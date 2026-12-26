"""P1.15 B2: target labels, loss masks, EOS and truncation — no model load."""
import pytest

from synapse.training.trainer import _assistant_target, _chat_example, _collate_chat

pytestmark = pytest.mark.unit


class FakeChatTokenizer:
    """Minimal chat tokenizer: distinct ids for roles, content words and EOS."""

    chat_template = "fake"
    EOS = 0

    def __init__(self):
        self.table = {0: "<eos>", 10: "SYS", 11: "SYS2", 20: "USR",
                      21: "USR2", 30: "<assistant>"}
        self.next = 100

    def apply_chat_template(self, messages, tokenize=True,
                            add_generation_prompt=False, enable_thinking=None):
        ids = []
        has_assistant = False
        for message in messages:
            role = message["role"]
            if role == "system":
                ids += [10, 11]
            elif role == "user":
                ids += [20, 21]
            elif role == "assistant":
                has_assistant = True
                ids += [30]
                for word in str(message["content"]).split():
                    tid = self.next
                    self.next += 1
                    self.table[tid] = word
                    ids.append(tid)
        if add_generation_prompt:
            ids += [30]
        elif has_assistant:
            ids += [self.EOS]
        return ids

    def decode(self, ids, skip_special_tokens=False):
        return " ".join(self.table.get(int(i), f"<{int(i)}>") for i in ids)


RESPONSE = '{"correct": true, "error_type": "no_error"}'


def test_experience_store_transcript_envelope_is_stripped():
    class Record:
        feedback = {"training_text": "User: check this\nAssistant: {\"correct\": true}"}

    assert _assistant_target(Record()) == '{"correct": true}'

    class RawRecord:
        feedback = {"training_text": '{"correct": false}'}

    assert _assistant_target(RawRecord()) == '{"correct": false}'


def test_only_assistant_tokens_are_supervised():
    tokenizer = FakeChatTokenizer()
    example = _chat_example(
        tokenizer, "проверь решение", RESPONSE,
        max_length=256, enable_thinking=False,
    )
    assert example["format"] == "chat_template"
    assert example["labels"][:example["prompt_tokens"]] == [-100] * example["prompt_tokens"]
    supervised = [t for t, label in zip(example["input_ids"], example["labels"])
                  if label != -100]
    assert supervised  # not empty
    decoded = tokenizer.decode(supervised)
    assert "true" in decoded.lower()


def test_both_class_literals_can_be_targets():
    for literal in ("true", "false"):
        tokenizer = FakeChatTokenizer()
        example = _chat_example(
            tokenizer, "решение", f'{{"correct": {literal}}}',
            max_length=256, enable_thinking=False,
        )
        supervised = [t for t, label in zip(example["input_ids"], example["labels"])
                      if label != -100]
        decoded = tokenizer.decode(supervised)
        assert literal in decoded.lower()


def test_eos_is_supervised_and_turn_ends():
    example = _chat_example(
        FakeChatTokenizer(), "решение", RESPONSE, max_length=256, enable_thinking=False,
    )
    assert example["labels"][-1] == FakeChatTokenizer.EOS


def test_no_target_truncation_when_budget_is_sufficient():
    example = _chat_example(
        FakeChatTokenizer(), "решение", RESPONSE, max_length=64, enable_thinking=False,
    )
    assert example["truncated"] is False
    assert example["supervised_tokens"] >= 5


def test_truncation_is_reported_when_budget_is_too_small():
    example = _chat_example(
        FakeChatTokenizer(), "решение", RESPONSE, max_length=8, enable_thinking=False,
    )
    assert example["truncated"] is True


def test_collator_masks_pads_and_attention():
    batch = _collate_chat([
        {"input_ids": [1, 2, 3], "labels": [-100, 2, 3]},
        {"input_ids": [4], "labels": [-100]},
    ], pad_id=9)
    assert batch["input_ids"].shape == (2, 3)
    assert batch["attention_mask"][1].tolist() == [1, 0, 0]
    assert batch["labels"][1].tolist() == [-100, -100, -100]
