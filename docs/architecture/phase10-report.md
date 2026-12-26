# Phase 10 — фактический отчёт P0–P7 (Scientific Validation & World Benchmark Infrastructure)

**Статус:** EXPERIMENTAL, честный промежуточный отчёт. **Не COMPLETE, не AGI,
не доказательство интеллекта, retention, превосходства hybrid-архитектуры или
промышленной готовности.** Центральная гипотеза `max_{theta,a} Q·R/C` остаётся
**не доказанной**. Заморозка архитектурных флагов/оптимизаторов/новых
зависимостей сохраняется; базовые/Qwen веса и active adapters не менялись;
`InvocationService` gate, immutable candidate-only lifecycle, int8
`int8_quantized_v1` и default core 107 073 параметра сохранены. Коммитов и
`git push` не было; все артефакты прогонов — во временных каталогах вне
репозитория.

## 1. Что реально сделано

### P0 — математическая корректность (выполнено)

Исправлены 7 пунктов аудита `docs/architecture/neural-core-audit.md` (подробно
— §9 аудита), каждый с independent reference и/или gradient проверкой в
`tests/unit/test_neural_core_math_reference.py` (9 passed):

1. QK-Clip: `qk_clip_tau` применяется к causal/key-valid attention logits в
   `CausalSelfAttention.forward` через `qk_clip_scale` (detached scalar;
   диагностики `last_max_logit`, `last_pre_clip_max_logit`, `last_clip_scale`);
   `growth.py` не передаёт его как matrix-update bound в оптимизатор;
   `optimizer.qk_clip_max_logit` и `diagnostics.qk_clip_tau` отражают
   attention-logit target; compatibility API `qk_clip` в оптимизаторе
   сохранён и честно документирован как matrix-update bound, не QK-Clip.
2. Bradley–Terry: stable `softplus(neg - pos).mean()`, finite loss и
   ненулевой градиент в насыщенной области; обновлён старый тест clamp.
3. Value head: gather последней валидной позиции по `attention_mask`
   (right-padding safe), доказана инвариантность к PAD-токенам и градиент.
4. MoE aux/router z-loss: независимые коэффициенты
   `moe_aux_weight * load_balance + moe_z_loss_weight * z_loss`, z-loss
   отдаётся как `moe_z_loss`, aux/z-loss маскируются `attention_mask *
   lm_weight` (rejected не влияют на роутер), поддержан `token_weights` и
   `return_components=True`.
5. HybridMuon momentum: lerp `buf = momentum * buf + (1 - momentum) * grad`
   (старт с нулевого буфера); reference-тест сверяет параметры и буфер.
6. Token/accumulation accounting: token-weighted accumulation (эквивалент
   combined-batch token mean, градиенты проверены), реальные `lm_tokens` /
   `cumulative_lm_tokens` в `step_history` и `training_engine.tokens`,
   фактические cumulative supervised tokens в `scaling_law_report`,
   token-weighted `_evaluate`.
7. Blocked training: `training_engine.stability` сохраняется при блокировке
   (early corpus block, non-finite loss/gradient) с `steps_completed`,
   `loss_finite`, `non_finite_gradient_events`, `blocked`, `blocked_reason`.

### P1 — причина `CE > ln(vocab_size)` и диагностики (выполнено)

**Root cause:** tied `token_embedding` (и `lm_head`) инициализировался
`nn.Embedding` по умолчанию `N(0, 1)`. Начальные logits имели `std ≈ 4.05` и
`max |logit| ≈ 16.97`, поэтому CE при инициализации была `≈ 12.325` вместо
`ln(259) ≈ 5.5568`. Добавлен `SynapseHybridCore._init_parameters()` с
`N(0, 0.02)` для tied embedding, position embedding и MTP heads; имена/формы
параметров, `parameter_count`, 75 `state_dict` keys и strict load не изменены.
После исправления начальная CE `≈ 5.56`.

`scripts/neural_core_diagnostics.py` (CPU, tiny config
`dim=16/layers=2/heads=2/max_seq_len=32/experts=2/expert_hidden=24/top_k=1`,
12 449 параметров, seed 42, lr 0.005, torch 2.8.0+cu126, Python 3.12.10)
дал фактические результаты (JSON/SVG во временном каталоге вне репозитория):

| Диагностика | Фактический результат |
|---|---|
| Random Uniform Baseline | `5.556828` (analytic = measured = `ln(259)`) |
| Unigram Baseline (Laplace byte unigram) | `3.756061` (train/eval 132 байта) |
| Reference Implementation Parity | model `lm_loss = 5.53113794`, manual reference `5.53113794`, `max_abs_diff = 0.0` |
| Gradient Check (single element `final_norm.weight[6]`, eps 1e-3) | analytic `-0.00773039`, numerical `-0.00762939`, abs err `0.00010099`, rel err `0.013064`, ok |
| Single Batch Overfit (40 шагов, 62 supervised tokens) | `5.531138 → 2.66715` (reduction `2.863988`), all finite |
| Tiny Dataset Overfit (40 шагов, 3 последовательности, 32 supervised tokens) | `5.567328 → 2.325984` (reduction `3.241344`), all finite |

Это диагностики переобучения фиксированной выборки и корректности формул, а не
обобщение/retention/интеллект. `tests/unit/test_neural_core_diagnostics.py`
(7 passed) проверяет overfit ниже uniform, uniform/unigram, gradient check,
reference parity, воспроизводимость кривых и CLI (запись только вне
репозитория).

**Повторный baseline CLI** (команда:
`scripts/neural_core_baseline.py --steps 6 --batch-size 2 --seed 42 --learning-rate 3e-4 --optimizer adamw --verified-examples 12 --rejected-examples 3`,
вывод в `C:\Users\TimeBronx\AppData\Local\Temp\opencode\p1baseline`):

| Поле | Фактическое значение |
|---|---|
| `version_id` / `parameter_count` / `steps` | `core_20261225T124932_ac69aa` / `12961` / `6` |
| `validation_before.loss` / `validation_after.loss` | `5.749794` / `5.627707` (`validation_loss_improved = True`) |
| `quality.mean_cross_entropy` | `5.528776` |
| `quality.perplexity` | `251.835429` |
| `quality.next_byte_accuracy` | `0.0` (189 valid LM positions, 5 validation examples) |
| `training.wall_clock_seconds` / `steps_per_second` | `5.518812` / `1.087191` |
| `checkpoint_sha256` | `ce64314af424c34b6c9e28f389086dae60b6c83f15cfb541b32e01b417976c04` |
| `checkpoint_bytes` / compression ratio | `39797` / `1.72` |
| `versions` | torch `2.8.0+cu126`, Python `3.12.10`, protocol `1.0` |

До исправления тот же CLI давал CE `12.152993`, perplexity `189660.807321`,
accuracy `0.0` (историческое отрицательное свидетельство в аудите §5.2).
После исправления CE ниже uniform, но `next_byte_accuracy` остаётся `0.0`:
это по-прежнему крошечный синтетический прогон, а не качество ассистента;
`validation_loss_improved` — описательный флаг базового objective, не
acceptance-решение. График `loss_curve.svg` построен и лежит только во
временном каталоге (не коммитится).

### P2 — Evaluation Engine (выполнено в объёме модуль + docs)

`synapse/evaluation/engine.py` (stdlib-only, без новых зависимостей):
versioned registry `registry_version = "1.0"` (30 бенчмарков: 13 neural +
17 world, SHA-256 реестра `0d3f841e9e6856dd536ccceee3010924f7d4938bb3ee701bf16d918e8595d083`),
три независимых режима `synapse_core_only` / `synapse_core_plus_tools` /
`synapse_full_system`, запрет слияния режимов в единую метрику интеллекта
(`EvaluationEngineError`), запрет записи результатов для неинтегрированных
`N/A` записей, JSON-safe provenance/metrics. Все 30 записей по умолчанию
`status = "N/A"`, `integration_status = "not_integrated"`,
`official_verification = "not_performed"`, `official_version = None`,
`license = None`, `dataset_availability = "unverified"`. Тесты
`tests/unit/test_evaluation_engine.py`: 6 passed.

Документы: `docs/architecture/evaluation-engine.md`,
`docs/architecture/evaluation-harness-registry.md`,
`docs/architecture/neural-learning-benchmarks.md` (P3),
`docs/architecture/world-benchmark-suite.md` (P4).

### P3/P4 — `N/A` (честно)

Официальные версии/лицензии/методологии/доступность датасетов **не
проверялись**; harness'ы не интегрированы, заглушек нет, внешние модели не
имитируют собственное ядро. Все 30 позиций — `N/A`; это не результат и не
провал. Интеграция заблокирована проверкой и бюджетом/лицензиями.

### P5/P6 — `[B]` (не запускались)

- `docs/models/phase10-scaling-preregistration.md`: конфигурации
  107K/1M/10M/50M/150M/300M, equal-compute дизайн
  Dense/SSM/MoE/hybrid, pre-registered гипотезы/α/min-effect/n/статистика
  (`p117_stats`/`retention_stats`, Holm, McNemar, bootstrap, power), бюджет и
  independent controls. **Ни один дорогой прогон не запускался; бюджет не
  авторизован.**
- `docs/architecture/evolution-benchmark.md`: 10 треков только на immutable
  candidates в isolated env с независимыми критериями и подтверждением
  владельца. Все треки `N/A`, activation/rollback lifecycle отсутствует.

### P7 — этот отчёт

Фактические результаты P0/P1/P2 и честные ограничения приведены выше и в
таблицах ниже. Больших training curves, hardware-бенчмарков больших моделей,
независимых экзаменов и retention-отчёта собственного ядра **нет** — они не
выдумываются.

## 2. Проверка (фактический вывод команд)

- Targeted neural-core + math/diagnostics/evaluation: **122 passed in 60.66s**
  (`tests/unit/test_neural_core_contracts.py`,
  `test_neural_core_training.py`, `test_neural_core_optim.py`,
  `test_neural_core_objectives.py`, `test_neural_core_stage3_architecture.py`,
  `test_neural_core_stage3_growth.py`, `test_neural_core_training_engine.py`,
  `test_neural_core_math_reference.py`, `test_neural_core_diagnostics.py`,
  `test_evaluation_engine.py`, `test_neural_core_evolution.py`,
  `test_neural_core_agents.py`, `test_neural_core_self_development.py`,
  `test_neural_core_self_improvement.py`).
- `-m api`: **67 passed, 2959 deselected in 172.85s** (3026 collected).
- `-m unit`: **924 passed, 1 skipped, 2101 deselected, 2 warnings in 168.97s**
  (3026 collected; skip — существующий `test_project_analysis.py` skip, не
  ослабление тестов).
- `black --check` и `flake8 --max-line-length=100 --select=F` на изменённых
  файлах: **11 files unchanged**, flake8 без ошибок (exit 0).
- Новых зависимостей нет; использованы stdlib + существующий torch 2.8.0.

## 3. Доказано / не доказано

| Утверждение | Статус |
|---|---|
| P0-формулы (QK clip, Bradley–Terry, value gather, MoE веса/маска, Muon lerp, token accumulation, blocked stability) соответствуют independent reference/finite-difference проверкам | **доказано в рамках тестов** (код + 9 math reference tests + существующие 72) |
| Root cause `CE > ln(vocab_size)` — init `N(0,1)` tied embeddings | **подтверждено** фактическими числами до/после |
| Обучение на tiny/synthetic способно переобучить фиксированный batch/набор и снизить CE ниже uniform | **показано** (диагностики 40 шагов, baseline 6 шагов) |
| Модель обобщает, сохраняет знания (retention), рассуждает или достигает accuracy > 0 на next-byte | **не доказано** (accuracy `0.0`; только крошечные синтетические прогоны) |
| Центральная гипотеза `max Q·R/C` | **не доказана** |
| Преимущество hybrid/SSM/MoE или масштабирование 1M–300M | **не проверялось** (P5 `[B]`) |
| Официальные P3/P4 бенчмарки, независимые экзамены, world capabilities | **N/A** (не интегрированы, версии/лицензии не проверены) |
| AGI, self-development, industrial readiness | **нет оснований; заявления запрещены** |

## 4. Ограничения

- Все прогоны — CPU/FP32, крошечные синтетические последовательности и
  игрушечные конфигурации; нет pretraining/SFT в масштабе, mixed precision,
  offloading, distributed, GPU-бюджета.
- Нет sealed holdout behavioral exam, retention-теста собственного ядра,
  pre-registered `α/min-effect/n` для сравнений, multiplicity/power на реальных
  данных; P5/P6 не запускались.
- `validation_loss_improved` и `weight_update` — диагностики, не качество и не
  acceptance.
- Память измеряется только как прокси размера чекпоинта/параметров, не реальный
  пик VRAM/RSS; throughput — wall-clock вокруг `train_core` на CPU.
- Официальные версии/лицензии/методологии/датасеты не проверялись; все записи
  реестров `N/A`.
- Артефакты прогонов (JSON/SVG/чекпоинты) находятся во временных каталогах вне
  репозитория и не коммитятся; в репозиторий добавлены только код, тесты и
  документация.
