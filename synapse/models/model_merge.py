"""Merge a Synapse-trained LoRA into a derived checkpoint and verify it.

The result is a Qwen-derived Synapse model, never a from-scratch model. The
original base and adapter are left untouched; only a staging directory is
written, then atomically promoted to the final path.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from synapse.training.cpu_preflight import check_cpu_training_preflight

PROTOCOL_VERSION: str = "1.0"
DERIVED_ID: str = "Synapse-Base-v0.1-rc"


class MergeRefused(RuntimeError):
    """Preconditions for a safe merge were not met."""


@dataclass(frozen=True)
class MergeEvidence:
    status: str
    derived_id: str
    output_path: str
    base_path: str
    adapter_path: str
    base_hash: str
    adapter_hash: str
    merged_hash: str
    changed_tensors: int
    total_tensors: int
    finite: bool
    tokenizer_ok: bool
    config_ok: bool
    error: str | None = None
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    protocol_version: str = PROTOCOL_VERSION

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["protocol_version"] = PROTOCOL_VERSION
        return payload


def _tree_digest(path: Path) -> str:
    digest = hashlib.sha256()
    for item in sorted(p for p in path.rglob("*") if p.is_file()):
        digest.update(item.relative_to(path).as_posix().encode("utf-8"))
        digest.update(item.read_bytes())
    return digest.hexdigest()


def merge_lora_adapter(
    *,
    base_path: str | Path,
    adapter_path: str | Path,
    output_root: str | Path,
    expected_base_hash: str | None = None,
    expected_adapter_hash: str | None = None,
) -> MergeEvidence:
    """Merge with PEFT and verify changed, finite tensors before publishing."""
    import torch
    from peft import PeftModel
    from transformers import AutoModelForCausalLM, AutoTokenizer

    base = Path(base_path).expanduser().resolve()
    adapter = Path(adapter_path).expanduser().resolve()
    root = Path(output_root).expanduser().resolve()
    if not (base / "config.json").is_file() or not (base / "model.safetensors").is_file():
        raise MergeRefused("base checkpoint is incomplete")
    if (
        not (adapter / "adapter_config.json").is_file()
        or not (adapter / "adapter_model.safetensors").is_file()
    ):
        raise MergeRefused("adapter artifact is incomplete")
    base_hash = _tree_digest(base)
    adapter_hash = _tree_digest(adapter)
    if expected_base_hash and expected_base_hash != base_hash:
        raise MergeRefused("base hash mismatch")
    if expected_adapter_hash and expected_adapter_hash != adapter_hash:
        raise MergeRefused("adapter hash mismatch")
    preflight = check_cpu_training_preflight(model_path=base)
    if not preflight.ready:
        raise MergeRefused("resource preflight failed: " + ", ".join(preflight.blockers))

    root.mkdir(parents=True, exist_ok=True)
    staging = root / f".staging-{uuid.uuid4().hex}"
    staging.mkdir()
    try:
        dtype = torch.float32
        # Offline load only. No Hub download or remote revision lookup.
        tokenizer = AutoTokenizer.from_pretrained(str(base), local_files_only=True)  # nosec B615
        # Offline load only. No Hub download or remote revision lookup.
        model = AutoModelForCausalLM.from_pretrained(  # nosec B615
            str(base), local_files_only=True, dtype=dtype
        )
        before = {
            name: tensor.detach().clone()
            for name, tensor in model.state_dict().items()
            if torch.is_floating_point(tensor)
        }
        peft_model = PeftModel.from_pretrained(model, str(adapter), is_trainable=False)
        merged = peft_model.merge_and_unload()
        after = merged.state_dict()
        changed = 0
        finite = True
        for name, original in before.items():
            current = after.get(name)
            if current is None:
                continue
            if not torch.isfinite(current).all():
                finite = False
            if not torch.equal(original.cpu(), current.detach().cpu()):
                changed += 1
        if changed == 0:
            raise MergeRefused("merge produced no changed tensors")
        if not finite:
            raise MergeRefused("merged tensors contain NaN or Inf")
        merged.save_pretrained(str(staging), safe_serialization=True)
        tokenizer.save_pretrained(str(staging))
        config_ok = (staging / "config.json").is_file()
        tokenizer_ok = (staging / "tokenizer.json").is_file()
        if not (config_ok and tokenizer_ok):
            raise MergeRefused("merged artifact missing config or tokenizer")
        merged_hash = _tree_digest(staging)
        final = root / DERIVED_ID
        if final.exists():
            raise MergeRefused("derived artifact already exists")
        os.replace(staging, final)
        return MergeEvidence(
            status="completed",
            derived_id=DERIVED_ID,
            output_path=str(final),
            base_path=str(base),
            adapter_path=str(adapter),
            base_hash=base_hash,
            adapter_hash=adapter_hash,
            merged_hash=merged_hash,
            changed_tensors=changed,
            total_tensors=len(before),
            finite=finite,
            tokenizer_ok=tokenizer_ok,
            config_ok=config_ok,
        )
    except MergeRefused as exc:
        shutil.rmtree(staging, ignore_errors=True)
        return MergeEvidence(
            status="refused",
            derived_id=DERIVED_ID,
            output_path="",
            base_path=str(base),
            adapter_path=str(adapter),
            base_hash=base_hash,
            adapter_hash=adapter_hash,
            merged_hash="",
            changed_tensors=0,
            total_tensors=0,
            finite=False,
            tokenizer_ok=False,
            config_ok=False,
            error=str(exc),
        )
    except Exception as exc:  # never leave a partial artifact behind
        shutil.rmtree(staging, ignore_errors=True)
        return MergeEvidence(
            status="failed",
            derived_id=DERIVED_ID,
            output_path="",
            base_path=str(base),
            adapter_path=str(adapter),
            base_hash=base_hash,
            adapter_hash=adapter_hash,
            merged_hash="",
            changed_tensors=0,
            total_tensors=0,
            finite=False,
            tokenizer_ok=False,
            config_ok=False,
            error=f"{type(exc).__name__}: {exc}"[:500],
        )


def reload_and_check(path: str | Path, *, prompt: str = "Повтори: Synapse") -> dict[str, Any]:
    """Load the derived checkpoint from disk again and run real CPU inference."""
    import time
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer

    target = Path(path).expanduser().resolve()
    if not (target / "config.json").is_file():
        return {"success": False, "status": "missing_config"}
    started = time.perf_counter()
    try:
        # Offline load only. No Hub download or remote revision lookup.
        tokenizer = AutoTokenizer.from_pretrained(str(target), local_files_only=True)  # nosec B615
        # Offline load only. No Hub download or remote revision lookup.
        model = AutoModelForCausalLM.from_pretrained(  # nosec B615
            str(target), local_files_only=True, dtype=torch.float32
        )
        model.eval()
        load_time = round(time.perf_counter() - started, 3)
        inputs = tokenizer(prompt, return_tensors="pt")
        with torch.inference_mode():
            output = model.generate(
                **inputs,
                max_new_tokens=8,
                do_sample=False,
                pad_token_id=tokenizer.pad_token_id or tokenizer.eos_token_id,
            )
        text = tokenizer.decode(output[0][inputs["input_ids"].shape[1] :], skip_special_tokens=True)
        return {
            "success": True,
            "status": "healthy",
            "path": str(target),
            "load_time_seconds": load_time,
            "output": text,
            "output_digest": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "protocol_version": PROTOCOL_VERSION,
        }
    except Exception as exc:
        return {
            "success": False,
            "status": "reload_failed",
            "error": f"{type(exc).__name__}: {exc}"[:500],
        }


__all__ = [
    "DERIVED_ID",
    "PROTOCOL_VERSION",
    "MergeEvidence",
    "MergeRefused",
    "merge_lora_adapter",
    "reload_and_check",
]
