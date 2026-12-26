# Реестр harness'ов и бенчмарков (Phase 10, P2–P4)

**Статус:** EXPERIMENTAL, docs-only реестр + versioned machine-readable реестр
в `synapse/evaluation/engine.py` (`registry_version = "1.0"`, 30 записей).
**Ни один официальный harness не интегрирован; официальные версии, лицензии,
методологии и доступность датасетов не проверялись.** Все записи имеют
`status = "N/A"`, `integration_status = "not_integrated"`,
`official_verification = "not_performed"`, `official_version = None`,
`license = None`, `dataset_availability = "unverified"`. Заглушек (stubs) нет;
внешние модели, имитирующие собственное ядро, запрещены. `N/A` здесь означает
«не подтверждено и не интегрировано», а не «провалено» и не «готово».

Машиночитаемый источник правды: `build_benchmark_registry()`,
`validate_registry()`, `registry_sha256()`, `EvaluationEngine` в
`synapse/evaluation/engine.py`; SHA-256 реестра v1.0 —
`0d3f841e9e6856dd536ccceee3010924f7d4938bb3ee701bf16d918e8595d083`.
Обоснование режимов и запрет слияния метрик — `docs/architecture/evaluation-engine.md`.

## 1. Правило интеграции P4

Перед любой интеграцией бенчмарка обязательно проверить и зафиксировать:

1. **официальную версию** harness/датасета (тег/коммит/ревизию) и её
   неизменность на момент прогона;
2. **лицензию** harness'а, датасета и модели/весов (совместимость с
   использованием и публикацией результатов);
3. **методологию** официального лидерборда: splits, промпты, few-shot,
   инструменты, оценка, правила контаминации/карантина, допустимые scaffolds;
4. **доступность датасета** (скачивание, размер, лицензионные ограничения,
   наличие sealed/private split).

Пока все четыре пункта не подтверждены и harness не интегрирован, запись
остаётся `N/A`; `EvaluationEngine.record_result` для неё отклоняется. Нельзя
подменять официальный harness самописной заглушкой или внешней моделью,
имитирующей собственное ядро; результаты внешней модели не приписываются
`Core Only`.

## 2. P3 — neural learning benchmarks (13)

| `benchmark_id` | Название | Категория | Основные метрики | Статус |
|---|---|---|---|---|
| `copy` | Copy | sequence_transduction | accuracy, convergence_steps | N/A |
| `reverse` | Reverse | sequence_transduction | accuracy, convergence_steps | N/A |
| `selective_copy` | Selective Copy | sequence_transduction | accuracy, convergence_steps | N/A |
| `associative_recall` | Associative Recall | associative_memory | accuracy, generalization_gap | N/A |
| `mqar` | MQAR | associative_memory | accuracy, generalization_gap | N/A |
| `induction_tasks` | Induction Tasks | in_context_learning | accuracy, convergence_steps | N/A |
| `dyck` | Dyck | formal_language | accuracy, generalization_gap | N/A |
| `parity` | Parity | algorithmic | accuracy, generalization_gap | N/A |
| `modular_arithmetic` | Modular Arithmetic | algorithmic | accuracy, generalization_gap | N/A |
| `tinystories` | TinyStories | language_modeling | perplexity, throughput_tokens_per_second | N/A |
| `babylm` | BabyLM | language_modeling | perplexity, accuracy | N/A |
| `wikitext` | WikiText | language_modeling | perplexity, throughput_tokens_per_second | N/A |
| `blimp` | BLiMP | linguistic_knowledge | accuracy | N/A |

Для каждой записи обязательно измерять (когда официальный harness это даёт):
`convergence_steps`, `perplexity`, `accuracy`, `generalization_gap`,
`throughput_tokens_per_second`, `peak_memory_bytes`, `compute_flops_measured`;
отсутствующие измерения не выдумываются. Подробно — `docs/architecture/neural-learning-benchmarks.md`.

## 3. P4 — world benchmark suite (17)

| `benchmark_id` | Название | Категория | Основные метрики | Статус |
|---|---|---|---|---|
| `arc_agi` | ARC-AGI | abstract_reasoning | accuracy | N/A |
| `swe_bench` | SWE-bench | software_engineering | accuracy | N/A |
| `terminal_bench` | Terminal-Bench | terminal_agents | accuracy | N/A |
| `livecodebench` | LiveCodeBench | coding | accuracy | N/A |
| `livebench` | LiveBench | general_capability | accuracy | N/A |
| `metr_time_horizons` | METR Time Horizons | agentic_capability | accuracy | N/A |
| `hle` | HLE | expert_reasoning | accuracy | N/A |
| `frontiermath` | FrontierMath | mathematics | accuracy | N/A |
| `gpqa_diamond` | GPQA Diamond | science_qa | accuracy | N/A |
| `mmlu_pro` | MMLU-Pro | knowledge | accuracy | N/A |
| `gaia` | GAIA | agentic_tasks | accuracy | N/A |
| `bfcl` | BFCL | function_calling | accuracy | N/A |
| `longmemeval` | LongMemEval | long_term_memory | accuracy | N/A |
| `memoryagentbench` | MemoryAgentBench | agent_memory | accuracy | N/A |
| `webarena` | WebArena | web_agents | accuracy | N/A |
| `mmmu_pro` | MMMU-Pro | multimodal | accuracy | N/A |
| `mlperf` | MLPerf | systems_training_inference | throughput_tokens_per_second, peak_memory_bytes, compute_flops_measured | N/A |

Подробно — `docs/architecture/world-benchmark-suite.md`.

## 4. Режимы и атрибуция

Каждая запись реестра допускает три независимых режима
(`synapse_core_only`, `synapse_core_plus_tools`, `synapse_full_system`), но
результаты ведутся раздельно: `Core Only` — единственный режим, относящийся к
собственному ядру `theta`; `Core+Tools` и `Full System` не приписываются ядру;
слияние режимов в одну метрику интеллекта запрещено и технически невозможно
через API (`EvaluationEngineError`).

## 5. Честные ограничения

- Верификация официальных версий/лицензий/методологий/датасетов **не
  выполнена**; никакие конкретные версии, лицензии или URL не заявляются.
- Нет интеграции официальных harness'ов, нет GPU/API-бюджета, нет скачанных
  датасетов; всё это `[B]` до проверки и одобрения владельца.
- `N/A` — не результат и не скрытая реализация; P7 не заполняется
  ожидаемыми числами.
