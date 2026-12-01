# Synapse — канонический продуктовый контракт

**Версия:** 1.0 · **Дата аудита:** 2026-11-19 · **Статус:** обязательный источник истины для продуктовых и архитектурных решений.

Этот документ фиксирует, чем Synapse является **фактически** и чем должен стать. Он не заменяет `current-state.md`, `invocation-service.md` и `distributed-node-runtime.md`, а согласует их с продуктовой целью. При расхождении приоритет имеют проверенный код и эти три документа; данный файл обновляется вместе с ними.

---

## 1. Проверенные факты аудита (не из отчётов, а из рабочего дерева)

| Факт | Подтверждение |
|---|---|
| Репозиторий — зрелая платформа оркестрации агентов, а не пустой проект | `synapse/` содержит ~70 подпакетов; `pyproject.toml` v3.4.1 |
| Рабочее дерево содержит обширные незакоммиченные изменения | `git status`: ~40 изменённых файлов + ~45 untracked (node runtime, budget, InvocationService, personal AI) |
| Единый шлюз invocation реально существует и обязателен для перенесённых действий | `synapse/api/invocation_service.py`, `synapse/core/invocation.py`, 20+ `ActionManifest` в `platform_actions.py` |
| Реальный training backend существует | `synapse/training/trainer.py`: `torch.optim.AdamW`, PEFT `get_peft_model`, forward/backward, holdout, reload smoke |
| Реальный local inference существует | `synapse/llm/local_model.py`: `AutoModelForCausalLM`, `torch.inference_mode()`, promotes adapter |
| **Реальные веса есть на диске, но не в git** | `.synapse/models/Qwen-Qwen2.5-0.5B-Instruct/model.safetensors` (~988 МБ, Apache-2.0); 42 `adapter_model.safetensors` (~2,1 МБ каждый) в `.synapse/adapters/`; `.gitignore:38` исключает `.synapse/` |
| **Собственной базовой модели Synapse с нуля не существует** | Есть только adoptированный upstream-чекинг Qwen; «личность» Synapse задаётся `_SYSTEM_PROMPT` и LoRA-адаптерами |
| Personal AI workflow реализован сквозно | integration-тесты `test_personal_ai.py`, `test_personal_memory_goals.py`, `test_personal_dashboard.py`; реальные SQLite/InvocationService/WorkEngine |
| Dashboard имеет реальные обработчики | `dashboard.js` → `POST /sessions/{id}/tasks`, `/platform/profile`, `/platform/goals`, `/platform/personal-memory`, `/platform/computer/inspect` и др. |
| Streaming-ответов в чате НЕТ | UI опрашивает `/sessions/{id}/events` каждые 900 мс; `/ws` — только echo |
| Distributed Node Runtime — первый срез реализован | `synapse/node/*`, mTLS, tenant binding, capability intersection, receipts (`current-state.md` P1) |
| Независимый полный regression-прогон 2026-11-20 | **2390 passed, 22 skipped, 0 failed** перед P1.7.2; sealed 24×8→24×20 прогон: 1 passed (878,49 с), решение `keep_candidate` |
| Реальный evaluation-эксперимент promote/reject | **1 passed (64,83 с)**: promote + reject с измеренными метриками, не заглушками |

**Обязательный ответ на вопрос аудита:** *реальных весов собственной Synapse Base Model в репозитории нет.* В репозитории нет ни одного weight-файла. На машине в git-игнорируемом каталоге `.synapse/` лежат настоящие веса: один сторонний open-weight чекинг и 42 реально обученных LoRA-адаптера. Инфраструктура обслуживания, обучения и продвижения моделей — реальная; линия «Synapse Base» как отдельная линия версий весов до настоящего момента не была описана.Данный контракт и модули `synapse/models/lineage.py`, `synapse/models/regression_guardian.py` устраняют именно этот пробел, **не выдавая** сторонний чекинг за обученную с нуля модель.

---

## 2. Продуктовое видение

Synapse — свободная, модульная, локально разворачиваемая платформа персонального ИИ с собственной развиваемой моделью. Пользователь владеет памятью, адаптерами, данными, задачами и историей; базовая работа не требует GPU, облачной подписки или удалённого узла.

Принципы (непереговорные): local-first, CPU-first, user-owned intelligence, persistent identity, verifiable autonomy, no fake functionality, no uncontrolled degradation.

---

## 3. Обязательные возможности и фактический статус

| Возможность | Статус | Основание |
|---|---|---|
| Единый authorization gate | Fully | InvocationService + ActionManifest + capability intersection |
| Capability / approval / lease / heartbeat / interrupted recovery | Fully | `invocation-service.md` |
| Durable WorkEngine, Orchestrator, schedulers | Fully | `synapse/work`, `synapse/core`, `synapse/control_plane` |
| OmniRouter / ProviderRegistry / CredentialStore | Fully | `synapse/llm` |
| ModelRegistry + безопасная загрузка | Fully | `synapse/models/registry.py`, `secure_download.py` |
| Реальный LoRA training backend + sandbox | Fully (CPU-ready; Docker-изоляция не проверена на Windows) | `trainer.py`, `sandbox.py` |
| Personal memory с provenance, ревизиями, tombstone, export | Fully | `workspace_store.py`, `platform_actions.py` |
| Profile / goals / goal→task→computer/inspect→evidence | Partially | только `computer/inspect`; нет browser/desktop/fs milestone, расписаний |
| Dashboard: чат, профиль, цели, память, компьютер, модели, обучение | Partially | реальные handlers; нет streaming, редактирования памяти в UI, DAG в UI |
| Local Computer Node (read-only) | Experimental | `computer/inspect` — диагностика без env/fs/processes |
| Реальный training-driven weight update | Fully (на малых моделях) | 42 реальных адаптера на диске |
| Линия Synapse Base, lineage, Regression Guardian | Implemented this iteration | `lineage.py`, `regression_guardian.py` |
| Desktop / browser / shell computer control | Partially / not in first phase | browser execute/controller есть; desktop — нет |
| Coding harness (PLL, diff, worktree, тесты) | Partially | `integrations/codex_engine.py`, skills, but no end-to-end acceptance slice |
| Harness² self-improvement, JEV, replication sync, distributed compute, IoT | Not implemented / experimental | см. `current-state.md` |

---

## 4. Архитектура: 7 логических слоёв → существующий код

| Слой | Ответственность | Канонический владелец (переиспользовать, не дублировать) |
|---|---|---|
| 1. Personal Experience | чат, задачи, проекты | `synapse/api/app.py`, `ui/web/*`, `WorkspaceStore` |
| 2. Personal Intelligence | профиль, память, цели | `workspace_store.py`, `platform_actions.py`, `work/engine.py` |
| 3. Synapse Model Intelligence |(base/adapters/inference/eval/promotion) | `models/lineage.py`, `models/regression_guardian.py`, `training/*`, `llm/local_model.py` |
| 4. Agent & Harness Runtime | агенты, skills, MCP | `agents/*`, `skills/*`, `mcp/*`, `integrations/*` |
| 5. Secure Execution Kernel | единый шлюз | `api/invocation_service.py`, `security/*`, `core/invocation*` |
| 6. Computer & Distributed Runtime | локальный ПК, узлы | `node/*`, `computer_use/*`, `browser/*`, `control_plane/*` |
| 7. Data & Model Storage | память, артефакты, секреты | `memory/*`, `experience/*`, `models/*`, `llm/credentials/*` |

**Запрещено:** второй InvocationService, второй scheduler, второй CredentialStore, дублирующий MemoryStore/Grafana, фиктивный training backend, выдача RAG за обучение.

---

## 5. Стратегия модели (честно)

### 5.1. Разделение сущностей

- **Synapse Base** — общая линия базовых весов. Корень `0.1.0-upstream-root` — adoptированный `Qwen/Qwen2.5-0.5B-Instruct` (Apache-2.0). Origin явно `upstream_open_weights`, `from_scratch_pretraining=false`.
- **Synapse Personal** — owner-scoped LoRA-адаптеры (`synapse_personal`), созданные реальным `train_lora`.
- **Synapse Task** — специализированные адаптеры (`synapse_task`).
- **Synapse Memory / Synapse Harness** — внешние знания и алгоритмы; **не регистрируются** как модельные веса.

Реализовано в `synapse/models/lineage.py`. Поле `status` корня — `candidate`, пока нет полного evaluation-отчёта: честное «stable» требует доказательств.

### 5.2. Линейность и provenance

Каждая запись lineage содержит: `model_id`, `family`, `version`, `parent_version`, `architecture`, `tokenizer_id`, `base_checkpoint`, `origin`, `license`, `provenance`, `training_recipe`, `dataset_manifest`, `training_config`, `adapter_lineage`, `evaluation_ids`, `compatibility`, `artifact_checksums`, `artifact_sizes`, `status`, `owner_id/tenant_id`, `created_at/promoted_at`.

Хешируются только небольшие метафайлы; крупные тензорные файлы фиксируются размером — это evidence, а не подмена полной проверки целостности.

---

## 6. Стратегия обучения

Реальный пайплайн: `ExperienceStore` (verified records) → `DatasetSnapshot` (train/holdout) → `check_training_preflight` → `train_lora` (PEFT LoRA, `require_gpu=False` по умолчанию) → holdout loss + determinированные behavioral probes → `TrainingRunEvidence` → adapter → `RegressionGuardian` → promotion/rollback.

Запрещено: обновлять веса после каждого диалога; смешивать LoRA одного владельца с общей базой; запускать обучение без verificated snapshot; называть квантованный GGUF trainable checkpoint.

---

## 7. Политика Regression Guardian

Измерительная часть реализована в `synapse/models/evaluation.py` (реальная генерация на CPU, 14 детерминированных критериев + измеренные tokens/sec и RSS; шум временных метрик имеет относительный допуск 10%, а не ослабление качества). Решение принимается в `synapse/models/regression_guardian.py`:

- 24 категории eval-матрицы; консервативный набор обязательных категорий.
- Критические категории (safety, permissions, factual reliability, tool calling, instruction following, structured output): регрессия ⇒ **reject**, даже если средний балл вырос.
- Недостаточная уверенность (`confidence < min_confidence`), отсутствующие категории, пересечение train/holdout, отсутствие execution evidence, рассинхрон версий ⇒ **blocked** / **keep_candidate**.
- Promote только при `promote` и явной авторизации (политика может быть изменена только явно); единственный путь смены `status → stable` — `RegressionGuardian.decide()`.
- Decision и report сохраняются атомарно в `.synapse/models/evaluations.json`; аудит через `observability.audit`.
- Rollback — смена статуса на `rolled_back` без удаления evidence.

Гарантия «никакой регрессии» не утверждается: политика измеримая и консервативная.

---

## 8. Границы безопасности

Действуют все инварианты раздела 21 исходного ТЗ. Ключевой принцип: LLM не выдаёт себе capabilities; capabilities проверяются и в manager, и в delegation context;Внешние побочные эффекты не повторяются при неопределённом исходе (`interrupted` + reconciliation). evolution/self-improvement не может ослабить audit, approval, sandbox, secrets, scope.

---

## 9. Пользовательский опыт

Реально доступно: чат с progressive status, профиль, цели, personal memory, computer/inspect, router/catalog, training/evolution, approvals. Ограничения, подлежащие устранению: нет streaming; goal UI хардкодит один milestone; нет PATCH-редактирования памяти в UI; `loadProfile()` не заполняет `pf-projects`; `computer/inspect` — только диагностика.

---

## 10. Этапы и критерии приёмки

| Фаза | Критерий | Статус |
|---|---|---|
| 1. Personal AI Essentials | установка, локальная модель, память, цель, реальный результат | **P1.9: автономная учебная цель из естественного языка → curriculum → Verified corpus → реальное CPU обучение → Guardian → Dashboard. Нет streaming** |
| 3. Coding Harness | поиск бага, patch, тесты, diff | **Disposable workspace + transfer с live preimage verification, approve-resume, E2E с model-generated proposal. Реальный Qwen-0.5B coding smoke: корректный patch, но fenced JSON → invalid proposal (честно). Linux Docker verification pending** |
| 2. Real Computer Control | fs write/process/terminal/browser/desktop с evidence | Частично |
| 3. Coding Harness | найти баг, исправить, тесты, diff, evidence | Частично |
| 4. Base Model & Continual Learning | lineage, candidate/stable, реальный weight update, Regression Guardian, rollback | **P1.7.1: полный 24×8 прогон (192 задачи × 2 модели), coverage 1.0, 0.771→0.812, 8 улучшений / 0 регрессий, Guardian `evaluation_incomplete` из-за недостаточной статистической мощности. Stable v0.1 НЕ выпущена** |
| 5. Self-Improving Harness | проверяемые улучшения стратегий | Не реализована |
| 6. Personal Replication | перенос без секретов и прав | Частично (bundle/export есть) |
| 7. Distributed Intelligence | multi-node, IoT, fault tolerance | Первый срез Node Runtime |

---

## 11. Явные не-утверждения

Synapse **не** утверждает: что обучил базовую модель с нуля; что guarantee absence of regression; что Docker-изоляция проверена на Windows; что remote side effects exactly-once; что `/ws` — рабочий streaming; что UI-кнопки без handler работают; что JEV обязателен.

---

## 12. Ссылки

- `docs/architecture/current-state.md` — фактическое состояние и.baseline
- `docs/architecture/invocation-service.md` — контракт единого шлюза
- `docs/architecture/distributed-node-runtime.md` — контракт узлов
- `docs/architecture/target-state.md`, `migration-plan.md`, `repository-references.md`
