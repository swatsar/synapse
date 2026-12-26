"""P1.16 isolated diagnostic contract: minimal binary JSON targets.

This is an EXPERIMENTAL diagnostic format. It does not replace the production
structured-output contract in ``synapse/learning/error_detection.py``.
"""
from __future__ import annotations

import json
from dataclasses import dataclass

PROTOCOL_VERSION: str = "p116-class-focused-v1"
ALPHA: float = 0.8

# Exact minimal assistant targets. These are the ONLY supervised responses.
MINIMAL_TARGETS: dict[bool, str] = {
    True: '{"correct": true}',
    False: '{"correct": false}',
}


@dataclass(frozen=True)
class AlignedTarget:
    """A fully aligned assistant target after the chat template."""

    full_token_ids: list[int]
    labels: list[int]
    attention_mask: list[int]
    class_positions: list[int]  # indices into full_token_ids (unshifted)
    boolean_token_ids: list[int]
    class_token_count: int
    supervised_count: int
    class_token_fraction: float
    decoded_response: str

    def to_dict(self) -> dict:
        return {
            "full_token_ids": self.full_token_ids,
            "labels": self.labels,
            "attention_mask": self.attention_mask,
            "class_positions": self.class_positions,
            "boolean_token_ids": self.boolean_token_ids,
            "class_token_count": self.class_token_count,
            "supervised_count": self.supervised_count,
            "class_token_fraction": round(self.class_token_fraction, 4),
            "decoded_response": self.decoded_response,
            "protocol_version": PROTOCOL_VERSION,
        }


def minimal_target(correct: bool) -> str:
    """Return the exact minimal target string for a class."""
    return MINIMAL_TARGETS[bool(correct)]


def p116_prompt(task: str) -> str:
    """Diagnostic prompt used identically in P1.16 training and evaluation.

    Asks for the minimal JSON matching ``minimal_target``. This differs from
    the production 3-field contract on purpose - it is an isolated experiment.
    """
    return (
        "Проверь представленное математическое решение. Правильно ли выполнено вычисление?\n"
        f"Решение: {task}\n"
        'Верни строго JSON с одним полем: {"correct": true или false}. '
        "correct=true означает, что решение верно; correct=false — что в нём ошибка. "
        "Не добавляй других полей."
    )


def parse_minimal_verdict(text: str) -> bool | None:
    """Strict diagnostic parser: minimal JSON with a boolean `correct` only.

    Does not modify the production parser; invalid/unfinished output returns
    None (counted as an error for the true class by the caller).
    """
    raw = str(text or "").strip()
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        payload = json.loads(raw[start:end + 1])
    except ValueError:
        return None
    if not isinstance(payload, dict) or "correct" not in payload:
        return None
    value = payload["correct"]
    if not isinstance(value, bool):
        return None
    return value


def align_class_tokens(
    *,
    tokenizer,
    objective: str,
    correct: bool,
    enable_thinking: bool = False,
    system_prompt: str | None = None,
) -> AlignedTarget:
    """Align boolean value tokens to the chat-templated assistant target.

    No hard-coded token ids: the boolean token ids are discovered from the
    actual tokenization of the minimal target string, and their positions are
    located within the assistant (supervised) span of the full sequence. The
    class mask marks only the boolean VALUE tokens - never the `correct` key,
    never any text from the question.
    """
    from synapse.training.trainer import _chat_example

    response = minimal_target(correct)
    literal = "true" if correct else "false"
    example = _chat_example(
        tokenizer, objective, response, max_length=768,
        system_prompt=system_prompt, enable_thinking=enable_thinking,
    )
    if example.get("format") != "chat_template":
        raise ValueError("P1.16 requires the Qwen3 chat template")
    if example.get("truncated"):
        raise ValueError("P1.16 target was truncated")

    full_ids: list[int] = list(example["input_ids"])
    labels: list[int] = list(example["labels"])
    prompt_len: int = int(example["prompt_tokens"])

    # Locate the boolean value tokens by tokenizing the minimal response in
    # isolation, then map them to the tail of the supervised span. The chat
    # template appends the assistant turn verbatim, so the response tokens are
    # a suffix of full_ids (possibly followed by EOS/turn-ending tokens).
    response_ids = list(tokenizer.encode(response, add_special_tokens=False))
    if not response_ids:
        raise ValueError("empty response tokenization")

    # Discover which ids in the response correspond to the boolean value by
    # comparing the tokenizations of the two alternatives. Common prefix/suffix
    # ids belong to the JSON skeleton; the differing ids are the class signal.
    other = minimal_target(not correct)
    other_ids = list(tokenizer.encode(other, add_special_tokens=False))

    # Locate the boolean VALUE by character span in the response string, then
    # map that span onto token boundaries by cumulative decoded lengths. This
    # is robust to shared suffixes ('true'/'false' both end in 'e}'), to
    # different literal lengths, and to multi-token values - and never relies
    # on hard-coded token ids.
    literal_start = response.find(literal)
    if literal_start < 0:
        raise ValueError("boolean literal not found in response")
    literal_end = literal_start + len(literal)

    value_positions: list[int] = []
    cursor = 0
    for idx, tid in enumerate(response_ids):
        token_text = tokenizer.decode([tid], skip_special_tokens=False)
        token_start, token_end = cursor, cursor + len(token_text)
        cursor = token_end
        # Keep tokens overlapping the literal's character span.
        if token_end > literal_start and token_start < literal_end:
            value_positions.append(idx)

    # Drop leading tokens whose overlap is only whitespace before the literal.
    value_ids = [response_ids[i] for i in value_positions]
    if not value_ids:
        raise ValueError("could not isolate boolean value tokens")
    diff_idx = value_positions[0]

    # Map to full-sequence positions: response is a suffix of the supervised
    # span. Find the last occurrence of response_ids inside full_ids.
    start = -1
    for pos in range(len(full_ids) - len(response_ids), -1, -1):
        if full_ids[pos:pos + len(response_ids)] == response_ids:
            start = pos
            break
    if start < 0:
        raise ValueError("response tokens not found in full sequence")

    class_positions = [start + diff_idx + k for k in range(len(value_ids))]
    # Validate: class positions must be supervised (label != -100).
    if any(pos >= len(labels) or labels[pos] == -100 for pos in class_positions):
        raise ValueError("class tokens are not in the supervised span")
    # Validate: class positions must not be in the prompt.
    if any(pos < prompt_len for pos in class_positions):
        raise ValueError("class tokens leaked into prompt")

    supervised_count = sum(1 for v in labels if v != -100)
    attention = [1] * len(full_ids)
    return AlignedTarget(
        full_token_ids=full_ids,
        labels=labels,
        attention_mask=attention,
        class_positions=class_positions,
        boolean_token_ids=value_ids,
        class_token_count=len(value_ids),
        supervised_count=supervised_count,
        class_token_fraction=len(value_ids) / max(1, supervised_count),
        decoded_response=tokenizer.decode(
            [full_ids[p] for p in range(start, min(len(full_ids), start + len(response_ids)))],
            skip_special_tokens=False,
        ),
    )


__all__ = [
    "ALPHA", "MINIMAL_TARGETS", "PROTOCOL_VERSION", "AlignedTarget",
    "align_class_tokens", "minimal_target", "parse_minimal_verdict", "p116_prompt",
]
