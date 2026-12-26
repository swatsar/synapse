"""Torch-free contracts: tokenizer, config, registry, corpus and deterministic split."""

from __future__ import annotations

import json

import pytest

from synapse.experience import ExperienceRecord, ExperienceStore
from synapse.neural_core.config import CoreConfig, TINY_CORE_CONFIG
from synapse.neural_core.data import build_corpus, corpus_status, split_corpus
from synapse.neural_core.registry import CoreRegistry
from synapse.neural_core.tokenizer import (
    BOS_ID,
    EOS_ID,
    PAD_ID,
    VOCAB_SIZE,
    ByteTokenizer,
)

pytestmark = pytest.mark.unit


def _record(**overrides) -> ExperienceRecord:
    defaults = {
        "task_id": "task-1",
        "objective": "Explain X",
        "provider": "opencode",
        "model": "opencode/teacher",
        "execution_success": True,
        "verifier_passed": True,
        "verifier_status": "passed",
        "eligibility": "eligible",
        "feedback": {"training_text": "User: Explain X\nAssistant: Answer one."},
        "provenance": {"source": "http_task"},
        "created_at": "2026-12-25T01:00:00+00:00",
    }
    defaults.update(overrides)
    return ExperienceRecord(**defaults)


def _sample_records() -> list[ExperienceRecord]:
    return [
        _record(),
        _record(
            task_id="task-2",
            provider="local_transformers",
            model="local/qwen",
            feedback={"training_text": "User: Write Y\nAssistant: Local answer."},
        ),
        _record(
            task_id="task-3",
            provider="documentation",
            model=None,
            provenance={"source": "grounded_self_study"},
            feedback={"training_text": "User: Fact Z\nAssistant: Documented fact."},
        ),
        _record(
            task_id="task-rejected",
            objective="Wrong answer",
            verifier_passed=False,
            verifier_status="failed",
            eligibility="ineligible",
            feedback={
                "candidate_training_text": ("User: Wrong answer\nAssistant: Incorrect."),
                "human_feedback": {"passed": False},
            },
        ),
        _record(
            task_id="task-candidate",
            objective="Draft answer",
            verifier_passed=None,
            verifier_status="inconclusive",
            eligibility="ineligible",
            feedback={"candidate_training_text": "User: Draft answer\nAssistant: Draft."},
        ),
        _record(
            task_id="task-private",
            objective="Private",
            privacy={"allow_training": False},
            feedback={"training_text": "User: Private\nAssistant: Private answer."},
        ),
        _record(
            task_id="task-secret",
            objective="Secret",
            feedback={"training_text": "User: Secret\nAssistant: api_key=abcdef123456"},
        ),
    ]


def test_byte_tokenizer_roundtrip_truncation_and_decode():
    tokenizer = ByteTokenizer()
    assert len(tokenizer) == tokenizer.vocab_size == VOCAB_SIZE
    text = "Привет, мир! code(): 42 🚀"
    ids = tokenizer.encode(text)
    assert ids[0] == BOS_ID and ids[-1] == EOS_ID
    assert tokenizer.decode(ids) == text
    assert tokenizer.decode([BOS_ID, PAD_ID, EOS_ID, *list(b"ok")]) == "ok"
    truncated = tokenizer.encode("abcdef", max_length=4)
    assert len(truncated) == 4
    assert truncated[0] == BOS_ID and truncated[-1] == EOS_ID
    no_eos = tokenizer.encode("abc", add_eos=False, add_bos=False)
    assert no_eos == [97, 98, 99]
    with pytest.raises(ValueError, match="max_length"):
        tokenizer.encode("x", max_length=0)


def test_core_config_validation_and_roundtrip():
    config = TINY_CORE_CONFIG
    assert CoreConfig.from_dict(config.to_dict()) == config
    with pytest.raises(ValueError, match="divisible"):
        CoreConfig(dim=15, heads=4)
    with pytest.raises(ValueError, match="max_seq_len"):
        CoreConfig(max_seq_len=4)
    with pytest.raises(ValueError, match="top_k"):
        CoreConfig(experts=2, top_k=3)
    with pytest.raises(ValueError, match="non-negative"):
        CoreConfig(value_loss_weight=-0.1)


def test_candidate_registry_versions_are_atomic_and_never_activated(tmp_path):
    registry = CoreRegistry(tmp_path)
    assert registry.list_versions() == []
    assert registry.status()["versions_count"] == 0
    assert registry.status()["activation_pointer"] is None

    for index in range(2):
        version_id = f"core_test_{index}"
        version_dir = registry.version_dir(version_id)
        version_dir.mkdir(parents=True)
        (version_dir / "manifest.json").write_text(
            json.dumps({"version_id": version_id, "status": "candidate"}),
            encoding="utf-8",
        )
        registry.record_version(
            {
                "version_id": version_id,
                "created_at": f"2026-12-25T01:0{index}:00+00:00",
                "status": "candidate",
                "parameter_count": 123,
            }
        )
    versions = registry.list_versions()
    assert [item["version_id"] for item in versions] == [
        "core_test_1",
        "core_test_0",
    ]
    status = registry.status()
    assert status["versions_count"] == 2
    assert status["latest_version"] == "core_test_1"
    assert status["activated"] is False and status["activation_pointer"] is None
    assert registry.get_manifest("core_test_1")["version_id"] == "core_test_1"
    assert registry.get_manifest("../escape") is None
    index = json.loads(registry.index_path.read_text(encoding="utf-8"))
    assert index["activated_pointer"] is None
    with pytest.raises(ValueError, match="already registered"):
        registry.record_version({"version_id": "core_test_1"})
    with pytest.raises(ValueError, match="version"):
        registry.record_version({"version_id": "../bad"})


def test_corpus_uses_verified_lm_and_rejected_value_only(tmp_path):
    workspace = tmp_path / "workspace"
    store = ExperienceStore(workspace / ".synapse" / "experience.sqlite3")
    for record in _sample_records():
        store.append(record)
    try:
        corpus = build_corpus(store, max_examples=10, max_value_examples=10)
        assert corpus.records_total == 7
        assert corpus.training_examples == 3
        assert corpus.value_examples == 4
        assert corpus.by_origin == {
            "external_teacher": 1,
            "local_model": 1,
            "grounded_self_study": 1,
        }
        assert corpus.skipped["candidate"] == 1
        assert corpus.skipped["privacy_blocked"] == 1
        assert corpus.skipped["secret_like"] == 1
        assert len(corpus.examples) == 4
        verified = [item for item in corpus.examples if item.lm_target]
        rejected = [item for item in corpus.examples if not item.lm_target]
        assert len(verified) == 3 and all(item.value_target == 1.0 for item in verified)
        assert len(rejected) == 1 and rejected[0].value_target == 0.0
        summary = corpus.to_dict()
        assert "Incorrect" not in json.dumps(summary, ensure_ascii=False)
        assert "example_keys_sha256" in summary

        train_a, val_a = split_corpus(corpus, validation_fraction=0.25)
        train_b, val_b = split_corpus(corpus, validation_fraction=0.25)
        assert [item.example_key for item in train_a] == [item.example_key for item in train_b]
        assert [item.example_key for item in val_a] == [item.example_key for item in val_b]
        train_keys = {item.example_key for item in train_a}
        val_keys = {item.example_key for item in val_a}
        assert train_keys and val_keys
        assert not (train_keys & val_keys)
        assert train_keys | val_keys == {item.example_key for item in corpus.examples}
        with pytest.raises(ValueError, match="validation_fraction"):
            split_corpus(corpus, validation_fraction=0.75)

        limited = build_corpus(
            store,
            max_examples=1,
            max_value_examples=0,
        )
        assert limited.training_examples == 1
        assert limited.skipped["over_limit"] >= 3
        assert corpus_status(None)["available"] is False
    finally:
        store.close()
