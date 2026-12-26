# Долгосрочные кодинг/компьютерные задачи (Horizon)

**Статус:** экспериментальный durable-координатор; действия только
координирует и хранит доказательства, **не исполняет** инструменты и не
выдаёт approvals.
**Код:** `synapse/horizon/` (`models.py`, `planner.py`, `store.py`),
`synapse/api/horizon_actions.py`, `synapse/api/routes/horizon.py`.
**API:** `/api/v1/horizon/*`. **Манифесты:** 7 действий `horizon/*`.
**Хранилище:** `.synapse/horizon.sqlite3` (SQLite WAL).

## Назначение

Horizon — durable-план для долгих задач кодинга и управления компьютером:
он переживает перезапуск сервера, хранит шаги, результаты, бюджеты, ретраи,
паузу/возобновление и чекпоинты. Каждый шаг — это **ссылка на уже
существующее gated-действие**:

- компьютер: `computer/inspect` (read-only диагностика);
- браузер/UI: `browser/navigate`, `screenshot`, `scrape`, `wait`, `scroll`
  (read-only) и `click`, `fill`, `evaluate` (risk 3, требуют approval);
- кодинг: `code/plan_fix`, `propose_patch`, `propose_model_patch`,
  `prepare_disposable`, `prepare_transfer`, `resume`, `run_tests` (risk 3,
  approval), `verify_fix`, `status`, `status_list`.

Сам Horizon **не запускает** эти действия. Он возвращает `next_step` с
`gated_action` (`action_type`, `action_name`, `params`, capabilities, risk,
approval). Исполнитель (агент/оператор) обязан выполнить шаг через
`InvocationService` (для risk ≥3 — с approval) и затем записать результат и
receipt через `horizon/record_step`. Это сохраняет единый gate, approval
binding и audit.

## Планирование

`planner.py` содержит детерминированный каталог разрешённых шагов и
`normalize_step`:

- неизвестные пары `action_type/action_name` отклоняются;
- risk не может быть ниже каталожного; `requires_approval` принудительно
  true для risk ≥3 и каталожных approval-действий;
- `params` проходят secret-key/размерные проверки (8 КБ; metadata — 32 КБ);
- `step_id` уникальны, максимум 64 шага;
- `suggest_steps(objective, url=..., analysis_id=..., task_id=...,
  project_id=...)` строит стартовый read-only план: `computer/inspect`,
  браузерная цепочка `navigate → screenshot → scrape` если в objective/параметре
  есть URL, затем `code/plan_fix` / `code/status` / `code/status_list` по
  переданным id. Мутирующие шаги модель/агент добавляет явно.

## Состояния и бюджеты

`HorizonSession`: `session_id`, scope `(tenant, workspace, user)`, title,
objective, acceptance_criteria, status (`active`, `paused`, `blocked`,
`completed`, `cancelled`), `max_steps`, `max_attempts`, `steps_used`,
`version`, timestamps.

`HorizonStep`: `step_id`, position, title, action_type/action_name, params,
required_capabilities, risk_level, requires_approval, status (`pending`,
`completed`, `failed`, `blocked`, `skipped`), attempts, result (включая
`invocation_receipt`), error, timestamps.

- Каждый `record_step` увеличивает `attempts` шага и `steps_used`; превышение
  `max_steps`/`max_attempts` → `conflict`.
- `completed`/`skipped` всех шагов → сессия автоматически `completed`.
- `failed`/`blocked` шаг → сессия `blocked`; `retry_step` возвращает
  failed/blocked шаг в `pending` (в пределах попыток/бюджета).
- `pause`/`resume` останавливают/возобновляют выдачу `next_step`; `cancel`
  терминален. Запись результата в paused/blocked/терминальную сессию
  отклоняется.
- Checkpoint (`horizon/checkpoint`) сохраняет снимок сессии/шагов/прогресса и
  state с SHA-256; `resume` возвращает прогресс, следующий шаг, последний
  checkpoint и последние события. Всё durable в SQLite и переживает рестарт.

## API

Read-only:
- `GET /api/v1/horizon/actions` — каталог разрешённых шагов;
- `GET /api/v1/horizon/sessions?status=&limit=&offset=`;
- `GET /api/v1/horizon/sessions/{id}` — сессия, шаги, прогресс, `next_step`;
- `GET /api/v1/horizon/sessions/{id}/resume` — восстановление контекста;
- `GET .../steps`, `GET .../events`, `GET .../checkpoints`.

Gated mutations (возвращают `invocation_receipt`, поддерживают
`Idempotency-Key`):
- `POST /api/v1/horizon/sessions` (`horizon/create`);
- `POST .../steps/{step_id}/record` (`horizon/record_step`);
- `POST .../steps/{step_id}/retry` (`horizon/retry_step`);
- `POST .../pause`, `POST .../resume` (`horizon/pause|resume`);
- `POST .../cancel` (`horizon/cancel`);
- `POST .../checkpoint` (`horizon/checkpoint`).

## Манифесты и capabilities

| Action | Capability | Risk | Approval | Idempotency | Scope |
|---|---|---:|---|---|---|
| `horizon/create` | `horizon:write` | 2 | no | optional | none |
| `horizon/record_step` | `horizon:write` | 2 | no | optional | none |
| `horizon/retry_step` | `horizon:write` | 2 | no | optional | none |
| `horizon/pause` | `horizon:write` | 1 | no | optional | none |
| `horizon/resume` | `horizon:write` | 1 | no | optional | none |
| `horizon/cancel` | `horizon:manage` | 2 | no | optional | none |
| `horizon/checkpoint` | `horizon:write` | 1 | no | optional | none |

Новые capabilities `horizon:read/write/manage` добавлены в
`DEFAULT_OPERATOR_CAPABILITIES`; новых зависимостей нет.

## Управление компьютером: что реально есть

- **Браузерное управление** (`SecureBrowserController`, Playwright):
  навигация, скриншот, скрейп текста, ожидание, скролл, клик, заполнение
  форм, JS evaluate; доменные allow/blocklist, запрет private/local host по
  умолчанию, мутирующие действия — risk 3 с approval. Это реальный
  computer-use через браузер; Horizon умеет включать такие шаги в план.
- **Локальная диагностика** `computer/inspect`: только платформа/CPU/время,
  без env/файлов/процессов.
- **OS-уровневого ввода (мышь/клавиатура/скриншоты рабочего стола) и
  произвольных GUI-действий нет.** `synapse/computer_use/protocol.py` остаётся
  абстрактным контрактом (`screen_read`/`keyboard`) без конкретного backend;
  реализация потребует отдельного security-решения и capability-грантов.

## Честные ограничения

- Horizon — координатор, а не автономный исполнитель: он не вызывает
  `browser/*`/`code/*` сам и не запрашивает approvals; модели/агенту нужно
  выполнять `next_step.gated_action` через существующий gate и записывать
  результат.
- Нет автоматического фонового цикла «взять следующий шаг → выполнить»;
  планировщик задаёт шаги, а исполнение остаётся за оркестратором/агентом/
  оператором.
- Браузер зависит от установленного Playwright/Chromium и allowlist доменов;
  реальные GUI-действия требуют capability/approval и могут быть blocked.
- Собственное ядро пока не является драйвером tool-calling для Horizon;
  связка «ядро → план → gated-действия» — следующий исследовательский шаг.
- Результаты шагов ограничены 32 КБ, receipt 8 КБ; большие скриншоты нужно
  хранить/передавать отдельно (в ledger пишется только ссылка/факт получения).

## Проверка

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests\unit\test_horizon.py tests\api\test_horizon_api.py
```

Покрыто: каталог/нормализация шагов, запрет неизвестных действий и секретов,
suggested coding/browser план, полный lifecycle (pause/resume/blocked/retry/
completed/cancel), бюджет и max attempts, checkpoint/restart/scope isolation,
capability denial, HTTP create/record/checkpoint/resume/failed/retry/completed,
шаблон с computer+browser+code шагами.
