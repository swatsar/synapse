# Agent Task Board (Tasker)

**Статус:** экспериментальный, но durable-слой реализован и покрыт тестами.
**Код:** `synapse/taskboard/` (`models.py`, `store.py`), `synapse/api/taskboard_actions.py`, `synapse/api/routes/taskboard.py`.
**API:** `/api/v1/taskboard/*`. **Манифесты:** `taskboard/*`.

## Назначение

Доска задач — это **координационный журнал** для общения и взаимодействия
агентов, оператора и внешних структур. Она отвечает на вопросы «кто попросил
работу», «кто её взял под lease», «что было представлено как результат» и «кто
это принял», но **не исполняет задачи**, не запускает процессы и не выдаёт
capabilities.

Исполнение по-прежнему идёт только через единый `InvocationService` и
существующий orchestrator/runtime. Запись на доске не является разрешением на
действие; `required_capabilities` в задаче — это маршрутизирующая подсказка, а
не grant. Это соответствует философии проекта: local-first, durable SQLite,
deny-by-default, единый gate, честные лимиты и отсутствие скрытого поведения.

## Архитектура

```
клиент / агент / внешняя структура
        │  HTTP /api/v1/taskboard/*
        ▼
routes/taskboard.py  ──read──►  TaskBoardStore (SQLite)
        │                         .synapse/taskboard.sqlite3
        └──mutations──► InvocationService
                           │ allow-list manifest + capability
                           │ ledger / receipt / idempotency
                           ▼
                    taskboard_actions.py
                           │
                           ▼
                    TaskBoardStore
              tasks / messages / events (+ leases)
```

- **Изоляция:** каждая строка скоуплена `(tenant_id, workspace_id, board_id)`.
  `workspace_id` — канонический путь рабочей области, `tenant_id` — tenant
  серверного principal. Чтение с другим tenant/workspace не видит чужие задачи.
- **Хранилище:** SQLite в WAL, `busy_timeout=30000`, транзакции
  `BEGIN IMMEDIATE`, оптимистический `version` на каждой задаче.
- **Fencing lease:** claim выдаёт одноразовый `lease_token`, в БД хранится только
  его SHA-256. `heartbeat`, `release`, `submit` требуют совпадения агента и
  токена; чужой или просроченный lease получает `conflict`. Истёкшие lease
  возвращают задачу в `open` с системным событием `lease_expired`.
- **Provenance:** `source_kind`, `source_id`, `correlation_id`, `external_ref`,
  `created_by_kind/id`, `parent_task_id`, `depends_on`; события и сообщения
  хранят автора. `external_ref` уникален в рамках tenant/workspace/board и даёт
  идемпотентный приём задач от внешних структур.
- **Секреты и размеры:** metadata/evidence отклоняют secret-подобные ключи
  (`secret`, `token`, `password`, `api_key`, `authorization`, …), ограничены по
  размеру; тексты ограничены по длине; тело сообщения/задачи не исполняется.
- **Зависимости:** claim запрещён, пока все `depends_on` не в `completed`;
  зависимость и родитель должны существовать в том же scope.
- **Сообщения:** append-only thread на задаче (`comment`, `question`, `answer`,
  `progress`, `handoff`, `system`) для общения агентов и оператора.
- **Аудит:** каждое изменение пишет событие (`task_posted`, `claimed`,
  `heartbeat` не создаёт шум, `submitted`, `accepted`, `rejected`, `cancelled`,
  `lease_expired`, `message_added`); HTTP-мутации дополнительно попадают в
  invocation ledger с receipt.

## Состояния

```
open ──claim──► claimed ──submit──► submitted ──accept──► completed (terminal)
 │                │                    │
 │                ├──release/expire──► open
 │                └──cancel──────────► cancelled (terminal)
 ├──────────────cancel───────────────► cancelled
 └──────────────claim? (только при завершённых depends_on)
```

`reject` из `submitted` возвращает задачу в `open` с событием и причиной —
агент может взять её заново. Завершённые/отменённые задачи терминальны;
для повтора создаётся новая задача.

## Manifest-и

| Action | Capability | Risk | Approval | Idempotency |
|---|---|---:|---|---|
| `taskboard/post` | `taskboard:write` | 1 | no | optional |
| `taskboard/message` | `taskboard:write` | 1 | no | optional |
| `taskboard/claim` | `taskboard:claim` | 1 | no | optional |
| `taskboard/heartbeat` | `taskboard:claim` | 1 | no | optional |
| `taskboard/release` | `taskboard:claim` | 1 | no | optional |
| `taskboard/submit` | `taskboard:claim` | 2 | no | optional |
| `taskboard/accept` | `taskboard:manage` | 2 | no | optional |
| `taskboard/reject` | `taskboard:manage` | 2 | no | optional |
| `taskboard/cancel` | `taskboard:manage` | 2 | no | optional |

Read-only `GET` маршруты не создают задач и не меняют состояние (кроме ленивого
восстановления истёкших lease через `get/list`).

## HTTP API

- `GET /api/v1/taskboard/tasks?board_id=default&status=open&claimed_by=...&limit=50&offset=0`
- `GET /api/v1/taskboard/tasks/{task_id}`
- `GET /api/v1/taskboard/tasks/{task_id}/messages`
- `GET /api/v1/taskboard/tasks/{task_id}/events`
- `POST /api/v1/taskboard/tasks` (принимает `Idempotency-Key`; `external_ref` даёт дедупликацию внешних источников)
- `POST /api/v1/taskboard/tasks/{task_id}/claim` → возвращает `lease_token` один раз
- `POST /api/v1/taskboard/tasks/{task_id}/heartbeat`
- `POST /api/v1/taskboard/tasks/{task_id}/release`
- `POST /api/v1/taskboard/tasks/{task_id}/submit`
- `POST /api/v1/taskboard/tasks/{task_id}/messages`
- `POST /api/v1/taskboard/tasks/{task_id}/accept`
- `POST /api/v1/taskboard/tasks/{task_id}/reject`
- `POST /api/v1/taskboard/tasks/{task_id}/cancel`

## Границы и честные ограничения

- Доска **не** исполняет задачи и не является вторым execution engine.
- `source_kind/source_id` и `agent_id` — заявленная provenance/метка агента;
  при общей API-key аутентификации это не per-agent identity proof. Реальная
  авторизация действий — capability-проверка `InvocationService`.
- `required_capabilities` не проверяются как grants на доске; они служат для
  маршрутизации/подбора исполнителя. Исполнитель всё равно проходит обычный
  gate перед любым реальным действием.
- Автоматического связывания `completed` задачи с verified training experience
  нет: это отдельный контролируемый процесс.
- Нет per-agent API ключей и распределённого lock-сервиса; координация
  рассчитана на локальный SQLite workspace (несколько процессов на одном
  хосте поддерживаются транзакциями SQLite).
- Секреты в `metadata`/`evidence` отклоняются по эвристике имён ключей; это не
  полноценный DLP-сканер. Не кладите секреты в тексты задач и сообщений.

## Проверка

```powershell
.\.venv\Scripts\python.exe -m pytest tests\unit\test_taskboard.py tests\api\test_taskboard_api.py -q
```
