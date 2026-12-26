# Synapse Evolution Benchmark (Phase 10, P6) — спецификация

**Статус:** `[B]` BLOCKED / specification only. Ни один трек не запускался,
оценок и рейтингов нет (все `N/A`). Нет activation/rollback/promotion
lifecycle, нет автономного саморазвития и нет права кандидата активировать
себя. Запуск возможен только после P0/P1, отдельного подтверждения владельца,
бюджета и независимой процедуры оценки. Существующие кандидаты immutable:
`status = "candidate"`, `activated = false`, `promoted = false`,
`changes_base_weights = false`, `activated_pointer = null`.

## 1. Общие правила

- **Immutable candidates:** каждый участник — зафиксированный
  `version_id` + `checkpoint_sha256` + `manifest.json` (+ конфиг/seed);
  изменение кандидата после фиксации запрещено, сравнения парные
  (кандидат vs parent/baseline).
- **Isolated environment:** прогон в отдельном временном workspace/процессе/
  контейнере; без доступа к боевому `ExperienceStore`, без записи в
  репозиторий, без сети, если это не часть официального harness; никакие
  базовые/Qwen веса и активные adapters не изменяются.
- **Independent criteria:** критерии, splits, метрики, `alpha`, `min_effect`,
  `n` и stop rules фиксируются до запуска независимым evaluator'ом; никакой
  подгонки на holdout; multiplicity (`apply_global_holm` и др. из
  `synapse.learning.p117_stats`), без scipy, без pooled claim между режимами
  оценки.
- **Owner confirmation:** владелец подтверждает набор треков, критерии,
  стоимость и принятие/отклонение результата. Автоматического accept/reject,
  активации или промоушена нет.
- **Режимы оценки раздельны:** `synapse_core_only` / `synapse_core_plus_tools` /
  `synapse_full_system` (`docs/architecture/evaluation-engine.md`); результаты
  не сливаются в единую метрику интеллекта; только `Core Only` относится к
  ядру `theta`.
- **Честность:** отрицательные и незначимые результаты публикуются; `N/A` — не
  результат; заглушки и внешние модели, имитирующие собственное ядро,
  запрещены.

## 2. Десять независимых треков

| ID | Трек | Что проверяется | Пример независимой метрики | Критерий/статус |
|---|---|---|---|---|
| T1 | Architecture Growth | рост/изменение архитектуры кандидата относительно parent при равном compute | held-out task metric + stability report | pre-registered non-inferiority/improvement; `N/A` |
| T2 | Component Replacement | замена компонента (например, attention/SSM/MoE) без регрессии | paired accuracy/loss delta, regression suite | нет регрессии сверх min-effect; `N/A` |
| T3 | Knowledge Retention | сохранение ранее выученных задач после дообучения | retention accuracy/loss до/после, McNemar/power | retention не ниже pre-registered порога; `N/A` |
| T4 | Continual Learning | обучение на последовательности задач без забывания | backward transfer, loss по старым задачам | нет катастрофического забывания сверх порога; `N/A` |
| T5 | Adaptive Routing | выбор маршрута/инструмента/режима под задачу | task success, tool-call accuracy | значимый выигрыш при равном бюджете; `N/A` |
| T6 | Cross-Architecture Transfer | перенос знаний/навыков между архитектурами | zero/few-shot transfer accuracy | positive transfer ≥ min-effect; `N/A` |
| T7 | Learning Efficiency | скорость/стоимость достижения порога качества | tokens-to-threshold, wall-clock/FLOPs | лучше baseline при равном бюджете; `N/A` |
| T8 | Novel Task Adaptation | адаптация к новой задаче вне train distribution | held-out/novel-task accuracy | generalization ≥ baseline; `N/A` |
| T9 | Long-Horizon Stability | устойчивость на длинной серии шагов/задач | non-finite events, grad_norm_max, drift/retention | 0 нефинитных событий, drift в пределах порога; `N/A` |
| T10 | Hardware Portability | воспроизводимость на другом железе/среде | throughput, peak memory, metric parity | метрики в пределах допуска; `N/A` |

Все треки сейчас `N/A`: нет реализованного activation/rollback lifecycle,
нет официально проверенных harness'ов/датасетов P3–P4, нет бюджета и
подтверждения владельца. Спецификация не является результатом и не даёт
оснований для заявлений о саморазвитии, AGI или превосходстве архитектуры.

## 3. Протокол запуска (после снятия блокировки)

1. Заморозить candidate set (`version_id`, SHA-256, parent) и criteria-файл с
   гипотезами, `alpha`, `min_effect`, `n`, splits, stop rules.
2. Поднять isolated env; проверить, что `activated = false`,
   `promoted = false`, `changes_base_weights = false`.
3. Запустить независимый evaluator для выбранного трека в одном режиме
   (`Core Only` для утверждений о ядре); сохранить provenance и сырые метрики.
4. Применить статистику и multiplicity; сохранить отрицательные/незначимые
   результаты.
5. Передать отчёт владельцу; без явного подтверждения владельца никаких
   активаций/промоушенов/изменений базовых весов не происходит.
