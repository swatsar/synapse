# Phase 10 — Scientific Validation & World Benchmark Infrastructure (roadmap)

**Статус:** IN PROGRESS / частично выполнен (P0, P1, P2-модуль, P2–P4 реестры,
P5/P6 спецификации, P7 отчёт). EXPERIMENTAL. Владелец принял текущий фундаментальный stage только как
**промежуточный инженерный результат**: центральная гипотеза
`max_{theta,a} Q*R/C` **не доказана**, приоритеты — математическая корректность,
реальное обучение собственного ядра, независимая оценка способностей. Заморозка
архитектурных возможностей из `docs/architecture/risk-register.md` **сохраняется**.

Опорные документы: `docs/architecture/neural-core-audit.md` (26 формул +
открытые проблемы), `docs/architecture/central-hypothesis.md`,
`docs/architecture/risk-register.md`, `docs/architecture/training-engine.md`,
`docs/architecture/evolution-engine.md`,
`docs/models/powered-factorial-protocol.md`, `docs/handoff.md`, `AGENTS.md`,
`tasks.md` (§58). Фазовая нумерация — `docs/roadmap.md` (Phase 9 in progress).

**База (документированная, не evidence этого документа):** полный прогон
`2954 passed / 49 skipped / 1 known transient timeout` (3004 collected);
`-m unit` `902 passed / 1 skipped`, `-m api` `67 passed`;
`scripts/neural_core_baseline.py` дал честный отрицательный результат
`mean_cross_entropy = 12.152993` > `ln(259) ≈ 5.557`,
`next_byte_accuracy = 0.0`, perplexity ≈ `1.9e5`. Зелёный `pytest` подтверждает
контракты, **не интеллект**; падение `step_history` при
`validation_loss_improved=True` не равно качеству весов.

**Легенда статусов:** `[S]` — малый срез, выполнимый сейчас без новых
зависимостей и без owner/GPU-бюджета; `[D]` — только реестр/документация с
честным `N/A`; `[B]` — заблокировано (owner approval / GPU budget / license /
toolchain); `N/A` — официальная версия/лицензия/методология/доступность данных
не подтверждены, интеграции нет и заглушки нет.

---

## 1. Таблица статусов P0–P7

| Раздел | Доступно сейчас (без новых deps / owner budget) | Owner / budget / license / toolchain-gated | Статус |
|---|---|---|---|
| **P0** Математическая корректность | Исправить все проблемы `neural-core-audit.md` в `synapse/neural_core/{model,optim,objectives,growth,config}.py`; независимые reference tests + gradient tests; существующие тесты не ослаблять | Любое изменение default `CoreConfig`, новых флагов/оптимизаторов/зависимостей; GPU-прогоны | `[S]` выполнено: 7 исправлений + `tests/unit/test_neural_core_math_reference.py` (9 passed) |
| **P1** Диагностика `CE > ln(vocab_size)` | `Single Batch Overfit`, `Tiny Dataset Overfit`, `Random Uniform Baseline`, `Unigram Baseline`, `Gradient Check`, `Reference Implementation Parity` на CPU/tiny-конфигурациях; воспроизводимые loss curves на достаточном числе шагов в существующих лимитах `CoreTrainConfig` | Длинные/дорогие прогоны, новый корпус, mixed precision/offloading/distributed, новые deps | `[S]` выполнено: root cause — init N(0,1) → std 0.02; `scripts/neural_core_diagnostics.py` + `tests/unit/test_neural_core_diagnostics.py` (7 passed) |
| **P2** `Synapse Evaluation Engine` | Versioned registry в `synapse/evaluation/engine.py`, три независимых режима `Core Only` / `Core+Tools` / `Full System`, запрет слияния режимов в одну метрику интеллекта собственного ядра; docs `evaluation-engine.md` | Реальные harness'ы, toolchain, лицензии, запуск оценок, GPU | `[D]` + модуль: `tests/unit/test_evaluation_engine.py` (6 passed); harness'ы не интегрированы |
| **P3** Neural learning benchmarks | Реестр задач и метрик (convergence / perplexity / accuracy / generalization / throughput / memory / compute) в `neural-learning-benchmarks.md` и registry v1.0 (13 записей) | Официальные датасеты/лицензии, загрузка корпусов, обучение больших моделей | `[D]`, все `N/A` до проверки доступности/лицензий/версий |
| **P4** World benchmark suite | Реестр `world-benchmark-suite.md` + `evaluation-harness-registry.md` с правилом проверки официальных version / license / methodology / dataset availability **ДО** интеграции; неподдержанное = `N/A` (17 записей) | Официальные harness'ы, API-ключи, контейнеры, лицензии, toolchain, бюджет | `[D]`, все `N/A`; verification не выполнена; без stubs и без внешних моделей |
| **P5** Research configs 107K/1M/10M/50M/150M/300M | Pre-registration `docs/models/phase10-scaling-preregistration.md`: гипотезы/критерии/объёмы/статистика/бюджет/independent controls; equal-compute дизайн `Dense Transformer` / `SSM` / `MoE` / `hybrid` | Явный owner approval + GPU budget + toolchain; дорогие эксперименты | `[B]` до корректности малых моделей и approval владельца; прогонов нет |
| **P6** `Synapse Evolution Benchmark` | Спецификация `docs/architecture/evolution-benchmark.md`: 10 треков, immutable candidates, isolated env, независимые критерии | Подтверждение владельцем, отдельный activation/rollback lifecycle (не реализован), бюджет | `[B]`; треки `N/A`, запусков нет |
| **P7** Results / отчётность | Фактический отчёт `docs/architecture/phase10-report.md`: P0/P1/P2 результаты, loss-кривые, baseline comparison, gradient/parity reports, честные ограничения, proven/unproven; большие прогоны/экзамены отсутствуют | Любые фактические числа/графики больших прогонов и независимых экзаменов | `[D]` для доступных результатов; `[B]`/`N/A` для P4/P5/P6 и больших моделей |

---

## 2. Упорядоченные малые срезы

Пути и имена тестов ниже — **планируемые** (кроме уже существующих файлов):
на момент записи они не созданы, и это не заявка на реализацию. Каждый срез —
отдельный малый коммит-кандидат с запуском целевых тестов; **без ослабления или
удаления существующих тестов**.

### P0 — сначала математика, потом обучение

1. **QK clipping correspondence.** `synapse/neural_core/config.py::qk_clip_tau`,
   `growth.py::_build_optimizer`, `optim.py::qk_clip_scale` /
   `HybridMuonOptimizer`: либо передать callable-провайдер attention logits, либо
   честно переименовать/задокументировать как bound на ортогонализованные
   матричные обновления; `last_max_logit` остаётcя диагностикой.
   Тест `tests/unit/test_neural_core_optim.py::test_qk_clip_tau_corresponds_to_attention_logits_or_is_documented_bound`.
2. **Bradley-Terry gradient stability.** `objectives.py::bradley_terry_preference_loss`:
   заменить `sigmoid(...).clamp_min(eps)` на численно стабильную форму
   `softplus(neg − pos)`, сохранив closed form и `log(2)` при нулевом margin.
   Тест `tests/unit/test_neural_core_objectives.py::test_bradley_terry_softplus_keeps_gradient_in_saturated_region`.
3. **Value head right-padding.** `model.py::SynapseHybridCore.forward`
   (`normalized[:, -1, :]`) + `growth.py::_collate`: gather последней валидной
   позиции, а не `PAD_ID`-позиции.
   Тест `tests/unit/test_neural_core_training.py::test_value_head_uses_last_valid_position_with_right_padding`.
4. **MoE aux / router z-loss weighting.** `model.py::SparseMixtureOfExperts.forward`,
   `config.py::{moe_aux_weight,moe_z_loss_weight}`: независимый коэффициент
   z-loss (не `moe_aux_weight * moe_z_loss_weight`), `moe_aux_loss` маскируется
   `lm_weight`, чтобы rejected-примеры не влияли на роутер.
   Тест `tests/unit/test_neural_core_stage3_architecture.py::test_moe_aux_and_zloss_weighting_are_independent_and_lm_weight_masked`.
5. **HybridMuon momentum normalization.** `optim.py::HybridMuonOptimizer._step_matrix`:
   `buf = momentum*buf + (1−momentum)*grad` (lerp) вместо `momentum*buf + grad`.
   Тест `tests/unit/test_neural_core_optim.py::test_muon_momentum_lerp_matches_reference`.
6. **Correct token / accumulation accounting.** `growth.py::train_core`,
   `objectives.py::scaling_law_report`, манифест `training_engine`: реальное
   число supervised tokens с множителем `gradient_accumulation_steps`, без
   прокси `step*batch_size*max_seq_len`; fit остаётся диагностикой.
   Тест `tests/unit/test_neural_core_training_engine.py::test_token_accounting_includes_gradient_accumulation`.
7. **Stability report on blocked training.** `growth.py` (`CoreGrowthBlocked`,
   fail-closed), `training_engine.stability`: честный `stability_report` при
   заблокированном прогоне, без утверждения «обучение выполнено».
   Тест `tests/unit/test_neural_core_training_engine.py::test_stability_report_emitted_on_blocked_training`.
8. **Сквозные independent reference tests + gradient tests.**
   `tests/unit/test_neural_core_math_reference.py` (планируемый):
   `test_causal_ce_matches_reference_logsumexp`, `test_gradients_match_finite_differences`,
   `test_mtp_loss_offsets_match_reference`, `test_int8_roundtrip_reference`,
   `test_gradient_accumulation_matches_single_batch_gradient`. Сверка с
   независимой эталонной формулой, а не с текущей реализацией; `gradcheck`/finite
   differences на CPU/FP32, без новых deps.

### P1 — найти корень `CE > ln(vocab_size)`, а не «улучшить метрику»

Порядок: сначала P0, затем диагностики.

1. `scripts/neural_core_diagnostics.py` (планируемый, pure-stdlib + уже
   существующий `torch`, операторский CLI вне репозитория, как
   `scripts/neural_core_baseline.py`) с режимами `single_batch_overfit`,
   `tiny_dataset_overfit`, `random_uniform_baseline`, `unigram_baseline`,
   `gradient_check`, `reference_implementation_parity` — это реализации
   `Single Batch Overfit`, `Tiny Dataset Overfit`, `Random Uniform Baseline`,
   `Unigram Baseline`, `Gradient Check`, `Reference Implementation Parity`.
2. Чек-лист причин с привязкой к коду: init / logit scale (`model.py`,
   `config.py`), tokenizer / targets (`tokenizer.py`), causal mask / label shift
   (`model.py::forward`: `shift_logits`/`shift_labels`), padding / loss masking
   (`growth.py::_collate`, `attention_mask`, `ignore_index=-100`), loss
   normalization (`weight_mask.sum().clamp_min(1.0)`), LR (`CoreTrainConfig`),
   optimizer step (`optim.py`, `growth.py::_build_optimizer`), gradient
   accumulation (`growth.py::train_core`), aux objectives (`objectives.py`,
   `moe_aux`, `mtp`, `preference`, `world`, `value`).
3. Воспроизводимые loss curves на **достаточном** числе шагов (в лимитах
   `CoreTrainConfig.steps<=500`, CPU/tiny, без GPU-бюджета): `baseline.json` +
   `loss_curve.svg` вне репозитория, фиксированный `seed`, `checkpoint_sha256`,
   версии `torch`/`python`. `Random Uniform Baseline` = `ln(259)`,
   `Unigram Baseline` = эмпирическая частота байт; превышение этих уровней
   фиксируется как отрицательный результат, а не скрывается.
4. `tests/unit/test_neural_core_diagnostics.py` (планируемый):
   `test_single_batch_overfit_reaches_ce_below_uniform`,
   `test_uniform_baseline_equals_ln_vocab_size`,
   `test_unigram_baseline_is_finite_and_not_better_than_data`,
   `test_gradient_check_matches_finite_differences`,
   `test_reference_implementation_parity_on_fixed_seed`,
   `test_loss_curve_is_reproducible_across_workspaces`.
   Диагностики ≠ полноценные алгоритмы обучения; исправление причины CE
   проверяется в P0/коде, а не подбором на holdout.

### P2–P4 — реестр/документация с `N/A`

- `docs/architecture/evaluation-harness-registry.md` — может создаваться
  параллельно другим агентом; **этот документ его не редактирует и не
  дублирует**, а ссылается как на реестр официальных harness'ов/версий/лицензий.
- `docs/architecture/evaluation-engine.md` (планируемый, docs-only): versioned
  benchmark registry; три независимых режима `Core Only` / `Core+Tools` /
  `Full System`; отчёт по режимам раздельно; **никогда не объединять** их в одну
  метрику интеллекта собственного ядра; `Core Only` — единственный режим,
  относящийся к `θ` собственного ядра.
- `docs/architecture/neural-learning-benchmarks.md` (планируемый, docs-only, P3):
  `Copy/Reverse/Selective Copy`, `Associative Recall/MQAR`, `Induction`, `Dyck`,
  `Parity/Modular Arithmetic`, `TinyStories`, `BabyLM`, `WikiText`, `BLiMP`;
  метрики convergence / perplexity / accuracy / generalization / throughput /
  memory / compute; для каждой строки `status = N/A` до проверки официальных
  версии/лицензии/методологии/доступности датасета.
- `docs/architecture/world-benchmark-suite.md` (планируемый, docs-only, P4):
  `ARC-AGI`, `SWE-bench`, `Terminal-Bench`, `LiveCodeBench`, `LiveBench`,
  `METR Time Horizons`, `HLE`, `FrontierMath`, `GPQA Diamond`, `MMLU-Pro`,
  `GAIA`, `BFCL`, `LongMemEval`, `MemoryAgentBench`, `WebArena`, `MMMU-Pro`,
  `MLPerf`. Правило: **verify official versions/licenses/methodology/dataset
  availability BEFORE integration**; неподдержанное = `N/A` (не «провалено», не
  «реализовано заглушкой»); запрещены stubs и внешние модели, имитирующие
  собственное ядро; результаты внешней модели не приписываются `Core Only`.

### P5–P6 — `[B]` blocked

- **P5 `[B]`**: research configs `107K/1M/10M/50M/150M/300M`; equal compute /
  equal data / equal seeds сравнение `Dense Transformer`, `SSM`, `MoE`,
  `hybrid`; pre-registered hypotheses, criteria, sample sizes, statistics,
  budget и independent controls (`docs/models/powered-factorial-protocol.md` как
  образец). Никаких дорогих экспериментов до корректности малых моделей (P0/P1)
  и явного owner approval + GPU budget.
- **P6 `[B]`**: `Synapse Evolution Benchmark` — `Architecture Growth`,
  `Component Replacement`, `Knowledge Retention`, `Continual Learning`,
  `Adaptive Routing`, `Cross-Architecture Transfer`, `Learning Efficiency`,
  `Novel Task Adaptation`, `Long-Horizon Stability`, `Hardware Portability` —
  только на immutable candidates в isolated env, с независимыми критериями и
  подтверждением владельца; без активации/промоушена/самостоятельного принятия
  решений.

---

## 3. Pre-registration и статистическая строгость

- До каждого сравнения фиксируются pre-registered `α`, `min-effect`, `n`, число
  seeds/arm, метрики и правила остановки; power считается **до** интерпретации.
- Sealed holdout / frozen exam: `docs/models/powered-factorial-protocol.md`,
  `synapse/learning/p117_exam.py::generate_extended_exam`,
  `scripts/freeze_powered_exam.py`; заморозка сплита/экзамена до прогона;
  **no tuning on holdout**; data seed / RNG seed / train seed разделены
  (`synapse/development/powered_runner.py`, `TokenMatchPolicy`,
  `default_token_counter`, `supervised_tokens`).
- Multiplicity обязательна: `apply_global_holm`, `apply_holm_to_multiseed`,
  `mcnemar_exact` и `wilson_interval` (`wilson`) из
  `synapse.learning.p117_stats`; power и отчёты из
  `synapse.learning.retention_stats`: `mcnemar_exact_power_from_rows`,
  `mcnemar_exact_power`, `retention_power_report`, `sigma_diff_from_rows`,
  `paired_discordance_from_rows`, `sample_size_paired`; paired bootstrap, CI.
  **No scipy**, **no pooled claim**: парные сравнения по ячейкам/режимам, без
  объединения `Core Only` / `Core+Tools` / `Full System` в одну выборку и без
  переноса retention-результатов LoRA-траекторий на собственное ядро.
- Противоречивые, незначимые и отрицательные результаты публикуются как есть;
  `apply_global_holm` применяется ко всему семейству сравнений Phase 10.

---

## 4. Совместимость (неизменяемые ограничения)

- `InvocationService` — **единый gate**: `neural_core/train`,
  `neural_core/self_improve`, `neural_core/replicate`,
  `neural_core/self_develop` (`model:train`, risk 4, `requires_approval=True`,
  `idempotency_required=True`, `invocation_receipt`, audit); `owner_approved=False`
  → fail-closed `CoreGrowthBlocked("owner_approval_required")`. Ни один
  диагностический CLI/харнесс не обходит gate.
- **Immutable candidate-only**: `.synapse/neural_core/versions/<version_id>/`,
  `status="candidate"`, `activated_pointer: null`, `activated=false`,
  `promoted=false`, `changes_base_weights=false`, `parent_checkpoint_unchanged`;
  **нет активации/промоушена/rollback lifecycle** и скрытого фонового
  самообучения.
- Формат чекпоинта **сохранён**: `FORMAT_INT8` / `int8_quantized_v1`,
  `checkpoint_sha256`, `torch.load(..., weights_only=True)`,
  `quantize_state_dict`/`dequantize_state_dict`; default `CoreConfig()` =
  **107073 параметров**, additive flags выключены, прежние ключи манифеста и
  `state_dict` не ломаются.
- Базовые/Qwen-веса **не редактируются**: `Qwen/Qwen3-1.7B`, revision
  `70d244cc…`, SHA256 `693978c7…0169b`, `tie_word_embeddings`, активные
  adapters и `init_adapter_path`-родитель. Реальное обучение =
  `synapse.training.train_lora` (LoRA) для этого base и `train_core` для
  собственного ядра; не подменять одно другим.
- `AGENTS.md`: **no new deps**, малые срезы, не ослаблять/не удалять тесты, без
  `git push` без авторизации, без секретов/артефактов в коммитах, отчёт владельцу
  по-русски, `EXPERIMENTAL` без COMPLETE без доказательств.

---

## 5. Честные ограничения и критерии выхода из заморозки

Ограничения: нет stubs; диагностики (включая `hardware_report()`,
`scaling_law_report`, `evolution_objective`/`J(a,θ)`, `step_history`,
`validation_loss_improved`, `weight_update`) **не выдаются за полные алгоритмы
обучения**; пройденные тесты **не считаются доказательством интеллекта**;
`N/A` в реестре не является ни результатом, ни скрытой реализацией; режимы
оценки не сливаются; внешние модели не имитируют собственное ядро; P7 не
заполняется ожидаемыми числами. Без экспериментальных evidence запрещены
заявления об AGI, доказанном саморазвитии, преимуществе hybrid-архитектуры и
промышленной готовности. Заморозка новых архитектурных флагов, оптимизаторов,
objectives, read-only отчётов, Rust/HAL/бэкендов и автономного lifecycle
сохраняется до выполнения критериев выхода.

Критерии выхода (из `docs/architecture/risk-register.md`, одновременно):
(а) аудит отделяет полные реализации от диагностик и гипотез; (б) есть
воспроизводимый отчёт по **фактическим весам**, а не только зелёные тесты;
(в) протокол проверки `Q, R, C` согласован и не меняется на holdout; (г) владелец
разрешил вычислительный бюджет. Для Phase 10 дополнительно: закрыты все пункты
P0 с independent reference/gradient tests, найдена и исправлена причина
`CE > ln(vocab_size)` в P1 с воспроизводимыми кривыми, реестры P2–P4 проверены
по официальным version/license/methodology/availability. Заморозку снимает
только владелец на основании evidence, **не этот документ**.

---

## Проверка

Команды ниже — для регрессионного контроля; фактические результаты запусков
зафиксированы в `docs/architecture/phase10-report.md` и `docs/handoff.md`
(целевой прогон 122 passed, `-m api` 67 passed, `-m unit` 924 passed / 1
skipped, диагностики 7 passed, math reference 9 passed, evaluation engine 6
passed).

```powershell
.\.venv\Scripts\python.exe -m pytest -q -m unit
.\.venv\Scripts\python.exe -m pytest -q -m api
.\.venv\Scripts\python.exe -m pytest -q tests\unit\test_neural_core_training.py tests\unit\test_neural_core_optim.py tests\unit\test_neural_core_objectives.py tests\unit\test_neural_core_stage3_architecture.py tests\unit\test_neural_core_stage3_growth.py tests\unit\test_neural_core_training_engine.py
.\.venv\Scripts\python.exe -m pytest -q tests\unit\test_neural_core_math_reference.py tests\unit\test_neural_core_diagnostics.py
.\.venv\Scripts\python.exe scripts\neural_core_baseline.py --help
.\.venv\Scripts\python.exe scripts\neural_core_baseline.py --steps 6 --batch-size 2 --seed 42 --learning-rate 3e-4 --optimizer adamw --verified-examples 12 --rejected-examples 3
.\.venv\Scripts\python.exe -m black --check <changed files>
.\.venv\Scripts\python.exe -m flake8 --max-line-length=100 --select=F <changed files>
```

Файлы/тесты из раздела 2 теперь реально созданы (`tests/unit/test_neural_core_math_reference.py`
9 passed, `tests/unit/test_neural_core_diagnostics.py` 7 passed,
`tests/unit/test_evaluation_engine.py` 6 passed,
`synapse/evaluation/engine.py`, `scripts/neural_core_diagnostics.py`,
документы `evaluation-engine.md`, `evaluation-harness-registry.md`,
`neural-learning-benchmarks.md`, `world-benchmark-suite.md`,
`phase10-scaling-preregistration.md`, `evolution-benchmark.md`,
`phase10-report.md`); P0/P1/P2 закрыты в объёме малых срезов, P3–P6 остаются
`N/A`/`[B]`. `scripts/neural_core_baseline.py` даёт **tiny-run diagnostics**, а
не результаты P5-факториала. Перед любым «готово» — фактический вывод команд,
зафиксированный в `docs/handoff.md`, а не план из этого документа.
