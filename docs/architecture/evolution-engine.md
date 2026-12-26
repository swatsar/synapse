# Evolution Engine: read-only diagnostics и цель `J(a,theta)`

**Статус:** EXPERIMENTAL, **read-only diagnostics**. Малый stdlib-only срез
`J(a,theta)` как описательной оценки, а не автономный Evolution Engine из §8
предложения владельца. **Код:** `synapse/neural_core/evolution.py`
(`EvolutionWeights`, `evolution_objective(manifest)`,
`compare_candidates(registry)`, `architecture_search_report(registry)`);
read-only маршрут `GET /api/v1/neural-core/evolution/report` в
`synapse/api/routes/neural_core.py`. **Связанные документы:**
`docs/architecture/neural-core.md`,
`docs/architecture/core-self-development.md`,
`docs/architecture/hybrid-core-approaches.md`,
`docs/architecture/universal-compute-platform.md`,
`docs/architecture/security-controls.md`, `docs/handoff.md`. Новых зависимостей
нет; только stdlib и уже существующие `manifest.json` кандидатов.

Никаких COMPLETE/AGI-заявлений: срез не генерирует архитектуры, не принимает
решений, не активирует/промотирует версии, не меняет `InvocationService`, не
обучает и не запускает фоновый цикл.

## 1. Формула владельца и честный статус objective

Шаблон multi-objective цели (§8, также
`docs/architecture/universal-compute-platform.md` §4):

```
J(a,theta) = L_task + λ1*C_compute + λ2*C_memory + λ3*L_regression + λ4*C_latency
```

Здесь `a` — архитектура (флаги `CoreConfig`: `rope`, `kv_heads`,
`kv_latent_dim`, `mtp_steps`, `qk_clip_tau`, `moe_shared_expert`,
`moe_z_loss_weight`), `theta` — веса изолированного кандидата, `λ1..λ4` —
bounded веса `EvolutionWeights`. В коде **нет оптимизатора по `a`**:
`evolution_objective(manifest)` считает bounded diagnostic score по полям уже
существующего `manifest.json` (`growth.py`), а `compare_candidates(registry)`
лишь ранжирует кандидатов по этому score. `architecture_search_report(registry)`
сводит флаги/оптимизатор, а не ищет новую архитектуру.

| Член | Что берётся в реализации (proxy, stdlib-only) | Честная оговорка |
|---|---|---|
| `L_task` | `validation_after` (holdout loss), bounded | holdout loss прототипа, не качество ассистента и не внешний exam |
| `C_compute` | `parameter_count * steps` (parameter/step compute proxy) | не FLOPs, не wall-clock, не equal-compute budget |
| `C_memory` | `checkpoint_bytes` (int8 `checkpoint_format`, `checkpoint_fp32_tensor_bytes`, `checkpoint_compression_ratio`) | байты хранения чекпоинта, не RAM/VRAM/KV-cache в serving'е |
| `L_regression` | эвристика по `validation_before`/`validation_after` и `validation_loss_improved` (validation-improvement regression heuristic) | **не** доказательство отсутствия behavioral regression: нет frozen exam, behavioral suite, pre-registered α/min-effect/n и multiplicity |
| `C_latency` | step-count latency proxy из `steps` | **не измеренная** задержка: нет таймингов, перцентилей, профилировщика, serving-пути |

Единицы **разнородны** (loss, байты, число шагов, безразмерные λ); score —
условная взвешенная сумма для описательного ранжирования, а не физическая
стоимость и не доказательство оптимальности. `λ1..λ4` не подбираются на
holdout, не обновляются RL/GRPO и не являются measure of general intelligence.
Scaling laws (`L(C)=aC^b+c`, `L(N,D)=E+A/N^α+B/D^β` в `objectives.py`)
эмпиричны и используются только как диагностический fit на собственных точках;
единой формулы/теоремы интеллекта нет. Ранжирование по `J` не даёт
global minimum, не гарантирует улучшение качества/retention и не является
accept/reject решением.

## 2. Контролируемый experiment loop: сегодня vs research-only

Цикл владельца: analyse current quality → find weak components → generate
architecture candidates → train isolated → compare quality/speed/cost →
regression/safety check → accept/reject → create new version.

**Реализовано сегодня (контролируемые кирпичи, без автоматизации цикла):**

- Иммутабельные owner-approved кандидаты `CoreRegistry` (`registry.py`):
  `.synapse/neural_core/versions/<version_id>/` с `checkpoint.pt`,
  `manifest.json`, SHA-256, atomic `versions.json`, `activated_pointer: null`.
- `train_core`/`self_improve_core`/`self_develop_core`, `weight_update`,
  `base_version`, `base_checkpoint_sha256`, `parent_checkpoint_unchanged`,
  int8 `checkpoint_quantization` (`compression.py`), fail-closed
  `CoreGrowthBlocked` без owner approval.
- Holdout loss `validation_before`/`validation_after` и детерминированный hash
  split по `example_key`; корпус только из канонического `ExperienceStore`
  (verified → LM+value, rejected → только value).
- Единый `InvocationService` gate: `ActionManifest`, capabilities,
  `requires_approval=True`, `idempotency_required=True`, `invocation_receipt`,
  audit. Read-only `hardware_report()` в `/api/v1/neural-core/status`.
- `assess_evolution` L1–L5 policy (`synapse/cognition/development.py`): L4/L5
  — `research_only`/`blocked`.
- Stage-3 EXPERIMENTAL срез: флаги `CoreConfig`, `HybridMuonOptimizer`
  (MuonClip-style Newton–Schulz), Bradley–Terry/MTP/SAE/GRPO-style/scaling
  diagnostics, additive поля манифеста `objectives`, `diagnostics`,
  `optimizer`, `hardware`.
- Новый read-only срез: `evolution_objective`, `compare_candidates`,
  `architecture_search_report` и отчёт `/evolution/report` (только чтение и
  ранжирование уже существующих кандидатов).

**Research-only / не реализуется этим срезом:** learned router и генерация/поиск
архитектур `a`, автоматический accept/reject, отдельный
activation/promotion/rollback lifecycle, RL/GRPO policy updates (включая
обновление `λ`), GPU-cluster validation, согласованная independent verification
изменений trusted core, а также обязательное для владельца сравнение
экспериментальных архитектур с Transformer/MoE при **equal compute budget**
(такое сравнение не проводилось).

## 3. Отделение experimental контура от trusted core

- **Trusted core** — `InvocationService` с `ActionManifest`, capabilities,
  approval, idempotency, `invocation_receipt` и audit; он не переписывается и
  не обходится встроенными инструментами новых runtime'ов.
- **Experimental контур** — флаги `CoreConfig`, выбор `optimizer`, диагностики
  `objectives.py`/`evolution.py` и иммутабельные кандидаты в `.synapse/`.
- Саморазвитие **нейронных компонентов** (дообучение весов кандидата через
  `weight_update`) отделено от **изменений trusted core**; последние требуют
  независимой проверки, версионирования и отката и этим срезом не производятся.
- Все мутации — явные, owner-approved/gated (`neural_core/train`,
  `neural_core/self_improve`, `neural_core/replicate`,
  `neural_core/self_develop`), без self-approval, без изменения критериев
  проверки ради продвижения своих предложений, без hidden background loop
  (в `AutonomyLoop` самообучения ядра нет), без правки базовых/`Qwen3-1.7B`
  весов и активных adapters.
- Версионирование/rollback: старые версии остаются иммутабельными для
  сравнения; откат — выбор предыдущего кандидата оператором, **не**
  автоматическая процедура (отдельного activation/rollback endpoint нет,
  `activated=false`, `promoted=false`).

## 4. Read-only API/report contract

`GET /api/v1/neural-core/evolution/report?limit=` (`limit` 1..200, default 50):

| Поле | Источник |
|---|---|
| `comparison` | `compare_candidates(registry, limit=limit)` — ranked diagnostics по `evolution_objective` |
| `architecture_search` | `architecture_search_report(registry)` — сводка флагов/оптимизатора |
| `activated`, `promoted` | всегда `false` |
| `note` | "read-only diagnostic ranking; no acceptance, activation, promotion or architecture change" |
| `protocol_version` | `"1.0"` |

Маршрут **read-only**: не создаёт БД/версии/файлы при пустом реестре, не пишет
`manifest.json`/`versions.json`, не меняет `CoreRegistry`, не издаёт
`invocation_receipt` (это не gated mutation), не выполняет acceptance,
activation, promotion, architecture mutation и не запускает обучение. Пустой
реестр даёт пустой рейтинг, а не ошибку/генерацию кандидата.

## Проверка

Документ — только документация: тесты здесь не запускались, evidence не
заявляется. Для реализации среза — обычные проверки из `AGENTS.md`:

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests\unit\test_neural_core_evolution.py
.\.venv\Scripts\python.exe -m pytest -q -m unit
.\.venv\Scripts\python.exe -m pytest -q -m api
.\.venv\Scripts\python.exe -m black --check <changed files>
.\.venv\Scripts\python.exe -m flake8 --max-line-length=100 --select=F <changed files>
```

До среза полный прогон: **2933 passed, 49 skipped, 0 failed**; тесты не
ослабляются и не удаляются ради зелёного результата.

## Ограничения

- Собственное ядро — **107 073 параметра** (по умолчанию), byte-level
  прототип; реальное обучение в тестах — 1–3 шага на tiny configs, без
  GPU-масштабирования и длинных прогонов.
- Reasoning и retention не доказаны; отрицательные/незначимые результаты по
  retention зафиксированы в `docs/handoff.md` и `docs/models/*`. Любой вывод об
  улучшении требует pre-registered α/min-effect/n, holdout без tuning'а и
  multiplicity (`synapse.learning.p117_stats`, `retention_stats`), а не
  диагностического ранжирования.
- **Equal-compute comparison с Transformer/MoE не проводился**: proxy
  `parameter_count * steps` не заменяет честный бюджет вычислений и
  воспроизводимые бенчмарки; `C_latency` не измерен.
- Нет новых зависимостей, scipy, Rust/HAL/бэкендов, PyO3, CUDA-кернелов,
  распределённого обучения, RL/GRPO policy updates, learned router,
  архитектурной мутации и автоматического accept/reject.
- Нет гарантии global minimum, единой теоремы интеллекта, AGI guarantee и
  unlimited self-learning without degradation; центральная гипотеза (§58)
  остаётся недоказанной и не подменяется этим срезом.
- **EXPERIMENTAL, не COMPLETE**: любые изменения trusted core, активация,
  промоушен и rollback lifecycle остаются за границей среза и требуют явной
  авторизации владельца, независимой проверки и отдельного плана срезов.
