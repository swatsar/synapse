import math

import pytest
import torch

from synapse.neural_core import benchmarks as bench
from synapse.neural_core.config import TINY_CORE_CONFIG
from synapse.neural_core.experiments import TrainSpec, train_lm
from synapse.neural_core.model import SynapseHybridCore
from synapse.neural_core.tokenizer import BOS_ID, EOS_ID, PAD_ID, VOCAB_SIZE

EXPECTED_TASKS = {
    "mqar",
    "copy",
    "selective_copy",
    "associative_recall",
    "induction",
    "modular_arithmetic",
}


def test_synthetic_task_specs_and_examples_are_deterministic():
    assert set(bench.SYNTHETIC_TASKS) == EXPECTED_TASKS
    for name, spec in bench.SYNTHETIC_TASKS.items():
        assert spec.official_status == "LOCAL_IMPLEMENTATION_NOT_OFFICIAL_HARNESS"
        first = bench.build_example(name, seed=11, index=3, split="train")
        second = bench.build_example(name, seed=11, index=3, split="train")
        assert first == second
        tokens = first["tokens"]
        labels = first["labels"]
        assert len(tokens) == len(labels) == spec.seq_len
        assert tokens[0] == BOS_ID and tokens[-1] == EOS_ID
        assert all(0 <= token < VOCAB_SIZE for token in tokens)
        supervised = [pos for pos, label in enumerate(labels) if label != -100]
        assert len(supervised) == spec.answer_tokens_per_example
        for pos in supervised:
            assert labels[pos] == tokens[pos]
            assert pos >= 1
        assert isinstance(bench.decode_example(first), str)
        assert "[" in bench.decode_example(first, show_labels=True)


def test_examples_do_not_use_pad_and_respect_sequence_budget():
    for name, spec in bench.SYNTHETIC_TASKS.items():
        example = bench.build_example(name, seed=5, index=0, split="train")
        assert PAD_ID not in example["tokens"]
        assert spec.seq_len <= 128


def test_modular_arithmetic_split_is_pair_disjoint_and_correct():
    train_pairs = set()
    for index in range(34):
        example = bench.build_example("modular_arithmetic", seed=3, index=index, split="train")
        text = bench.decode_example(example)
        body = text.replace("<bos>", "").replace("<eos>", "")
        a = int(body[0])
        b = int(body[2])
        c = int(body[4])
        assert (a + b) % 7 == c
        train_pairs.add((a, b))
        assert (a, b) in bench.MOD_TRAIN_PAIRS
    eval_pairs = set()
    for index in range(15):
        example = bench.build_example("modular_arithmetic", seed=3, index=index, split="eval")
        text = bench.decode_example(example)
        body = text.replace("<bos>", "").replace("<eos>", "")
        a = int(body[0])
        b = int(body[2])
        c = int(body[4])
        assert (a + b) % 7 == c
        assert (a, b) in bench.MOD_EVAL_PAIRS
        eval_pairs.add((a, b))
    assert not (train_pairs & eval_pairs)
    assert train_pairs <= set(bench.MOD_TRAIN_PAIRS)
    assert eval_pairs <= set(bench.MOD_EVAL_PAIRS)
    assert len(train_pairs) >= 10
    assert len(eval_pairs) >= 5


def test_collate_and_batcher_shapes_masks_and_determinism():
    batcher = bench.SyntheticTaskBatcher("copy", batch_size=3, seed=7, split="train", pad_to=32)
    batch = batcher.batch(step=2)
    assert batch["input_ids"].shape == (3, 32)
    assert batch["labels"].shape == (3, 32)
    assert batch["attention_mask"].shape == (3, 32)
    assert batch["attention_mask"][:, : bench.SYNTHETIC_TASKS["copy"].seq_len].all()
    assert not batch["attention_mask"][:, bench.SYNTHETIC_TASKS["copy"].seq_len :].any()
    assert (batch["input_ids"][:, bench.SYNTHETIC_TASKS["copy"].seq_len :] == PAD_ID).all()
    assert (batch["labels"][:, bench.SYNTHETIC_TASKS["copy"].seq_len :] == -100).all()
    assert torch.allclose(batch["lm_weight"], torch.ones(3))
    again = batcher.batch(step=2)
    assert torch.equal(batch["input_ids"], again["input_ids"])
    assert torch.equal(batch["labels"], again["labels"])
    other = bench.SyntheticTaskBatcher("copy", batch_size=3, seed=8, split="train")
    assert not torch.equal(batch["input_ids"][:, :27], other.batch(step=2)["input_ids"])


def test_train_split_and_eval_split_differ_for_every_task():
    for name in EXPECTED_TASKS:
        train_example = bench.build_example(name, seed=42, index=0, split="train")
        eval_example = bench.build_example(name, seed=12345, index=0, split="eval")
        assert train_example["tokens"] != eval_example["tokens"]


@torch.no_grad()
def test_evaluate_task_and_baselines_run_on_tiny_model():
    torch.manual_seed(3)
    model = SynapseHybridCore(TINY_CORE_CONFIG).eval()
    result = bench.evaluate_task(
        model, "modular_arithmetic", num_examples=10, seed=99, batch_size=4, device="cpu"
    )
    assert result["official_status"] == "LOCAL_IMPLEMENTATION_NOT_OFFICIAL_HARNESS"
    assert result["supervised_positions"] == 10
    assert result["examples"] == 10
    assert math.isfinite(result["mean_cross_entropy"])
    assert 0.0 <= result["next_byte_accuracy"] <= 1.0
    assert 0.0 <= result["exact_match_accuracy"] <= 1.0
    assert result["uniform_accuracy"] == pytest.approx(1.0 / VOCAB_SIZE, abs=1e-8)
    baselines = bench.task_baseline_metrics(
        "modular_arithmetic", num_train_examples=80, num_eval_examples=20
    )
    assert baselines["uniform"]["mean_cross_entropy"] == pytest.approx(math.log(VOCAB_SIZE))
    assert baselines["unigram_answer_marginal"]["next_byte_accuracy"] >= 0.0
    assert baselines["bigram_context_to_answer"]["next_byte_accuracy"] >= 0.0
    assert baselines["official_status"] == "LOCAL_IMPLEMENTATION_NOT_OFFICIAL_HARNESS"


def test_chunked_text_dataset_and_text_baselines():
    documents = ["abcabcabcabc " * 10, "abcabcabcabc " * 10]
    dataset = bench.chunked_text_dataset(documents, seq_len=16, max_chars=1000)
    assert dataset["chunks"].shape[1] == 16
    assert dataset["chunks"].shape[0] >= 2
    assert dataset["tokens"] == dataset["chunks_count"] * 16
    train_chunks = dataset["chunks"][:-1]
    eval_chunks = dataset["chunks"][-1:]
    baselines = bench.text_chunk_baselines(train_chunks, eval_chunks)
    assert baselines["bigram"]["mean_cross_entropy"] < baselines["unigram"]["mean_cross_entropy"]
    assert baselines["unigram"]["mean_cross_entropy"] < baselines["uniform"]["mean_cross_entropy"]
    # Bigram must not count transitions across a chunk boundary.
    chunks = torch.tensor([[1, 2, 3], [4, 5, 6]])
    bigram = bench._BigramWithinChunks(smoothing=0.1).fit(chunks)
    assert float(bigram.counts.sum().item()) == 4.0
    assert float(bigram.counts[2, 4].item()) == 0.0
    assert float(bigram.counts[1, 2].item()) == 1.0


def test_train_lm_accepts_synthetic_task_batcher(tmp_path):
    torch.manual_seed(11)
    model = SynapseHybridCore(TINY_CORE_CONFIG)
    batcher = bench.SyntheticTaskBatcher(
        "modular_arithmetic", batch_size=4, seed=42, split="train", device="cpu"
    )
    spec = TrainSpec(
        steps=2,
        batch_size=4,
        seq_len=TINY_CORE_CONFIG.max_seq_len,
        learning_rate=1e-3,
        warmup_steps=1,
        seed=42,
        device="cpu",
        logit_every=1,
    )
    result = train_lm(model, batcher, spec, output_dir=tmp_path / "task-run")
    assert result["steps"] == 2
    assert len(result["history"]) == 2
    assert all(row["supervised_tokens"] == 4 for row in result["history"])
    assert all(math.isfinite(row["loss"]) for row in result["history"])


def test_official_benchmark_registry_is_honest():
    registry = bench.official_benchmark_registry()
    assert set(registry["benchmarks"]) == {
        "babyLM",
        "blimp",
        "ruler",
        "longmemeval",
        "bfcl",
    }
    for entry in registry["benchmarks"].values():
        assert entry["status"] == "verified_not_run"
        assert entry["source"].startswith("https://")
        assert entry["methodology"]
        assert entry["license"] != "see repository LICENSE (verify pin before use)"
        assert entry["version"] != "unpinned_metadata_only"
    assert "CC-BY-4.0" in registry["benchmarks"]["blimp"]["license"]
    assert "Apache-2.0" in registry["benchmarks"]["ruler"]["license"]
    assert "MIT" in registry["benchmarks"]["longmemeval"]["license"]
    assert "Apache-2.0" in registry["benchmarks"]["bfcl"]["license"]
