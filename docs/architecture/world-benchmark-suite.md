# World benchmark suite (Phase 10, P4)

**Статус:** `[D]` / `N/A` — только реестр с проверкой требований ДО интеграции;
интеграции нет, заглушек нет, официальные версии/лицензии/методологии/
доступность датасетов **не проверялись**. Машиночитаемые записи —
`synapse/evaluation/engine.py` (`suite = "world"`, 17 записей,
`registry_version = "1.0"`); все `status = "N/A"`,
`integration_status = "not_integrated"`, `official_verification =
"not_performed"`, `official_version = None`, `license = None`,
`dataset_availability = "unverified"`.

## 1. Правило

**Verify official versions/licenses/methodology/dataset availability BEFORE
integration.** Неподтверждённое = `N/A` (не «провалено», не «реализовано
заглушкой»). Запрещено:
- писать stub-имитацию официального harness'а;
- подменять собственное ядро внешней моделью;
- приписывать результаты внешней модели режиму `Core Only`;
- заявлять конкретные версии/лицензии/датасеты без проверки.

Проверка должна быть выполнена и задокументирована для каждого пункта
(официальный источник, тег/ревизия, лицензия harness/датасета, методология
splits/промптов/scaffold, доступность данных) до перевода записи в
`integrated`/`ready`. После интеграции результаты пишутся через
`EvaluationEngine.record_result` раздельно по трём режимам; слияние режимов
запрещено.

## 2. Реестр

| `benchmark_id` | Название | Категория | Что оценивает | Статус |
|---|---|---|---|---|
| `arc_agi` | ARC-AGI | abstract_reasoning | индукция правил на сетках | N/A |
| `swe_bench` | SWE-bench | software_engineering | исправление реальных issue с тестами | N/A |
| `terminal_bench` | Terminal-Bench | terminal_agents | задачи в терминале/shell | N/A |
| `livecodebench` | LiveCodeBench | coding | олимпиадное программирование без контаминации | N/A |
| `livebench` | LiveBench | general_capability | устойчивый к контаминации общий набор | N/A |
| `metr_time_horizons` | METR Time Horizons | agentic_capability | горизонт времени выполнения задач | N/A |
| `hle` | HLE | expert_reasoning | экспертные вопросы Humanity's Last Exam | N/A |
| `frontiermath` | FrontierMath | mathematics | исследовательская математика | N/A |
| `gpqa_diamond` | GPQA Diamond | science_qa | graduate-level science QA | N/A |
| `mmlu_pro` | MMLU-Pro | knowledge | широкие знания и рассуждения | N/A |
| `gaia` | GAIA | agentic_tasks | реальные задачи ассистента с tools | N/A |
| `bfcl` | BFCL | function_calling | вызов функций/инструментов | N/A |
| `longmemeval` | LongMemEval | long_term_memory | долговременная память диалога | N/A |
| `memoryagentbench` | MemoryAgentBench | agent_memory | память агентных систем | N/A |
| `webarena` | WebArena | web_agents | задачи в веб-средах | N/A |
| `mmmu_pro` | MMMU-Pro | multimodal | мультимодальные задачи | N/A |
| `mlperf` | MLPerf | systems_training_inference | производительность обучения/инференса | N/A |

## 3. Режимы и границы

- `synapse_core_only` — только собственное ядро (без tools/retrieval/внешних
  LLM/оркестрации); единственный режим, относящийся к `theta`.
- `synapse_core_plus_tools` — ядро + явно объявленные tools; способности
  системы, не ядра.
- `synapse_full_system` — полный продукт Synapse; способности продукта, не
  ядра.
- Для любого бенчмарка допустимы все три режима как раздельные абляции;
  результаты не сливаются и не интерпретируются как единая метрика интеллекта.
- Для world-бенчмарков с внешними средами (терминал, репозитории, браузер,
  API) `Core Only` на практике может быть неприменим/близок к нулю без tools —
  это честно фиксируется как ограничение, а не подменяется scaffold'ом.

## 4. Почему сейчас `N/A`

Нет проверки официальных версий/лицензий/методологий/датасетов, нет
скачанных harness'ов/датасетов, нет API-ключей/контейнеров/GPU-бюджета;
интеграция и любые реальные прогоны заблокированы до проверки и одобрения
владельца. Никакие числа по этим бенчмаркам в P7 не заявляются.
