# Adaptive Cognitive Architecture — этап 0 (когнитивная оболочка)

**Статус:** экспериментальный слой; хранилища, API и политика покрыты тестами,
но это **не** собственная нейросеть и не полная ACA.
**Код:** `synapse/cognition/` (`models.py`, `validation.py`, `memory.py`,
`projects.py`, `team.py`, `development.py`), `synapse/api/cognition_actions.py`,
`synapse/api/routes/cognition.py`.
**API:** `/api/v1/cognition/*`. **Манифесты:** `cognition/*`.
**Хранилище:** `.synapse/cognition.sqlite3` (SQLite WAL).

## Назначение и место в архитектуре

Документ-видение ACA предлагает выращивать систему последовательно и начинать
не с собственного Transformer+SSM ядра, а с **когнитивной оболочки**: памяти,
долгосрочного планирования и runtime, используя готовую модель (в Synapse это
`Qwen/Qwen3-1.7B` + существующий LoRA-конвейер) как временное ядро. Этот пакет
реализует именно этап 0 для четырёх недостающих опор:

1. **Шесть типов памяти** (`working`, `episodic`, `semantic`, `procedural`,
   `prospective`, `project`) с durable-хранением, provenance и консолидацией.
2. **Долгосрочное состояние проекта** — фазы, прогресс, связи с задачами
   task board, чекпоинты и возобновление контекста после перезапуска.
3. **Динамическая команда агентов** — детерминированный композитор ролей
   (Supervisor, Planner, Architect, Developer, Researcher, Reviewer, Tester,
   Data Scientist, Vision Agent, Memory Manager, Learning Agent), который
   только вычисляет пересечение требуемых и выданных capability.
4. **Управляемая лестница саморазвития L1–L5** — политика и preflight-оценка
   предложений; ничего не применяется, не обучается и не промотируется.

Слой является **координационным и знаниевым**. Он не исполняет задачи, не
запускает процессы, не вызывает инструменты, не обучает/не активирует модели,
не меняет promotion gate и не выдаёт capabilities. Любое реальное действие
по-прежнему проходит через единый `InvocationService` и обычный
orchestrator/runtime.

## Архитектура

```
клиент / агент / оператор / внешняя структура
        │  HTTP /api/v1/cognition/*
        ▼
routes/cognition.py ──read──► CognitiveMemoryStore   (.synapse/cognition.sqlite3)
        │                     ProjectStateStore
        │                     (6 kinds, conflicts, projects, checkpoints)
        └──mutations──► InvocationService
                           │ allow-list manifests + capabilities
                           │ ledger / receipts / idempotency
                           ▼
                    cognition_actions.py
                     ├─ CognitiveMemoryStore / ProjectStateStore
                     ├─ TaskBoardStore (только проверка/чтение связанных задач)
                     └─ compose_team / assess_evolution (pure functions)
```

Связь с task board: проект хранит `board_id`, а `link_task` проверяет, что
задача существует на доске в том же `(tenant, workspace)`; `resume` вычисляет
прогресс фаз по статусам связанных задач (`completed`, `submitted`, `claimed`,
`open`, `cancelled`). Доска задач и доска проекта — разные журналы: первая
координирует исполнение, вторая — состояние долгосрочного проекта.

## 1. Когнитивная память (`synapse/cognition/memory.py`)

- **Изоляция:** каждая строка скоуплена `(tenant_id, workspace_id, user_id)`.
  Другой tenant/workspace/user не видит и не изменяет запись.
- **Типы:** `working` (рабочий контекст, обычно с TTL), `episodic` (события и
  результаты), `semantic` (факты; поддерживает `subject/predicate/object_value`
  для поиска противоречий), `procedural` (проверенные процедуры),
  `prospective` (будущие обязательства/условия), `project` (состояние проекта).
- **Provenance и версии:** обязательный `provenance`; `source_kind`, `source_id`,
  `tags`, `confidence`, `verification` (`unverified`/`verified`/`rejected`),
  `revision`, `created_at/updated_at`, `content_hash`.
- **Дедупликация и версии:** при повторе с тем же `dedupe_key` и тем же
  содержимым возвращается существующая запись (`created=false`); повышение
  `verification` и новые теги обновляют её с ростом `revision`. Если содержимое
  изменилось — старая запись помечается `superseded_by`, новая хранит
  `supersedes`; история сохраняется.
- **TTL:** `ttl_seconds` или `expires_at`; просроченные записи исключаются из
  `recall`/`list` и помечаются `expired_at` при консолидации.
- **Recall:** детерминированный лексический скоринг по содержимому, summary,
  тегам и структурированным полям + confidence/verification; без вызова модели
  и без побочных эффектов (read-only).
- **Консолидация (`consolidate`):**
  1. истекает TTL-записи;
  2. сливает дубликаты внутри типа (оставляет `verified`/более уверенную,
     остальные помечает `superseded_by`, фиксирует `consolidated_from`);
  3. ищет противоречия среди активных `semantic`-записей с одинаковыми
     `(subject, predicate)` и разными `object_value`; создаёт/обновляет
     открытый конфликт с кандидатами, но **не выбирает истину сам**;
  4. формирует список кандидатов на повышение `verified episodic` →
     `semantic`/`procedural`; само повышение выполняется только при явном
     `promote=true` и только при наличии `metadata.promote_to`.
  Возвращаемый отчёт всегда содержит `changes_weights=false`,
  `promotion_granted=false`.
- **Конфликты:** `resolve_conflict` либо разрешает конфликт выбранным
  `winner_memory_id` (проигравшие получают `superseded_by`, опционально
  победитель помечается `verified`), либо закрывает его как `dismissed`.
- **Удаление:** `forget` ставит tombstone (`deleted_at`), пишет событие и честно
  возвращает `removes_from_trained_weights=false` — удаление записи не является
  neural unlearning.
- **Защита:** отклоняются secret-подобные значения в тексте/JSON (ключи вида
  `api_key`, `token`, `password`, … и типичные форматы токенов), ограничены
  длины текстов, теги, metadata (16 КБ), размеры conflict/событий. Это
  эвристика, а не DLP-сканер; секреты нельзя класть и в обычный текст.

## 2. Долгосрочное состояние проекта (`synapse/cognition/projects.py`)

- `CognitiveProject`: `project_id`, `(tenant, workspace, user)`, `title`,
  `objective`, `status` (`active`, `paused`, `completed`, `cancelled`),
  `board_id`, `external_ref`, `phases`, `metadata`, оптимистичный `version`.
- `ProjectPhase`: `phase_id`, `name`, `position`, `status` (`pending`, `active`,
  `blocked`, `completed`, `cancelled`), `progress` (0..1), `weight`,
  `task_ids`, `acceptance`, `note`.
- Переходы статуса проекта явные; `completed`/`cancelled` терминальны.
  Изменение фаз терминального проекта запрещено (`conflict`).
- `external_ref` уникален в рамках scope и даёт идемпотентный приём проекта
  (`created=false` при повторе).
- `link_task` связывает существующую задачу task board с фазой; одна задача не
  может быть привязана к двум фазам; повтор идемпотентен.
- `project_progress` считает прогресс: по задачам, если передан mapping
  статусов (`completed=1.0`, `submitted=0.75`, `claimed=0.5`), иначе по явному
  `phase.progress`; общий прогресс — взвешенное среднее по фазам.
- `record_checkpoint` сохраняет снимок проекта, `state` (решения, изменённые
  файлы, пройденные тесты, открытые вопросы), SHA-256 `content_hash`,
  `project_version`; `list_checkpoints`/`get_checkpoint` возвращают историю.
- `resume` собирает durable-контекст: проект, прогресс, последний чекпоинт,
  число чекпоинтов, последние события, следующую незавершённую фазу и открытые
  связанные задачи. Это **контекст для продолжения планирования**, а не запуск
  работы.
- Все изменения пишут append-only события (`project_created`, `phase_updated`,
  `status_changed`, `task_linked`, `checkpoint_recorded`). Metadata/state
  проходят те же secret/size проверки.

## 3. Динамическая команда агентов (`synapse/cognition/team.py`)

- Каталог из 11 логических ролей; каждая роль описывает обязанности,
  `required_capabilities`, ключевые слова-триггеры, `adapter_hint="shared_core"`
  (обученных LoRA-адаптеров под роли пока нет) и заметку.
- `compose_team(objective, available_capabilities, max_agents, risk_level)`
  детерминированно выбирает роли: Supervisor/Planner всегда, остальные — по
  ключевым словам (английский и русский) или риску; Reviewer добавляется при
  `risk_level >= 3`.
- Для каждой роли возвращается `capability_scope = required ∩ available`,
  `missing_capabilities`, `eligible`, `grants_capabilities=false`,
  `can_execute_directly=false`. Роль с недостающей capability помечается
  `eligible=false` и попадает в `unavailable_roles`.
- `Learning Agent` не требует `model:train`; каталог в принципе не содержит
  `model:train`/`model:activate`. Композиция ничего не запускает и не выдаёт:
  каждый вызов инструмента всё равно проверяется gate по реальным grants.

## 4. Лестница саморазвития L1–L5 (`synapse/cognition/development.py`)

| Уровень | Что меняется | Реализация | Вес/промоушен |
|---|---|---|---|
| L1 Memory | знания и опыт | `implemented_gated` (память/консолидация через gate) | веса не меняются |
| L2 Skills | проверенные процедуры | `policy_only` (оценка; авто-регистрации навыков нет и она не должна выдавать capabilities) | веса не меняются |
| L3 Adapters | LoRA/QLoRA-кандидаты | `gated_training_pipeline_activation_blocked` (preflight для существующего owner-gated конвейера) | требует owner, изоляции, eval, regression, holdout, rollback; gate не меняется; активация не выполняется |
| L4 Experts | MoE/специализированные блоки | `research_only` | всегда `blocked` |
| L5 Architecture | изменение структуры | `research_only` | всегда `blocked` |

`assess_evolution(...)` возвращает `decision`, `reasons`, `gates`,
`auto_apply=false`, `applied=false`, `changes_promotion_gate=false`,
`grants_capabilities=false`. Даже при всех технических галочках L3 получает
лишь `eligible_for_promotion_review` — это приглашение в существующий
owner-approved процесс, а не разрешение. HTTP-эндпоинт
`POST /api/v1/cognition/evolution/assess` **не принимает** `owner_approved` от
клиента и всегда считает его отсутствующим (`approval_verified_by_server=false`),
поэтому через HTTP L3+ остаётся `blocked` с причиной
`owner_approval_required`. L4/L5 блокируются всегда.

## Манифесты InvocationService

| Action | Capability | Risk | Approval | Idempotency | Scope |
|---|---|---:|---|---|---|
| `cognition/memory_retain` | `cognition:write` | 1 | no | optional | none |
| `cognition/memory_consolidate` | `cognition:write` | 2 | no | optional | none |
| `cognition/memory_forget` | `cognition:manage` | 2 | no | optional | none |
| `cognition/conflict_resolve` | `cognition:manage` | 2 | no | optional | none |
| `cognition/project_create` | `cognition:write` | 1 | no | optional | none |
| `cognition/project_phase` | `cognition:write` | 1 | no | optional | none |
| `cognition/project_status` | `cognition:write` | 1 | no | optional | none |
| `cognition/link_task` | `cognition:write` | 1 | no | optional | none |
| `cognition/project_checkpoint` | `cognition:write` | 1 | no | optional | none |
| `cognition/team_compose` | `cognition:read` | 1 | no | optional | none |
| `cognition/evolution_assess` | `cognition:read` | 1 | no | optional | none |

Новые capabilities: `cognition:read`, `cognition:write`, `cognition:manage`
(добавлены в `DEFAULT_OPERATOR_CAPABILITIES`; политика выдачи — как у остальных
операторских прав).

## HTTP API

Read-only:
- `GET /api/v1/cognition/projects?status=&limit=&offset=`
- `GET /api/v1/cognition/projects/{project_id}`
- `GET /api/v1/cognition/projects/{project_id}/resume`
- `GET /api/v1/cognition/projects/{project_id}/checkpoints?limit=`
- `GET /api/v1/cognition/projects/{project_id}/events?after=&limit=`
- `GET /api/v1/cognition/memory?q=&kind=&verification=&tag=&limit=&offset=`
  (`q` включает recall-режим, иначе list)
- `GET /api/v1/cognition/memory/{memory_id}?include_deleted=`
- `GET /api/v1/cognition/context?q=&max_chars=&kind=&limit=` — bounded lossy
  context pack (citations, compression ratio, read-only; originals unchanged)
- `GET /api/v1/cognition/conflicts?status=open|resolved|dismissed|all`
- `GET /api/v1/cognition/evolution/levels`
- `GET /api/v1/cognition/roles`

Gated mutations / preflight (возвращают `invocation_receipt`; поддерживают
`Idempotency-Key`):
- `POST /api/v1/cognition/memory`
- `POST /api/v1/cognition/memory/consolidate`
- `POST /api/v1/cognition/memory/{memory_id}/forget`
- `POST /api/v1/cognition/conflicts/{conflict_id}/resolve`
- `POST /api/v1/cognition/projects`
- `POST /api/v1/cognition/projects/{project_id}/phase`
- `POST /api/v1/cognition/projects/{project_id}/status`
- `POST /api/v1/cognition/projects/{project_id}/link-task`
- `POST /api/v1/cognition/projects/{project_id}/checkpoint`
- `POST /api/v1/cognition/team/compose`
- `POST /api/v1/cognition/evolution/assess`

Ошибки: `not_found` → 404, `conflict` → 409, валидация/`failed` → 400,
нет capability → 403.

## Честные границы (что из видения ACA ещё НЕ реализовано)

- **Гибридное нейронное ядро** (Transformer + Mamba/SSM, MoE, GNN, Vision
  Encoder, World Model, Value Network) не создавалось. Временное ядро —
  существующая `Qwen/Qwen3-1.7B` и LoRA-конвейер; архитектурная пластичность
  L4/L5 — research-only и заблокирована.
- **Обучение координации** (learned router/planner/evaluator, комбинированная
  loss из §11 видения) не реализовано; композитор команд детерминированный и
  основан на ключевых словах/пересечении capability, а не на обученной модели.
- **Continual learning из runtime-опыта** не подключён автоматически: verified
  episodic → semantic/procedural — это консолидация памяти, не обучение весов;
  LoRA-обучение остаётся отдельным owner-approved процессом с gate.
- **Физические хранилища** из §10 (PostgreSQL/Qdrant/Neo4j/Redis/MinIO/
  Temporal/Ray/Firecracker) не добавлялись; используется локальный SQLite WAL
  и существующие компоненты проекта. Новых зависимостей нет.
- **Мультимодальность, GraphRAG, Computer Use/Browser Use как часть цикла** —
  существуют отдельными модулями проекта, но не объединены в этот слой.
- **Автоматическое создание команд/исполнение** отсутствует: `compose_team`
  только предлагает роли, `resume` только восстанавливает контекст.
- **Персональная идентификация агентов** ограничена той же моделью аутентификации
  (общий API key / серверный principal); `user_id` в scope — это principal id, а
  не proof личности отдельного агента.
- **Конфликты памяти** разрешаются оператором; автоматического выбора истины по
  confidence нет.
- **TTL/консолидация** запускаются явно (`POST .../consolidate`), фонового
  планировщика для cognition пока нет.

## Соответствие этапам выращивания (0–6 из видения ACA)

| Этап | Содержание по видению | Статус в Synapse |
|---|---|---|
| 0 | Когнитивная оболочка: готовая LLM, память, планировщик, инструменты, долгие задачи | `[~]` substrate добавлен: `synapse/cognition` (6 видов памяти, проекты/чекпоинты/resume, команда, L1–L5 policy) + task board + learning cycle + orchestrator/InvocationService; временное ядро — существующая `Qwen/Qwen3-1.7B`; автоматический scheduler reflection добавлен, opt-in orchestrator memory bridge ещё нет |
| 1 | Собственное гибридное ядро Transformer+SSM 50–300M | `[~]` создан собственный мини-прототип с нуля `synapse/neural_core/` (~107 тыс. параметров): byte-level Transformer attention + gated SSM-рекуррентность + sparse MoE + value/world-state головы; только кандидаты, без активации/масштабирования 50–300M |
| 2 | Специализация на коде, математике, языке, траекториях | `[~]` есть LoRA/QLoRA pipeline, teaching, exam, experience/dataset; собственное ядро — только мини-прототип на verified byte-взаимодействиях, без масштабной специализации |
| 3 | Обучаемая агентная координация (router/planner/evaluator) | `[ ]` не обучено: `GrowthNetwork`/`compose_team` детерминированные; обученного роутера/планировщика и полной комбинированной loss нет |
| 4 | Непрерывное обучение: консолидация опыта, адаптеры, навыки, защита от забывания | `[~]` исследовательские replay/retention-эксперименты и адаптеры с owner gate; консолидация памяти и learning cycle/scheduler добавлены; собственное ядро умеет продолжать кандидата с последней версии по verified-взаимодействиям, но авто-обучения ядра и L2-навыков нет |
| 5 | Архитектурная пластичность (MoE-эксперты, новые блоки) | `[B]` research-only, всегда `blocked` в `assess_evolution`; L4/L5 не реализованы |
| 6 | Масштабирование после подтверждения эффективности | `[ ]` не начато; GPU-факториал и центральная гипотеза Phase 9 не доказаны |

Ближайшие честные срезы (не заявляются сделанными): opt-in связка
orchestrator LEARN/RECALL с `CognitiveMemoryStore` через ledger (без скрытых
записей), фоновый/CLI-запуск консолидации, масштабирование/оценка собственного
ядра на большем verified-корпусе и отдельный owner-approved activation
lifecycle, обучение роутера на verified траекториях с отдельным holdout,
capability-neutral реестр L2-навыков.

## Проверка

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests\unit\test_cognition.py tests\api\test_cognition_api.py
```

Тесты покрывают: шесть типов памяти, recall/теги/фильтры, изоляцию по
tenant/workspace/user, dedupe/supersede/verification, TTL и tombstone,
консолидацию (дубликаты, противоречия, разрешение, promote verified episodic),
проекты (фазы, версии, статусы, link_task, прогресс по task board, чекпоинты,
resume, перезапуск store с диска), композицию команды и пересечение capability,
L1–L5 preflight, capability denial и idempotent replay HTTP-мутаций.
