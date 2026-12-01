"""P1.12 chat-template training and label-masking contract."""
import pytest

from synapse.training.trainer import _chat_example, _collate_chat

pytestmark = pytest.mark.unit


class FakeTokenizer:
    chat_template = "fake"
    pad_token_id = 0
    eos_token_id = 2

    def apply_chat_template(self, messages, tokenize=True, add_generation_prompt=False, **kwargs):
        self.last_kwargs = kwargs
        if not tokenize:
            return "rendered"
        prefix = [1, 2]
        body = []
        for message in messages:
            body += [10 + len(str(message["content"]))]
            if message["role"] == "assistant":
                body += [77, 78]
        if add_generation_prompt:
            body += [99]
        return prefix + body


def test_chat_example_supervises_only_assistant_tokens():
    item = _chat_example(
        FakeTokenizer(), "question", "answer", max_length=64, system_prompt="sys"
    )
    assert item["format"] == "chat_template"
    assert item["prompt_tokens"] > 0 and item["supervised_tokens"] > 0
    assert item["labels"][: item["prompt_tokens"]] == [-100] * item["prompt_tokens"]
    assert item["labels"][item["prompt_tokens"] :] == item["input_ids"][item["prompt_tokens"] :]
    assert len(item["input_ids"]) == len(item["labels"])


def test_chat_example_truncation_is_flagged():
    item = _chat_example(FakeTokenizer(), "q", "a", max_length=3)
    assert item["truncated"] is True
    assert len(item["input_ids"]) == 3


def test_thinking_flag_is_forwarded_to_chat_template():
    tokenizer = FakeTokenizer()
    _chat_example(tokenizer, "q", "a", max_length=64, enable_thinking=False)
    assert tokenizer.last_kwargs["enable_thinking"] is False


def test_collate_pads_but_never_supervises_padding():
    examples = [
        {"input_ids": [5, 6, 7], "labels": [-100, 6, 7]},
        {"input_ids": [8], "labels": [-100]},
    ]
    batch = _collate_chat(examples, pad_id=0)
    assert batch["input_ids"].shape == (2, 3)
    assert batch["attention_mask"][1].tolist() == [1, 0, 0]
    assert batch["labels"][1].tolist() == [-100, -100, -100]


def test_tokenizer_without_chat_template_uses_explicit_fallback():
    class Raw(FakeTokenizer):
        chat_template = None

        def __call__(self, text, **kwargs):
            return {"input_ids": [[11, 12, 13]]}

    item = _chat_example(Raw(), "q", "a", max_length=16)
    assert item["format"] == "raw_fallback"
    assert item["supervised_tokens"] == len(item["input_ids"])
