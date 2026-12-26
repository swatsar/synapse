"""Reproducible Phase 11 experiment infrastructure (EXPERIMENTAL).

This module provides deterministic dataset preparation, byte-level batching,
a small language-model training loop with LR schedule/checkpoint/resume and
evaluation, plus statistical baselines.  It is infrastructure for the own
neural core experiments; it does not activate or promote any candidate, does
not touch base/active weights and never writes inside the repository by
itself (callers choose an external output directory).

No new dependencies: stdlib + torch; optional psutil/pyarrow are used when
already available in the environment (they are part of existing optional
training/evaluation extras).
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import random
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

import torch
import torch.nn.functional as F

from synapse.neural_core.tokenizer import VOCAB_SIZE, ByteTokenizer

PROTOCOL_VERSION = "1.0"
LN_VOCAB = math.log(VOCAB_SIZE)

try:  # psutil is declared in the existing optional evaluation extra
    import psutil
except ImportError:  # pragma: no cover - optional
    psutil = None


# ---------------------------------------------------------------------------
# Hashing / provenance helpers
# ---------------------------------------------------------------------------


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def canonical_json_sha256(payload: Any) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def json_safe(value: Any) -> Any:
    """Recursively convert tensors/paths to JSON-safe values."""
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Path):
        return str(value)
    if torch.is_tensor(value):
        return json_safe(value.detach().cpu().tolist())
    if isinstance(value, dict):
        return {str(key): json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [json_safe(item) for item in value]
    return str(value)


# ---------------------------------------------------------------------------
# Data download (official sources, explicit revision, sha256 captured)
# ---------------------------------------------------------------------------


def _download_to_cache(
    url: str,
    path: Path,
    *,
    byte_range: tuple[int, int] | None = None,
    timeout: float = 120.0,
) -> dict[str, Any]:
    target = urlsplit(url)
    if target.scheme != "https" or not target.hostname:
        raise ValueError("Expected an HTTPS URL with a host")
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file() and path.stat().st_size > 0:
        return {
            "path": str(path),
            "bytes": path.stat().st_size,
            "sha256": sha256_file(path),
            "cached": True,
            "url": url,
            "byte_range": list(byte_range) if byte_range is not None else None,
        }
    headers = {"User-Agent": "synapse-phase11-experiments/1.0"}
    if byte_range is not None:
        start, end = byte_range
        if start < 0 or end < start:
            raise ValueError("invalid byte_range")
        if end - start + 1 > 64_000_000:
            raise ValueError("byte_range too large for this offline downloader")
        headers["Range"] = f"bytes={start}-{end}"
    import httpx

    temp_path = path.with_suffix(path.suffix + ".part")
    digest = hashlib.sha256()
    size = 0
    with httpx.stream(
        "GET", url, headers=headers, timeout=timeout, follow_redirects=True
    ) as response:
        response.raise_for_status()
        if byte_range is not None and response.status_code != 206:
            raise RuntimeError(
                f"server did not honor Range request for {url} (status {response.status_code})"
            )
        with temp_path.open("wb") as handle:
            for block in response.iter_bytes(chunk_size=1 << 16):
                handle.write(block)
                digest.update(block)
                size += len(block)
    temp_path.replace(path)
    return {
        "path": str(path),
        "bytes": size,
        "sha256": digest.hexdigest(),
        "cached": False,
        "url": url,
        "byte_range": list(byte_range) if byte_range is not None else None,
    }


TINYSTORIES_REVISION = "f54c09fd23315a6f9c86f9dc80f725de7d8f9c64"
WIKITEXT2_REVISION = "b08601e04326c79dfdd32d625aee71d232d685c3"
TINYSTORIES_VALID_URL = (
    "https://huggingface.co/datasets/roneneldan/TinyStories/resolve/"
    f"{TINYSTORIES_REVISION}/TinyStoriesV2-GPT4-valid.txt"
)
TINYSTORIES_TRAIN_URL = (
    "https://huggingface.co/datasets/roneneldan/TinyStories/resolve/"
    f"{TINYSTORIES_REVISION}/TinyStoriesV2-GPT4-train.txt"
)
WIKITEXT2_BASE_URL = (
    "https://huggingface.co/datasets/Salesforce/wikitext/resolve/"
    f"{WIKITEXT2_REVISION}/wikitext-2-raw-v1"
)


def _read_parquet_text(path: Path) -> list[str]:
    try:
        import pyarrow.parquet as pq

        table = pq.read_table(path, columns=["text"])
        return [str(row) if row is not None else "" for row in table["text"].to_pylist()]
    except ImportError:
        try:
            import pandas as pd

            frame = pd.read_parquet(path, columns=["text"])
            return [str(row) if row is not None else "" for row in frame["text"].tolist()]
        except ImportError as exc:  # pragma: no cover - optional
            raise RuntimeError(
                "reading official WikiText-2 parquet requires existing pyarrow/pandas"
            ) from exc


def load_wikitext2(cache_dir: str | Path) -> dict[str, Any]:
    """Download official WikiText-2 raw parquet splits and return texts/provenance."""
    root = Path(cache_dir) / "wikitext2"
    documents: dict[str, list[str]] = {}
    files: dict[str, dict[str, Any]] = {}
    for split in ("train", "validation", "test"):
        filename = f"{split}-00000-of-00001.parquet"
        url = f"{WIKITEXT2_BASE_URL}/{filename}"
        path = root / filename
        info = _download_to_cache(url, path)
        rows = _read_parquet_text(path)
        # Each parquet row is an original raw line; keep non-empty lines as
        # documents to avoid BOS/EOS spam on blank lines while preserving text.
        documents[split] = [row for row in rows if row.strip()]
        files[split] = {**info, "rows": len(rows), "non_empty_rows": len(documents[split])}
    return {
        "name": "wikitext-2-raw-v1",
        "source": "https://huggingface.co/datasets/Salesforce/wikitext",
        "revision": WIKITEXT2_REVISION,
        "license": "cc-by-sa-3.0 OR gfdl",
        "splits": documents,
        "files": files,
        "split_protocol": "official train/validation/test parquet splits (no custom split)",
    }


def load_tinystories(
    cache_dir: str | Path,
    *,
    train_slice_bytes: int = 2_000_000,
    valid_sample_bytes: int | None = None,
) -> dict[str, Any]:
    """Download an official TinyStories V2 GPT-4 train slice and valid sample.

    The official train file is ~2.2 GB, so this local pipeline intentionally
    downloads only the first ``train_slice_bytes`` via an HTTP Range request
    (documented and hashed).  The official valid file is downloaded in full
    unless ``valid_sample_bytes`` is given, in which case only that prefix is
    fetched via Range.  This is a *local subset experiment*, not the full
    official TinyStories benchmark split.
    """
    root = Path(cache_dir) / "tinystories"
    train_path = root / f"train_first_{train_slice_bytes}.txt"
    train_info = _download_to_cache(
        TINYSTORIES_TRAIN_URL,
        train_path,
        byte_range=(0, train_slice_bytes - 1),
    )
    if valid_sample_bytes is None:
        valid_path = root / "TinyStoriesV2-GPT4-valid.txt"
        valid_info = _download_to_cache(TINYSTORIES_VALID_URL, valid_path)
    else:
        valid_path = root / f"valid_first_{valid_sample_bytes}.txt"
        valid_info = _download_to_cache(
            TINYSTORIES_VALID_URL,
            valid_path,
            byte_range=(0, valid_sample_bytes - 1),
        )
    train_text = train_path.read_text(encoding="utf-8", errors="replace")
    valid_text = valid_path.read_text(encoding="utf-8", errors="replace")
    train_docs = [part.strip() for part in train_text.splitlines() if part.strip()]
    valid_docs = [part.strip() for part in valid_text.splitlines() if part.strip()]
    return {
        "name": "tinystories-v2-gpt4-valid-local",
        "source": "https://huggingface.co/datasets/roneneldan/TinyStories",
        "revision": TINYSTORIES_REVISION,
        "license": "cdla-sharing-1.0",
        "train_slice_documents": train_docs,
        "valid_documents": valid_docs,
        "files": {"train_slice": train_info, "valid": valid_info},
        "split_protocol": (
            "first train_slice_bytes of official train file via HTTP Range, "
            "line-stripped as documents; local deterministic hash split of the "
            "train slice into train/validation; official valid file is held-out "
            "test sample only. Not the full official benchmark protocol."
        ),
    }


# ---------------------------------------------------------------------------
# Leakage-safe deterministic splitting / token packing
# ---------------------------------------------------------------------------


def _normalized_doc_hash(text: str) -> str:
    normalized = " ".join(text.strip().split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def split_documents_no_leakage(
    documents: list[str],
    *,
    seed: int = 42,
    train_fraction: float = 0.8,
    validation_fraction: float = 0.1,
) -> dict[str, Any]:
    """Deduplicate and deterministically split documents by content hash.

    Returns train/validation/test document lists plus a leakage audit showing
    duplicate removal and zero hash overlap across splits.
    """
    if not 0.0 < train_fraction < 1.0:
        raise ValueError("train_fraction must be in (0, 1)")
    if not 0.0 < validation_fraction < 1.0 - train_fraction:
        raise ValueError("validation_fraction leaves no test split")
    seen: set[str] = set()
    unique: list[tuple[str, str]] = []
    duplicates = 0
    for text in documents:
        if not text.strip():
            continue
        digest = _normalized_doc_hash(text)
        if digest in seen:
            duplicates += 1
            continue
        seen.add(digest)
        unique.append((digest, text))
    buckets: dict[str, list[str]] = {"train": [], "validation": [], "test": []}
    test_fraction = 1.0 - train_fraction - validation_fraction
    train_zero = train_fraction
    val_zero = train_zero + validation_fraction
    for digest, text in unique:
        key = f"{seed}:{digest}".encode("utf-8")
        value = int.from_bytes(hashlib.sha256(key).digest()[:8], "big") / 2**64
        if value < train_fraction:
            buckets["train"].append(text)
        elif value < val_zero:
            buckets["validation"].append(text)
        else:
            buckets["test"].append(text)
    hashes = {split: {_normalized_doc_hash(t) for t in values} for split, values in buckets.items()}
    overlap = {
        "train_validation": len(hashes["train"] & hashes["validation"]),
        "train_test": len(hashes["train"] & hashes["test"]),
        "validation_test": len(hashes["validation"] & hashes["test"]),
    }
    if any(overlap.values()):
        raise AssertionError(f"leakage detected: {overlap}")
    return {
        "splits": buckets,
        "audit": {
            "input_documents": len(documents),
            "unique_documents": len(unique),
            "duplicates_removed": duplicates,
            "split_fractions": {
                "train": train_fraction,
                "validation": validation_fraction,
                "test": round(test_fraction, 10),
            },
            "documents": {split: len(values) for split, values in buckets.items()},
            "hash_overlap": overlap,
        },
    }


def encode_documents(
    documents: list[str],
    *,
    max_documents: int | None = None,
    max_chars: int | None = None,
) -> list[int]:
    """Encode documents with BOS/EOS boundaries into one byte-token stream."""
    tokenizer = ByteTokenizer()
    ids: list[int] = []
    chars = 0
    for index, text in enumerate(documents):
        if max_documents is not None and index >= max_documents:
            break
        if max_chars is not None and chars >= max_chars:
            break
        piece = text
        if max_chars is not None:
            remaining = max_chars - chars
            if len(piece) > remaining:
                piece = piece[:remaining]
        ids.extend(tokenizer.encode(piece, add_bos=True, add_eos=True))
        chars += len(piece)
    return ids


def make_chunks(ids: list[int] | torch.Tensor, seq_len: int) -> torch.Tensor:
    """Split a token stream into fixed length chunks (stride = seq_len).

    The model internally shifts labels by one, so a chunk of ``seq_len``
    tokens yields ``seq_len - 1`` supervised next-token positions; the last
    token of each chunk is context only.
    """
    if seq_len < 2:
        raise ValueError("seq_len must be >= 2")
    if not torch.is_tensor(ids):
        token_tensor = torch.tensor(ids, dtype=torch.long)
    else:
        token_tensor = ids.to(torch.long)
    count = token_tensor.numel() // seq_len
    if count == 0:
        return torch.empty((0, seq_len), dtype=torch.long)
    usable = count * seq_len
    return token_tensor[:usable].reshape(count, seq_len).contiguous()


class ByteChunkBatcher:
    """Deterministic epoch-shuffled batch sampler over fixed-length chunks.

    Batch content for global optimizer step ``step`` depends only on
    ``(seed, step, batch_size)``, which makes checkpoint/resume exact without
    serializing sampler RNG state.
    """

    def __init__(
        self,
        chunks: torch.Tensor,
        *,
        batch_size: int,
        seed: int,
        device: str | torch.device = "cpu",
    ) -> None:
        if chunks.ndim != 2:
            raise ValueError("chunks must be [num_chunks, seq_len]")
        if batch_size < 1:
            raise ValueError("batch_size must be positive")
        self.chunks = chunks
        self.batch_size = int(batch_size)
        self.seed = int(seed)
        self.device = torch.device(device)
        self._orders: dict[int, list[int]] = {}

    def _order_for_epoch(self, epoch: int) -> list[int]:
        if epoch not in self._orders:
            order = list(range(int(self.chunks.shape[0])))
            rng = random.Random(self.seed * 1_000_003 + epoch * 97 + 17)
            rng.shuffle(order)
            self._orders[epoch] = order
        return self._orders[epoch]

    def indices_for_step(self, step: int) -> list[int]:
        if self.chunks.shape[0] == 0:
            raise ValueError("no chunks available")
        count = int(self.chunks.shape[0])
        start = (int(step) * self.batch_size) % count
        epoch = (int(step) * self.batch_size) // count
        result: list[int] = []
        while len(result) < self.batch_size:
            order = self._order_for_epoch(epoch)
            take = min(self.batch_size - len(result), count - start)
            result.extend(order[start : start + take])
            epoch += 1
            start = 0
        return result

    def batch(self, step: int) -> dict[str, torch.Tensor]:
        indices = torch.tensor(self.indices_for_step(step), dtype=torch.long)
        input_ids = self.chunks.index_select(0, indices)
        rows, seq_len = input_ids.shape
        labels = input_ids.clone()
        attention_mask = torch.ones((rows, seq_len), dtype=torch.bool)
        lm_weight = torch.ones((rows,), dtype=torch.float32)
        value_targets = torch.full((rows,), float("nan"), dtype=torch.float32)
        return {
            "input_ids": input_ids.to(self.device),
            "attention_mask": attention_mask.to(self.device),
            "labels": labels.to(self.device),
            "lm_weight": lm_weight.to(self.device),
            "value_targets": value_targets.to(self.device),
        }


# ---------------------------------------------------------------------------
# Synthetic corpora for P1 / P4
# ---------------------------------------------------------------------------


def make_synthetic_lm_documents(*, seed: int = 7, count: int = 400) -> list[str]:
    """Deterministic synthetic procedural text documents for P1 real+synthetic."""
    rng = random.Random(seed)
    colors = ["red", "blue", "green", "gold", "gray", "black", "white", "brown"]
    shapes = ["circle", "square", "triangle", "star", "hexagon", "diamond"]
    actions = ["moves", "jumps", "waits", "turns", "glows", "shrinks"]
    docs: list[str] = []
    for index in range(count):
        color = rng.choice(colors)
        shape = rng.choice(shapes)
        action = rng.choice(actions)
        number = rng.randrange(0, 100)
        pattern = " ".join(rng.choice(["ab", "cd", "ef"]) for _ in range(rng.randrange(3, 7)))
        docs.append(
            f"Item {index} is a {color} {shape}. The {shape} {action} at step {number}. "
            f"Pattern: {pattern}.\n"
        )
    return docs


# ---------------------------------------------------------------------------
# Training / evaluation / checkpoints
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TrainSpec:
    steps: int = 100
    batch_size: int = 8
    seq_len: int = 128
    learning_rate: float = 3e-4
    min_lr_ratio: float = 0.1
    warmup_steps: int = 10
    weight_decay: float = 0.01
    grad_clip: float = 1.0
    seed: int = 42
    device: str = "auto"
    eval_every: int = 0
    checkpoint_every: int = 0
    logit_every: int = 10

    def to_dict(self) -> dict[str, Any]:
        return asdict(self) | {"protocol_version": PROTOCOL_VERSION}


def resolve_device(device: str = "auto") -> torch.device:
    if device == "auto":
        return torch.device("cuda" if torch.cuda.is_available() else "cpu")
    resolved = torch.device(device)
    if resolved.type == "cuda" and not torch.cuda.is_available():
        raise RuntimeError("cuda requested but not available")
    return resolved


def lr_at_step(step: int, spec: TrainSpec) -> float:
    """Linear warmup then cosine decay to ``learning_rate * min_lr_ratio``."""
    if spec.steps <= 0:
        return float(spec.learning_rate)
    warmup = max(0, min(int(spec.warmup_steps), int(spec.steps)))
    if step <= warmup and warmup > 0:
        return float(spec.learning_rate) * (step / warmup)
    decay_steps = max(1, spec.steps - warmup)
    progress = min(1.0, max(0.0, (step - warmup) / decay_steps))
    min_lr = float(spec.learning_rate) * float(spec.min_lr_ratio)
    cosine = 0.5 * (1.0 + math.cos(math.pi * progress))
    return float(min_lr + (spec.learning_rate - min_lr) * cosine)


def save_checkpoint(
    path: str | Path,
    *,
    model: torch.nn.Module,
    optimizer: torch.optim.Optimizer,
    step: int,
    spec: TrainSpec,
    history: list[dict[str, Any]],
    evals: list[dict[str, Any]],
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "protocol_version": PROTOCOL_VERSION,
        "step": int(step),
        "spec": spec.to_dict(),
        "model_state": {key: value.detach().cpu() for key, value in model.state_dict().items()},
        "optimizer_state": optimizer.state_dict(),
        "history": history,
        "evals": evals,
        "metadata": json_safe(metadata or {}),
        "torch_rng_state": torch.get_rng_state(),
        "cuda_rng_state": (torch.cuda.get_rng_state_all() if torch.cuda.is_available() else None),
    }
    temp_path = path.with_suffix(path.suffix + ".tmp")
    torch.save(payload, temp_path)
    temp_path.replace(path)
    return {
        "path": str(path),
        "bytes": path.stat().st_size,
        "sha256": sha256_file(path),
        "step": int(step),
    }


def load_checkpoint(
    path: str | Path,
    *,
    map_location: str | torch.device = "cpu",
) -> dict[str, Any]:
    payload = torch.load(Path(path), map_location=map_location, weights_only=True)
    if not isinstance(payload, dict) or "model_state" not in payload:
        raise ValueError("invalid checkpoint payload")
    return payload


def _rss_bytes() -> int | None:
    if psutil is None:
        return None
    try:
        return int(psutil.Process(os.getpid()).memory_info().rss)
    except Exception:
        return None


def _parameter_count(model: torch.nn.Module) -> int:
    counter = getattr(model, "parameter_count", None)
    if callable(counter):
        return int(counter())
    return int(sum(parameter.numel() for parameter in model.parameters()))


def _batch_supervised_tokens(batch: dict[str, torch.Tensor]) -> int:
    labels = batch["labels"]
    if labels.shape[1] < 2:
        return 0
    valid = (labels[:, 1:] != -100) & batch["attention_mask"][:, :-1]
    weights = batch["lm_weight"].to(dtype=torch.float32).reshape(-1, 1)
    return int((valid & (weights > 0)).sum().item())


def train_lm(
    model: torch.nn.Module,
    batcher: ByteChunkBatcher,
    spec: TrainSpec,
    *,
    output_dir: str | Path,
    eval_fn: Callable[[int, torch.nn.Module], dict[str, Any]] | None = None,
    resume_checkpoint: str | Path | None = None,
    metadata: dict[str, Any] | None = None,
    checkpoint_name: str = "checkpoint.pt",
    stop_at_step: int | None = None,
) -> dict[str, Any]:
    """Train a causal LM with deterministic steps, LR schedule and resume.

    ``stop_at_step`` (optional) runs only through that step while keeping the
    LR schedule of the full ``spec.steps`` horizon, so the saved checkpoint can
    be resumed later on the exact same schedule.
    """
    if spec.steps < 1:
        raise ValueError("steps must be >= 1")
    if stop_at_step is not None and not 1 <= int(stop_at_step) <= int(spec.steps):
        raise ValueError("stop_at_step must be in [1, spec.steps]")
    final_step = int(spec.steps) if stop_at_step is None else int(stop_at_step)
    if spec.batch_size < 1:
        raise ValueError("batch_size must be >= 1")
    if not 0.0 <= spec.min_lr_ratio <= 1.0:
        raise ValueError("min_lr_ratio must be in [0, 1]")
    if spec.learning_rate <= 0.0:
        raise ValueError("learning_rate must be positive")
    output_path = Path(output_dir)
    output_path.mkdir(parents=True, exist_ok=True)
    device = resolve_device(spec.device)
    model.to(device)
    optimizer = torch.optim.AdamW(
        model.parameters(),
        lr=float(spec.learning_rate),
        weight_decay=float(spec.weight_decay),
    )
    history: list[dict[str, Any]] = []
    evals: list[dict[str, Any]] = []
    start_step = 0
    torch.manual_seed(int(spec.seed))
    if resume_checkpoint is not None:
        payload = load_checkpoint(resume_checkpoint, map_location=device)
        model.load_state_dict(payload["model_state"])
        optimizer.load_state_dict(payload["optimizer_state"])
        start_step = int(payload.get("step", 0))
        history = list(payload.get("history") or [])
        evals = list(payload.get("evals") or [])
        rng_state = payload.get("torch_rng_state")
        if rng_state is not None:
            torch.set_rng_state(rng_state.cpu())
        cuda_rng = payload.get("cuda_rng_state")
        if cuda_rng is not None and torch.cuda.is_available():
            try:
                torch.cuda.set_rng_state_all([state.cpu() for state in cuda_rng])
            except (RuntimeError, ValueError):
                pass
    if device.type == "cuda":
        torch.cuda.reset_peak_memory_stats(device)

    history_path = output_path / "history.json"
    checkpoint_path = output_path / checkpoint_name
    cumulative_tokens = sum(int(row.get("supervised_tokens") or 0) for row in history)
    started = time.perf_counter()
    last_checkpoint: dict[str, Any] | None = None
    model.train()
    if start_step >= final_step:
        raise ValueError(f"checkpoint step {start_step} is not before target step {final_step}")
    for step in range(start_step + 1, final_step + 1):
        lr = lr_at_step(step, spec)
        for group in optimizer.param_groups:
            group["lr"] = lr
        step_started = time.perf_counter()
        batch = batcher.batch(step - 1)
        optimizer.zero_grad(set_to_none=True)
        output = model(
            input_ids=batch["input_ids"],
            attention_mask=batch["attention_mask"],
            labels=batch["labels"],
            lm_weight=batch["lm_weight"],
            value_targets=batch["value_targets"],
        )
        loss = output["loss"]
        if not bool(torch.isfinite(loss).item()):
            raise RuntimeError(f"non-finite training loss at step {step}")
        loss.backward()
        grad_norm_tensor = torch.nn.utils.clip_grad_norm_(model.parameters(), spec.grad_clip)
        grad_norm = float(grad_norm_tensor.detach().cpu().item())
        if not math.isfinite(grad_norm):
            raise RuntimeError(f"non-finite gradient norm at step {step}")
        optimizer.step()
        if device.type == "cuda":
            torch.cuda.synchronize(device)
        step_seconds = max(1e-9, time.perf_counter() - step_started)
        supervised_tokens = int(output.get("supervised_lm_tokens") or 0)
        if supervised_tokens == 0:
            supervised_tokens = _batch_supervised_tokens(batch)
        cumulative_tokens += supervised_tokens
        row: dict[str, Any] = {
            "step": step,
            "lr": round(lr, 10),
            "loss": round(float(loss.detach().cpu().item()), 6),
            "lm_loss": round(float(output.get("lm_loss", loss).detach().cpu().item()), 6),
            "grad_norm": round(grad_norm, 6),
            "supervised_tokens": supervised_tokens,
            "cumulative_lm_tokens": cumulative_tokens,
            "step_seconds": round(step_seconds, 6),
            "tokens_per_second": round(supervised_tokens / step_seconds, 3),
        }
        if "moe_aux_loss" in output:
            row["moe_aux_loss"] = round(float(output["moe_aux_loss"].detach().cpu().item()), 6)
        if "value_loss" in output:
            row["value_loss"] = round(float(output["value_loss"].detach().cpu().item()), 6)
        if "world_loss" in output:
            row["world_loss"] = round(float(output["world_loss"].detach().cpu().item()), 6)
        if spec.logit_every > 0 and (step % spec.logit_every == 0 or step == final_step):
            logits = output["logits"].detach().float()
            row["logits_mean"] = round(float(logits.mean().cpu().item()), 6)
            row["logits_std"] = round(float(logits.std(unbiased=False).cpu().item()), 6)
            row["logits_abs_max"] = round(float(logits.abs().max().cpu().item()), 6)
        history.append(row)
        if eval_fn is not None and spec.eval_every > 0 and step % spec.eval_every == 0:
            eval_result = eval_fn(step, model)
            evals.append(eval_result)
            model.train()
        if spec.checkpoint_every > 0 and step % spec.checkpoint_every == 0:
            last_checkpoint = save_checkpoint(
                checkpoint_path,
                model=model,
                optimizer=optimizer,
                step=step,
                spec=spec,
                history=history,
                evals=evals,
                metadata=metadata,
            )
    wall_clock = max(1e-9, time.perf_counter() - started)
    if last_checkpoint is None or int(last_checkpoint.get("step", -1)) != final_step:
        last_checkpoint = save_checkpoint(
            checkpoint_path,
            model=model,
            optimizer=optimizer,
            step=final_step,
            spec=spec,
            history=history,
            evals=evals,
            metadata=metadata,
        )
    history_path.write_text(
        json.dumps(json_safe(history), ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    peak_vram = None
    if device.type == "cuda":
        peak_vram = int(torch.cuda.max_memory_allocated(device))
    device_name = (
        torch.cuda.get_device_name(device)
        if device.type == "cuda"
        else (os.environ.get("PROCESSOR_IDENTIFIER") or "cpu")
    )
    result: dict[str, Any] = {
        "protocol_version": PROTOCOL_VERSION,
        "status": "completed",
        "steps": int(final_step),
        "planned_steps": int(spec.steps),
        "start_step": start_step,
        "resumed": resume_checkpoint is not None,
        "device": str(device),
        "device_name": device_name,
        "dtype": "float32",
        "mixed_precision": "none",
        "parameter_count": _parameter_count(model),
        "spec": spec.to_dict(),
        "history": history,
        "evals": evals,
        "wall_clock_seconds": round(wall_clock, 6),
        "tokens_total": cumulative_tokens,
        "tokens_per_second": round(cumulative_tokens / wall_clock, 3),
        "peak_vram_bytes": peak_vram,
        "process_rss_bytes": _rss_bytes(),
        "checkpoint": last_checkpoint,
        "checkpoint_path": str(checkpoint_path),
        "history_path": str(history_path),
        "torch_version": torch.__version__,
        "cuda_version": torch.version.cuda,
        "python_version": sys.version.split()[0],
        "metadata": json_safe(metadata or {}),
        "compute_proxy": {
            "tokens": cumulative_tokens,
            "optimizer_steps": int(final_step) - start_step,
            "measured_wall_clock_seconds": round(wall_clock, 6),
            "measured_tokens_per_second": round(cumulative_tokens / wall_clock, 3),
            "approx_training_flops_6P_per_token": (6 * _parameter_count(model) * cumulative_tokens),
            "note": (
                "6*P*tokens is a standard dense training FLOPs proxy, not a "
                "hardware FLOP counter; MoE computes all experts in this core."
            ),
        },
    }
    return result


def _shifted_token_loss(
    logits: torch.Tensor,
    labels: torch.Tensor,
    attention_mask: torch.Tensor,
) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
    shift_logits = logits[:, :-1, :].contiguous()
    shift_labels = labels[:, 1:].contiguous()
    token_loss = F.cross_entropy(
        shift_logits.reshape(-1, logits.shape[-1]),
        shift_labels.reshape(-1),
        ignore_index=-100,
        reduction="none",
    ).reshape(shift_labels.shape)
    valid = (shift_labels != -100) & attention_mask[:, :-1]
    return token_loss, shift_labels, valid


@torch.no_grad()
def evaluate_lm(
    model: torch.nn.Module,
    chunks: torch.Tensor,
    *,
    batch_size: int = 16,
    device: str | torch.device = "cpu",
    max_chunks: int | None = None,
    return_per_chunk: bool = False,
) -> dict[str, Any]:
    """Evaluate next-byte LM metrics on fixed chunks (CE, PPL, bits/byte, accuracy)."""
    device = torch.device(device)
    model.to(device)
    model.eval()
    data = chunks if max_chunks is None else chunks[: int(max_chunks)]
    if data.shape[0] == 0:
        raise ValueError("no evaluation chunks")
    total_nll = 0.0
    total_tokens = 0
    correct = 0
    top5_correct = 0
    per_chunk: list[float] = []
    logit_sq_sum = 0.0
    logit_abs_max = 0.0
    logit_count = 0
    for start in range(0, data.shape[0], batch_size):
        input_ids = data[start : start + batch_size].to(device)
        rows, seq_len = input_ids.shape
        labels = input_ids.clone()
        attention_mask = torch.ones((rows, seq_len), dtype=torch.bool, device=device)
        lm_weight = torch.ones((rows,), dtype=torch.float32, device=device)
        value_targets = torch.full((rows,), float("nan"), dtype=torch.float32, device=device)
        output = model(
            input_ids=input_ids,
            attention_mask=attention_mask,
            labels=labels,
            lm_weight=lm_weight,
            value_targets=value_targets,
        )
        logits = output["logits"].detach().float()
        if not bool(torch.isfinite(logits).all().item()):
            raise RuntimeError("non-finite logits during evaluation")
        token_loss, shift_labels, valid = _shifted_token_loss(logits, labels, attention_mask)
        if not bool(valid.any().item()):
            continue
        row_losses = (token_loss * valid.float()).sum(dim=1) / valid.float().sum(dim=1).clamp_min(1)
        chunk_nll = float((token_loss * valid.float()).sum().item())
        chunk_tokens = int(valid.sum().item())
        total_nll += chunk_nll
        total_tokens += chunk_tokens
        per_chunk.extend(float(value) for value in row_losses.cpu().tolist())
        predictions = logits[:, :-1, :].argmax(dim=-1)
        correct += int(((predictions == shift_labels) & valid).sum().item())
        top5 = logits[:, :-1, :].topk(5, dim=-1).indices
        top5_correct += int(
            ((top5 == shift_labels.unsqueeze(-1)) & valid.unsqueeze(-1)).any(dim=-1).sum().item()
        )
        logit_sq_sum += float(logits.square().sum().item())
        logit_abs_max = max(logit_abs_max, float(logits.abs().max().item()))
        logit_count += int(logits.numel())
    if total_tokens == 0:
        raise RuntimeError("evaluation produced zero supervised tokens")
    mean_ce = total_nll / total_tokens
    result: dict[str, Any] = {
        "protocol_version": PROTOCOL_VERSION,
        "chunks": int(data.shape[0]),
        "batch_size": int(batch_size),
        "supervised_positions": total_tokens,
        "mean_cross_entropy": round(mean_ce, 8),
        "perplexity": round(math.exp(min(mean_ce, 50.0)), 6),
        "perplexity_loss_cap": 50.0,
        "bits_per_byte": round(mean_ce / math.log(2.0), 8),
        "next_byte_accuracy": round(correct / total_tokens, 8),
        "top5_accuracy": round(top5_correct / total_tokens, 8),
        "logits_std": round(math.sqrt(logit_sq_sum / max(1, logit_count)), 6),
        "logits_abs_max": round(logit_abs_max, 6),
        "all_logits_finite": True,
    }
    if return_per_chunk:
        result["per_chunk_ce"] = per_chunk
    return result


# ---------------------------------------------------------------------------
# Simple statistical baselines
# ---------------------------------------------------------------------------


def _target_positions_from_chunks(chunks: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
    """Return (contexts, targets) for all chunk transitions, flattened."""
    if chunks.shape[1] < 2:
        raise ValueError("chunks must have seq_len >= 2")
    contexts = chunks[:, :-1].reshape(-1)
    targets = chunks[:, 1:].reshape(-1)
    return contexts, targets


def uniform_baseline(*, vocab_size: int = VOCAB_SIZE) -> dict[str, Any]:
    ce = math.log(vocab_size)
    return {
        "protocol_version": PROTOCOL_VERSION,
        "name": "uniform",
        "vocab_size": int(vocab_size),
        "mean_cross_entropy": round(ce, 8),
        "perplexity": round(float(vocab_size), 6),
        "bits_per_byte": round(ce / math.log(2.0), 8),
        "next_byte_accuracy": round(1.0 / vocab_size, 8),
        "top5_accuracy": round(min(5, vocab_size) / vocab_size, 8),
        "note": "analytic uniform distribution over the byte vocabulary",
    }


class UnigramBaseline:
    def __init__(self, *, vocab_size: int = VOCAB_SIZE, smoothing: float = 1.0) -> None:
        self.vocab_size = int(vocab_size)
        self.smoothing = float(smoothing)
        self.counts = torch.zeros(self.vocab_size, dtype=torch.float64)
        self.fitted = False

    def fit(self, train_tokens: torch.Tensor) -> "UnigramBaseline":
        flat = train_tokens.reshape(-1).to(torch.long)
        flat = flat[(flat >= 0) & (flat < self.vocab_size)]
        counts = torch.bincount(flat, minlength=self.vocab_size).to(torch.float64)
        self.counts = counts
        self.fitted = True
        return self

    def log_probs(self) -> torch.Tensor:
        if not self.fitted:
            raise RuntimeError("UnigramBaseline must be fitted first")
        probs = (self.counts + self.smoothing) / (
            self.counts.sum() + self.smoothing * self.vocab_size
        )
        return torch.log(probs.clamp_min(1e-300))

    def evaluate(self, chunks: torch.Tensor) -> dict[str, Any]:
        logp = self.log_probs()
        targets = chunks[:, 1:].reshape(-1).to(torch.long)
        nll = -logp[targets]
        top = torch.topk(logp, k=min(5, self.vocab_size)).indices
        return {
            "protocol_version": PROTOCOL_VERSION,
            "name": "unigram",
            "vocab_size": self.vocab_size,
            "smoothing": self.smoothing,
            "supervised_positions": int(targets.numel()),
            "mean_cross_entropy": round(float(nll.mean().item()), 8),
            "perplexity": round(math.exp(min(float(nll.mean().item()), 50.0)), 6),
            "bits_per_byte": round(float(nll.mean().item()) / math.log(2.0), 8),
            "next_byte_accuracy": round(
                float((logp.argmax() == targets).double().mean().item()), 8
            ),
            "top5_accuracy": round(
                float((top == targets.unsqueeze(-1)).any(dim=-1).double().mean().item()), 8
            ),
        }


class BigramBaseline:
    def __init__(self, *, vocab_size: int = VOCAB_SIZE, smoothing: float = 1.0) -> None:
        self.vocab_size = int(vocab_size)
        self.smoothing = float(smoothing)
        self.counts = torch.zeros((self.vocab_size, self.vocab_size), dtype=torch.float64)
        self.fitted = False

    def fit(self, train_tokens: torch.Tensor) -> "BigramBaseline":
        flat = train_tokens.reshape(-1).to(torch.long)
        flat = flat[(flat >= 0) & (flat < self.vocab_size)]
        if flat.numel() < 2:
            raise ValueError("need at least two tokens to fit bigram baseline")
        contexts = flat[:-1]
        targets = flat[1:]
        counts = torch.zeros((self.vocab_size, self.vocab_size), dtype=torch.float64)
        counts.index_put_(
            (contexts, targets), torch.ones_like(targets, dtype=torch.float64), accumulate=True
        )
        self.counts = counts
        self.fitted = True
        return self

    def log_probs(self) -> torch.Tensor:
        if not self.fitted:
            raise RuntimeError("BigramBaseline must be fitted first")
        probs = (self.counts + self.smoothing) / (
            self.counts.sum(dim=1, keepdim=True) + self.smoothing * self.vocab_size
        )
        return torch.log(probs.clamp_min(1e-300))

    def evaluate(self, chunks: torch.Tensor) -> dict[str, Any]:
        logp = self.log_probs()
        contexts, targets = _target_positions_from_chunks(chunks)
        contexts = contexts.to(torch.long)
        targets = targets.to(torch.long)
        relevant = logp[contexts]
        nll = -relevant.gather(1, targets.unsqueeze(-1)).squeeze(-1)
        top = torch.topk(relevant, k=min(5, self.vocab_size), dim=-1).indices
        return {
            "protocol_version": PROTOCOL_VERSION,
            "name": "bigram",
            "vocab_size": self.vocab_size,
            "smoothing": self.smoothing,
            "supervised_positions": int(targets.numel()),
            "mean_cross_entropy": round(float(nll.mean().item()), 8),
            "perplexity": round(math.exp(min(float(nll.mean().item()), 50.0)), 6),
            "bits_per_byte": round(float(nll.mean().item()) / math.log(2.0), 8),
            "next_byte_accuracy": round(
                float((relevant.argmax(dim=-1) == targets).double().mean().item()), 8
            ),
            "top5_accuracy": round(
                float((top == targets.unsqueeze(-1)).any(dim=-1).double().mean().item()), 8
            ),
        }


__all__ = [
    "BigramBaseline",
    "ByteChunkBatcher",
    "LN_VOCAB",
    "PROTOCOL_VERSION",
    "TINYSTORIES_REVISION",
    "TrainSpec",
    "UnigramBaseline",
    "WIKITEXT2_REVISION",
    "canonical_json_sha256",
    "encode_documents",
    "evaluate_lm",
    "json_safe",
    "load_checkpoint",
    "load_tinystories",
    "load_wikitext2",
    "lr_at_step",
    "make_chunks",
    "make_synthetic_lm_documents",
    "resolve_device",
    "save_checkpoint",
    "sha256_bytes",
    "sha256_file",
    "split_documents_no_leakage",
    "train_lm",
    "uniform_baseline",
]
