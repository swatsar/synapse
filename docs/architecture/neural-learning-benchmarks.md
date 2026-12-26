# Neural learning benchmarks (Phase 10, P3)

**Статус:** `[D]` / `N/A` — реестр задач и метрик, без интеграции и без
заглушек. Официальные версии, лицензии, методологии и доступность датасетов
**не проверялись**. Машиночитаемые записи — `synapse/evaluation/engine.py`
(`suite = "neural_learning"`, 13 записей, `registry_version = "1.0"`); все
`status = "N/A"`, `integration_status = "not_integrated"`; записать результат
через `EvaluationEngine.record_result` до проверки и интеграции нельзя.

## 1. Задачи

| Задача | Что проверяет | Что измеряется | Статус |
|---|---|---|---|
| Copy | копирование входной последовательности | accuracy, convergence_steps | N/A |
| Reverse | обратный порядок символов | accuracy, convergence_steps | N/A |
| Selective Copy | копирование только отмеченных токенов | accuracy, convergence_steps | N/A |
| Associative Recall | восстановление значений по ключам из контекста | accuracy, generalization_gap | N/A |
| MQAR | multi-query associative recall | accuracy, generalization_gap | N/A |
| Induction Tasks | предсказание продолжения ранее встреченного паттерна | accuracy, convergence_steps | N/A |
| Dyck | сбалансированные скобочные последовательности | accuracy, generalization_gap | N/A |
| Parity | чётность битовой строки | accuracy, generalization_gap | N/A |
| Modular Arithmetic | модульная арифметика | accuracy, generalization_gap | N/A |
| TinyStories | языковое моделирование на простых историях | perplexity, throughput | N/A |
| BabyLM | малое языковое моделирование | perplexity, accuracy | N/A |
| WikiText | языковое моделирование на WikiText | perplexity, throughput | N/A |
| BLiMP | минимальные пары грамматичности | accuracy | N/A |

Эти задачи — синтетические/исследовательские (часть — algorithmic tasks), а не
«экзамен на интеллект». Они не заменяют P4 и не дают права на заявления об
AGI/retention/industrial readiness.

## 2. Обязательные метрики

Для каждого реального прогона (после проверки официального harness/датасета)
фиксируются:

- **convergence** — число шагов/токенов до достижения порога (или кривая);
- **perplexity** — для языковых задач, на зафиксированном split;
- **accuracy** — для классификационных/алгоритмических задач;
- **generalization** — разрыв train/held-out и/или out-of-distribution split;
- **throughput** — токены/секунду на указанном железе;
- **memory** — измеренный пик памяти (не прокси размера чекпоинта);
- **compute** — измеренные FLOPs либо явно оговорённый прокси (не выдавать
  прокси за измерение).

Отсутствующие измерения не заполняются ожидаемыми числами. Условия
(seed, конфиг, версия чекпоинта, split, количество токенов/шагов, железо)
записываются в provenance.

## 3. Режимы оценки

Каждый бенчмарк может выполняться в трёх независимых режимах
`synapse_core_only` / `synapse_core_plus_tools` / `synapse_full_system`
(`docs/architecture/evaluation-engine.md`). Только `Core Only` относится к
собственному ядру; результаты режимов не сливаются в одну метрику и не
сравниваются как единый «интеллект».

## 4. Почему сейчас `N/A`

- Официальные версии/лицензии/датасеты не подтверждены; скачанных датасетов
  и harness-кода в репозитории нет.
- Интеграция требует проверки лицензий, загрузки корпусов, выбора splits и
  бюджета обучения; это `[B]` (owner approval / budget / toolchain).
- Заглушки и внешние модели, имитирующие собственное ядро, запрещены.
- Текущие P1-диагностики (`scripts/neural_core_diagnostics.py`) проверяют
  корректность обучения на синтетических последовательностях и не являются
  результатами P3.
