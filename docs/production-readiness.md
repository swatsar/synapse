# Production readiness

**Дата проверки:** 2026-11-04
**Ветка:** `feat/v3.4.2-reliable-execution-and-learning`
**Статус:** pre-production; этот документ описывает evidence, а не намерения.

## Что проверено

| Область | Evidence | Статус |
|---|---|---|
| Локальный API/UI | FastAPI запущен на `127.0.0.1:8000`; `/health` и `/api/v1/status` ответили HTTP 200; UI открыт встроенным браузером; `README.md` успешно прочитан через `POST /api/v1/tasks` с `status=completed` | подтверждено |
| Runtime container | `synapse/runtime/container.py`; health агрегирует workspace, credentials, router и worker backend | подтверждено частично |
| Dynamic skills | Stage A acceptance: AST manifest без импорта в control-plane, capabilities и subprocess worker | подтверждено тестами |
| Provider transport | OpenAI-compatible и Ollama adapters; unsupported modes fail closed | подтверждено тестами |
| Task/run ledger | SQLite WorkEngine с явными переходами, optimistic version/revision, lease recovery и event ledger | подтверждено unit-тестами |
| HTTP task invocation | API task создаёт durable Task/Run, lease, проходит через `InvocationService`, сохраняет `invocation_receipt` и terminal state; approval без доступного container остаётся unavailable | подтверждено `tests/test_real_task_execution.py` |
| Canonical experience evidence | `ExperienceRecord`/`ExperienceStore` сохраняет immutable-at-write hash, provenance и разделяет `execution_success` от независимого `verifier_passed`; HTTP task записи пока `inconclusive` до verifier | подтверждено unit-тестом; verified dataset ещё не включён |
| Dataset snapshot boundary | `DatasetSnapshotStore` принимает только verified+eligible records, сохраняет manifest hash и disjoint train/dev/holdout split; пустой verified набор блокируется | подтверждено unit-тестом; trainer/serving ещё не включены |
| Unified invocation boundary | `InvocationService` существует и проверяет auth/capabilities/approval/budget; интеграция всех execution paths ещё не завершена | частично подтверждено |
| Codex CLI | `codex-cli 0.166.0`, `codex exec --help` доступны | live read-only smoke: `returncode=0`, 17 events; safe policy блокировала shell branch check, output это отразил |
| Claude Code CLI | `Claude Code 2.1.316` доступен | live read-only smoke: `returncode=0`, 4 events; safe mode, без edits/bash |
| Credentials | env backend доступен; внешние LLM credentials не использовались | blocked для live provider smoke |
| GPU/training | RTX 3060 12 GiB, CUDA 12.6; Qwen/Qwen2.5-0.5B-Instruct скачана и локально загружается | подтверждено live smoke |
| Training preflight | Установлены `torch==2.8.0+cu126`, `transformers==4.57.3`, `peft==0.17.1`, `trl==0.24.0`, `datasets==3.3.2`; preflight блокирует отсутствие verified snapshot/base model | подтверждено тестами |
| Real LoRA training | Реальный 1-step LoRA: loss `6.091617584228516`, trainable `540672`, base hash `0d41648e…139a1e`, reload forward-pass=true; adapter сохранён в disposable smoke output | подтверждено live smoke; promotion/serving ещё не включены |
| Training preflight | На Windows Python 3.12 отсутствуют `torch`, `transformers`, `peft`, `trl`, `datasets`; CUDA недоступна для текущего окружения; preflight блокирует обучение без verified snapshot/base model | подтверждено fail-closed тестами; training не запускался |
| Portable replication bundle | ZIP bundle с manifest/SHA-256 для memory/work/experience/datasets/model registry/adapters/trajectories/skills/plugins; secrets исключаются, import проверяет hash | подтверждено unit-тестом; live peer sync не включён |
| HTTP/UI clarity | API key field hidden when `SYNAPSE_API_KEY` is unset; Settings explains that it protects HTTP API and is not a provider key | подтверждено browser smoke |

## Локальный запуск

```powershell
$env:SYNAPSE_WORKSPACE_ROOT = (Get-Location).Path
$env:SYNAPSE_UI_DB_PATH = "$PWD\.synapse\workspace.sqlite3"
$env:SYNAPSE_DB_PATH = "$PWD\.synapse\memory.sqlite3"
$env:SYNAPSE_VECTOR_DIR = "$PWD\.synapse\vectors"
.\.venv\Scripts\python.exe -m uvicorn synapse.api.app:app --host 127.0.0.1 --port 8000
```

Открыть:

- `http://127.0.0.1:8000/`
- `http://127.0.0.1:8000/providers.html`
- `http://127.0.0.1:8000/health`
- `http://127.0.0.1:8000/api/v1/status`

## Тесты

Целевой regression/acceptance набор:

```powershell
.\.venv\Scripts\python.exe -m pytest `
  tests\acceptance\test_stage_a_acceptance.py `
  tests\unit\providers `
  tests\unit\test_skills_library.py `
  tests\unit\work\test_work_engine.py `
  -q --basetemp=.pytest_temp\production-readiness
```

Перед заявлением о полном suite нужно выполнить отдельный clean run с новым `--basetemp` и сохранить полный stdout/stderr. Ошибки Windows cleanup нельзя трактовать как pass.

## Executor smoke policy

Проверка наличия бинарников безопасна и выполняется так:

```powershell
codex --version
codex exec --help
claude --version
claude --help
```

Реальный `codex exec` или `claude -p` должен запускаться только с:

1. явным opt-in оператора;
2. отдельным disposable workspace;
3. argv-only параметрами и ограниченным `cwd`;
4. таймаутом и process-tree cleanup;
5. сохранением JSONL/events и execution receipt;
6. без `--dangerously-bypass-approvals-and-sandbox`.

Наличие CLI не является evidence успешного model execution: нужны credentials, network policy и smoke receipt.

## Что ещё не готово

- production-safe Codex/Claude executor adapters с полным JSONL event contract, cancel/resume и receipt;
- единое подключение `InvocationService` ко всем HTTP/UI/slash/MCP/plugin/browser/patch paths;
- verified-only dataset snapshots с immutable manifest/hash и независимой верификацией;
- настоящий torch/transformers/peft/trl LoRA/QLoRA trainer и serving path;
- полноценная live peer-синхронизация между компьютерами и конфликт-резолюция;
- независимая held-out eval, promotion gates и rollback registry;
- устойчиво зелёный full Windows suite без исторического транзиентного таймаута (`test_opencode_stop_waits_for_the_process_tree` в последнем прогоне прошёл, но флейк не устранён);
- deployment smoke в Docker/production profile с реальными credentials.

До появления соответствующего evidence эти пункты намеренно имеют статус `blocked` или `not verified`.

## Актуализация 2026-12-25

Полный прогон на Windows с изолированным `--basetemp`:

```text
2954 passed, 49 skipped, 1 failed, 2 warnings in 738.02s
-m unit: 902 passed, 1 skipped
-m api:  67 passed
```

Единственное падение полного прогона — известный транзиентный таймаут
`tests/unit/test_managed_agent_runs.py::test_opencode_stop_waits_for_the_process_tree`
(8-секундное ожидание очистки дочернего процесса под нагрузкой полного
прогона); отдельно тест проходил (`1 passed in 2.02s`) и проходил в двух
предыдущих полных прогонах, но в этом снова упал — флейк не устранён.
`tests/api/test_router_api.py`
(10 тестов) теперь изолирует workspace через `tmp_path` и не зависит от
накопленной mycelial-истории маршрутизации; тесты не удалялись и не
ослаблялись.

Дополнительно выполнен реальный smoke локальной практики на
`Qwen/Qwen2.5-0.5B-Instruct` во временном workspace (не артефакт репозитория):
verified-пример с `output_contains:READY` дал ответ `READY`,
`verification_status=passed`, `criteria_passed=1`, `exact_match=true`,
`changes_weights=false`, ~14.2 с CPU. LoRA-обучение не запускалось.

Собственное ядро: воспроизводимый tiny baseline
(`scripts/neural_core_baseline.py`, seed 42, 3 шага) дал `val_loss=12.295184`,
`perplexity≈218640`, `next-byte accuracy=0.0`,
`validation_before/after=12.702576/12.546572`, 0.79 steps/s, int8 ×1.72.
6-шаговый прогон аудита дал `mean_cross_entropy=12.152993` при
`ln(259)≈5.557` (хуже uniform) и `next_byte_accuracy=0.0` при
`validation_loss_improved=True`: это честная диагностика фактических весов
прототипа, а не доказательство качества, retention или интеллекта.
Центральная гипотеза `max Q·R/C`
(`docs/architecture/central-hypothesis.md`) остаётся непроверенной.

Закрыто в этот день (с тестами):
- добавлена durable **доска задач / tasker** (`synapse/taskboard/`, `/api/v1/taskboard/*`, 9 манифестов `taskboard/*`): SQLite WAL, изоляция `(tenant, workspace, board)`, явный lifecycle `open→claimed→submitted→completed/cancelled`, SHA-256 lease-token с heartbeat/release/expiry, зависимости/родитель, `external_ref`-дедупликация, сообщения и события, запрет secret-ключей и лимиты размеров; доска только координирует работу, не исполняет её и не выдаёт capabilities/training-права;
- добавлена экспериментальная **ACA stage-0 когнитивная оболочка** (`synapse/cognition/`, `/api/v1/cognition/*`, 11 манифестов `cognition/*`): durable память шести типов (`working`, `episodic`, `semantic`, `procedural`, `prospective`, `project`) с изоляцией `(tenant, workspace, user)`, provenance/verification, dedupe/supersede, TTL, детерминированным recall, консервативной консолидацией (дубликаты, конфликты противоречий с ручным разрешением, явное повышение только verified-episodic) и tombstone-удалением без заявления об unlearning; долгосрочное состояние проекта (фазы, версии, связи с task board, производный прогресс, чекпоинты, resume-контекст); детерминированный композитор 11 ролей, пересекающий реальные grants без их выдачи; политика L1–L5, где HTTP никогда не подтверждает owner approval, а L4/L5 остаются research-only; слой только хранит знания/координацию, не исполняет работу, не обучает и не активирует модели, не меняет promotion gate;
- обе мутации managed agent tasks переведены на единый `InvocationService` (`synapse/api/agent_run_actions.py`, манифесты `agent_task/submit` с `agent:invoke`, risk 4, approval + обязательной idempotency и `agent_task/cancel` с `agent:lifecycle`, risk 2): loopback/origin-проверка сохранена, `ManagedAgentRuns` привязан к сервису в lifespan, в роутах не осталось прямого `start`/`stop`, успешный ответ несёт `invocation_receipt`; dashboard использует стабильный `idempotency_key` и показывает `approval_id` без автоодобрения; read-only `/agent-executors` не изменён; тесты 8 + регрессии `tests/test_dashboard.py` и `tests/unit/test_managed_agent_runs.py`;
- добавлены **саморазвитие ядра, декларативное создание/управление агентами и контролируемая саморепликация** (`synapse/neural_core/{agents,replication,development}.py`, `/api/v1/neural-core/agents`, `/replicate`, `/self-develop`, 5 новых манифестов): scoped профили агентов ядра с ролью, запрошенными capabilities (без выдачи), статусами, generation/hash/events, secret/size-валидацией; точная проверяемая по SHA-256 репликация чекпоинта кандидата в новую иммутабельную версию и репликация профиля; явный owner-approved цикл `self_develop_core` (introspection собственных весов → обучение/self-improve → управление агентами → репликация профиля и весов) с `weight_update`, validation before/after, `improvement_status`, `agent_profiles`, `parent_checkpoint_unchanged`; без активации/промоушена/порождения процессов/фонового цикла; тесты 2+3+2;
- добавлен **stage-3 гибридный срез ядра и Python-only аппаратная диагностика** (`synapse/neural_core/{config,model,growth,optim,objectives,hardware}.py`, `docs/architecture/hybrid-core-approaches.md`, `docs/architecture/universal-compute-platform.md`): additive legacy-off флаги (RoPE, GQA, латентное KV/MLA-стиль, MTP-головы, QK-Clip, shared expert, router z-loss), `HybridMuonOptimizer` (Newton–Schulz + AdamW-fallback), Bradley–Terry preference, GRPO-диагностика, MTP loss, SAE/L1, чисто-stdlib эмпирический scaling-law fit, principle data gate, read-only `hardware_report()` в status/манифесте (torch/CUDA/MPS, dtype-пробы, bounded batch/precision); additive поля манифеста; конфигурация по умолчанию (107 073 параметра), int8, иммутабельные owner-approved кандидаты и все прежние ключи сохранены; без новых зависимостей, без PPO/RLHF/GRPO-RL, без активации/промоушена/правки Qwen-весов; Rust/HAL/бэкенды — только roadmap;
- добавлены **ограниченный Training Engine срез, воспроизводимый baseline и документы центральной гипотезы/рисков** (`synapse/neural_core/{growth,model}.py`, `tests/unit/test_neural_core_training_engine.py` (5), `scripts/neural_core_baseline.py`, `docs/architecture/{training-engine,central-hypothesis,risk-register,neural-core-audit}.md`): реальные `gradient_accumulation_steps` (1..64), opt-in `gradient_checkpointing`, `stability_checks` с fail-closed проверками loss/градиентов/нормы и `training_engine.stability`; mixed precision/offloading/distributed честно помечены нереализованными; первый tiny baseline (seed 42, 3 шага) дал `val_loss=12.295184`, `perplexity≈218640`, `next-byte accuracy=0.0`, `validation 12.702576→12.546572`, 0.79 steps/s, int8 ×1.72 — честный отрицательный диагностический результат, не доказательство качества или интеллекта; центральная гипотеза `max Q·R/C` и реестр рисков владельца зафиксированы с заморозкой расширения функциональности до pre-registered проверки;
- добавлены **read-only диагностики Evolution Engine** (`synapse/neural_core/evolution.py`, `GET /api/v1/neural-core/evolution/report`, `docs/architecture/evolution-engine.md`): bounded `J(a,θ)=L_task+λ1C_compute+λ2C_memory+λ3L_regression+λ4C_latency` по манифестам иммутабельных кандидатов, ранжирование `compare_candidates`, отчёт `architecture_search_report`; без записей, acceptance, активации/промоушена, изменения архитектуры, RL и новых зависимостей; разделение experimental candidates и доверенного `InvocationService`, версионирование и откат сохранены;
- добавлено **сжатие памяти и низкое потребление ресурсов**: int8-квантизация чекпоинтов собственного ядра (`synapse/neural_core/compression.py`; per-tensor scale, загрузка `weights_only` с деквантизацией, по умолчанию `checkpoint_quantization="int8"`, в манифесте формат/размеры/коэффициент сжатия) и read-only bounded `context_pack` когнитивной памяти (`GET /api/v1/cognition/context`) с цитатами и коэффициентом сжатия без изменения оригиналов/событий;
- добавлен **durable long-horizon координатор кодинг/компьютерных задач** (`synapse/horizon/`, `/api/v1/horizon/*`, 7 манифестов `horizon/*` + capabilities `horizon:read/write/manage`): scoped SQLite WAL планы/шаги/чекпоинты/события; allowlist шагов только на существующие gated-действия (`computer/inspect`, `browser/*`, `code/*`) с неуменьшаемыми risk/approval и secret/size-валидацией; бюджеты/попытки/ретраи/pause/resume/cancel/автозавершение; `next_step` только выдаёт `gated_action` для исполнения через InvocationService и никогда не исполняет/не одобряет сам; реальное управление браузером — существующий Playwright `SecureBrowserController`, OS-уровневого ввода/скриншотов рабочего стола нет (честное ограничение); тесты 3+1;
- добавлен **комплексный цикл обучения** (`synapse/growth/learning_cycle.py`, `/api/v1/growth/learning/*`, 4 манифеста `growth/learning_*`): читает канонический `ExperienceStore` (задачи пользователя), классифицирует опыт по происхождению (`external_teacher` / `local_model` / `grounded_self_study`), статусу и источнику проверки; дедуплицирует по training identity с доминированием rejected/privacy-blocked; ведёт durable ledger, строит детерминированный курикулум только из verified-записей; даёт локальной модели ограниченную практику (`verification_*` по исходным acceptance criteria через `verify_task_outcome`; `exact_match`/`token_overlap` — вторичная диагностика; без автообучения); цикл пишет episodic-память в `synapse.cognition` и показывает готовность существующего `AutonomyLoop`; `AutonomyLoop.tick` вне pytest автоматически запускает reflection при новом verified-опыте/по cooldown, а bounded local practice — только opt-in (`SYNAPSE_AUTONOMY_LOCAL_PRACTICE=1`, 1..3, 64..1024 токенов, cooldown 3600s); состояние пишется в `autonomy_state.json`; read-эндпоинты не создают БД, мутации идут через gate (`memory:write`, `llm:route`, `cognition:write`); слой сам не обучает/не активирует/не промотирует — реальный LoRA-шаг и promotion gate остаются прежними; реальный smoke локальной практики на `Qwen/Qwen2.5-0.5B-Instruct` прошёл (`READY`, criteria passed, `changes_weights=false`, ~14s CPU), LoRA-прогон не выполнялся;
- `POST /api/v1/tasks/{task_id}/feedback` переведён на `InvocationService` (манифест `task/feedback`, `memory:write`, risk 2, optional idempotency, `invocation_receipt`; отказ 403, идемпотентный replay); managed agent tasks переведены на `agent_task/submit|cancel`, workspace/session/approval/log UI-маршруты пока остаются вне gate;
- создано **экспериментальное собственное гибридное нейронное ядро этапа 1** (`synapse/neural_core/`, `/api/v1/neural-core/*`, манифест `neural_core/train`): с нуля написанная byte-level модель (~107 тыс. параметров по умолчанию) с causal multi-head attention, gated recurrent SSM-сканом, sparse top-k MoE с load-balancing loss, value-головой и вспомогательной world-state головой; обучается только по verified-взаимодействиям из `ExperienceStore` (rejected — только value-цель с замаскированной LM-потерей; candidate/privacy/secret-like исключены), детерминированный hash train/validation split; `neural_core/train` требует `model:train`, risk 4, owner approval и idempotency; каждая версия — иммутабельный кандидат с `checkpoint.pt`, `manifest.json`, SHA-256 и атомарным `versions.json`; продолжение от последнего кандидата, несовпадение архитектуры — blocked; активного указателя/активации/промоушена/изменения базовых весов нет; read-only status/versions ничего не создают; тесты 4+4+4+3 (включая int8-сжатие/деквантизацию, own-weight introspection и controlled self-improve); добавлены read-only `GET /api/v1/neural-core/weights` и gated `neural_core/self_improve` (из последнего кандидата, с `weight_update`, без изменения родительских/базовых весов и без активации); полноценное обучение 50–300M, активация и serving не выполнялись;
- мутации `/api/v1/development/*` и `/api/v1/teaching/*` переведены на `InvocationService` (allow-list, capabilities, ledger, receipts; GET/детекция больше не пишут состояние);
- мутации `/api/v1/settings/env`, `/backup`, `/restore/{id}` переведены на `InvocationService` (approval + idempotency для env/restore);
- `synapse/restore.py`: восстановлен CLI, согласованы путь pending-маркеров, целевая БД, проверка SQLite integrity и confinement backup-каталога;
- исправлены падения HA (`os` import, `/api/v1/ha/status` без lifespan), отсутствующий маршрут `/api/v1/status`, SBOM при повреждённых метаданных, сломанный replication `/sync/resolve`;
- HA-мутации (`drain/activate/quorum`), мутации integrations (`mcp`, `executors`, `plugins`, `reset-quota`, `sync`), restore checkpoint и replication peer/sync-мутации переведены на `InvocationService` с approval/idempotency для высокорисковых операций; write-режим executor выбирает approval-манифест даже при уже сохранённом `write_enabled`;
- `DatasetSnapshotStore.load` проверяет путь/ID, manifest hash и непротиворечивость split'ов, запись атомарна; ошибки целостности дают HTTP 409 в training API;
- `replication/bundle.py` отклоняет Windows/UNC/traversal пути, ограничивает размеры, проверяет declared size и импортирует атомарно;
- `peer_sync.py` получил блокируемую атомарную персистентность, fail-closed при повреждённом файле, строгую валидацию peer URL, дедупликацию конфликтов и обязательное наличие конфликта при resolve;
- реальный `ExternalCliHarness` выставляет `verified`/`verified_scope`/`protocol_version` только при успешном завершении с непустым финальным ответом; `_agent_invoke` проверяет success/non-empty output/receipt.

Что **по-прежнему не готово** (не считать production-ready):
- managed agent tasks (`/sessions/{id}/agent-tasks`, `/tasks/{id}/cancel`) переведены на единый gate (`agent_task/submit`, `agent_task/cancel`); workspace/session/approval/log UI-маршруты всё ещё вне gate (task feedback уже переведён на `task/feedback`; остальные требуют явной классификации как UI control-plane);
- нет аутентифицированного/подписанного peer-transport: `/replication/sync/apply` сейчас требует operator approval, автоматический cross-host sync не production-ready;
- OS-уровневое управление компьютером (мышь/клавиатура/скриншоты рабочего стола) не реализовано: есть реальный gated browser automation (Playwright) и read-only `computer/inspect`; Horizon координирует долгосрочные планы, но не исполняет шаги и не одобряет их сам; собственное ядро пока не является tool-calling драйвером (следующий исследовательский шаг).
- нет Docker/production smoke с реальными credentials;
- центральная научная гипотеза Phase 9 не доказана; powered GPU-факториал заблокирован до явного owner approval, GPU-бюджета и замороженного exam/token-match;
- ACA-видение: этап 0 (когнитивная оболочка) и собственный мини-прототип гибридного ядра этапа 1 (`synapse/neural_core/`, ~107 тыс. параметров, byte-level, attention+SSM+MoE+value/world-aux, только кандидаты) реализованы; полноценного предобученного гибридного ядра 50–300M (Transformer+SSM+MoE+GNN/world model/value network), обученного роутера/планировщика, continual learning из runtime-опыта и уровней L4/L5 по-прежнему нет — это research-only. Композитор команды детерминированный, L3+ остаётся за существующим owner-approved gate, активации собственного ядра/адаптеров нет; learning cycle ведёт ledger/курикулум/локальную диагностику и reflection, но сам не обучает — LoRA-шаг и promotion gate остаются в существующем gated-контуре; собственное ядро обучается только явным owner-approved действием `neural_core/train` в изолированного кандидата.
