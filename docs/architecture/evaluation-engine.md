# Evaluation Engine (Phase 10, P2): режимы и versioned registry

**Статус:** EXPERIMENTAL, `[D]` + малый stdlib-only модуль. Новых зависимостей нет,
официальные harness'ы **не интегрированы**, заглушек нет, результаты не
выдумываются. Код: `synapse/evaluation/engine.py`, экспорт —
`synapse/evaluation/__init__.py`; тесты — `tests/unit/test_evaluation_engine.py`
(6 passed, 0.60s, CPU, Python 3.12.10). Этот срез — инфраструктура оценки, а не
доказательство интеллекта и не результаты экзаменов.

## 1. Запрет смешивания режимов

Evaluation Engine знает ровно три **независимых** режима:

| Режим (`mode`) | Что оценивается | `attributed_to_own_core` |
|---|---|---|
| `synapse_core_only` (Synapse Core Only) | только собственное ядро `theta` с прямым входом/выходом; без tools, retrieval, внешних LLM и оркестрации | **True** — единственный режим, относящийся к способностям собственного ядра |
| `synapse_core_plus_tools` (Synapse Core + Tools) | собственное ядро + явно объявленные tools (retrieval, калькулятор, исполнение кода, память, браузер и т.п.) | False — это способности системы «ядро + tools», не ядра |
| `synapse_full_system` (Synapse Full System) | полный продукт Synapse: оркестратор, агенты, память, tools и любые реально подключённые внешние модели | False — способности продукта, не `theta` |

Правила зашиты в код:

- `EvaluationEngine.record_result(...)` принимает **один** режим из
  `EVALUATION_MODES`; список/`all`/`combined` отклоняются
  (`EvaluationEngineError`);
- результаты хранятся и отдаются в `report()["modes"][mode]` раздельно;
  кросс-режимные поля `overall`/`own_core_intelligence` отсутствуют, в отчёте
  явно `"modes_are_independent": true`, `"cross_mode_aggregation": "forbidden"`,
  `"merged_own_core_intelligence_metric": "not_defined_by_design"`;
- `EvaluationEngine.merge_modes_into_own_core_metric()` и
  `forbid_mode_merge()` всегда выбрасывают `EvaluationEngineError`;
- `mode_summary(mode)` — описательная сводка **внутри одного режима**; она не
  является единой метрикой интеллекта и не предназначена для сравнения/слияния
  режимов;
- внешняя модель, имитирующая собственное ядро, запрещена; результаты
  `Core+Tools`/`Full System` никогда не приписываются `Core Only`.

## 2. Versioned benchmark registry

`build_benchmark_registry()` возвращает JSON-safe реестр
`registry_version = "1.0"`, `protocol_version = "1.0"`, 30 бенчмарков
(13 neural-learning P3 + 17 world P4), `registry_sha256` канонической
JSON-формы (для текущих данных `0d3f841e9e6856dd536ccceee3010924f7d4938bb3ee701bf16d918e8595d083`).
Каждая запись версионируется (`entry_version = "1.0"`) и содержит:
`benchmark_id`, `name`, `suite`, `category`, `description`,
`primary_metrics`, `eligible_modes`, `official_source`, `official_version`,
`license`, `dataset_availability`, `methodology_verified`,
`integration_status`, `official_verification`, `status`, `notes`.
`validate_registry(registry)` проверяет версии, уникальность id, допустимые
статусы и запрещает заявлять `ready`/`integrated`/`verified` без
подтверждённых версии, лицензии, методологии и доступности датасета.

Состояние по умолчанию для **всех 30 записей**: `status = "N/A"`,
`integration_status = "not_integrated"`, `official_verification = "not_performed"`,
`official_version = None`, `license = None`,
`dataset_availability = "unverified"`, `methodology_verified = False`.
Официальные версии/лицензии/методологии/доступность датасетов в этом срезе
**не проверялись**; интеграции и заглушек нет. Поэтому
`record_result` для записей по умолчанию отклоняется
(`benchmark ... is 'N/A'/'not_integrated'`). Записать результат можно только
после реальной проверки и интеграции (тест использует явную test-fixture
запись, помеченную `test-fixture-*`; это не заявление о реальном harness).

Поля измерений P3 (`MEASUREMENT_FIELDS`): `convergence_steps`, `perplexity`,
`accuracy`, `generalization_gap`, `throughput_tokens_per_second`,
`peak_memory_bytes`, `compute_flops_measured`. Метрики записи должны быть
непустыми конечными числами (bool/NaN/Inf запрещены), `sample_size` —
положительное целое или `None`, `provenance` — JSON-safe.

## 3. Проверка

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests\unit\test_evaluation_engine.py
.\.venv\Scripts\python.exe -m black --check synapse\evaluation tests\unit\test_evaluation_engine.py
.\.venv\Scripts\python.exe -m flake8 --max-line-length=100 --select=F synapse\evaluation tests\unit\test_evaluation_engine.py
```

## 4. Границы и честные ограничения

- Единой метрики интеллекта собственного ядра нет и не будет из смешивания
  режимов; `Core Only` — единственный допустимый источник утверждений о `theta`.
- Официальные harness'ы, лицензии, версии и датасеты не проверены → все
  `N/A`; это не «провал» и не «реализовано», а честная отметка отсутствия
  проверки и интеграции.
- Модуль не пишет файлы, не ходит в сеть, не запускает harness'ы, не обучает,
  не активирует/не промотирует кандидатов, не обходит `InvocationService`.
- Результаты на синтетических/малых диагностиках (P0/P1) не являются
  результатами P2–P7 и не доказывают AGI, retention или готовность.
