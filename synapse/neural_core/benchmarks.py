"""Local Phase 11 P2 task benchmarks (EXPERIMENTAL, not official harnesses).

The synthetic tasks in this module are *local byte-level formulations* of
classic sequence-modeling probes: multi-query associative recall, copy,
selective copy, associative recall, induction and modular arithmetic.  They
are deterministic, leakage-controlled and cheap enough to run with the small
own core on a single GPU.  They are deliberately labelled as local
implementations: they are **not** the official benchmark harnesses and must
never be reported as official international benchmark results.

TinyStories and WikiText-2 are loaded from their official pinned sources by
``synapse.neural_core.experiments``; this module only wraps those official
splits in fixed byte chunks for training/evaluation and records provenance.

No new dependencies: stdlib + torch.
"""

from __future__ import annotations

import hashlib
import math
import random
from dataclasses import asdict, dataclass
from typing import Any

import torch
import torch.nn.functional as F

from synapse.neural_core.experiments import (
    BigramBaseline,
    UnigramBaseline,
    encode_documents,
    make_chunks,
    uniform_baseline,
)
from synapse.neural_core.tokenizer import BOS_ID, EOS_ID, PAD_ID, VOCAB_SIZE

PROTOCOL_VERSION = "1.0"

# Byte symbols deliberately avoid special tokens (256..258).
_UPPER_KEYS = "ABCDEFGH"
_LOWER_VALUES = "abcdefgh"
_COPY_ALPHABET = "abcdefgh"

# Deterministic 70/30 split of the 49 modular-addition pairs.  Train and eval
# inputs are disjoint at the (a, b) pair level, not just different random seeds.
_MOD_PAIRS = [(a, b) for a in range(7) for b in range(7)]
_split_rng = random.Random(20261225)
_split_rng.shuffle(_MOD_PAIRS)
MOD_TRAIN_PAIRS = tuple(_MOD_PAIRS[:34])
MOD_EVAL_PAIRS = tuple(_MOD_PAIRS[34:])
assert len(MOD_TRAIN_PAIRS) == 34 and len(MOD_EVAL_PAIRS) == 15
assert not (set(MOD_TRAIN_PAIRS) & set(MOD_EVAL_PAIRS))


@dataclass(frozen=True)
class SyntheticTaskSpec:
    name: str
    description: str
    origin: str
    official_status: str
    seq_len: int
    answer_tokens_per_example: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self) | {"protocol_version": PROTOCOL_VERSION}


SYNTHETIC_TASKS: dict[str, SyntheticTaskSpec] = {
    "mqar": SyntheticTaskSpec(
        name="mqar",
        description=(
            "4 key-value byte pairs, then 2 queries (key followed by its value); "
            "only query answers are supervised"
        ),
        origin="local byte-level formulation inspired by multi-query associative recall",
        official_status="LOCAL_IMPLEMENTATION_NOT_OFFICIAL_HARNESS",
        seq_len=15,
        answer_tokens_per_example=2,
    ),
    "copy": SyntheticTaskSpec(
        name="copy",
        description="copy a 12-symbol random string after a '/' separator",
        origin="local byte-level formulation inspired by the copy task",
        official_status="LOCAL_IMPLEMENTATION_NOT_OFFICIAL_HARNESS",
        seq_len=27,
        answer_tokens_per_example=12,
    ),
    "selective_copy": SyntheticTaskSpec(
        name="selective_copy",
        description=(
            "16 input slots with content symbols or '.' blanks; reproduce content "
            "at content slots and '.' at blank slots"
        ),
        origin="local byte-level formulation inspired by selective copy",
        official_status="LOCAL_IMPLEMENTATION_NOT_OFFICIAL_HARNESS",
        seq_len=35,
        answer_tokens_per_example=16,
    ),
    "associative_recall": SyntheticTaskSpec(
        name="associative_recall",
        description=("5 key->value byte pairs, then a reverse query value; predict its key"),
        origin="local byte-level formulation inspired by associative recall",
        official_status="LOCAL_IMPLEMENTATION_NOT_OFFICIAL_HARNESS",
        seq_len=15,
        answer_tokens_per_example=1,
    ),
    "induction": SyntheticTaskSpec(
        name="induction",
        description=(
            "an 8-symbol permutation prefix, then '/', a query symbol from the "
            "prefix and its successor; predict the successor"
        ),
        origin="local byte-level formulation inspired by induction-head probes",
        official_status="LOCAL_IMPLEMENTATION_NOT_OFFICIAL_HARNESS",
        seq_len=13,
        answer_tokens_per_example=1,
    ),
    "modular_arithmetic": SyntheticTaskSpec(
        name="modular_arithmetic",
        description=(
            "single-digit mod-7 addition 'a+b=c' with disjoint train/eval " "(a, b) pair partitions"
        ),
        origin="local byte-level formulation inspired by modular arithmetic probes",
        official_status="LOCAL_IMPLEMENTATION_NOT_OFFICIAL_HARNESS",
        seq_len=7,
        answer_tokens_per_example=1,
    ),
}


def _derive_seed(*parts: Any) -> int:
    payload = ":".join(str(part) for part in parts).encode("utf-8")
    return int.from_bytes(hashlib.sha256(payload).digest()[:8], "big")


def _rng_for(task_name: str, seed: int, index: int, split: str) -> random.Random:
    return random.Random(_derive_seed("benchmark", task_name, split, seed, index))


def _chars(text: str) -> list[int]:
    return [ord(char) for char in text]


def _assemble(
    body: list[int],
    answer_positions: list[int],
    *,
    start: int = 0,
) -> tuple[list[int], list[int]]:
    """Wrap ``body`` with BOS/EOS and label only the answer positions."""
    tokens = [BOS_ID, *body, EOS_ID]
    labels = [-100] * len(tokens)
    for position in answer_positions:
        absolute = 1 + position
        labels[absolute] = tokens[absolute]
    return tokens, labels


def _build_mqar(rng: random.Random) -> tuple[list[int], list[int]]:
    keys = rng.sample(list(_UPPER_KEYS), 4)
    values = rng.sample(list(_LOWER_VALUES), 4)
    mapping = dict(zip(keys, values))
    pairs: list[int] = []
    for key, value in zip(keys, values):
        pairs.extend(_chars(key + value))
    queries = rng.sample(keys, 2)
    body = [*pairs, ord("/")]
    answer_positions: list[int] = []
    for key in queries:
        body.extend([ord(key), ord(mapping[key])])
        answer_positions.append(len(body) - 1)
    return _assemble(body, answer_positions)


def _build_copy(rng: random.Random) -> tuple[list[int], list[int]]:
    symbols = "".join(rng.choice(_COPY_ALPHABET) for _ in range(12))
    prompt = _chars(symbols)
    target = _chars(symbols)
    body = [*prompt, ord("/"), *target]
    start = len(prompt) + 1
    answer_positions = list(range(start, start + len(target)))
    return _assemble(body, answer_positions)


def _build_selective_copy(rng: random.Random) -> tuple[list[int], list[int]]:
    source_chars: list[str] = []
    target_chars: list[str] = []
    for _ in range(16):
        if rng.random() < 0.5:
            symbol = rng.choice(_COPY_ALPHABET)
            source_chars.append(symbol)
            target_chars.append(symbol)
        else:
            source_chars.append(".")
            target_chars.append(".")
    body = [*_chars("".join(source_chars)), ord("/"), *_chars("".join(target_chars))]
    start = 16 + 1
    answer_positions = list(range(start, start + 16))
    return _assemble(body, answer_positions)


def _build_associative_recall(rng: random.Random) -> tuple[list[int], list[int]]:
    keys = rng.sample(list(_UPPER_KEYS[:6]), 5)
    values = rng.sample(["0", "1", "2", "3", "4", "5"], 5)
    mapping = dict(zip(keys, values))
    reverse = {value: key for key, value in mapping.items()}
    pairs: list[int] = []
    for key, value in zip(keys, values):
        pairs.extend(_chars(key + value))
    query_value = rng.choice(values)
    answer_key = reverse[query_value]
    body = [*pairs, ord("/"), ord(query_value), ord(answer_key)]
    answer_position = len(body) - 1
    return _assemble(body, [answer_position])


def _build_induction(rng: random.Random) -> tuple[list[int], list[int]]:
    permutation = rng.sample(list(_UPPER_KEYS), 8)
    query_index = rng.randrange(0, 7)
    query = permutation[query_index]
    successor = permutation[query_index + 1]
    body = [*_chars("".join(permutation)), ord("/"), ord(query), ord(successor)]
    return _assemble(body, [len(body) - 1])


def _build_modular_arithmetic(
    rng: random.Random,
    *,
    split: str,
) -> tuple[list[int], list[int]]:
    pairs = MOD_TRAIN_PAIRS if split == "train" else MOD_EVAL_PAIRS
    if split not in {"train", "eval"}:
        pairs = tuple(MOD_TRAIN_PAIRS) + tuple(MOD_EVAL_PAIRS)
    a, b = pairs[rng.randrange(len(pairs))]
    result = (a + b) % 7
    body = _chars(f"{a}+{b}={result}")
    return _assemble(body, [len(body) - 1])


def build_example(
    task_name: str,
    *,
    seed: int,
    index: int,
    split: str = "train",
) -> dict[str, Any]:
    """Deterministically build one task example (tokens + supervised labels)."""
    if task_name not in SYNTHETIC_TASKS:
        raise ValueError(f"unknown synthetic task {task_name!r}")
    if split not in {"train", "eval"}:
        raise ValueError("split must be 'train' or 'eval'")
    spec = SYNTHETIC_TASKS[task_name]
    rng = _rng_for(task_name, int(seed), int(index), split)
    if task_name == "mqar":
        tokens, labels = _build_mqar(rng)
    elif task_name == "copy":
        tokens, labels = _build_copy(rng)
    elif task_name == "selective_copy":
        tokens, labels = _build_selective_copy(rng)
    elif task_name == "associative_recall":
        tokens, labels = _build_associative_recall(rng)
    elif task_name == "induction":
        tokens, labels = _build_induction(rng)
    elif task_name == "modular_arithmetic":
        tokens, labels = _build_modular_arithmetic(rng, split=split)
    else:  # pragma: no cover - guarded by registry
        raise ValueError(f"unknown synthetic task {task_name!r}")
    if len(tokens) != spec.seq_len:
        raise AssertionError(f"{task_name} generated length {len(tokens)}, expected {spec.seq_len}")
    if sum(1 for label in labels if label != -100) != spec.answer_tokens_per_example:
        raise AssertionError(f"{task_name} generated unexpected number of labels")
    if len(tokens) > 128:
        raise AssertionError(f"{task_name} exceeds the default 128-token context")
    return {
        "task": task_name,
        "tokens": tokens,
        "labels": labels,
        "seq_len": len(tokens),
        "seed": int(seed),
        "index": int(index),
        "split": split,
    }


def decode_example(example: dict[str, Any], *, show_labels: bool = False) -> str:
    """Human-readable ASCII rendering of a synthetic example."""
    tokens = example["tokens"]
    labels = example["labels"]
    chars: list[str] = []
    for position, token in enumerate(tokens):
        if token == BOS_ID:
            text = "<bos>"
        elif token == EOS_ID:
            text = "<eos>"
        elif token == PAD_ID:
            text = "<pad>"
        else:
            text = chr(token) if 32 <= token < 127 else f"<{token}>"
        if show_labels and labels[position] != -100:
            text = f"[{text}]"
        chars.append(text)
    return "".join(chars)


def collate_examples(
    examples: list[dict[str, Any]],
    *,
    pad_to: int | None = None,
    device: str | torch.device = "cpu",
) -> dict[str, torch.Tensor]:
    """Collate examples into a fixed [batch, seq] tensor with padding mask."""
    if not examples:
        raise ValueError("examples must not be empty")
    width = max(len(example["tokens"]) for example in examples)
    if pad_to is not None:
        width = max(width, int(pad_to))
    rows = len(examples)
    input_ids = torch.full((rows, width), PAD_ID, dtype=torch.long)
    labels = torch.full((rows, width), -100, dtype=torch.long)
    attention_mask = torch.zeros((rows, width), dtype=torch.bool)
    for row, example in enumerate(examples):
        length = len(example["tokens"])
        input_ids[row, :length] = torch.tensor(example["tokens"], dtype=torch.long)
        labels[row, :length] = torch.tensor(example["labels"], dtype=torch.long)
        attention_mask[row, :length] = True
    return {
        "input_ids": input_ids.to(device),
        "labels": labels.to(device),
        "attention_mask": attention_mask.to(device),
        "lm_weight": torch.ones(rows, dtype=torch.float32, device=device),
        "value_targets": torch.full((rows,), float("nan"), dtype=torch.float32, device=device),
    }


class SyntheticTaskBatcher:
    """Deterministic task batcher compatible with ``experiments.train_lm``."""

    def __init__(
        self,
        task_name: str,
        *,
        batch_size: int,
        seed: int,
        split: str = "train",
        device: str | torch.device = "cpu",
        pad_to: int | None = None,
        index_offset: int = 0,
    ) -> None:
        if task_name not in SYNTHETIC_TASKS:
            raise ValueError(f"unknown synthetic task {task_name!r}")
        if batch_size < 1:
            raise ValueError("batch_size must be positive")
        if index_offset < 0:
            raise ValueError("index_offset must be non-negative")
        self.task_name = task_name
        self.batch_size = int(batch_size)
        self.seed = int(seed)
        self.split = split
        self.device = torch.device(device)
        self.pad_to = pad_to
        self.index_offset = int(index_offset)

    def examples_for_step(self, step: int) -> list[dict[str, Any]]:
        start = self.index_offset + int(step) * self.batch_size
        return [
            build_example(
                self.task_name,
                seed=self.seed,
                index=start + offset,
                split=self.split,
            )
            for offset in range(self.batch_size)
        ]

    def batch(self, step: int) -> dict[str, torch.Tensor]:
        return collate_examples(
            self.examples_for_step(step),
            pad_to=self.pad_to,
            device=self.device,
        )


@torch.no_grad()
def evaluate_task(
    model: torch.nn.Module,
    task_name: str,
    *,
    num_examples: int = 256,
    seed: int = 12345,
    split: str = "eval",
    batch_size: int = 32,
    device: str | torch.device = "cpu",
    pad_to: int | None = None,
) -> dict[str, Any]:
    """Teacher-forced next-token evaluation on a local synthetic task."""
    if num_examples < 1:
        raise ValueError("num_examples must be positive")
    if task_name not in SYNTHETIC_TASKS:
        raise ValueError(f"unknown synthetic task {task_name!r}")
    device = torch.device(device)
    model.to(device)
    model.eval()
    total_nll = 0.0
    total_correct = 0
    total_positions = 0
    exact_rows = 0
    scored_rows = 0
    for start in range(0, num_examples, batch_size):
        indices = range(start, min(start + batch_size, num_examples))
        examples = [
            build_example(task_name, seed=seed, index=index, split=split) for index in indices
        ]
        batch = collate_examples(examples, pad_to=pad_to, device=device)
        input_ids = batch["input_ids"]
        labels = batch["labels"]
        attention_mask = batch["attention_mask"]
        output = model(
            input_ids=input_ids,
            attention_mask=attention_mask,
            labels=labels,
            lm_weight=batch["lm_weight"],
            value_targets=batch["value_targets"],
        )
        logits = output["logits"].detach().float()
        shift_logits = logits[:, :-1, :]
        shift_labels = labels[:, 1:]
        valid = (shift_labels != -100) & attention_mask[:, :-1]
        if not bool(valid.any().item()):
            continue
        token_nll = F.cross_entropy(
            shift_logits.reshape(-1, shift_logits.shape[-1]),
            shift_labels.reshape(-1),
            ignore_index=-100,
            reduction="none",
        ).reshape(shift_labels.shape)
        total_nll += float((token_nll * valid).sum().item())
        total_positions += int(valid.sum().item())
        predictions = shift_logits.argmax(dim=-1)
        correct_mask = (predictions == shift_labels) & valid
        total_correct += int(correct_mask.sum().item())
        row_targets = valid.sum(dim=1)
        row_correct = correct_mask.sum(dim=1)
        scored = row_targets > 0
        exact_rows += int(((row_correct == row_targets) & scored).sum().item())
        scored_rows += int(scored.sum().item())
    if total_positions == 0:
        raise RuntimeError("task evaluation produced zero supervised positions")
    mean_ce = total_nll / total_positions
    spec = SYNTHETIC_TASKS[task_name]
    return {
        "protocol_version": PROTOCOL_VERSION,
        "task": task_name,
        "official_status": spec.official_status,
        "examples": int(num_examples),
        "scored_examples": int(scored_rows),
        "supervised_positions": int(total_positions),
        "seed": int(seed),
        "mean_cross_entropy": round(mean_ce, 8),
        "perplexity": round(math.exp(min(mean_ce, 50.0)), 6),
        "bits_per_target": round(mean_ce / math.log(2.0), 8),
        "next_byte_accuracy": round(total_correct / total_positions, 8),
        "exact_match_accuracy": round(exact_rows / max(1, scored_rows), 8),
        "uniform_accuracy": round(1.0 / VOCAB_SIZE, 8),
    }


def _supervised_transitions(
    task_name: str,
    *,
    num_examples: int,
    seed: int,
    split: str,
) -> tuple[list[int], list[int], list[int]]:
    contexts: list[int] = []
    targets: list[int] = []
    all_targets: list[int] = []
    for index in range(num_examples):
        example = build_example(task_name, seed=seed, index=index, split=split)
        tokens = example["tokens"]
        labels = example["labels"]
        for position, label in enumerate(labels):
            if label == -100 or position == 0:
                continue
            contexts.append(int(tokens[position - 1]))
            targets.append(int(label))
            all_targets.append(int(label))
    return contexts, targets, all_targets


def task_baseline_metrics(
    task_name: str,
    *,
    train_seed: int = 777,
    eval_seed: int = 888,
    num_train_examples: int = 256,
    num_eval_examples: int = 256,
    smoothing: float = 0.1,
) -> dict[str, Any]:
    """Uniform, empirical-unigram/majority and bigram baselines on a task."""
    if task_name not in SYNTHETIC_TASKS:
        raise ValueError(f"unknown synthetic task {task_name!r}")
    train_contexts, train_targets, _ = _supervised_transitions(
        task_name, num_examples=num_train_examples, seed=train_seed, split="train"
    )
    eval_contexts, eval_targets, _ = _supervised_transitions(
        task_name, num_examples=num_eval_examples, seed=eval_seed, split="eval"
    )
    if not eval_targets:
        raise RuntimeError("no eval targets")
    uniform = uniform_baseline()
    # Unigram over supervised answer tokens (empirical answer-token marginal).
    counts = torch.zeros(VOCAB_SIZE, dtype=torch.float64)
    for target in train_targets:
        counts[target] += 1.0
    probs = (counts + smoothing) / (counts.sum() + smoothing * VOCAB_SIZE)
    logp = torch.log(probs.clamp_min(1e-300))
    eval_targets_t = torch.tensor(eval_targets, dtype=torch.long)
    nll = -logp[eval_targets_t]
    unigram_ce = float(nll.mean().item())
    unigram_acc = float((logp.argmax() == eval_targets_t).double().mean().item())
    # Bigram over (previous input token -> supervised answer token) transitions.
    bigram = _BigramWithinChunks(vocab_size=VOCAB_SIZE, smoothing=smoothing)
    # Fit counts from supervised (previous input token -> answer token) pairs.
    bigram.counts.zero_()
    bigram.counts.index_put_(
        (
            torch.tensor(train_contexts, dtype=torch.long),
            torch.tensor(train_targets, dtype=torch.long),
        ),
        torch.ones(len(train_targets), dtype=torch.float64),
        accumulate=True,
    )
    bigram.fitted = True
    bigram_logp = bigram.log_probs()
    eval_contexts_t = torch.tensor(eval_contexts, dtype=torch.long)
    relevant = bigram_logp[eval_contexts_t]
    bigram_nll = -relevant.gather(1, eval_targets_t.unsqueeze(-1)).squeeze(-1)
    bigram_acc = float((relevant.argmax(dim=-1) == eval_targets_t).double().mean().item())
    spec = SYNTHETIC_TASKS[task_name]
    return {
        "protocol_version": PROTOCOL_VERSION,
        "task": task_name,
        "official_status": spec.official_status,
        "eval_positions": len(eval_targets),
        "uniform": uniform,
        "unigram_answer_marginal": {
            "smoothing": smoothing,
            "mean_cross_entropy": round(unigram_ce, 8),
            "next_byte_accuracy": round(unigram_acc, 8),
        },
        "bigram_context_to_answer": {
            "smoothing": smoothing,
            "mean_cross_entropy": round(float(bigram_nll.mean().item()), 8),
            "next_byte_accuracy": round(bigram_acc, 8),
        },
    }


# ---------------------------------------------------------------------------
# Official text dataset adapters (pinned sources via experiments.py)
# ---------------------------------------------------------------------------


def chunked_text_dataset(
    documents: list[str],
    *,
    seq_len: int = 128,
    max_chars: int | None = 250_000,
    max_documents: int | None = None,
) -> dict[str, Any]:
    """Encode documents to byte chunks with an auditable token count."""
    ids = encode_documents(documents, max_documents=max_documents, max_chars=max_chars)
    chunks = make_chunks(ids, seq_len)
    if chunks.shape[0] < 2:
        raise ValueError("not enough text to build at least two chunks")
    return {
        "chunks": chunks,
        "tokens": int(chunks.numel()),
        "token_stream_length": len(ids),
        "chunks_count": int(chunks.shape[0]),
        "seq_len": int(seq_len),
        "max_chars": max_chars,
        "max_documents": max_documents,
        "token_stream_sha256": hashlib.sha256(repr(ids).encode("utf-8")).hexdigest(),
    }


def text_chunk_baselines(train_chunks: torch.Tensor, eval_chunks: torch.Tensor) -> dict[str, Any]:
    """Uniform, unigram and bigram baselines on fixed text chunks."""
    unigram = UnigramBaseline(smoothing=0.1).fit(train_chunks)
    bigram = _BigramWithinChunks(smoothing=0.1).fit(train_chunks)
    return {
        "protocol_version": PROTOCOL_VERSION,
        "uniform": uniform_baseline(),
        "unigram": unigram.evaluate(eval_chunks),
        "bigram": bigram.evaluate(eval_chunks),
    }


class _BigramWithinChunks(BigramBaseline):
    """Bigram baseline counting only within-chunk transitions."""

    def fit(self, train_tokens: torch.Tensor) -> "_BigramWithinChunks":
        if train_tokens.ndim == 2:
            contexts = train_tokens[:, :-1].reshape(-1).to(torch.long)
            targets = train_tokens[:, 1:].reshape(-1).to(torch.long)
        else:
            flat = train_tokens.reshape(-1).to(torch.long)
            contexts = flat[:-1]
            targets = flat[1:]
        valid = (
            (contexts >= 0)
            & (contexts < self.vocab_size)
            & (targets >= 0)
            & (targets < self.vocab_size)
        )
        counts = torch.zeros((self.vocab_size, self.vocab_size), dtype=torch.float64)
        counts.index_put_(
            (contexts[valid], targets[valid]),
            torch.ones(int(valid.sum().item()), dtype=torch.float64),
            accumulate=True,
        )
        self.counts = counts
        self.fitted = True
        return self


# ---------------------------------------------------------------------------
# Verified official benchmark metadata (P2 second-stage list)
# ---------------------------------------------------------------------------


def official_benchmark_registry() -> dict[str, Any]:
    """Metadata for the second-stage official benchmarks.

    Populated only with verified source/license/version/methodology notes.
    ``status`` is ``verified_not_run`` whenever the official harness requires
    capabilities or data beyond the current small own core; no simplified
    local substitute is ever reported as an official result.
    """
    return {
        "protocol_version": PROTOCOL_VERSION,
        "verified_on": "2026-12-26",
        "note": (
            "Official international benchmark metadata; verification of source, "
            "pinned revision, license and methodology is tracked separately from "
            "local synthetic tasks. Local task numbers are never official scores."
        ),
        "benchmarks": {
            "babyLM": {
                "status": "verified_not_run",
                "source": "https://babylm.github.io/",
                "evaluation_repository": "https://github.com/babylm-org/babylm-eval",
                "version": (
                    "BabyLM 2026 (4th edition); evaluation repo commit "
                    "6f825c291e2c4c78ad33b1935fd64d45f52642dc; dataset "
                    "BabyLM-community/BabyLM-2026-Strict-Small@"
                    "c92ab16b4f08858304b0815706065b3354d8fc0a"
                ),
                "license": (
                    "dataset card: MIT; evaluation repository has no LICENSE file "
                    "at the pinned commit (no unified code license declared)"
                ),
                "methodology": (
                    "official BabyLM 2026 strict/strict-small track: train on "
                    "restricted developmentally plausible corpora (10M/100M words, "
                    "<=10 epochs) and evaluate with the official zero-shot + "
                    "fine-tuning pipeline and leaderboard prediction collation"
                ),
                "run_reason": (
                    "official pipeline requires HF/GPT-2 tokenizer fine-tuning "
                    "harness and exceeds the bounded Phase 11 own-core budget; "
                    "no official BabyLM run is claimed"
                ),
            },
            "blimp": {
                "status": "verified_not_run",
                "source": "https://github.com/alexwarstadt/blimp",
                "version": (
                    "commit 3e56b06fcabca9b30822fc66435fca6b1aa40bb1; "
                    "67 paradigms x 1000 minimal pairs (data/ and BLiMP.zip)"
                ),
                "license": "CC-BY-4.0 (repository README license section)",
                "methodology": (
                    "minimal-pair sentence acceptability: compare sentence_good "
                    "vs sentence_bad log-likelihood under the official word-level "
                    "sentence protocol across 67 linguistic paradigms"
                ),
                "run_reason": (
                    "official protocol uses word-level GPT-2 tokenization and "
                    "sentence pairs; a byte-level adaptation is not the official "
                    "evaluation, so no BLiMP score is claimed"
                ),
            },
            "ruler": {
                "status": "verified_not_run",
                "source": "https://github.com/NVIDIA/RULER",
                "version": (
                    "commit db43f92ff634bbce1c33d1fb15858aec4bba509a; "
                    "rulerv1-ns/rulerv2-ns pipelines"
                ),
                "license": "Apache-2.0 (repository LICENSE)",
                "methodology": (
                    "synthetic long-context suite: 4 task categories / 13 tasks "
                    "across configurable context lengths up to 128K tokens with "
                    "official data generation and evaluation scripts"
                ),
                "run_reason": (
                    "requires long-context models far beyond the 128-byte "
                    "context of the current own core; not run"
                ),
            },
            "longmemeval": {
                "status": "verified_not_run",
                "source": "https://github.com/xiaowu0162/LongMemEval",
                "version": (
                    "code commit 9e0b455f4ef0e2ab8f2e582289761153549043fc; "
                    "dataset xiaowu0162/longmemeval-cleaned@"
                    "98d7416c24c778c2fee6e6f3006e7a073259d48f"
                ),
                "license": "MIT (repository LICENSE and dataset card)",
                "methodology": (
                    "500 long-term memory questions over 5 abilities (information "
                    "extraction, multi-session reasoning, knowledge updates, "
                    "temporal reasoning, abstention) with timestamped chat "
                    "histories (~115k tokens for S; ~500 sessions for M) and "
                    "official evaluation scripts in src/evaluation"
                ),
                "run_reason": (
                    "requires long-context chat memory and official evaluation "
                    "harness beyond current 128-byte own-core scope; not run"
                ),
            },
            "bfcl": {
                "status": "verified_not_run",
                "source": (
                    "https://github.com/ShishirPatil/gorilla/tree/main/"
                    "berkeley-function-call-leaderboard"
                ),
                "version": "commit 6ea57973c7a6097fd7c5915698c54c17c5b1b6c8 (BFCL v4)",
                "license": "Apache-2.0 (repository LICENSE)",
                "methodology": (
                    "Berkeley Function Calling Leaderboard v4: AST/executable "
                    "function-call accuracy across simple/parallel/multiple calls, "
                    "multi-turn/multi-step scenarios and agentic web-search, "
                    "memory and format-sensitivity categories"
                ),
                "run_reason": (
                    "requires tool-calling/assistant stack, chat template and "
                    "official BFCL harness; the own byte-level core does not "
                    "implement BFCL; not run"
                ),
            },
        },
    }


__all__ = [
    "MOD_EVAL_PAIRS",
    "MOD_TRAIN_PAIRS",
    "PROTOCOL_VERSION",
    "SYNTHETIC_TASKS",
    "SyntheticTaskBatcher",
    "SyntheticTaskSpec",
    "build_example",
    "chunked_text_dataset",
    "collate_examples",
    "decode_example",
    "evaluate_task",
    "official_benchmark_registry",
    "task_baseline_metrics",
    "text_chunk_baselines",
]
