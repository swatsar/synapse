# Саморазвитие ядра, агенты и контролируемая саморепликация

**Статус:** EXPERIMENTAL (stage 2). **Код:** `synapse/neural_core/agents.py`,
`replication.py`, `development.py`; `synapse/api/core_development_actions.py`,
`synapse/api/core_development_scope.py`, `synapse/api/routes/neural_core.py`.
**API:** `/api/v1/neural-core/agents`, `/replicate`, `/self-develop`.
**Манифесты:** `core_agent/create|manage|replicate`, `neural_core/replicate`,
`neural_core/self_develop`. **Хранилище:** `.synapse/neural_core/agents.sqlite3`
и версии `.synapse/neural_core/versions/<id>/`.

## Что реализовано

1. **Доступ ядра к собственным весам и их изменение** (этап 1 + этап 2):
   `SynapseHybridCore.own_weight_snapshot()` / `own_weight_summary()`,
   `compute_weight_delta`, `self_improve_core`, `weight_update`,
   `base_checkpoint_sha256`, проверка SHA-256 чекпоинта при загрузке.
2. **Самосовершенствование**: `self_improve_core` явно, с owner approval,
   создаёт новый иммутабельный кандидат от последних собственных весов.
3. **Создание и управление агентами**: `CoreAgentStore` хранит scoped
   `(tenant, workspace, user)` декларативные профили агентов ядра: имя, роль,
   описание, запрошенные capabilities (без их выдачи), config/metadata, статус
   `active|disabled|archived`, generation, provenance, hash и append-only events.
   Gated действия `core_agent/create`, `core_agent/manage` создают/управляют
   профилями; ничего не запускает процессы и не активирует модель.
4. **Саморепликация (контролируемая)**:
   - `core_agent/replicate` создаёт декларативную копию профиля агента с
     `replicated_from` и `generation+1`;
   - `neural_core/replicate` (owner approval + idempotency) создаёт новый
     иммутабельный кандидат с **точной побайтовой копией** чекпоинта ранее
     существующего кандидата; родитель загружается с проверкой SHA-256, его
     own-weight summary пишется в provenance, копия проверяется по хэшу.
   - Это репликация весов/профилей, а не автономное самокопирование процессов,
     развёртывание или запуск новых экземпляров модели.
5. **Саморазвитие**: `self_develop_core` — один явный owner-approved цикл через
   `neural_core/self_develop`: читает own-weight summary → создаёт/дообучает
   кандидат (`train_core`/`self_improve_core` на verified-опыте) → создаёт или
   управляет профилем `core_self_developer` → реплицирует профиль → реплицирует
   кандидат → возвращает `weight_update`, validation before/after,
   `improvement_status`, `agent_profiles`, `core_replication`,
   `parent_checkpoint_unchanged`. Фонового цикла нет.

## Манифесты и capabilities

| Action | Capability | Risk | Approval | Idempotency | Scope |
|---|---|---:|---|---|---|
| `core_agent/create` | `agent:lifecycle` | 2 | no | optional | none |
| `core_agent/manage` | `agent:lifecycle` | 2 | no | optional | none |
| `core_agent/replicate` | `agent:lifecycle` | 2 | no | optional | none |
| `neural_core/replicate` | `replication:export` | 3 | yes | required | none |
| `neural_core/self_develop` | `model:train` | 4 | yes | required | none |

Capabilities уже существуют в `DEFAULT_OPERATOR_CAPABILITIES`; новых
зависимостей нет. Все мутации идут через единый `InvocationService` с
`invocation_receipt`; capability denial, approval binding и idempotent replay
покрыты тестами. Read-only маршруты не создают БД при отсутствии данных.

## API

Read-only:
- `GET /api/v1/neural-core/agents?status=&limit=&offset=`;
- `GET /api/v1/neural-core/agents/{agent_id}`;
- `GET /api/v1/neural-core/agents/{agent_id}/events?after=&limit=`.

Gated mutations:
- `POST /api/v1/neural-core/agents` (`core_agent/create`);
- `POST /api/v1/neural-core/agents/{agent_id}/manage` (`core_agent/manage`);
- `POST /api/v1/neural-core/agents/{agent_id}/replicate` (`core_agent/replicate`);
- `POST /api/v1/neural-core/replicate?approval_id=&version_id=&note=&idempotency_key=`;
- `POST /api/v1/neural-core/self-develop?approval_id=&steps=&max_examples=&learning_rate=&idempotency_key=`.

## Границы и честные ограничения

- Профили агентов **декларативные**: это описания ролей и запрошенных прав для
  координации ядра, а не порождение новых автономных процессов/агентов.
- Репликация кандидата — точная копия чекпоинта в новую версию без обучения,
  активации, serving, промоушена или изменения базовых/Qwen весов.
- Родительский чекпоинт и все предыдущие версии остаются неизменными;
  `activated_pointer` в реестре отсутствует, `activated/promoted=false`.
- `self_develop_core` запускается только явно, под owner approval; нет hidden
  background loop, автономной постановки целей, RL/online continual learning,
  изменения архитектуры или кода ядра.
- Обучающий опыт по-прежнему берётся только из канонического
  `ExperienceStore` (verified/rejected-for-value), с детерминированным split.
- Контроль риска: шаги 1..50, `max_examples` 1..2000,
  `learning_rate` 1e-6..1e-2 для self-develop; размеры config/metadata,
  secret-key проверки и 1..16 capabilities для профилей.

## Проверка

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests\unit\test_neural_core_agents.py tests\unit\test_neural_core_self_development.py tests\api\test_core_development_api.py
```

Покрыто: lifecycle/изоляция/события/hash/secret-валидация профилей;
репликация профиля с provenance; exact-copy репликация весов с проверкой хэша и
неизменностью родителя; owner-approval fail-closed; полный self-develop цикл с
созданием/управлением агентов, репликацией и `weight_update`; HTTP gate,
capability denial, approval/idempotency/replay и read-only маршруты.
