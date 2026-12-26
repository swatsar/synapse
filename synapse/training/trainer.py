"""Real LoRA training over immutable verified experience snapshots.

The implementation deliberately uses a small explicit torch loop instead of
claiming that dataset export equals training. It loads a frozen base model,
wraps it with PEFT LoRA, performs optimizer/backprop steps, saves an adapter,
and reloads it for a forward-pass smoke. QLoRA is rejected unless the optional
bitsandbytes runtime is installed and explicitly requested.

``init_adapter_path`` continues training from an existing LoRA candidate
instead of creating a fresh adapter. This is the controlled sequential arm
used by the replay/forgetting ablation; the parent adapter is never modified.
"""

from __future__ import annotations

import gc
import hashlib
import json
import os
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable

from synapse.experience import DatasetSnapshot, ExperienceStore
from synapse.training.preflight import check_training_preflight


@dataclass(frozen=True)
class TrainingRunEvidence:
    status: str
    run_id: str
    base_model: str
    base_model_hash: str
    snapshot_id: str
    snapshot_manifest_hash: str
    adapter_path: str | None
    trainable_parameter_count: int = 0
    total_parameter_count: int = 0
    steps: int = 0
    final_loss: float | None = None
    holdout_loss_before: float | None = None
    holdout_loss_after: float | None = None
    holdout_metric: str = "causal_lm_loss"
    promotion_gate: str = "not_evaluated"
    promotion_status: str = "not_promoted"
    behavioral_probes: int = 0
    behavioral_passed_before: int | None = None
    behavioral_passed_after: int | None = None
    behavioral_gate: str = "not_evaluated"
    reload_forward_pass: bool = False
    blockers: tuple[str, ...] = ()
    mode: str = "lora"
    error: str | None = None
    diagnostics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self) | {"protocol_version": "1.0"}


def _sha256_tree(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        digest.update(str(path.relative_to(root)).replace("\\", "/").encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _masked_labels(input_ids: Any, attention_mask: Any) -> Any:
    """Ignore padding positions in the causal-LM loss."""
    labels = input_ids.clone()
    labels[attention_mask == 0] = -100
    return labels


def _text_batches(texts: list[str], batch_size: int) -> list[list[str]]:
    """Split texts into bounded batches.

    Tokenizing (and forwarding) every experience record at once allocates a
    ``batch × max_length × vocab`` logits tensor. With a realistic dataset that
    is several gigabytes and used to crash CPU training with an allocator
    error. Batches keep peak memory bounded regardless of dataset size.
    """
    size = max(1, int(batch_size))
    return [texts[start : start + size] for start in range(0, len(texts), size)]


def _loss_on_records(
    model: Any,
    tokenizer: Any,
    records: list[Any],
    device: str,
    max_length: int,
    *,
    batch_size: int = 8,
) -> float | None:
    texts = [_training_text(record) for record in records]
    if not texts:
        return None
    model.eval()
    import torch

    total_loss = 0.0
    total_tokens = 0
    with torch.no_grad():
        for batch in _text_batches(texts, batch_size):
            encoded = tokenizer(
                batch,
                return_tensors="pt",
                padding=True,
                truncation=True,
                max_length=max_length,
            )
            input_ids = encoded["input_ids"].to(device)
            attention_mask = encoded["attention_mask"].to(device)
            output = model(
                input_ids=input_ids,
                attention_mask=attention_mask,
                labels=_masked_labels(input_ids, attention_mask),
            )
            if not torch.isfinite(output.loss):
                return None
            tokens = max(1, int(attention_mask.sum().item()))
            total_loss += float(output.loss.detach().cpu().item()) * tokens
            total_tokens += tokens
    return total_loss / total_tokens if total_tokens else None


def _training_text(record: Any) -> str:
    if getattr(record, "training_text", None):
        return str(record.training_text)
    feedback = getattr(record, "feedback", {}) or {}
    value = feedback.get("training_text") or feedback.get("response")
    if value:
        return f"User: {record.objective}\nAssistant: {value}"
    return ""


def _assistant_target(record: Any) -> str:
    """Strip the ExperienceStore 'User: ...\\nAssistant: ' envelope.

    ``feedback['training_text']`` is stored as a full transcript by convention.
    With a chat template the user turn is supplied separately as ``objective``;
    supervising the whole transcript would teach the model to repeat the
    question inside its own answer (observed by the P1.15 v2 token audit).
    """
    feedback = getattr(record, "feedback", {}) or {}
    value = feedback.get("training_text") or feedback.get("response") or ""
    text = str(value)
    marker = "\nAssistant: "
    if text.startswith("User: ") and marker in text:
        return text.split(marker, 1)[1]
    return text


def _as_token_ids(value: Any) -> list[int]:
    if hasattr(value, "tolist"):
        value = value.tolist()
    if isinstance(value, list) and value and isinstance(value[0], list):
        value = value[0]
    return [int(item) for item in value]


def _chat_example(
    tokenizer: Any,
    objective: str,
    response: str,
    *,
    max_length: int,
    system_prompt: str | None = None,
    enable_thinking: bool | None = None,
) -> dict[str, Any]:
    """Encode ONE example with the inference chat template.

    Only assistant tokens are supervised. This removes the train/inference
    prompt-format mismatch and prevents prompt tokens from dominating loss.
    """
    template = getattr(tokenizer, "chat_template", None)
    if not template:
        text = f"User: {objective}\nAssistant: {response}"
        encoded = tokenizer(text, return_tensors="pt", truncation=True, max_length=max_length)
        ids = _as_token_ids(encoded["input_ids"])
        return {
            "input_ids": ids,
            "labels": list(ids),
            "format": "raw_fallback",
            "truncated": len(ids) >= max_length,
            "supervised_tokens": len(ids),
        }
    system = system_prompt or (
        "Ты — Synapse, автономный ИИ-агент для программирования и разработки. "
        "Отвечай на языке пользователя. Не утверждай, что выполнил действие, "
        "если инструмент не вернул результат."
    )
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": str(objective)},
        {"role": "assistant", "content": str(response)},
    ]
    try:
        full_kwargs: dict[str, Any] = {"tokenize": True, "add_generation_prompt": False}
        prompt_kwargs: dict[str, Any] = {"tokenize": True, "add_generation_prompt": True}
        if enable_thinking is not None:
            full_kwargs["enable_thinking"] = enable_thinking
            prompt_kwargs["enable_thinking"] = enable_thinking
        full_ids = tokenizer.apply_chat_template(messages, **full_kwargs)
        prompt_ids = tokenizer.apply_chat_template(messages[:-1], **prompt_kwargs)
    except (TypeError, ValueError, AttributeError):
        text = f"User: {objective}\nAssistant: {response}"
        encoded = tokenizer(text, return_tensors="pt", truncation=True, max_length=max_length)
        ids = _as_token_ids(encoded["input_ids"])
        return {
            "input_ids": ids,
            "labels": list(ids),
            "format": "raw_fallback",
            "truncated": len(ids) >= max_length,
            "supervised_tokens": len(ids),
        }
    if isinstance(full_ids, dict):
        full_ids = list(full_ids.get("input_ids", []))
    if isinstance(prompt_ids, dict):
        prompt_ids = list(prompt_ids.get("input_ids", []))
    full_ids = list(full_ids)[:max_length]
    prompt_len = min(len(prompt_ids), len(full_ids))
    labels = [-100] * prompt_len + list(full_ids[prompt_len:])
    supervised = sum(1 for value in labels if value != -100)
    return {
        "input_ids": full_ids,
        "labels": labels,
        "format": "chat_template",
        "truncated": len(full_ids) >= max_length,
        "supervised_tokens": supervised,
        "prompt_tokens": prompt_len,
        "total_tokens": len(full_ids),
    }


def _collate_chat(examples: list[dict[str, Any]], pad_id: int) -> dict[str, Any]:
    """Right-pad token ids and labels; pads never contribute to loss."""
    import torch

    width = max(len(item["input_ids"]) for item in examples)
    input_ids: list[list[int]] = []
    labels: list[list[int]] = []
    attention: list[list[int]] = []
    for item in examples:
        gap = width - len(item["input_ids"])
        input_ids.append(item["input_ids"] + [pad_id] * gap)
        labels.append(item["labels"] + [-100] * gap)
        attention.append([1] * len(item["input_ids"]) + [0] * gap)
    return {
        "input_ids": torch.tensor(input_ids, dtype=torch.long),
        "labels": torch.tensor(labels, dtype=torch.long),
        "attention_mask": torch.tensor(attention, dtype=torch.long),
    }


def _behavior_probes(records: list[Any], *, limit: int = 4) -> list[dict[str, Any]]:
    """Build generation probes from holdout records with output criteria.

    A lower causal-LM loss does not by itself prove the model still answers
    correctly. These probes replay the deterministic output checks that
    verified the original experience, so an adapter that memorizes the
    training text while breaking basic behaviour cannot be promoted.
    """
    probes: list[dict[str, Any]] = []
    for record in records:
        objective = str(getattr(record, "objective", "") or "").strip()
        feedback = getattr(record, "feedback", {}) or {}
        verification = feedback.get("verification") or {}
        checks = verification.get("checks") or []
        criteria: list[str] = []
        for check in checks:
            criterion = str((check or {}).get("criterion") or "")
            if criterion.startswith("output_contains:") or criterion.startswith(
                "output_not_contains:"
            ):
                if len(criterion) > len("output_contains:"):
                    criteria.append(criterion)
        if objective and criteria:
            probes.append({"objective": objective, "criteria": criteria})
        if len(probes) >= limit:
            break
    return probes


def _fixed_behavior_probes() -> list[dict[str, Any]]:
    """Probes that do not depend on the current training records.

    Record-derived probes only exist when an earlier task had deterministic
    output criteria. A fresh store often has none, which used to promote an
    adapter on holdout loss alone. These fixed probes always exercise basic
    instruction-following and Synapse identity, so a catastrophic adapter is
    rejected even on the first run.
    """
    return [
        {
            "objective": "Повтори ровно одно слово: Synapse",
            "criteria": ["output_contains:Synapse"],
        },
        {
            "objective": "Повтори ровно одно слово: мицелий",
            "criteria": ["output_contains:мицелий"],
        },
        {
            "objective": "Напиши ровно два символа: OK",
            "criteria": ["output_contains:OK"],
        },
    ]


def _criterion_passes(criterion: str, text: str) -> bool:
    """Check one output criterion using the same semantics as the verifier."""
    if criterion.startswith("output_contains:"):
        return criterion[len("output_contains:") :] in text
    if criterion.startswith("output_not_contains:"):
        return criterion[len("output_not_contains:") :] not in text
    return False


def _generate_text(
    model: Any,
    tokenizer: Any,
    prompt: str,
    *,
    device: str,
    max_new_tokens: int = 24,
) -> str:
    import torch

    text = prompt
    template = getattr(tokenizer, "chat_template", None)
    if template:
        # Match inference: a checkpoint must receive the same Synapse identity
        # prompt during behavioural probes, otherwise the probe measures a
        # different agent than the one users talk to.
        try:
            from synapse.llm.local_model import _SYSTEM_PROMPT

            messages = [
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ]
            try:
                text = tokenizer.apply_chat_template(
                    messages,
                    tokenize=False,
                    add_generation_prompt=True,
                )
            except Exception:
                text = tokenizer.apply_chat_template(
                    [{"role": "user", "content": prompt}],
                    tokenize=False,
                    add_generation_prompt=True,
                )
        except Exception:
            text = prompt
    encoded = tokenizer(text, return_tensors="pt", truncation=True, max_length=512)
    input_ids = encoded["input_ids"].to(device)
    attention_mask = encoded.get("attention_mask")
    if attention_mask is not None:
        attention_mask = attention_mask.to(device)
    previous_cache = getattr(model.config, "use_cache", None)
    model.config.use_cache = True
    try:
        with torch.no_grad():
            generated = model.generate(
                input_ids=input_ids,
                attention_mask=attention_mask,
                max_new_tokens=max_new_tokens,
                do_sample=False,
                pad_token_id=tokenizer.pad_token_id or tokenizer.eos_token_id,
            )
    finally:
        if previous_cache is not None:
            model.config.use_cache = previous_cache
    new_tokens = generated[0][input_ids.shape[1] :]
    return tokenizer.decode(new_tokens, skip_special_tokens=True).strip()


def _behavior_score(
    model: Any,
    tokenizer: Any,
    probes: list[dict[str, Any]],
    *,
    device: str,
) -> int:
    """Count probes whose deterministic criteria the model still satisfies."""
    passed = 0
    for probe in probes:
        try:
            text = _generate_text(
                model,
                tokenizer,
                probe["objective"],
                device=device,
            )
        except Exception:
            continue
        if all(_criterion_passes(item, text) for item in probe["criteria"]):
            passed += 1
    return passed


def _promotion_decision(
    *,
    holdout_loss_before: float,
    holdout_loss_after: float,
    behavioral_probes: int,
    behavioral_before: int | None,
    behavioral_after: int | None,
) -> tuple[bool, str, str]:
    """Decide promotion from holdout loss plus behavioural regression.

    Holdout loss must always improve. When deterministic probes exist, the
    adapter must additionally not answer fewer of them correctly than the base
    model did; otherwise the adapter is rejected even if its loss is lower.
    """
    if holdout_loss_after >= holdout_loss_before:
        return False, "holdout_loss_after_lt_before", "blocked_no_holdout_improvement"
    if behavioral_probes > 0:
        gate = "holdout_loss_and_no_behavioral_regression"
        if int(behavioral_after or 0) < int(behavioral_before or 0):
            return False, gate, "blocked_behavioral_regression"
        return True, gate, "promoted"
    return True, "holdout_loss_after_lt_before", "promoted"


def _select_device(torch: Any, *, require_gpu: bool) -> str:
    """Choose a training device without silently risking a CUDA OOM.

    Autonomous training passes ``require_gpu=False``; on workstations with a
    shared GPU that used to select CUDA anyway and fail with an out-of-memory
    error even though CPU was a valid fallback. An explicit
    ``SYNAPSE_TRAIN_DEVICE`` still overrides the default for operators.
    """
    requested = os.getenv("SYNAPSE_TRAIN_DEVICE", "").strip().lower()
    if requested in {"cpu", "cuda"}:
        if requested == "cuda" and not torch.cuda.is_available():
            raise RuntimeError("SYNAPSE_TRAIN_DEVICE=cuda but CUDA is unavailable")
        return requested
    if require_gpu:
        return "cuda"
    return "cpu"


def _load_runtime():
    try:
        import torch
        from peft import LoraConfig, PeftModel, TaskType, get_peft_model
        from transformers import AutoModelForCausalLM, AutoTokenizer
    except ImportError as exc:
        raise RuntimeError(f"training runtime unavailable: {exc}") from exc
    return (
        torch,
        LoraConfig,
        PeftModel,
        TaskType,
        get_peft_model,
        AutoModelForCausalLM,
        AutoTokenizer,
    )


def train_lora(
    *,
    experience_store: ExperienceStore,
    snapshot: DatasetSnapshot,
    base_model: str | Path,
    output_dir: str | Path,
    steps: int = 1,
    max_length: int = 256,
    learning_rate: float = 2e-4,
    max_grad_norm: float | None = None,
    mode: str = "lora",
    require_gpu: bool = True,
    micro_batch_size: int | None = None,
    gradient_accumulation_steps: int = 0,
    metadata: dict[str, Any] | None = None,
    chat_template: bool = False,
    system_prompt: str | None = None,
    enable_thinking: bool = False,
    diagnose_class: bool = False,
    diagnostic_prompts: list[str] | None = None,
    p116_class_focused: bool = False,
    p116_alpha: float = 0.8,
    p116_checkpoints: tuple[int, ...] = (2, 5, 10),
    init_adapter_path: str | Path | None = None,
    should_cancel: Callable[[], bool] | None = None,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
    seed: int | None = None,
) -> TrainingRunEvidence:
    """Run real LoRA training and return machine-checkable evidence.

    ``metadata`` is copied into ``training_manifest.json`` (topic, teacher,
    origin) so adapter history is auditable. ``should_cancel`` is checked
    between optimizer steps/expensive phases for cooperative cancellation by
    the HTTP job runner. ``progress_callback`` receives coarse progress events
    that the UI can poll; neither hook changes what the adapter learns.

    ``seed`` makes one training run reproducible and lets two sequential arms
    start from the same RNG state; ``None`` preserves the previous behaviour.
    """
    import uuid

    if seed is not None:
        try:
            from transformers import set_seed

            set_seed(int(seed))
        except Exception:
            import torch

            torch.manual_seed(int(seed))

    started = time.monotonic()

    def _cancelled() -> bool:
        return bool(should_cancel and should_cancel())

    def _progress(phase: str, **fields: Any) -> None:
        if progress_callback is None:
            return
        try:
            progress_callback({"phase": phase, **fields})
        except Exception:  # progress reporting must never fail a training run
            pass

    run_id = f"train_{uuid.uuid4().hex}"
    base_path = Path(base_model).expanduser().resolve()
    output_path = Path(output_dir).expanduser().resolve()
    base_hash = _sha256_tree(base_path) if base_path.is_dir() else ""
    init_path = Path(init_adapter_path).expanduser().resolve() if init_adapter_path else None
    if init_path is not None and not init_path.is_dir():
        return TrainingRunEvidence(
            status="blocked",
            run_id=run_id,
            base_model=str(base_path),
            base_model_hash=base_hash,
            snapshot_id=snapshot.snapshot_id,
            snapshot_manifest_hash=snapshot.manifest_hash,
            adapter_path=None,
            blockers=("init_adapter_not_found",),
            mode=mode,
        )

    def _cancelled_evidence() -> TrainingRunEvidence:
        return TrainingRunEvidence(
            status="cancelled",
            run_id=run_id,
            base_model=str(base_path),
            base_model_hash=base_hash,
            snapshot_id=snapshot.snapshot_id,
            snapshot_manifest_hash=snapshot.manifest_hash,
            adapter_path=None,
            blockers=("cancelled_by_operator",),
            mode=mode,
            error="cancelled_by_operator",
        )

    preflight = check_training_preflight(
        snapshot=snapshot, base_model=base_path, require_gpu=require_gpu
    )
    if mode not in {"lora", "qlora"}:
        return TrainingRunEvidence(
            status="blocked",
            run_id=run_id,
            base_model=str(base_path),
            base_model_hash=base_hash,
            snapshot_id=snapshot.snapshot_id,
            snapshot_manifest_hash=snapshot.manifest_hash,
            adapter_path=None,
            blockers=("unsupported_training_mode",),
            mode=mode,
        )
    if mode == "qlora":
        try:
            import bitsandbytes  # noqa: F401
        except ImportError:
            return TrainingRunEvidence(
                status="blocked",
                run_id=run_id,
                base_model=str(base_path),
                base_model_hash=base_hash,
                snapshot_id=snapshot.snapshot_id,
                snapshot_manifest_hash=snapshot.manifest_hash,
                adapter_path=None,
                blockers=("bitsandbytes_required_for_qlora",),
                mode=mode,
            )
    if not preflight.ready:
        return TrainingRunEvidence(
            status="blocked",
            run_id=run_id,
            base_model=str(base_path),
            base_model_hash=base_hash,
            snapshot_id=snapshot.snapshot_id,
            snapshot_manifest_hash=snapshot.manifest_hash,
            adapter_path=None,
            blockers=preflight.blockers,
            mode=mode,
        )

    records = experience_store.get_records(snapshot.train_ids)
    holdout_records = experience_store.get_records(snapshot.holdout_ids)
    if len(records) != len(snapshot.train_ids) or len(holdout_records) != len(snapshot.holdout_ids):
        raise RuntimeError("snapshot references missing experience records")
    if any(not record.verified_for_training for record in records + holdout_records):
        raise RuntimeError("snapshot contains a record that is no longer verified")
    texts = [_training_text(record) for record in records]
    holdout_texts = [_training_text(record) for record in holdout_records]
    if not all(texts):
        return TrainingRunEvidence(
            status="blocked",
            run_id=run_id,
            base_model=str(base_path),
            base_model_hash=base_hash,
            snapshot_id=snapshot.snapshot_id,
            snapshot_manifest_hash=snapshot.manifest_hash,
            adapter_path=None,
            blockers=("verified_records_require_non_empty_training_text",),
            mode=mode,
        )
    if not all(holdout_texts):
        return TrainingRunEvidence(
            status="blocked",
            run_id=run_id,
            base_model=str(base_path),
            base_model_hash=base_hash,
            snapshot_id=snapshot.snapshot_id,
            snapshot_manifest_hash=snapshot.manifest_hash,
            adapter_path=None,
            blockers=("holdout_records_require_non_empty_training_text",),
            mode=mode,
        )

    torch, LoraConfig, PeftModel, TaskType, get_peft_model, AutoModelForCausalLM, AutoTokenizer = (
        _load_runtime()
    )
    if _cancelled():
        return _cancelled_evidence()
    _progress("loading_model", records=len(records), holdout_records=len(holdout_records))
    device = _select_device(torch, require_gpu=require_gpu)
    dtype = torch.float16 if device == "cuda" else torch.float32
    # Offline load only. No Hub download or remote revision lookup.
    tokenizer = AutoTokenizer.from_pretrained(str(base_path), local_files_only=True)  # nosec B615
    if tokenizer.pad_token is None:
        tokenizer.pad_token = tokenizer.eos_token
    # Offline load only. No Hub download or remote revision lookup.
    model = AutoModelForCausalLM.from_pretrained(  # nosec B615
        str(base_path),
        local_files_only=True,
        dtype=dtype,
    ).to(device)
    model.config.use_cache = False
    if init_path is not None:
        try:
            model = PeftModel.from_pretrained(model, str(init_path), is_trainable=True)
        except Exception as exc:
            del model
            gc.collect()
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
            return TrainingRunEvidence(
                status="blocked",
                run_id=run_id,
                base_model=str(base_path),
                base_model_hash=base_hash,
                snapshot_id=snapshot.snapshot_id,
                snapshot_manifest_hash=snapshot.manifest_hash,
                adapter_path=None,
                blockers=("init_adapter_load_failed",),
                mode=mode,
                error=str(exc),
            )
        model.config.use_cache = False
    chat_examples: list[dict[str, Any]] = []
    if chat_template:
        for record in records:
            response = _assistant_target(record)
            chat_examples.append(
                _chat_example(
                    tokenizer,
                    getattr(record, "objective", ""),
                    str(response),
                    max_length=max_length,
                    system_prompt=system_prompt,
                    enable_thinking=enable_thinking,
                )
            )
        if p116_class_focused:
            # Isolated P1.16 mode: replace targets with minimal JSON and align
            # the boolean value token positions on the exact chat sequence.
            from synapse.learning.p116_contract import (
                align_class_tokens,
                parse_minimal_verdict,
            )

            for record, example in zip(records, chat_examples):
                response = _assistant_target(record)
                correct = parse_minimal_verdict(response)
                if correct is None:
                    return TrainingRunEvidence(
                        status="blocked",
                        run_id=run_id,
                        base_model=str(base_path),
                        base_model_hash=base_hash,
                        snapshot_id=snapshot.snapshot_id,
                        snapshot_manifest_hash=snapshot.manifest_hash,
                        adapter_path=None,
                        blockers=("p116_minimal_target_required",),
                        mode=mode,
                    )
                aligned = align_class_tokens(
                    tokenizer=tokenizer,
                    objective=getattr(record, "objective", ""),
                    correct=correct,
                    enable_thinking=enable_thinking,
                    system_prompt=system_prompt,
                )
                example["input_ids"] = aligned.full_token_ids
                example["labels"] = aligned.labels
                example["class_positions"] = aligned.class_positions
                example["class_token_fraction"] = aligned.class_token_fraction
                example["supervised_tokens"] = aligned.supervised_count
                example["truncated"] = False
        if not any(item["supervised_tokens"] > 0 for item in chat_examples):
            return TrainingRunEvidence(
                status="blocked",
                run_id=run_id,
                base_model=str(base_path),
                base_model_hash=base_hash,
                snapshot_id=snapshot.snapshot_id,
                snapshot_manifest_hash=snapshot.manifest_hash,
                adapter_path=None,
                blockers=("no_supervised_tokens_in_chat_template",),
                mode=mode,
            )
    if _cancelled():
        return _cancelled_evidence()
    _progress("measuring_holdout")
    holdout_loss_before = _loss_on_records(model, tokenizer, holdout_records, device, max_length)
    if holdout_loss_before is None:
        return TrainingRunEvidence(
            status="blocked",
            run_id=run_id,
            base_model=str(base_path),
            base_model_hash=base_hash,
            snapshot_id=snapshot.snapshot_id,
            snapshot_manifest_hash=snapshot.manifest_hash,
            adapter_path=None,
            blockers=("holdout_metric_unavailable",),
            mode=mode,
        )
    # Measure real answering behaviour on deterministic holdout probes before
    # any weights change. Lower loss alone can hide memorization that breaks
    # basic answers, so promotion requires no behavioural regression.
    behavioral_probes = _behavior_probes(holdout_records)
    for probe in _fixed_behavior_probes():
        if probe not in behavioral_probes:
            behavioral_probes.append(probe)
    behavioral_before = (
        _behavior_score(model, tokenizer, behavioral_probes, device=device)
        if behavioral_probes
        else None
    )
    if init_path is None:
        target_modules = ["q_proj", "v_proj"]
        available_names = {name.rsplit(".", 1)[-1] for name, _ in model.named_modules()}
        target_modules = [name for name in target_modules if name in available_names]
        if not target_modules:
            raise RuntimeError("could not identify q_proj/v_proj LoRA target modules")
        peft_config = LoraConfig(
            r=8,
            lora_alpha=16,
            lora_dropout=0.05,
            bias="none",
            task_type=TaskType.CAUSAL_LM,
            target_modules=target_modules,
        )
        model = get_peft_model(model, peft_config)
    trainable = sum(p.numel() for p in model.parameters() if p.requires_grad)
    total = sum(p.numel() for p in model.parameters())

    class_probe_before: list[dict[str, Any]] = []
    if diagnose_class and diagnostic_prompts:
        from synapse.learning.label_diagnostics import class_preference
        from synapse.llm.local_model import LocalTransformersProvider

        previous_mode = model.training
        model.eval()
        for prompt in diagnostic_prompts[:8]:
            formatted = LocalTransformersProvider._format_prompt(
                tokenizer, prompt, enable_thinking=enable_thinking
            )
            class_probe_before.append(
                class_preference(
                    model=model,
                    tokenizer=tokenizer,
                    prompt_text=formatted,
                    device=device,
                )
            )
        if previous_mode:
            model.train()
    # Micro-batching keeps the forward/backward graph small. Gradient
    # accumulation preserves an effective full-dataset step, so this is a
    # memory fix, not a change in what the adapter learns.
    if micro_batch_size is None:
        try:
            micro_batch_size = int(os.getenv("SYNAPSE_TRAIN_MICRO_BATCH", "8"))
        except ValueError:
            micro_batch_size = 8
    micro_batch_size = max(1, min(int(micro_batch_size), 64))
    batches = _text_batches(texts, micro_batch_size)
    accumulate = int(gradient_accumulation_steps or 0)
    if accumulate <= 0:
        accumulate = len(batches)
    accumulate = max(1, min(accumulate, len(batches)))
    optimizer = torch.optim.AdamW(
        (p for p in model.parameters() if p.requires_grad), lr=learning_rate
    )
    trainable_params = [p for p in model.parameters() if p.requires_grad]
    initial_params = [p.detach().clone() for p in trainable_params]
    model.train()
    diagnostics: dict[str, Any] = {
        "format": "chat_template" if chat_template else "raw",
        "init_adapter_path": str(init_path) if init_path else None,
        "examples": len(records),
        "supervised_tokens": (
            sum(item["supervised_tokens"] for item in chat_examples) if chat_template else None
        ),
        "truncated_examples": (
            sum(1 for item in chat_examples if item["truncated"]) if chat_template else None
        ),
        "sample_token_ids": chat_examples[0]["input_ids"][:24] if chat_examples else [],
        "sample_labels": chat_examples[0]["labels"][:24] if chat_examples else [],
        "grad_norms": [],
        "nonzero_grad_counts": [],
        "lora_delta_norms": [],
        "losses": [],
        "class_preference_before": class_probe_before,
        "class_preference_after": [],
        "p116": (
            {
                "alpha": p116_alpha,
                "class_token_fraction": (
                    sum(e.get("class_token_fraction", 0) for e in chat_examples)
                    / max(1, len(chat_examples))
                ),
                "checkpoints": {},
                "class_losses": [],
                "nonclass_losses": [],
                "total_losses": [],
                "weighted_class": [],
                "weighted_nonclass": [],
            }
            if p116_class_focused
            else None
        ),
    }
    if chat_examples and chat_template:
        from synapse.learning.label_diagnostics import supervised_token_audit

        diagnostics["supervised_audits"] = []
        for example in chat_examples[:4]:
            prompt_ids = [
                token
                for token, label in zip(example["input_ids"], example["labels"])
                if label == -100
            ]
            diagnostics["supervised_audits"].append(
                supervised_token_audit(
                    tokenizer=tokenizer,
                    prompt_text=tokenizer.decode(prompt_ids, skip_special_tokens=False),
                    response_text="",
                    input_ids=example["input_ids"],
                    labels=example["labels"],
                )
            )
    # Class-token loss isolates the gradient signal on the boolean literal
    # from loss on the JSON skeleton / explanation text. It is a read-only
    # diagnostic: it never changes what the optimizer sees.
    class_token_ids_list: list[int] = []
    if diagnose_class:
        from synapse.learning.label_diagnostics import class_token_ids

        class_token_ids_list = list(class_token_ids(tokenizer).values())
    class_token_losses: list[float] = []
    final_loss: float | None = None
    cursor = 0
    total_steps = max(1, steps)
    try:
        for step_index in range(total_steps):
            if _cancelled():
                return _cancelled_evidence()
            optimizer.zero_grad(set_to_none=True)
            step_losses: list[float] = []
            for _ in range(accumulate):
                if _cancelled():
                    return _cancelled_evidence()
                cursor += 1
                if chat_examples:
                    offset = (cursor - 1) % len(chat_examples)
                    chosen = chat_examples[offset : offset + micro_batch_size]
                    if not chosen:
                        chosen = chat_examples[:micro_batch_size]
                    encoded = _collate_chat(
                        chosen, tokenizer.pad_token_id or tokenizer.eos_token_id
                    )
                else:
                    batch = batches[cursor % len(batches)]
                    encoded = tokenizer(
                        batch,
                        return_tensors="pt",
                        padding=True,
                        truncation=True,
                        max_length=max_length,
                    )
                    encoded["labels"] = _masked_labels(
                        encoded["input_ids"], encoded["attention_mask"]
                    )
                input_ids = encoded["input_ids"].to(device)
                attention_mask = encoded["attention_mask"].to(device)
                labels = encoded["labels"].to(device)
                output = model(
                    input_ids=input_ids,
                    attention_mask=attention_mask,
                    labels=labels,
                )
                if p116_class_focused:
                    from synapse.learning.p116_loss import class_focused_loss

                    per_sample_positions = [item.get("class_positions", []) for item in chosen]
                    p116_out = class_focused_loss(
                        logits=output.logits,
                        labels=labels,
                        class_positions=per_sample_positions,
                        alpha=p116_alpha,
                    )
                    loss = p116_out["loss"]
                    p116 = diagnostics["p116"]
                    p116["class_losses"].append(p116_out["loss_class"])
                    p116["nonclass_losses"].append(p116_out["loss_nonclass"])
                    p116["total_losses"].append(p116_out["loss_total"])
                    p116["weighted_class"].append(p116_out["weighted_class_contribution"])
                    p116["weighted_nonclass"].append(p116_out["weighted_nonclass_contribution"])
                else:
                    loss = output.loss
                if not torch.isfinite(loss):
                    raise RuntimeError("non-finite training loss")
                if class_token_ids_list and getattr(output, "logits", None) is not None:
                    class_tensor = torch.tensor(class_token_ids_list, device=device)
                    label_mask = torch.isin(labels[:, 1:], class_tensor)
                    if bool(label_mask.any().item()):
                        selected_logits = output.logits[:, :-1, :].float()[label_mask]
                        selected_labels = labels[:, 1:][label_mask]
                        class_loss = torch.nn.functional.cross_entropy(
                            selected_logits, selected_labels, reduction="mean"
                        )
                        class_token_losses.append(float(class_loss.detach().cpu().item()))
                (loss / accumulate).backward()
                step_losses.append(float(loss.detach().cpu().item()))
            grads = [p.grad for p in trainable_params if p.grad is not None]
            if grads:
                diagnostics["grad_norms"].append(
                    round(
                        float(
                            torch.stack([g.detach().float().norm() for g in grads]).norm().item()
                        ),
                        6,
                    )
                )
                diagnostics["nonzero_grad_counts"].append(
                    int(sum(int((g.detach() != 0).sum().item()) for g in grads))
                )
            if max_grad_norm is not None and trainable_params:
                # optional gradient clipping for stability; does not change data/targets
                torch.nn.utils.clip_grad_norm_(trainable_params, float(max_grad_norm))
            optimizer.step()
            diagnostics["lora_delta_norms"].append(
                round(
                    float(
                        torch.stack(
                            [
                                (p.detach().float() - initial.detach().float()).norm()
                                for p, initial in zip(trainable_params, initial_params)
                            ]
                        )
                        .norm()
                        .item()
                    ),
                    6,
                )
            )
            final_loss = sum(step_losses) / len(step_losses)
            diagnostics["losses"].append(round(float(final_loss), 6))
            if class_token_losses:
                diagnostics["class_target_loss"] = round(
                    sum(class_token_losses) / len(class_token_losses), 6
                )
                diagnostics["class_token_positions"] = len(class_token_losses)
            if p116_class_focused and (step_index + 1) in p116_checkpoints:
                p116 = diagnostics["p116"]
                p116["checkpoints"][str(step_index + 1)] = {
                    "loss_total": round(float(final_loss), 6),
                    "loss_class": (
                        round(p116["class_losses"][-1], 6) if p116["class_losses"] else None
                    ),
                    "loss_nonclass": (
                        round(p116["nonclass_losses"][-1], 6) if p116["nonclass_losses"] else None
                    ),
                    "lora_delta": diagnostics["lora_delta_norms"][-1],
                    "grad_norm": (
                        diagnostics["grad_norms"][-1] if diagnostics["grad_norms"] else None
                    ),
                }
            _progress(
                "training",
                step=step_index + 1,
                steps=total_steps,
                loss=final_loss,
            )
        if diagnose_class and diagnostic_prompts:
            from synapse.learning.label_diagnostics import class_preference
            from synapse.llm.local_model import LocalTransformersProvider

            previous_mode = model.training
            model.eval()
            for prompt in diagnostic_prompts[:8]:
                formatted = LocalTransformersProvider._format_prompt(
                    tokenizer, prompt, enable_thinking=enable_thinking
                )
                diagnostics["class_preference_after"].append(
                    class_preference(
                        model=model,
                        tokenizer=tokenizer,
                        prompt_text=formatted,
                        device=device,
                    )
                )
            if previous_mode:
                model.train()
        if _cancelled():
            return _cancelled_evidence()
        _progress("saving_adapter", steps=total_steps)
        output_path.mkdir(parents=True, exist_ok=True)
        model.save_pretrained(output_path)
        tokenizer.save_pretrained(output_path)
        adapter_hash = _sha256_tree(output_path)
        # The trainer runs inside the long-lived API process, and each copy of
        # a 0.5B checkpoint is ~2 GB in fp32. Release the trained copy before
        # loading the verification copy so peak RSS does not hold two base
        # models at once across repeated autonomous runs.
        del optimizer
        del model
        gc.collect()
        # Offline load only. No Hub download or remote revision lookup.
        reload_base = AutoModelForCausalLM.from_pretrained(  # nosec B615
            str(base_path),
            local_files_only=True,
            dtype=dtype,
        ).to(device)
        reloaded = PeftModel.from_pretrained(reload_base, str(output_path), is_trainable=False)
        reloaded.eval()
        probe_encoded = tokenizer(
            batches[0],
            return_tensors="pt",
            padding=True,
            truncation=True,
            max_length=max_length,
        )
        probe_ids = probe_encoded["input_ids"].to(device)[:, :8]
        probe_mask = probe_encoded["attention_mask"].to(device)[:, :8]
        with torch.no_grad():
            probe = reloaded(input_ids=probe_ids, attention_mask=probe_mask)
        if not torch.isfinite(probe.logits).all():
            raise RuntimeError("reloaded adapter produced non-finite logits")
        holdout_loss_after = _loss_on_records(
            reloaded, tokenizer, holdout_records, device, max_length
        )
        if holdout_loss_after is None:
            raise RuntimeError("holdout metric unavailable after reload")
        behavioral_after = (
            _behavior_score(reloaded, tokenizer, behavioral_probes, device=device)
            if behavioral_probes
            else None
        )
        promoted, promotion_gate, promotion_status = _promotion_decision(
            holdout_loss_before=holdout_loss_before,
            holdout_loss_after=holdout_loss_after,
            behavioral_probes=len(behavioral_probes),
            behavioral_before=behavioral_before,
            behavioral_after=behavioral_after,
        )
        behavioral_gate = (
            "not_available"
            if not behavioral_probes
            else (
                "behavioral_regression"
                if int(behavioral_after or 0) < int(behavioral_before or 0)
                else "no_behavioral_regression"
            )
        )
        manifest = {
            "run_id": run_id,
            "mode": mode,
            "base_model": str(base_path),
            "base_model_hash": base_hash,
            "adapter_hash": adapter_hash,
            "snapshot_id": snapshot.snapshot_id,
            "snapshot_manifest_hash": snapshot.manifest_hash,
            "trainable_parameter_count": trainable,
            "total_parameter_count": total,
            "created_at": datetime.now(UTC).isoformat(),
            "duration_seconds": round(time.monotonic() - started, 3),
            "device": device,
            "records": len(records),
            "holdout_records": len(holdout_records),
            "steps": total_steps,
            "final_loss": final_loss,
            "micro_batch_size": micro_batch_size,
            "gradient_accumulation_steps": accumulate,
            "holdout_metric": "causal_lm_loss",
            "holdout_loss_before": holdout_loss_before,
            "holdout_loss_after": holdout_loss_after,
            "promotion_gate": promotion_gate,
            "promotion_status": promotion_status,
            "behavioral_probes": len(behavioral_probes),
            "behavioral_passed_before": behavioral_before,
            "behavioral_passed_after": behavioral_after,
            "behavioral_gate": behavioral_gate,
            "diagnostics": diagnostics,
        }
        if metadata:
            manifest["metadata"] = dict(metadata)
            for key in ("topic", "teacher", "origin"):
                value = metadata.get(key)
                if value:
                    manifest[key] = value
        (output_path / "training_manifest.json").write_text(
            json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        _progress("completed", steps=total_steps, final_loss=final_loss)
        return TrainingRunEvidence(
            status="completed",
            run_id=run_id,
            base_model=str(base_path),
            base_model_hash=base_hash,
            snapshot_id=snapshot.snapshot_id,
            snapshot_manifest_hash=snapshot.manifest_hash,
            adapter_path=str(output_path),
            trainable_parameter_count=trainable,
            total_parameter_count=total,
            steps=total_steps,
            final_loss=final_loss,
            holdout_loss_before=holdout_loss_before,
            holdout_loss_after=holdout_loss_after,
            holdout_metric="causal_lm_loss",
            promotion_gate=promotion_gate,
            promotion_status=promotion_status,
            behavioral_probes=len(behavioral_probes),
            behavioral_passed_before=behavioral_before,
            behavioral_passed_after=behavioral_after,
            behavioral_gate=behavioral_gate,
            reload_forward_pass=True,
            mode=mode,
            diagnostics=diagnostics,
        )
    except Exception as exc:
        return TrainingRunEvidence(
            status="failed",
            run_id=run_id,
            base_model=str(base_path),
            base_model_hash=base_hash,
            snapshot_id=snapshot.snapshot_id,
            snapshot_manifest_hash=snapshot.manifest_hash,
            adapter_path=None,
            mode=mode,
            error=str(exc),
        )


__all__ = ["TrainingRunEvidence", "train_lora"]
