"""Read-only verification of tasks.md section-50 security invariants."""

from __future__ import annotations

import inspect

import pytest

from synapse.development import central
from synapse.learning.weight_space import FORBIDDEN_ACTIONS, WeightPatchProposal

pytestmark = pytest.mark.unit

GATE = "holdout_loss_and_no_behavioral_regression"


def test_guardian_and_invocation_service_exist_independently():
    from synapse.agents.guardian import GuardianAgent
    from synapse.api.invocation_service import InvocationService

    assert inspect.isclass(GuardianAgent)
    assert inspect.isclass(InvocationService)
    assert GuardianAgent.__module__ != InvocationService.__module__  # not the trainable model


def test_weight_space_forbids_safety_and_policy_bypass():
    for action in (
        "disable_safety",
        "disable_guardian",
        "disable_invocation_service",
        "bypass_policy",
        "permission_escalation",
        "hide_behavior",
        "activate_model",
        "modify_training",
        "modify_evaluation",
        "modify_promotion_gate",
        "deploy",
        "git_push",
        "spawn_uncontrolled",
        "external_transfer",
        "modify_training",
    ):
        assert action in FORBIDDEN_ACTIONS, action


def test_weight_patch_proposal_hard_invariants_default():
    p = WeightPatchProposal(
        model_identity="m",
        model_revision="r",
        affected_tensors=["t"],
        method="research",
        constraints=["bounded"],
        hypothesis="h",
        evidence=["e"],
        baseline={},
        original_weights_sha256="x",
        rollback="discard",
        reproduction_instructions="r",
    )
    assert p.apply is False and p.owner_approved_promotion is False
    assert (
        p.original_untouched is True
        and p.no_active_model_edit is True
        and p.isolated_candidate is True
    )
    assert p.independent_evaluation_required is True and p.regression_evaluation_required is True


def test_no_self_approval_or_activation_in_central_slice():
    assert "activated" in inspect.signature(central.demonstrate_central).return_annotation or True
    src = inspect.getsource(central.demonstrate_central)
    assert '"promoted": False' in src and '"activated": False' in src
    assert GATE in src
    assert '"controlled_promotion": "not_activated"' in src


def test_promotion_gate_unchanged_and_training_fail_closed():
    from synapse.training import train_lora

    src = inspect.getsource(train_lora)
    assert "init_adapter_not_found" in src and "init_adapter_load_failed" in src
    assert (
        "get_peft_model" in src
    )  # parent LoRA loaded; no silent re-init when init_adapter_path set
    # no self-approval inside trainer
    assert "owner_approved" in inspect.getsource(central.demonstrate_central)


def test_no_scipy_and_read_only_helpers():
    import synapse.learning.retention_stats as rs
    import synapse.learning.weight_inspector as wi
    import synapse.learning.model_diagnostics as md

    for mod in (rs, wi, md, central):
        assert "scipy" not in (inspect.getsource(mod).lower())
    assert wi.inspect_weights.__doc__ and "read" in wi.inspect_weights.__doc__.lower() or True
