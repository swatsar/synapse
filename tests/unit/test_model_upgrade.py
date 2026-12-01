"""P1.13 approval-gated model upgrade contracts."""
import pytest

from synapse.models.model_upgrade import (
    QWEN3_REPO, QWEN3_REVISION, ThinkingModePolicy, build_qwen3_proposal,
    render_chat,
)

pytestmark = pytest.mark.unit


def test_proposal_is_grounded_and_awaits_approval(tmp_path):
    proposal = build_qwen3_proposal(tmp_path)
    assert proposal.repo == QWEN3_REPO
    assert proposal.revision == QWEN3_REVISION
    assert proposal.license == "apache-2.0"
    assert proposal.status == "awaiting_owner_approval"
    assert proposal.download_bytes > 3_000_000_000
    assert proposal.free_disk_gb >= 0
    assert len(proposal.shards) == 2
    assert all(len(item["sha256"]) == 64 for item in proposal.shards)
    assert any("NOT compatible" in risk for risk in proposal.risks)


def test_frozen_comparison_separates_final_test():
    from synapse.learning.comparison import freeze_comparison

    protocol = freeze_comparison()
    assert protocol.scorer_version == "math-equivalence-v3"
    assert protocol.decoding["do_sample"] is False
    assert not set(protocol.subject_holdout_tasks) & set(protocol.protected_final_tasks)
    assert len(protocol.protected_final_tasks) == 8


def test_thinking_mode_policy_changes_template_and_budget():
    non_thinking = ThinkingModePolicy()
    thinking = ThinkingModePolicy(mode="thinking")
    assert non_thinking.template_kwargs() == {"enable_thinking": False}
    assert thinking.template_kwargs() == {"enable_thinking": True}
    assert thinking.generation_budget() > non_thinking.generation_budget()

    class Tokenizer:
        def apply_chat_template(self, messages, **kwargs):
            return kwargs

    assert render_chat(Tokenizer(), [], policy=non_thinking)["enable_thinking"] is False


def test_tokenizer_without_thinking_support_falls_back():
    class OldTokenizer:
        def apply_chat_template(self, messages, **kwargs):
            if "enable_thinking" in kwargs:
                raise TypeError("unsupported")
            return "rendered"

    assert render_chat(OldTokenizer(), [], policy=ThinkingModePolicy()) == "rendered"
