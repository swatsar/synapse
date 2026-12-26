# Phase 10 P5 — pre-registration: research configs и equal-compute факториал

**Статус:** `[B]` BLOCKED / pre-registration. **Ни один дорогой эксперимент не
запускался и не авторизован.** Документ фиксирует протокол ДО прогонов, чтобы
исключить подгонку под holdout. Условия старта: (1) закрыты P0 и P1 с
independent reference/gradient tests и воспроизводимыми кривыми; (2) явное
`owner approval`; (3) выделенный GPU-бюджет и toolchain; (4) заморозка
архитектурных флагов/оптимизаторов сохраняется (без новых architecture flags,
backend/Rust/mixed precision/distributed/offloading). Центральная гипотеза
`max_{theta,a} Q(theta,a)·R(theta,a)/C(theta,a)` остаётся **не доказанной**.

## 1. Конфигурации масштаба

| Конфигурация | Целевой порядок параметров | Фактическое `parameter_count()` | Статус |
|---|---|---|---|
| core-107K | ~107K (текущее default ядро: 107 073 параметра) | фиксируется перед запуском | заблокировано |
| core-1M | ~1M | фиксируется перед запуском | заблокировано |
| core-10M | ~10M | фиксируется перед запуском | заблокировано |
| core-50M | ~50M | фиксируется перед запуском | заблокировано |
| core-150M | ~150M | фиксируется перед запуском | заблокировано |
| core-300M | ~300M | фиксируется перед запуском | заблокировано |

Правила:
- фактические `parameter_count()`, `state_dict` keys, конфиг, SHA-256
  чекпоинта и `seed` логируются для каждой ячейки; «целевые» числа не
  подменяют фактический подсчёт;
- масштабирование выполняется только существующими средствами
  `CoreConfig`/`train_core` без новых архитектурных флагов, оптимизаторов и
  зависимостей; default `CoreConfig()` (107 073 параметра) не меняется;
- 1M/10M/50M/150M/300M **не запускались**; оценочная стоимость в GPU-часах
  будет рассчитана и утверждена владельцем до старта, здесь не выдумывается.

## 2. Equal-compute факториал: Dense Transformer / SSM / MoE / hybrid

Цель — сравнить четыре архитектурных семейства при равных условиях, а не
заявить преимущество hybrid без доказательств.

Контролируемые оси (equal-compute / equal-data / equal-seeds):
- **compute budget**: одинаковый утверждённый бюджет (измеренные FLOPs либо
  документированный прокси `C = 6*N*D` с честной пометкой, что это не
  измеренные FLOPs); бюджет фиксируется в `compute_budget.json` до прогона;
- **data budget**: одинаковое число supervised LM токенов (реальные токены
  `labels != -100`, `attention_mask`, `lm_weight > 0`, с учётом
  `gradient_accumulation_steps`), одинаковые train/held-out splits;
- **seeds**: одинаковые `n` независимых seeds на ячейку (см. §3);
- **context / tokenizer / vocabulary**: байтовый `ByteTokenizer`, vocab 259,
  одинаковая `max_seq_len`;
- **optimizer / LR schedule / grad clip / eval protocol**: одинаковые и
  зафиксированные до запуска; допустимые отличия только те, что следуют из
  определения архитектуры, и фиксируются в pre-registration addendum;
- **arms**: `dense_transformer`, `ssm`, `moe`, `hybrid` — конкретные
  реализации и конфигурации должны быть перечислены и заморожены до первого
  запуска; если какая-то arm не реализована существующим кодом без нарушения
  feature freeze, она остаётся `N/A` и не имитируется заглушкой.

## 3. Pre-registered гипотезы, критерии и статистика

Все гипотезы, α, min-effect, n и primary metric фиксируются **до** просмотра
результатов. Никакой подгонки гиперпараметров на holdout; sealed holdout
замораживается до прогона (аналогично `docs/models/powered-factorial-protocol.md`).

| ID | Гипотеза (направление) | Primary metric | Success criterion (предварительно; уточняется владельцем до запуска) |
|---|---|---|---|
| H1 | Больше параметров при фиксированном data/compute снижает held-out LM loss | token-weighted held-out CE / perplexity | монотонное снижение в пределах pre-registered min-effect, Holm-adjusted p < α |
| H2 | При равном compute hybrid не хуже лучшей из dense/SSM/MoE | held-out CE | lower/upper CI разности не выходит за pre-registered min-effect (non-inferiority) |
| H3 | При равном compute MoE даёт лучший loss-per-FLOP, чем dense при том же params | held-out CE при равном бюджете | значимый выигрыш ≥ min-effect после Holm |
| H4 | Рост масштаба не ухудшает стабильность обучения | non-finite loss/grad events, grad_norm_max, steps_completed | 0 нефинитных событий; стабильность не хуже baseline |
| H5 | Выигрыш на validation переносится на sealed holdout | held-out CE / task accuracy | направление и значимость сохраняются на sealed holdout |

Обязательные параметры (заполняются владельцем/исследователем до запуска, без
подглядывания в результаты):
- `alpha` (например, 0.05; итоговое значение утверждается до запуска);
- `min_effect` (минимальный значимый эффект в единицах метрики);
- `n` seeds/arm и `sample_size` (число примеров/токенов на eval);
- `primary_metric` и правило агрегации (paired по seed/ячейке);
- `stopping rule` и правило исключения сбоев (сбои не скрываются).

Статистика (без scipy, только `synapse.learning.p117_stats` и
`synapse.learning.retention_stats`):
- paired bootstrap CI для разностей средних/loss;
- `mcnemar_exact` для парных бинарных сравнений accuracy; power —
  `mcnemar_exact_power`, `mcnemar_exact_power_from_rows`;
- multiplicity — `apply_global_holm` / `apply_holm_to_multiseed` по всему
  семейству сравнений Phase 10; без «pooled claim» между режимами
  `Core Only` / `Core+Tools` / `Full System`;
- power/sample size — `retention_power_report`, `sample_size_paired`,
  `paired_discordance_from_rows`, `sigma_diff_from_rows` до интерпретации;
- противоречивые, незначимые и отрицательные результаты публикуются как есть;
  `retention` LoRA-траекторий не переносится на собственное ядро.

## 4. Бюджет и независимые контроли

- **Бюджет:** GPU-часы/стоимость/время на каждую arm и конфигурацию
  оцениваются и утверждаются владельцем **до** запуска; таблица бюджета
  заполняется фактическими оценками, сейчас `TBD` (не авторизовано).
- **Independent controls:**
  - random-uniform baseline (`ln(259) ≈ 5.5568`) и эмпирический unigram
    baseline;
  - init-only (без обучения) и seed-разделённые прогоны;
  - sealed holdout, недоступный для выбора гиперпараметров;
  - независимый evaluator (отдельный от обучающего кода/скрипта), read-only
    immutable candidates;
  - `owner approval` и `InvocationService` gate для любого обучения;
  - фиксация версий `torch`/`python`, конфига, датасета, seed и SHA-256
    чекпоинтов.
- **Запрещено:** запускать дорогие прогоны до P0/P1 и approval; подменять
  holdout; заявлять hybrid superiority/AGI/retention без данных; новые
  зависимости/архитектурные флаги.

## 5. Критерии выхода из блокировки

1. P0 закрыт (independent reference/gradient tests зелёные).
2. P1: причина `CE > ln(vocabsize)` найдена и исправлена, кривые
   воспроизводимы, parity/gradient check пройдены.
3. Владелец утвердил бюджет, гиперпараметры, `alpha`/`min_effect`/`n`,
   список arms и sealed holdout.
4. Только после этого создаются job-конфиги; результаты идут в P7 отчёт с
   фактическими числами и честными ограничениями.
