"""Phase 11 P1 experiment-infrastructure tests (CPU, small configs)."""

from __future__ import annotations

import math

import pytest

torch = pytest.importorskip("torch")

from synapse.neural_core import experiments as exp  # noqa: E402
from synapse.neural_core.config import CoreConfig  # noqa: E402
from synapse.neural_core.model import SynapseHybridCore  # noqa: E402
from synapse.neural_core.tokenizer import VOCAB_SIZE  # noqa: E402

pytestmark = pytest.mark.unit


def _tiny_config() -> CoreConfig:
    return CoreConfig(
        dim=16,
        layers=1,
        heads=2,
        max_seq_len=32,
        experts=2,
        expert_hidden=24,
        top_k=1,
    )


def test_split_documents_deduplicates_and_never_leaks_across_splits():
    docs = [f"document {i} unique text {i * 7}" for i in range(120)]
    docs += ["document 0 unique text 0", "document 1 unique text 7"]
    result = exp.split_documents_no_leakage(
        docs, seed=11, train_fraction=0.7, validation_fraction=0.15
    )
    audit = result["audit"]
    assert audit["input_documents"] == 122
    assert audit["unique_documents"] == 120
    assert audit["duplicates_removed"] == 2
    assert audit["hash_overlap"] == {
        "train_validation": 0,
        "train_test": 0,
        "validation_test": 0,
    }
    assert sum(audit["documents"].values()) == 120
    assert all(audit["documents"][name] > 0 for name in ("train", "validation", "test"))
    # Deterministic for the same seed.
    again = exp.split_documents_no_leakage(
        docs, seed=11, train_fraction=0.7, validation_fraction=0.15
    )
    assert result["splits"] == again["splits"]
    with pytest.raises(ValueError):
        exp.split_documents_no_leakage(docs, train_fraction=0.5, validation_fraction=0.6)


def test_batcher_is_deterministic_and_epoch_shuffled():
    chunks = torch.arange(5 * 8, dtype=torch.long).reshape(5, 8)
    first = exp.ByteChunkBatcher(chunks, batch_size=2, seed=7, device="cpu")
    second = exp.ByteChunkBatcher(chunks, batch_size=2, seed=7, device="cpu")
    for step in (0, 1, 2, 3, 7):
        assert first.indices_for_step(step) == second.indices_for_step(step)
        assert torch.equal(first.batch(step)["input_ids"], second.batch(step)["input_ids"])
    # Same seed reproduces the same epoch ordering and wrap behaviour.
    assert len(first.indices_for_step(0)) == 2
    assert len(set(first.indices_for_step(2))) == 2
    assert len(first.indices_for_step(11)) == 2
    assert set(first.indices_for_step(0)) != set(second.indices_for_step(1))
    with pytest.raises(ValueError):
        exp.ByteChunkBatcher(chunks, batch_size=0, seed=7)


def test_lr_schedule_warmup_and_cosine_decay():
    spec = exp.TrainSpec(steps=20, learning_rate=1e-3, warmup_steps=4, min_lr_ratio=0.1)
    assert exp.lr_at_step(0, spec) == 0.0
    assert exp.lr_at_step(2, spec) == pytest.approx(5e-4)
    assert exp.lr_at_step(4, spec) == pytest.approx(1e-3)
    assert exp.lr_at_step(12, spec) == pytest.approx(5.5e-4, rel=1e-3)
    assert exp.lr_at_step(20, spec) == pytest.approx(1e-4, rel=1e-6)
    assert exp.lr_at_step(25, spec) >= 1e-4 - 1e-12


def test_train_checkpoint_resume_matches_uninterrupted_run(tmp_path):
    docs = exp.make_synthetic_lm_documents(seed=3, count=24)
    split = exp.split_documents_no_leakage(docs, seed=3)
    ids = exp.encode_documents(split["splits"]["train"])
    chunks = exp.make_chunks(ids, 32)
    assert chunks.shape[0] >= 3
    config = _tiny_config()
    batcher = exp.ByteChunkBatcher(chunks, batch_size=2, seed=5, device="cpu")

    torch.manual_seed(17)
    straight = SynapseHybridCore(config)
    spec_full = exp.TrainSpec(
        steps=6,
        batch_size=2,
        seq_len=32,
        learning_rate=2e-3,
        warmup_steps=2,
        seed=17,
        device="cpu",
        logit_every=3,
    )
    full_dir = tmp_path / "full"
    full = exp.train_lm(straight, batcher, spec_full, output_dir=full_dir)
    assert full["status"] == "completed"
    assert len(full["history"]) == 6
    assert full["tokens_total"] == 6 * 2 * 31
    assert full["history"][-1]["step"] == 6
    assert full["checkpoint"]["sha256"] == exp.sha256_file(full["checkpoint_path"])
    assert (full_dir / "history.json").is_file()
    loaded = exp.load_checkpoint(full["checkpoint_path"], map_location="cpu")
    assert loaded["step"] == 6
    assert loaded["spec"]["steps"] == 6

    # Reproduce the state after step 3 of the *same* six-step schedule, save a
    # checkpoint, then resume a fresh model for steps 4..6.
    torch.manual_seed(17)
    first = SynapseHybridCore(config)
    optimizer = torch.optim.AdamW(first.parameters(), lr=2e-3, weight_decay=0.01)
    prefix_history: list[dict[str, object]] = []
    for step in range(1, 4):
        lr = exp.lr_at_step(step, spec_full)
        for group in optimizer.param_groups:
            group["lr"] = lr
        batch = batcher.batch(step - 1)
        optimizer.zero_grad(set_to_none=True)
        output = first(
            input_ids=batch["input_ids"],
            attention_mask=batch["attention_mask"],
            labels=batch["labels"],
            lm_weight=batch["lm_weight"],
            value_targets=batch["value_targets"],
        )
        output["loss"].backward()
        torch.nn.utils.clip_grad_norm_(first.parameters(), spec_full.grad_clip)
        optimizer.step()
        prefix_history.append(
            {
                "step": step,
                "lr": round(lr, 10),
                "loss": round(float(output["loss"].detach().item()), 6),
                "supervised_tokens": int(output["supervised_lm_tokens"]),
            }
        )
    short_dir = tmp_path / "short"
    checkpoint = exp.save_checkpoint(
        short_dir / "mid.pt",
        model=first,
        optimizer=optimizer,
        step=3,
        spec=spec_full,
        history=prefix_history,
        evals=[],
    )
    assert [row["loss"] for row in prefix_history] == [row["loss"] for row in full["history"][:3]]
    torch.manual_seed(999)
    resumed_model = SynapseHybridCore(config)
    resumed = exp.train_lm(
        resumed_model,
        batcher,
        spec_full,
        output_dir=short_dir,
        resume_checkpoint=checkpoint["path"],
    )
    assert resumed["resumed"] is True
    assert resumed["start_step"] == 3
    assert len(resumed["history"]) == 6
    assert [row["loss"] for row in resumed["history"]] == [row["loss"] for row in full["history"]]
    assert [row["lr"] for row in resumed["history"]] == [row["lr"] for row in full["history"]]
    for key, value in straight.state_dict().items():
        assert torch.allclose(value, resumed_model.state_dict()[key], atol=1e-6), key


def test_stop_at_step_then_resume_matches_uninterrupted_run(tmp_path):
    docs = exp.make_synthetic_lm_documents(seed=3, count=24)
    split = exp.split_documents_no_leakage(docs, seed=3)
    chunks = exp.make_chunks(exp.encode_documents(split["splits"]["train"]), 32)
    config = _tiny_config()
    spec = exp.TrainSpec(
        steps=6,
        batch_size=2,
        seq_len=32,
        learning_rate=2e-3,
        warmup_steps=2,
        seed=17,
        device="cpu",
        logit_every=3,
    )
    batcher = exp.ByteChunkBatcher(chunks, batch_size=2, seed=5, device="cpu")
    torch.manual_seed(17)
    straight = exp.train_lm(
        SynapseHybridCore(config), batcher, spec, output_dir=tmp_path / "straight"
    )
    torch.manual_seed(17)
    partial = exp.train_lm(
        SynapseHybridCore(config),
        batcher,
        spec,
        output_dir=tmp_path / "split",
        checkpoint_name="mid.pt",
        stop_at_step=3,
    )
    assert partial["steps"] == 3
    assert partial["planned_steps"] == 6
    assert partial["resumed"] is False
    assert partial["checkpoint"]["step"] == 3
    resumed = exp.train_lm(
        SynapseHybridCore(config),
        batcher,
        spec,
        output_dir=tmp_path / "split",
        resume_checkpoint=partial["checkpoint_path"],
    )
    assert resumed["steps"] == 6
    assert resumed["start_step"] == 3
    assert resumed["resumed"] is True
    assert [row["loss"] for row in resumed["history"]] == [
        row["loss"] for row in straight["history"]
    ]
    assert [row["lr"] for row in resumed["history"]] == [row["lr"] for row in straight["history"]]
    with pytest.raises(ValueError):
        exp.train_lm(
            SynapseHybridCore(config),
            batcher,
            spec,
            output_dir=tmp_path / "bad",
            stop_at_step=7,
        )


def test_evaluate_lm_metrics_match_manual_shifted_cross_entropy():
    chunks = torch.tensor([[1, 2, 3, 4, 5], [5, 4, 3, 2, 1]], dtype=torch.long)
    torch.manual_seed(5)
    model = SynapseHybridCore(_tiny_config()).eval()
    result = exp.evaluate_lm(model, chunks, batch_size=2, device="cpu")
    with torch.no_grad():
        out = model(input_ids=chunks, labels=chunks)
        manual = float(out["lm_loss"].item())
    assert result["mean_cross_entropy"] == pytest.approx(manual, abs=1e-6)
    assert result["perplexity"] == pytest.approx(math.exp(manual), rel=1e-4)
    assert result["bits_per_byte"] == pytest.approx(manual / math.log(2.0), abs=1e-6)
    assert result["supervised_positions"] == 8
    assert result["all_logits_finite"] is True
    assert 0.0 <= result["next_byte_accuracy"] <= 1.0
    assert result["top5_accuracy"] >= result["next_byte_accuracy"]
    with pytest.raises(ValueError):
        exp.evaluate_lm(model, torch.empty((0, 5), dtype=torch.long))


def test_uniform_unigram_and_bigram_baselines_are_exact_on_toy_data():
    uniform = exp.uniform_baseline()
    assert uniform["mean_cross_entropy"] == pytest.approx(math.log(VOCAB_SIZE), abs=1e-6)
    assert uniform["perplexity"] == pytest.approx(VOCAB_SIZE, abs=1e-4)
    assert uniform["next_byte_accuracy"] == pytest.approx(1 / VOCAB_SIZE, abs=1e-8)

    # Repeated pattern makes the bigram baseline much better than uniform.
    data = torch.tensor([[1, 2, 1, 2, 1, 2], [1, 2, 1, 2, 1, 2]], dtype=torch.long)
    unigram = exp.UnigramBaseline(smoothing=0.1).fit(data)
    uni_eval = unigram.evaluate(data)
    assert math.isfinite(uni_eval["mean_cross_entropy"])
    assert uni_eval["next_byte_accuracy"] > 0.0
    bigram = exp.BigramBaseline(smoothing=0.1).fit(data)
    bi_eval = bigram.evaluate(data)
    assert bi_eval["mean_cross_entropy"] < uni_eval["mean_cross_entropy"]
    assert bi_eval["next_byte_accuracy"] == pytest.approx(1.0, abs=1e-8)
    # Manual bigram probability for the 1 -> 2 transition under smoothing.
    logp = bigram.log_probs()
    manual_smooth_bigram = (6.0 + 0.1) / (6.0 + 0.1 * VOCAB_SIZE)
    assert torch.exp(logp[1, 2]).item() == pytest.approx(manual_smooth_bigram, rel=1e-6)
    with pytest.raises(ValueError):
        exp.BigramBaseline().fit(torch.tensor([1]))
    with pytest.raises(RuntimeError):
        exp.UnigramBaseline().log_probs()


def test_make_synthetic_documents_and_chunks_are_deterministic():
    first = exp.make_synthetic_lm_documents(seed=9, count=12)
    second = exp.make_synthetic_lm_documents(seed=9, count=12)
    assert first == second
    assert len(first) == 12
    ids = exp.encode_documents(first[:2], max_chars=300)
    assert ids[0] == 257  # BOS
    chunks = exp.make_chunks(ids, 32)
    assert chunks.shape == (len(ids) // 32, 32)
    with pytest.raises(ValueError):
        exp.make_chunks(ids, 1)
