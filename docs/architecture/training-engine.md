# Training Engine: честная карта соответствия директиве §2/§3/§7

**Статус:** EXPERIMENTAL. Полноценного **Training Engine** в репозитории нет.
Есть owner-approved обучение изолированных кандидатов собственного ядра
(`synapse/neural_core/growth.py::train_core`), отдельный LoRA-путь
(`synapse.training.train_lora`) и набор read-only диагностик. Заметка фиксирует,
что из новой директивы владельца (**§2** — Training Engine, **§3** —
воспроизводимые факториальные эксперименты, **§7** — запрет выдавать заглушки за
функциональность) реально реализовано, что делается текущим срезом, а что
заблокировано. **Не COMPLETE, не AGI, не industrial readiness, не автономное
саморазвитие;** `docs/handoff.md` и `docs/roadmap.md` — источник текущего
состояния. Код не менялся этим документом, тесты не запускались.

Опорные документы: `docs/architecture/neural-core.md`,
`docs/architecture/hybrid-core-approaches.md`,
`docs/architecture/universal-compute-platform.md`,
`docs/architecture/evolution-engine.md`, `AGENTS.md`, `tasks.md` (§58).

## 1. Что есть сегодня

`train_core` — реальный, но **малый** training loop на `torch`: данные только из
verified `ExperienceStore`, детерминированный hash-split по `example_key`,
byte-level causal LM cross-entropy + `value_mse`/`world_mse`/`moe_aux`, выбор
`AdamW` или `HybridMuonOptimizer` через `CoreTrainConfig.optimizer`,
`grad_clip`, `validation_before`/`validation_after`, `step_history`,
`weight_update`, иммутабельная версия-кандидат с int8 `checkpoint.pt`,
`manifest.json` и `checkpoint_sha256`. `CoreTrainConfig` ограничивает
`steps<=500`, `batch_size<=64`, `max_examples<=5000`, `learning_rate`, `seed`.
По умолчанию **107 073 параметра**, CPU/FP32, обучение в тестах на 1–3 шагах.
Полный прогон на момент записи: 2954 passed / 49 skipped / 1 failed — это
**инженерная проверка контрактов, не доказательство интеллекта** (§7).

## 2. Требование §2 → статус

Легенда: **impl** — реализовано и покрыто тестами; **slice** — реализованный
малый срез (проверен `tests/unit/test_neural_core_training_engine.py`, 5 passed);
**blocked** — research-only / заблокировано (owner approval, GPU budget, новые
зависимости или toolchain).

| Требование §2 | Статус | Код / файл | Честная граница |
|---|---|---|---|
| pretraining | blocked | `synapse/neural_core/growth.py`, `synapse/neural_core/data.py` | Нет корпуса/пайплайна предобучения; только owner-approved кандидаты из verified `ExperienceStore` |
| SFT (в масштабе) | blocked | `synapse.training.train_lora`, `synapse/development/pipeline.py` | Реальный `train_lora` — LoRA на зафиксированном `Qwen/Qwen3-1.7B`; SFT-стека для собственного ядра нет |
| `AdamW` | impl | `growth.py::_build_optimizer`, `CoreTrainConfig.optimizer="adamw"` (default) | `torch.optim.AdamW` + `clip_grad_norm_`; bounded lr/steps |
| MuonClip + numerical checks | impl (EXPERIMENTAL) | `synapse/neural_core/optim.py`: `HybridMuonOptimizer`, `newton_schulz_orthogonalize`, `qk_clip_scale`; `growth.py::_build_optimizer`, `CoreTrainConfig.optimizer="muonclip"`; `tests/unit/test_neural_core_optim.py` | MuonClip-**style** публичная идеализированная итерация Newton–Schulz + AdamW-fallback, без проприетарных коэффициентов/ fused kernels; `ns_steps=5`, `qk_clip`, `max_update_norm`; no convergence claim |
| gradient accumulation | slice | `CoreTrainConfig.gradient_accumulation_steps` (1..64), micro-batch loop в `train_core` | Реализовано: усреднение `loss/accumulation`, один `optimizer.step()` на шаг; `training_engine.stability.gradient_accumulation_steps` |
| gradient checkpointing | slice | `gradient_checkpointing` в `CoreTrainConfig`, `SynapseHybridCore.enable_gradient_checkpointing()`, `torch.utils.checkpoint` для `HybridBlock` | Реализовано opt-in, только при `training` и включённом grad; backward-градиенты проверены; default-конфигурация не изменена |
| numerical stability control | impl + slice | impl: `torch.isfinite(loss)` → `non_finite_training_loss`, `clip_grad_norm_`, пропуск non-finite grads в `HybridMuonOptimizer.step`, `_finite_*` в `objectives.py`, `qk_clip_scale`; slice: `training_engine.stability` | Реализованы fail-closed проверки loss/градиентов/norm, `grad_norm_max`, `steps_completed`; это не «полный алгоритм численной устойчивости» и не mixed precision |
| mixed precision (BF16/FP16/FP8, autocast, GradScaler) | blocked | `synapse/neural_core/hardware.py::hardware_report`, `dtype_support` | Обучение кандидатов CPU/FP32; dtype-пробы — read-only диагностика, precision не выбирается и не применяется |
| automatic memory detection / auto batch | blocked | `hardware_report()` → `device_memory`, `recommended` (bounded heuristic) | Отчёт в `GET /api/v1/neural-core/status` и `manifest.hardware`; бэкенд/precision/batch **не** выбираются автоматически |
| CPU/GPU offloading | blocked | `docs/architecture/universal-compute-platform.md` (шаг 11 §10) | Offloading, RAM/VRAM/SSD budget, INT4 — roadmap, не код |
| save / resume training | impl (частично) | `train_core(..., resume=True, resume_required=True)`, `load_candidate`, `latest_version()`, `checkpoint_sha256`, `base_checkpoint_sha256`, `checkpoint_architecture_mismatch`; `synapse/neural_core/registry.py` | Возобновление **с последнего кандидата** по весам; нет optimizer/scheduler-state, mid-epoch restart, elastic/distributed restart |
| dataset / checkpoint versioning | impl | `data.py::build_corpus`/`split_corpus`, `train_keys_sha256`, `validation_keys_sha256`, `corpus` в манифесте; `registry.py::CoreRegistry`, `versions.json`, `manifest.json`; `compression.py` (`FORMAT_INT8`, `quantize_state_dict`, `dequantize_state_dict`) | Версионирование **ключей** корпуса и иммутабельных чекпоинтов с SHA-256, не content-addressed snapshot store и не версионирование сырых данных; `weights_only=True` на загрузке |
| speed / memory / compute profiling | impl как proxy / diagnostics | `step_history` (per-step losses), `checkpoint_bytes`/`checkpoint_fp32_tensor_bytes`/`checkpoint_compression_ratio`, `hardware_report`, `scaling_law_report`, `synapse/neural_core/evolution.py::evolution_objective` (`J(a,θ)`) | Нет wall-clock throughput, VRAM/RAM profiler'а, FLOPs-счётчика и kernel profiler'а; `J(a,θ)` — bounded диагностика по манифестам, не оптимизатор архитектуры |
| distributed / elastic, fused kernels | blocked | `docs/architecture/universal-compute-platform.md` (шаги 6–8, 12) | Нет NCCL/RCCL/MPI, Flash Attention, Triton/CUDA kernels, kernel selection |
| learned router, activation / rollback lifecycle | blocked | `docs/architecture/neural-core.md`, `synapse/cognition/development.py::assess_evolution` | `SparseMixtureOfExperts` — top-k router с aux loss, **не** learned hybrid router; L4/L5 `research_only`; отдельного activation/rollback endpoint нет |

**Итог:** имплементированные пункты — это малый candidate-training контур и
диагностики; `step_history`, `hardware_report`, `scaling_law_report`,
`evolution_objective` и `weight_update` — **инженерные диагностики, а не полные
алгоритмы обучения** (прямой запрет §7). Заглушки как функциональность не
выдаются: отсутствующие возможности явно помечены blocked.

## 3. §3: протокол экспериментов (sketch, не результаты)

Целевой дизайн: шкала **1M / 10M / 50M → 150–300M** параметров и факториал
`Dense Transformer` / `Transformer+MoE` / `SSM` / `Transformer+SSM` / `hybrid
with learned routing` × `AdamW` vs `MuonClip` × `MTP` vs `no MTP`, при
**equal compute, equal data, equal conditions** (одинаковые токены/FLOPs-бюджет,
шаги, `batch_size`/effective batch, `seed`, токенизация, расписание lr,
`grad_clip`, hardware, число повторов). Data seed / RNG seed / train seed
разделяются (см. `synapse/development/powered_runner.py` и
`docs/models/powered-factorial-protocol.md`); sealed holdout не используется для
tuning'а; freeze экзамена/сплита до прогона.

Метрики: `validation loss`, `perplexity`, `throughput`, `latency`, `memory`,
`stability`, `task quality`, `retention`. Статистика — pre-registered
**α / min-effect / n**, paired `mcnemar_exact`, `wilson`, paired bootstrap,
`apply_holm_to_multiseed` / `apply_global_holm`, `retention_power_report`,
`sigma_diff_from_rows` из `synapse.learning.p117_stats` и
`synapse.learning.retention_stats` (no scipy, no pooled claim, multiplicity
obligatory). Число seeds/arm фиксируется до запуска, power считается до
интерпретации, отрицательные/незначимые результаты публикуются.

**Что считалось бы evidence:** предрегистрированное парное сравнение arm'ов на
sealed holdout/независимом экзамене с CI, скорректированными p-value,
достигнутым min-effect и воспроизводимостью по seeds/манифестам/SHA-256.
**Что остаётся engineering diagnostics:** `step_history`, `hardware_report`,
`scaling_law_report`, `J(a,θ)`, `validation_loss_improved`, `weight_update`,
int8 `checkpoint_compression_ratio`, зелёный `pytest` и tiny-run CLI.

**Явно:** для собственного ядра такой факториал **не запускался**; сравнения
архитектур/оптимизаторов/MTP при equal compute/data, 150–300M прогонов,
графиков потерь и hardware-бенчмарков больших моделей нет. **Retention и task
quality для собственного ядра не заявлены**; известные отрицательные и
незначимые retention-результаты по LoRA-траекториям — в `docs/handoff.md` и
`docs/models/*`. Powered GPU-run заблокирован owner approval + GPU budget +
4-arm runner + frozen exam.

## 4. Совместимость и ограничения (constraints)

- `AGENTS.md`: **no new deps** (optional `torch` из `training` extra, импорт
  ленивый), малые срезы, не ослаблять/не удалять тесты, без `git push` без
  авторизации. `tasks.md` §58: сначала центральное доказательство, не
  расширять архитектуру до доказательства обучения; infra-предпосылка
  допускается только если нужна для центрального эксперимента.
- `InvocationService` — **единый gate**: `neural_core/train`,
  `neural_core/self_improve`, `neural_core/replicate`,
  `neural_core/self_develop` (`model:train`, risk 4, `requires_approval=True`,
  `idempotency_required=True`, `invocation_receipt`). `owner_approved=False`
  → fail-closed `CoreGrowthBlocked("owner_approval_required")`.
- Только **immutable candidate-only**: `.synapse/neural_core/versions/<version_id>/`,
  `status="candidate"`, `activated_pointer: null`, `activated=false`,
  `promoted=false`, `changes_base_weights=false`, atomic `versions.json`.
  **Нет активации/промоушена/serving'а** и отдельного activation/rollback
  lifecycle; откат — выбор предыдущего кандидата оператором.
- Базовые веса не редактируются: `Qwen/Qwen3-1.7B`, revision `70d244cc…`,
  SHA256 `693978c7…0169b`, `tie_word_embeddings`, активные adapters,
  `init_adapter_path`-родитель. Родительский чекпоинт кандидата побайтово
  неизменен (`parent_checkpoint_unchanged`, `base_checkpoint_sha256`).
- Формат чекпоинта **сохранён**: `checkpoint_format` `FORMAT_INT8` /
  `int8_quantized_v1` (или `FORMAT_FLOAT32` при `checkpoint_quantization="none"`),
  `quantize_state_dict`/`dequantize_state_dict`, `torch.load(...,
  weights_only=True)`, `checkpoint_sha256`. **107 073 параметра** в
  `CoreConfig()` по умолчанию; все новые возможности — **additive flags**
  (`CoreConfig`: `rope`, `kv_heads`, `kv_latent_dim`, `mtp_steps`,
  `qk_clip_tau`, `moe_shared_expert`, `moe_z_loss_weight`; additive поля
  манифеста `optimizer`, `objectives`, `diagnostics`, `hardware`,
  `scaling_law_report`, `preference_metrics`, `sae_metrics`), legacy
  `state_dict` и manifest keys не ломаются.
- Rust/HAL/бэкенды, PyO3/Maturin, CUDA/ROCm/Metal/Vulkan, distributed
  execution, GPU-cluster validation — **roadmap**, см.
  `docs/architecture/universal-compute-platform.md` (§10, шаги 4–8, 12),
  а не поставленный код; прототип не переписывается без явной авторизации.

## 5. Честные ограничения

- Диагностика ≠ training algorithm: `hardware_report()` не выбирает бэкенд и не
  меняет precision; `scaling_law_report` — эмпирический fit на собственных
  точках, не план обучения и не доказательство emergence; `J(a,θ)` — bounded
  score, не оптимизатор архитектуры; `group_relative_advantages` и
  `preference_accuracy` — диагностики, не GRPO/RLHF-loop.
- **scaling laws эмпиричны, единой формулы/теоремы интеллекта нет**;
  `h_{t+1}` и `J(a,θ)` — research-only формулировки. Пройденные тесты
  (2954 passed, один известный транзиентный timeout) подтверждают контракты, **не интеллект** и не AGI (§7);
  `EXPERIMENTAL`, не COMPLETE, не industrial readiness.
- 107k-прототип, byte-level словарь 259, CPU/tiny runs (1–3 шага в temp
  workspace); нет GPU-факториала, 1M/10M/50M→150–300M прогонов, loss graphs,
  throughput/latency/VRAM benchmarks больших моделей, сравнения качества с
  базовой LLM; owner approval и GPU budget — явные блокировщики.
- `scripts/neural_core_baseline.py` (реализован, проверен) даёт **только
  tiny-run evidence** на малых конфигурациях; это не
  evidence масштабирования, retention или качества. Проверять наличие и флаги
  CLI по файлу, не по этой заметке.
- Value/world heads — минимальные прототипы; learned router/planner, GNN,
  Vision, мультимодальность, L4/L5, автономное self-modification доверенного
  ядра отсутствуют.

## Проверка

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests\unit\test_neural_core_training.py tests\unit\test_neural_core_optim.py tests\unit\test_neural_core_stage3_growth.py tests\unit\test_neural_core_objectives.py tests\unit\test_neural_core_contracts.py tests\api\test_neural_core_api.py
.\.venv\Scripts\python.exe -m pytest -q -m unit
.\.venv\Scripts\python.exe -m pytest -q -m api
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe scripts\neural_core_baseline.py --help
.\.venv\Scripts\python.exe -m black --check <changed files>
.\.venv\Scripts\python.exe -m flake8 --max-line-length=100 --select=F <changed files>
```

`scripts\neural_core_baseline.py` — только если скрипт присутствует; его вывод
— tiny-run diagnostics, не результаты §3-сравнения. Полный прогон и маркеры
фиксируются в `docs/handoff.md`; перед любым утверждением «готово» — evidence
из фактического вывода команд, а не из этой заметки.
