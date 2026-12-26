# Managed agent task gate

**Статус:** текущий срез реализован; фокусные тесты
`tests/api/test_managed_agent_task_gate.py` (8) и регрессионные
`tests/test_dashboard.py` / `tests/unit/test_managed_agent_runs.py` проходят.
Полный прогон после среза ещё собирается; без заявлений COMPLETE/AGI.
**Код:** `synapse/api/agent_runs.py`, новый `synapse/api/agent_run_actions.py`,
`synapse/api/gated_action.py`, `synapse/ui/web/static/dashboard.js`.
**Связанные документы:** `docs/architecture/managed-agent-tasks.md`,
`docs/architecture/invocation-service.md`, `docs/architecture/current-state.md`,
`docs/production-readiness.md`, `docs/handoff.md`.

## Назначение

Закрыть известный production blocker: мутирующие маршруты managed agent tasks
до сих пор выполняются напрямую, минуя единый `InvocationService`. До среза
`POST /api/v1/sessions/{id}/agent-tasks` (202) и
`POST /api/v1/tasks/{id}/cancel` сами создают запись в `WorkspaceStore`,
запускают `asyncio`-задачу в `ManagedAgentRuns` и останавливают её; защита —
только `_local_operator` и API-key middleware. `GET /api/v1/agent-executors`
остаётся read-only loopback-опросом доступных исполнителей и в gate не
переводится. `GET /api/v1/tasks/{id}` также остаётся чтением.

Срез переводит **обе мутации** через `invoke_gated_action` с серверными
`ActionManifest`, сохраняя внешний контракт (в первую очередь `202` для submit)
и шаблон, уже применённый к `task/feedback`, `teaching/*`, `taskboard/*`.
Цель — не новый execution engine, а единая точка авторизации, approval,
idempotency и аудита (`invocation_receipt`) для каждой мутации.

## Граница доверия

```
dashboard.js / оператор (loopback)
   │  X-API-Key + Origin check + _local_operator(request)
   ▼
agent_runs.py: HTTP-маршрут (валидация тела, совместимый статус)
   │  invoke_gated_action(action_type, action_name, params,
   │                      approval_id=..., idempotency_key=...)
   ▼
InvocationService (allow-list ActionManifest, capability check,
   │              approval по action_fingerprint, idempotent replay, ledger)
   ▼
agent_run_actions.py: handler
   │  submit_agent_task_record / cancel_agent_task_record
   ▼
ManagedAgentRuns (владеет asyncio jobs) → WorkspaceStore / ExperienceStore
```

- `_local_operator(request)` вызывается **до** gate: loopback `request.client`,
  host в `{127.0.0.1, ::1, localhost}`, совпадение `Origin` с
  `scheme://netloc`. Это локальная desktop-граница, а не per-agent identity.
- `invoke_gated_action` сам строит `InvocationRequest` с
  `operator_principal(..., principal_id="api-operator", role="operator")` и
  `ApprovalReference(fingerprint=action_fingerprint(action_type, action_name,
  payload))`; клиент не передаёт risk, capabilities, approval boolean или
  секреты. Повтор с `approval_id` требует **тех же** params (иначе fingerprint
  не сойдётся).
- Поля манифеста (capabilities, risk, approval, idempotency, resource scope,
  version) — server-owned. `SYNAPSE_APPROVAL_RISK_THRESHOLD` (default 3) и
  двойная проверка capabilities (до и после потребления approval) работают как
  у всех остальных манифестов.
- `ManagedAgentRuns` по-прежнему единственный владелец `asyncio.Task`;
  handlers переиспользуют извлечённые helpers `submit_agent_task_record` /
  `cancel_agent_task_record`, чтобы в маршрутах не осталось прямого исполнения.
  Каждая успешная мутация возвращает `invocation_receipt` (через
  `invoke_gated_action`), а отказ честно транслируется
  `invocation_http_error`.

## Manifest-ы (реализованные)

Новые `ActionManifest` в `synapse/api/agent_run_actions.py` (регистрация
`register_agent_run_actions(service)` по образцу остальных `*_actions.py`):

| Action key (`action_type`/`action_name`) | Capability | Risk | Approval | Idempotency |
|---|---|---:|---|---|
| `agent_task`/`submit` | `agent:invoke` | 4 | yes (`requires_approval=True`) | required (`idempotency_required=True`) |
| `agent_task`/`cancel` | `agent:lifecycle` | 2 | no | optional |

`cancel` — emergency-подобная операция по образцу `agent/stop` и
`model/cancel`: approval не требуется, но capability, ledger и receipt
обязательны. `submit` требует approval, поскольку запускает внешний
исполнитель и пишет в durable ledger.

## Контракт маршрутов

| Маршрут | Изменения | Статусы |
|---|---|---|
| `GET /api/v1/agent-executors` | без изменений, read-only loopback | 200 |
| `POST /api/v1/sessions/{id}/agent-tasks` | `approval_id`, `idempotency_key` — query params; зовёт `invoke_gated_action("agent_task", "submit", ...)` | **202** сохранён; 403 `approval_required`/`denied`, 409/404/503 через `invocation_http_error` |
| `POST /api/v1/tasks/{id}/cancel` | `idempotency_key` — query param; зовёт `invoke_gated_action("agent_task", "cancel", ...)` | 200 (прежний контракт); те же gate-ошибки |

- `approval_id` и `idempotency_key` передаются **query params**: CORS
  `allow_headers=["Content-Type", "X-API-Key", "X-Correlation-ID", "X-Trace-ID"]`
  в `synapse/api/app.py` не включает `Idempotency-Key`, поэтому заголовок для
  cross-origin вызова ненадёжен (остальные routes читают его как fallback,
  здесь это не требуется).
- Тело submit — прежний `AgentTaskRequest` (`agent`, `task`, `model`,
  `acceptance_criteria`, `timeout_seconds`) плюс `session_id` в params gate;
  проверки доступности модели/CLI, `TASK_PREFIX`, лимит 4 активных задач и
  `recover_expired()` сохраняются в helper'е.
- Успешный ответ handler'а — `{"success": True, "record": ..., "protocol_version": ...}`
  плюс `invocation_receipt` от `invoke_gated_action`; HTTP-маршрут через
  `_gate_record` **разворачивает** `record` в прежнюю task-shaped форму
  (`id`, `created_at`, `status`, ...) для `dashboard.js` и добавляет receipt.
  Статусы `queued/running/cancelled` не попадают на верхний уровень ответа
  invocation, чтобы `_verify_result` не счёл успех FAILURE. Handler'ы — тонкие
  адаптеры к helper'ам с честным `unavailable`, если runtime/helpers ещё не
  инициализированы.
- 403 `approval_required` содержит `status`, `error`, `requires_approval`,
  `invocation_id`, `approval_id`, `fingerprint`, `action_key`, `risk_level`.
  Идемпотентный replay с тем же `idempotency_key` возвращает записанный
  результат без второго запуска задачи; конфликт ключа с другим payload —
  `conflict` (HTTP 409).

## UI flow (`dashboard.js`)

1. Для каждой отправки managed agent task генерируется **стабильный**
   `idempotency_key` и добавляется в query уже существующего вызова
   `/sessions/${...}/agent-tasks`.
2. Ответ 403 с `approval_required`: показать `detail.approval_id` оператору
   (вкладка Approvals), не создавая задачу повторно «вслепую».
3. После approve оператор повторяет **тот же** запрос с тем же
   `idempotency_key` и `approval_id=...`; отправка остаётся 202, задача
   появляется один раз.
4. Stop managed-задачи идёт через тот же gate-маршрут cancel (с опциональным
   `idempotency_key`), без возврата к прямому исполнению; при правке JS не
   следует заново вводить запрещённые строковые шаблоны вида
   `tasks/${id}/cancel` / `tasks/${taskId}/cancel`: `tests/test_dashboard.py`
   проверяет строки скрипта (`test_model_list_and_no_fake_task_cancel`) и то,
   что отмена обычных задач недоступна (`Отмена задачи недоступна`), а
   отменяются только training runs.

## Test evidence checklist

Фокусный набор — `tests/api/test_managed_agent_task_gate.py`; что должно быть
подтверждено прогоном (без ослабления существующих тестов):

- [x] capability denial: отсутствие `agent:invoke` / `agent:lifecycle` даёт 403
      `denied`, задача не создана и не остановлена;
- [x] submit без `approval_id` → 403 `approval_required` с `approval_id` и
      `fingerprint`, без `ManagedAgentRuns.start`;
- [x] повтор с тем же fingerprint + `approval_id` выполняется один раз,
      approval одноразовый;
- [x] идемпотентный replay по `idempotency_key` возвращает прежний
      `invocation_receipt` без второго asyncio job / дубликата записи;
- [x] `status_code=202` для submit и прежний контракт cancel сохранены;
      `_local_operator` отклоняет не-loopback/`Origin` **до** gate;
- [x] в маршрутах не осталось прямого вызова `manager.start` / `manager.stop`
      (только helpers + `invoke_gated_action`), каждая мутация несёт
      `invocation_receipt`;
- [x] `tests/test_dashboard.py` и `tests/unit/test_managed_agent_runs.py`
      остаются зелёными; полные `-m unit` / `-m api` не регрессируют;
      `black --check` и `flake8 --select=F` на изменённых файлах чистые.

## Честные ограничения

- **Нет OS-уровневого управления desktop**: мышь/клавиатура/скриншоты
  рабочего стола не реализованы; есть Playwright browser automation и
  read-only `computer/inspect`. `ManagedAgentRuns` владеет `asyncio` jobs,
  а не OS-процессами через gate.
- **Нет автономного executor loop**: задачу явно отправляет оператор из
  dashboard; approval на submit обязателен, автоодобрения и скрытого ретрая
  нет. `recover_expired()` честно проваливает просроченные runs, не
  перезапуская агента.
- **Нет activation/promotion**: срез ничего не обучает, не активирует адаптер
  и не меняет promotion gate; eligible training evidence по-прежнему
  обрабатывается существующим локальным контуром.
- **Внешние агенты** запускаются через существующие harnesses с read-only caps:
  `CodexHarness` / `ClaudeCodeHarness` с `write_enabled=False` и
  `capabilities=("fs:read",)`, OpenCode через `OpenCodeCLIProvider` с
  запретом tool use; `agent/invoke` и `agent_task/submit` не расширяют
  delegated capabilities. Успех harness-result считается только при
  верифицируемом receipt; exactly-once для внешних CLI не заявляется.
- Idempotency защищает invocation ledger, а не побочные эффекты внешнего
  процесса; неопределённый исход требует ручной reconciliation, как описано в
  `docs/architecture/invocation-service.md`.
- `GET /api/v1/agent-executors` и остальные read-only маршруты не получают
  receipt и не проходят gate; workspace/session/approval/log UI-записи вне
  этого среза остаются отдельной классифицированной поверхностью.

## Проверка

```powershell
.\.venv\Scripts\python.exe -m pytest tests/api/test_managed_agent_task_gate.py -q
```

Фокусный набор `tests/api/test_managed_agent_task_gate.py`: **8 passed**;
`tests/test_dashboard.py` (30) и `tests/unit/test_managed_agent_runs.py` (6)
после правок также проходят. Маркеры: `-m unit` **902 passed/1 skipped**,
`-m api` **67 passed**; полный прогон **2954 passed, 49 skipped, 1 failed**
(3004 collected; известный транзиентный таймаут, отдельно 2.02s).
Без заявлений COMPLETE/AGI.
