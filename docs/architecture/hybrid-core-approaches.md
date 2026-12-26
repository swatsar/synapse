# Гибридные подходы к ядру: математический обзор и stage-3 slice

**Статус:** IMPLEMENTED / EXPERIMENTAL (stage-3 slice). Модули
`synapse/neural_core/optim.py`, `objectives.py`, `hardware.py`, additive флаги
`config.py`/`model.py` и подключение через `CoreTrainConfig.optimizer` в
`growth.py` реализованы; фокусные тесты и полный прогон фиксируются в
`docs/handoff.md` / `docs/production-readiness.md`. Stage-1/2 описаны в
`docs/architecture/neural-core.md`, `docs/architecture/core-self-development.md`.
Никаких новых зависимостей (только уже объявленный optional `torch` для
обучения и pure stdlib для диагностик), CPU-testable tiny configs,
candidate-only, без activation/promotion и без правок базовых/Qwen весов.

Обзор открытых математических/архитектурных подходов OpenAI, Anthropic,
Alibaba Qwen, DeepSeek, Moonshot Kimi и общего фундамента используется как
**источник идей и честных границ**, а не как спецификация закрытых моделей:
точные детали закрытых моделей не публичны, единой формулы/теоремы
интеллекта не существует, scaling laws эмпиричны.

## 1. Карта подходов

| Подход / компания | Что реализовано в stage-3 (EXPERIMENTAL) | Research-only / не реализуется |
|---|---|---|
| **OpenAI**: Transformer, scaled dot-product attention `softmax(QK^T/sqrt(d_k))V`, `L(C)=aC^b+c`, RLHF/PPO objective `J=E[R]-βKL`, PPO clip | attention-блок уже есть; pure-stdlib fit эмпирической кривой `L(C)=aC^b+c` как **диагностика** в `objectives.py`; `Bradley-Terry preference loss` как supervised-loss на размеченных парах | Полный PPO/RLHF RL loop, PPO clip как surrogate objective с rollout'ами, online policy optimization, вывод `L(C)` как закона для Synapse |
| **Anthropic**: Constitutional AI/RLAIF, Bradley-Terry preference model, SAE with L1 | `Bradley-Terry preference loss`, `SAE interpretability loss` (L1-штраф), `principle data gate` — детерминированная проверка принципов/прав на данных | RLAIF-генерация предпочтений моделью, автономная constitutional self-critique, обученный SAE как компонент serving'а |
| **Alibaba Qwen**: MoE top-k, GQA, RoPE | `SparseMixtureOfExperts` с top-k и load-balancing aux loss уже есть; реализованные additive флаги: `rope`, `kv_heads` (GQA), `kv_latent_dim`, `moe_shared_expert`, `moe_z_loss_weight` | Масштаб Qwen, true logit distillation from Qwen, правки/base/Qwen weights, копирование закрытых конфигураций |
| **DeepSeek**: MLA, MoE, GRPO `A_i=(r_i-mean)/(std+eps)`, MTP, distillation | `GRPO-style group-relative advantage diagnostic` (только числовая диагностика по группам, без обновления политики), `MTP loss`, реализованные `kv_latent_dim`/`mtp_steps` флаги | Полный GRPO RL loop, PPO/GRPO policy gradient update, distillation из внешнего учителя в логиты, MLA в промышленном масштабе |
| **Moonshot Kimi**: Muon/MuonClip Newton-Schulz `X_{k+1}=1/2 X(3I-X^TX)`, QK-Clip, 1T/32B MoE, 15.5T tokens | `optim.py`: MuonClip-style Newton-Schulz orthogonalization для 2D-матриц + `AdamW` fallback для остальных параметров; `QK-Clip` helper; выбор через `CoreTrainConfig.optimizer` | `1T/32B MoE`, `15.5T tokens`, trillion-scale MoE, воспроизведение MuonClip-масштаба, любые заявления о превосходстве оптимизатора |
| **Общий фундамент**: chain rule `P(x)=prod P(x_t|x_<t)`, CE/KL/Gibbs, SGD/AdamW, `L(N,D)=E+A/N^α+B/D^β`, universal approximation, Bayes, backprop chain rule, LLN, SVD, policy gradient theorem, Bellman, Shannon | Byte-level causal LM cross-entropy, `AdamW`, gradient clipping, `weight_update`, детерминированный hash split, диагностический fit `L(N,D)=E+A/N^α+B/D^β` на собственных точках | Теоретические гарантии качества/retention/global minimum, measure of general intelligence, автономный RL/ continual learning, AGI guarantee |

## 2. Математические основания

**Тождества, определения и теоремы** (математический статус не зависит от
Synapse):

- Chain rule вероятности `P(x)=prod P(x_t|x_<t)` — основа
  авторегрессионной LM цели; causal cross-entropy по следующему байту — её
  прямая реализация.
- `softmax(QK^T/sqrt(d_k))V` — определение scaled dot-product attention
  (архитектурная формула, не теорема об интеллекте).
- Cross-entropy / KL / Gibbs, Bayes, backprop chain rule, LLN, SVD,
  policy gradient theorem, Bellman, Shannon, universal approximation —
  классические результаты; они обосновывают отдельные операции, но **не**
  дают формулы интеллекта и не гарантируют обобщение конкретной сети.
- `Bradley-Terry preference model` — статистическая модель парных
  предпочтений (предположение о виде вероятности), а не теорема;
  `SAE with L1` — целевая функция с разреживающим штрафом.

**Эмпирические закономерности** (подгонка по наблюдениям, без доказательства):

- `L(C)=aC^b+c`, `L(N,D)=E+A/N^α+B/D^β` — scaling laws, аппроксимации
  кривых потерь; в stage-3 это **только диагностический fit** на собственных
  точках, не план обучения и не доказательство emergence.
- `15.5T tokens`, `1T/32B MoE` — опубликованные масштабы чужого обучения,
  не достижимые и не заявленные для 107k-прототипа.
- Эмпиричны также сами решения `AdamW`/`Muon`, `MoE top-k`, `RoPE`, `GQA`,
  `MLA`, `MTP`, `QK-Clip`: работоспособность показывается экспериментом.

**Инженерные эвристики / цели оптимизации** (не тождества и не теоремы):

- `AdamW`, SGD, MuonClip-style Newton-Schulz `X_{k+1}=1/2 X(3I-X^TX)`
  (итеративная ортогонализация), `QK-Clip` (ограничение attention logits).
- `MoE top-k` routing + load-balancing auxiliary loss; `GQA`/`MLA`/`RoPE`
  как компромиссы памяти/качества.
- RLHF/PPO objective `J=E[R]-βKL`, PPO clip, `GRPO A_i=(r_i-mean)/(std+eps)`
  — surrogate objectives и estimator'ы; policy gradient theorem обосновывает
  градиент, но не сходимость полного RL loop.
- `MTP loss`, distillation, SAE L1, `principle data gate` — вспомогательные
  цели/фильтры данных. В stage-3 это **диагностики и loss-члены**, а не
  автономный RL.

## 3. Честные утверждения

- Единой математической формулы/теоремы интеллекта нет; обзор фиксирует
  набор разрозненных результатов и эмпирических приёмов. Точные детали
  закрытых моделей не публичны.
- Ни одна из приведённых теорем не гарантирует: emergence of reasoning,
  measuring general intelligence, достижение global minimum, unlimited
  self-learning without degradation, AGI guarantee. Математически
  недоказаны и не проверены на Synapse.
- Собственное ядро — крошечный прототип: **107 073 параметра** в
  `DEFAULT_CORE_CONFIG`, byte-level словарь 259, `TINY_CORE_CONFIG` для
  CPU-тестов; в тестах реальное обучение — лишь 1–3 шага во временных
  workspace. Полноценных длинных прогонов, GPU-масштабирования и сравнения
  качества с базовой LLM не было.
- Retention и качество не доказаны (ср. отрицательные/незначимые результаты
  по retention в `docs/handoff.md`). Диагностический fit scaling laws и
  `GRPO-style group-relative advantage diagnostic` не являются evidence
  улучшения; описательные флаги вроде `validation_loss_improved` — не
  промоушен.
- Stage-3 не заявляется как COMPLETE, не является AGI и не вводит автономный
  RL.

## 4. Встраивание в контролируемый lifecycle

Новые модули добавляют **вычисления внутри уже существующего цикла**
`synapse/neural_core/growth.py` → `train_core`, не обходя ни одного gate:

- `InvocationService`: мутации по-прежнему идут только через зарегистрированные
  манифесты `neural_core/train`, `neural_core/self_improve`,
  `neural_core/replicate`, `neural_core/self_develop` с
  `invocation_receipt`; capability `model:train`, risk 4,
  `requires_approval=True`, `idempotency_required=True`. Новых манифестов и
  прямых HTTP-вызовов обучения не планируется.
- **Owner approval** остаётся fail-closed (`CoreGrowthBlocked`); corpus
  (`ExperienceStore`, verified → LM+value, rejected → только value),
  детерминированный hash split и `min_training_examples` /
  `min_validation_examples` не меняются; `principle data gate` — дополнительный
  фильтр, а не источник данных.
- `CoreTrainConfig.optimizer` — лишь выбор оптимизатора (`adamw` /
  MuonClip-style) внутри `train_core`; seed, `grad_clip`, bounded steps,
  проверка нечисловой потери и holdout-оценка сохраняются.
- Результат — тот же **иммутабельный кандидат** в
  `.synapse/neural_core/versions/<version_id>/` с `checkpoint.pt`,
  `manifest.json`, SHA-256, atomic rename и `versions.json`;
  `activated_pointer: null`, `activated=false`, `promoted=false`,
  `changes_base_weights=false`.
- `compute_weight_delta`/`weight_update` (изменённые тензоры, L2/relative/max
  delta, before/after hashes, `in_place=false`) считается как раньше;
  `base_version`, `base_checkpoint_sha256` и `resume_required=True` для
  self-improve не обходятся. `checkpoint_quantization="int8"` (или `"none"`)
  из `compression.py` применяется к чекпоинту без изменения математики
  обучения.
- Доступ к своим весам — read-only `own_weight_snapshot()` /
  `own_weight_summary()`; сырые значения по HTTP не отдаются.
  `neural_core/self_develop` остаётся явным owner-approved циклом
  (introspection → обучение/self-improve → профили агентов → репликация),
  фонового цикла и self-improvement в `AutonomyLoop` нет.
- Не делается: активация/serving, промоушен, in-place правка
  родительских/базовых/активных/Qwen весов, изменение promotion gate,
  переписывание кода ядра, обучение на непроверенных/приватно-запрещённых
  данных, автономная постановка целей.

## Проверка

Фокусные unit-тесты текущего slice (реализованы, CPU/tiny configs):

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests\unit\test_neural_core_optim.py tests\unit\test_neural_core_objectives.py tests\unit\test_neural_core_stage3_architecture.py tests\unit\test_neural_core_stage3_growth.py
.\.venv\Scripts\python.exe -m pytest -q tests\unit\test_neural_core_contracts.py tests\unit\test_neural_core_training.py tests\unit\test_neural_core_self_improvement.py tests\unit\test_neural_core_self_development.py
.\.venv\Scripts\python.exe -m black --check <changed files>
.\.venv\Scripts\python.exe -m flake8 --max-line-length=100 --select=F <changed files>
```

Проверено: 63 новых unit-теста (optim 40, objectives 14, stage-3
architecture 5, stage-3 growth 4), общий целевой набор 93 passed,
`-m unit` **902 passed/1 skipped**, `-m api` **67 passed**, полный прогон
**2954 passed, 49 skipped, 1 failed** (3004 collected; единственный известный
транзиентный таймаут, отдельно 2.02s). Покрыто: Newton-Schulz ортогонализация на tiny 2D-матрице и
`AdamW` fallback; `QK-Clip` helper; `Bradley-Terry preference loss`,
`GRPO-style group-relative advantage diagnostic` (`A_i=(r_i-mean)/(std+eps)`),
`MTP loss`, `SAE interpretability loss`, pure-stdlib scaling-law diagnostic fit,
`principle data gate`; неизменность lifecycle-инвариантов (owner approval,
immutable candidate, `weight_update`, int8 roundtrip, `activated=false`,
родительский чекпоинт неизменен). Тесты не ослабляются и не удаляются ради
зелёного прогона.

## Ограничения

- Stage-3 код реализован как EXPERIMENTAL additive срез; доказательства — только
  фокусные тесты и полные прогоны, зафиксированные в `docs/handoff.md`.
- Только `torch` (уже optional `training` extra) и stdlib; никаких новых
  зависимостей, scipy, внешних сервисов, загрузок моделей и committed
  artifacts/secrets.
- Диагностики не меняют данные `ExperienceStore`, не добавляют RL rollout'ы,
  не обучают внешнего учителя и не дают право на distillation из Qwen.
- Нет доказательств того, что MuonClip-style шаг, preference loss, MTP или
  SAE loss улучшают retention/качество ядра; для любого такого вывода нужны
  pre-registered α/min-effect/n, holdout без tuning'а и multiplicity
  (`synapse.learning.p117_stats`, `retention_stats`), а не 1–3 шага теста.
- Сохраняются все ограничения stage-1/2: 107k-прототип, declarative agent
  profiles (не процессы), exact-copy репликация (не самокопирование
  экземпляров), изоляция по workspace, отсутствие activation/promotion gate
  для собственного ядра, `assess_evolution` L4/L5 research-only.
- Центральная гипотеза (§58, `docs/handoff.md`, `docs/roadmap.md`) остаётся
  недоказанной; расширение центрального доказательства до проверки этих
  подходов не производится.
