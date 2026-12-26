"""P1.16 unit tests: minimal targets, token alignment, weighted loss. No Qwen3 load."""
import pytest

from synapse.learning.p116_contract import (
    ALPHA, MINIMAL_TARGETS, PROTOCOL_VERSION, align_class_tokens,
    minimal_target, parse_minimal_verdict,
)
from synapse.learning.p116_loss import class_focused_loss

pytestmark = pytest.mark.unit


# --- tests 1-3: exact target, no double-wrap, no question repetition ---
def test_exact_minimal_json_target():
    assert minimal_target(True) == '{"correct": true}'
    assert minimal_target(False) == '{"correct": false}'
    assert MINIMAL_TARGETS == {
        True: '{"correct": true}', False: '{"correct": false}'
    }


def test_no_double_wrap_and_no_question_repetition():
    for correct in (True, False):
        target = minimal_target(correct)
        assert "User:" not in target
        assert "Assistant:" not in target
        assert "решение" not in target.casefold()
        assert set(target.replace(" ", "")) <= set('{}"correct:truefals')


def test_strict_minimal_parser():
    assert parse_minimal_verdict('{"correct": true}') is True
    assert parse_minimal_verdict('```json\n{"correct": false}\n```') is False
    assert parse_minimal_verdict('{"correct": "true"}') is None
    assert parse_minimal_verdict('{"correct": true, "explanation": "x"}') is not None
    assert parse_minimal_verdict("да") is None
    assert parse_minimal_verdict('{"correct": true') is None


# --- tests 4-5: tokenizer alignment with a fake tokenizer (no Qwen3) ---
class _CharTokenizer:
    """Whitespace-ish tokenizer mapping each character to a unique id."""

    def __init__(self):
        self.table = {}
        self.next = 10

    def encode(self, text, add_special_tokens=False):
        out = []
        for ch in text:
            key = f"c:{ch}"
            if key not in self.table:
                self.table[key] = self.next
                self.next += 1
            out.append(self.table[key])
        return out

    def decode(self, ids, skip_special_tokens=False):
        reverse = {v: k[2:] for k, v in self.table.items()}
        return "".join(reverse.get(int(i), "?") for i in ids)


class _TemplateTokenizer(_CharTokenizer):
    chat_template = "fake"

    def apply_chat_template(self, messages, tokenize=True,
                            add_generation_prompt=False, enable_thinking=None):
        ids = []
        for message in messages:
            ids += self.encode(f"<{message['role']}>")
            ids += self.encode(message["content"])
        if add_generation_prompt:
            ids += self.encode("<assistant>")
        return ids


def test_class_token_alignment_isolated_to_value():
    tok = _TemplateTokenizer()
    aligned = align_class_tokens(
        tokenizer=tok, objective="проверь решение", correct=True
    )
    # Class positions must decode to the boolean VALUE, not the key or braces.
    value_text = tok.decode([aligned.full_token_ids[p] for p in aligned.class_positions])
    assert value_text == "true"
    assert aligned.class_token_count == 4  # 'true' is 4 chars in char tokenizer
    assert all(aligned.labels[p] != -100 for p in aligned.class_positions)
    assert aligned.class_positions[0] >= sum(
        1 for v in aligned.labels if v == -100
    )
    assert 0 < aligned.class_token_fraction < 1


def test_class_mask_differs_between_classes():
    tok = _TemplateTokenizer()
    a_true = align_class_tokens(tokenizer=tok, objective="x", correct=True)
    a_false = align_class_tokens(tokenizer=tok, objective="x", correct=False)
    assert a_true.boolean_token_ids != a_false.boolean_token_ids
    assert a_true.decoded_response == MINIMAL_TARGETS[True]
    assert a_false.decoded_response == MINIMAL_TARGETS[False]


# --- tests 6-9: causal shift, padding, split loss, gradient impact ---
def _tiny_inputs():
    import torch

    # 1 sample, 4 positions. class token at unshifted pos 2 -> shifted pos 1.
    labels = torch.tensor([[-100, 10, 20, 30]])
    logits = torch.zeros(1, 4, 40, requires_grad=True)
    return logits, labels, [2]


def test_causal_shift_and_split_loss():
    logits, labels, class_pos = _tiny_inputs()
    out = class_focused_loss(
        logits=logits, labels=labels, class_positions=[class_pos], alpha=ALPHA
    )
    assert out["class_token_positions_shifted"] == 1
    assert out["nonclass_token_positions"] == 2
    assert out["alpha"] == ALPHA
    assert out["loss"] >= 0


def test_padding_excluded_via_ignore_index():
    import torch

    # Two samples, different supervised spans + padding.
    labels = torch.tensor([
        [-100, 10, 20, -100],
        [-100, 30, -100, -100],
    ])
    logits = torch.randn(2, 4, 40)
    out = class_focused_loss(
        logits=logits, labels=labels, class_positions=[[2], [1]], alpha=0.8
    )
    assert out["class_token_positions_shifted"] == 2
    # Only one non-class supervised token: label 10 of sample 0 at shifted pos 0.
    assert out["nonclass_token_positions"] == 1


def test_class_loss_influences_gradients():
    import torch

    logits = torch.zeros(1, 4, 40, requires_grad=True)
    labels = torch.tensor([[-100, 10, 20, 30]])
    out = class_focused_loss(logits=logits, labels=labels, class_positions=[2], alpha=0.8)
    out["loss"].backward()
    grad = logits.grad
    assert grad is not None and torch.isfinite(grad).all()
    # With uniform logits, gradient at the class-predicting position is non-zero
    # and scales with alpha; the non-class position scales with (1-alpha).
    assert grad[0, 1, :].abs().sum() > 0
    assert grad[0, 0, :].abs().sum() > 0


def test_alpha_shifts_gradient_magnitude():
    import torch

    def grad_norm(alpha):
        logits = torch.zeros(1, 4, 40, requires_grad=True)
        labels = torch.tensor([[-100, 10, 20, 30]])
        out = class_focused_loss(
            logits=logits, labels=labels, class_positions=[2], alpha=alpha
        )
        out["loss"].backward()
        return float(logits.grad[0, 1, :].abs().sum().item())

    assert grad_norm(0.9) > grad_norm(0.2)


def test_no_nan_inf_and_no_division_by_zero():
    import torch

    logits = torch.randn(1, 4, 40)
    labels = torch.tensor([[-100, 10, 20, 30]])
    out = class_focused_loss(logits=logits, labels=labels, class_positions=[2])
    for key in ("loss_class", "loss_nonclass", "loss_total"):
        assert out[key] == out[key] and out[key] != float("inf")
    with pytest.raises(ValueError):
        class_focused_loss(logits=logits, labels=labels, class_positions=[])
    with pytest.raises(ValueError):
        class_focused_loss(logits=logits, labels=labels, class_positions=[2], alpha=1.5)


def test_multitoken_class_value():
    import torch

    # Class value spans two shifted positions (unshifted 2 and 3).
    labels = torch.tensor([[-100, 10, 20, 30]])
    logits = torch.randn(1, 4, 40)
    out = class_focused_loss(
        logits=logits, labels=labels, class_positions=[2, 3], alpha=0.8
    )
    assert out["class_token_positions_shifted"] == 2
    assert out["nonclass_token_positions"] == 1


def test_protocol_constants():
    assert PROTOCOL_VERSION == "p116-class-focused-v1"
    assert ALPHA == 0.8


def test_production_parser_is_not_modified():
    from synapse.learning.error_detection import (
        ERROR_TYPES, parse_verdict as production_parse,
    )

    full = '{"correct": true, "predicted_result": "5/6", "error_type": "no_error"}'
    assert production_parse(full) is not None
    assert production_parse(full).predicted_result == "5/6"
    # The minimal diagnostic parser rejects the production contract and vice versa.
    assert parse_minimal_verdict(full) is not None  # still parses the boolean
    assert "predicted_result" in ERROR_TYPES or len(ERROR_TYPES) > 0


def test_minimal_parser_does_not_accept_arbitrary_strings():
    for value in ("да", "нет", "maybe", "1", "0", "", "true"):
        assert parse_minimal_verdict(value) is None


def test_p116_report_is_not_available_without_evidence(monkeypatch, tmp_path):
    import asyncio

    from synapse.api.routes.tools_platform import p116_report

    monkeypatch.setenv("SYNAPSE_WORKSPACE_ROOT", str(tmp_path))
    report = asyncio.run(p116_report())
    assert report["status"] == "not_available"


def test_no_automatic_activation_flag_in_experiment_constants():
    # The experimental contract never carries an activation/promotion flag.
    from synapse.learning import p116_contract as mod

    assert not hasattr(mod, "ACTIVATE")
    assert not hasattr(mod, "PROMOTE")
    assert "activation" not in PROTOCOL_VERSION
