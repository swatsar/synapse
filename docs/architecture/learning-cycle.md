# Цикл обучения (Learning Cycle): задачи пользователя → внешние учителя и локальная модель

**Статус:** экспериментальный слой, durable ledger/curriculum/practice покрыты
тестами; реальное обучение весов по-прежнему выполняет существующий
owner-gated LoRA/autonomy pipeline и promotion gate без изменений.
**Код:** `synapse/growth/learning_cycle.py`,
`synapse/api/learning_cycle_actions.py`, маршруты в
`synapse/api/routes/growth.py`.
**API:** `/api/v1/growth/learning/*`.
**Манифесты:** `growth/learning_sync`, `growth/learning_curriculum`,
`growth/learning_practice`, `growth/learning_cycle`.
**Хранилище:** `.synapse/learning_cycle.sqlite3` (SQLite WAL).

## Зачем это нужно

Философия проекта: модель растёт **постепенно, на проверенном опыте, без
скрытого самообучения, без выдачи прав и без обхода единого gate**. Этот слой
замыкает цикл:

1. **Пользовательская задача** приходит через обычный `/api/v1/tasks` /
   `/api/v1/sessions/*` и исполняется оркестратором.
2. Ответ даёт либо **внешний провайдер** (OpenCode, настроенный провайдер,
   внешний агент), либо **локальная модель** (`local_transformers`), либо
   детерминированный инструмент. Существующий
   `ExperienceRecord` уже сохраняет фактического `provider`/`model`,
   `execution_success`, `verification`, `candidate_training_text` и
   `training_text` — только при реальном model-backed ответе.
3. **Проверка** — независимая: acceptance criteria (`verify_task_outcome`) или
   явное решение человека (`POST /api/v1/tasks/{id}/feedback`). Только
   `verified_for_training` попадает в обучающий контур.
4. **Learning Cycle** читает канонический `ExperienceStore` (не создаёт второй
   источник опыта), классифицирует каждый пример, ведёт durable ledger,
   строит детерминированный курикулум и позволяет локальной модели
   **участвовать** в решении проверенных примеров (local practice).
5. **AutonomyLoop** (существующий) сам считает `training_readiness`, берёт
   verified-записи, делает LoRA-шаг и применяет существующий promotion gate
   (`holdout_loss_and_no_behavioral_regression`). Ничего не активируется и не
   промотируется этим новым слоем.
6. **GrowthNetwork** запоминает task → skill → provider/model пути; успешные
   пути учитываются при маршрутизации похожих задач (mycelial recall).

```
пользовательская задача
      │
      ▼
OmniRouter / orchestrator ──► внешний провайдер (teacher) или локальная модель
      │                                    │
      │                           ответ + provider/model
      ▼                                    ▼
acceptance criteria / human feedback ──► ExperienceStore (immutable evidence)
                                                  │
                    ┌─────────────────────────────┤
                    ▼                             ▼
        LearningCycle (ledger, curriculum)   AutonomyLoop (training_readiness)
        ├─ origin/status classification      ├─ датасет только verified
        ├─ dedup by training identity        ├─ LoRA (существующий train_lora)
        ├─ local practice (unverified)       └─ promotion gate без изменений
        └─ episodic memory reflection
                    │
                    ▼
        GrowthNetwork → маршрутизация следующего похожего опыта
```

## Классификация опыта

Для каждого `ExperienceRecord` вычисляется:

- **`origin`**:
  - `external_teacher` — ответ дал внешний провайдер (не локальный);
  - `local_model` — `local_transformers`/`ollama`;
  - `grounded_self_study` — факт из документации проекта
    (`provider="documentation"` / `provenance.source="grounded_self_study"`);
  - `other` — нет провайдера/иное.
- **`status`** (по убыванию приоритета при слиянии одинаковых текстов):
  `rejected` > `privacy_blocked` > `verified` > `candidate` > `ineligible`.
  Отклонённый человеком пример **никогда** не становится `verified`, даже если
  другой провайдер позже дал тот же текст.
- **`verification_source`**: `acceptance_criteria`, `human_feedback`,
  `human_rejected`, `criteria_failed`, `none`.
- **`privacy_blocked`**: если в `record.privacy.allow_training` явно `False`,
  пример не попадает в курикулум и локальную практику (это новый
  дополнительный барьер; основной `ExperienceStore` gate не ослаблен).

Записи с одинаковым `training_identity` (нормализованный текст обучения)
объединяются в один пример: `sources` хранит все источники
(`provider/model/origin/status/experience_id`), `origins` — все источники
происхождения, `reference_experience_id` — лучший verified-источник (сначала
verified, затем `external_teacher` → `local_model` → `grounded_self_study`).
Сырой текст обучения в ledger/API не дублируется — только хэш, превью
`objective` (240 символов, с редактированием secret-подобных строк) и ссылки.

## Курикулум

`POST /api/v1/growth/learning/curriculum?max_items=N`

- Синхронизирует ledger с `ExperienceStore`.
- Берёт только `verified`, с непустым training text и `reference_experience_id`.
- Детерминированно сортирует по приоритету происхождения (внешние учителя →
  локальная модель → self-study → прочее) и `example_key`, ограничивает
  `max_items` (1..500).
- `curriculum_id = cur_<sha256[:16]>` от содержимого; повторная сборка того же
  состава возвращает существующий снимок (`created=false`).
- Возвращает `by_origin`, `excluded` (`rejected`, `privacy_blocked`,
  `candidate`, `ineligible`, `over_limit`), `items` (ссылки/хэши/превью),
  `changes_weights=false`, `trained=false`.
- Курикулум **сам по себе не запускает обучение**. `AutonomyLoop` обучается на
  verified-записях `ExperienceStore` через существующий датасет-снапшот.

## Локальная практика (участие модели)

`POST /api/v1/growth/learning/practice?limit=..&max_new_tokens=..&source_origin=..&local_model=..`

- Выбирает ещё не практиковавшиеся verified-примеры (по умолчанию
  `source_origin=external_teacher`; можно `local_model`,
  `grounded_self_study` или `any`).
- Если в workspace нет скачанной локальной модели — честный `status=blocked`,
  `reason=no_downloaded_local_model`, без фиктивных результатов и без создания
  записей практики.
- Иначе запускает локальную модель (или инжектированный runner в тестах) на
  `objective` выбранного примера, ограничивает `limit` (1..10) и
  `max_new_tokens` (64..2048).
- Результат — **диагностика, а не обучение**: `practice_id`, статус
  (`completed`/`empty`/`error`), `output_hash`, превью ответа (до 500 символов
  с redaction), `exact_match` и `token_overlap` относительно эталона
  (эвристика, не доказательство качества), а также независимая проверка по
  исходным `acceptance_criteria` записи (`verify_task_outcome`):
  `verification_status` (`passed`/`failed`/`no_criteria`/`not_evaluated`),
  `verification_passed`, `verification_checks`. В отчёте есть
  `criteria_checked/passed/failed`. `changes_weights=false`.
- Даже если критерии прошли, выход практики **не добавляется** в
  `ExperienceStore`/обучающие данные автоматически и не активирует адаптер:
  для обучения нужен отдельный verified-путь (задача/feedback).

## Отражение в когнитивной памяти

`POST /api/v1/growth/learning/cycle?max_items=N` (или `learning_cycle`):

1. `sync` ledger;
2. `build_curriculum`;
3. `autonomy.training_readiness()` (если доступен) — блокеры/готовность;
4. запись `episodic` памяти в `synapse.cognition` с
   `provenance="growth:learning_cycle"`, `source_kind="system"`,
   `dedupe_key="learning-cycle:<curriculum_id>"`, теги
   `learning_cycle/growth/curriculum`, метаданные по происхождению и блокерам;
5. durable запись цикла в `learning_cycles` + событие
   `learning_cycle_completed`.

Цикл явно возвращает `trained=false`, `changes_weights=false`,
`activated=false` — он готовит данные/наблюдаемость, но не обучает и не
промотирует. Повторный цикл на том же наборе данных не создаёт дубль памяти
(`memory.created=false`) и переиспользует `curriculum_id`.

## API

Read-only (не создают БД/записей, read-путь не синхронизирует ledger):
- `GET /api/v1/growth/learning` — сводка: классифицированный опыт, readiness,
  ledger snapshot, `self_development`, компактный `growth_network`.
- `GET /api/v1/growth/learning/examples?status=&origin=&limit=&offset=` —
  живая классификация из `ExperienceStore` (metadata only, без training text).
- `GET /api/v1/growth/learning/curricula?limit=`
- `GET /api/v1/growth/learning/practice?limit=`

Gated mutations/preflight (возвращают `invocation_receipt`, поддерживают
`Idempotency-Key`):
- `POST /api/v1/growth/learning/sync`
- `POST /api/v1/growth/learning/curriculum`
- `POST /api/v1/growth/learning/practice`
- `POST /api/v1/growth/learning/cycle`

## Манифесты

| Action | Capability | Risk | Approval | Idempotency | Scope |
|---|---|---:|---|---|---|
| `growth/learning_sync` | `memory:write` | 2 | no | optional | none |
| `growth/learning_curriculum` | `memory:write` | 2 | no | optional | none |
| `growth/learning_practice` | `llm:route`, `memory:write` | 2 | no | optional | none |
| `growth/learning_cycle` | `memory:write`, `cognition:write` | 2 | no | optional | none |

Новых capabilities и зависимостей нет. Файл ledger находится в workspace
`.synapse/`; запись в него и в cognitive memory возможна только через
gated-действия; чтение — без побочных эффектов.

## Что уже автоматически, а что явно

- **Автоматически (существующий контур):** запись `ExperienceRecord` после
  каждой задачи с реальным model-backed ответом; `AutonomyLoop` в рабочем
  сервере (не под pytest, отключается `SYNAPSE_AUTONOMY_AUTO_TRAIN=0`) сам
  проверяет readiness, берёт verified-записи (включая ответы внешних
  провайдеров и локальной модели) и запускает LoRA-шаг с promotion gate;
  Human feedback и acceptance criteria делают ответ verified.
- **Автоматический learning reflection в `AutonomyLoop`:** вне pytest и при
  `SYNAPSE_AUTONOMY_LEARNING_CYCLE != 0` (по умолчанию включён) каждый tick с
  новым verified-опытом, при первом запуске или по истечении
  `SYNAPSE_AUTONOMY_LEARNING_CYCLE_COOLDOWN` (900 с) выполняет
  `learning.run_cycle`: sync ledger → curriculum → readiness → episodic memory
  ➜ состояние `autonomy_state.json` (`last_learning_cycle_*`). При паузе
  autonomy цикл не выполняется. Bounded local practice планируется отдельно:
  только при явном `SYNAPSE_AUTONOMY_LOCAL_PRACTICE=1` (по умолчанию **выкл**),
  `SYNAPSE_AUTONOMY_LOCAL_PRACTICE_LIMIT` (1..3, default 1),
  `SYNAPSE_AUTONOMY_LOCAL_PRACTICE_MAX_TOKENS` (64..1024, default 256) и
  `SYNAPSE_AUTONOMY_LOCAL_PRACTICE_COOLDOWN` (3600 с); результаты пишутся в
  `last_local_practice_result`.
- **Явно через gate:** синхронизация ledger, сборка курикулума, локальная
  практика, цикл-рефлексия и запись памяти. Это позволяет инспектировать и
  планировать рост без скрытых фоновых изменений.
- **Не делается:** обучение по непроверенным ответам, автопромоушен из этого
  модуля, изменение promotion gate, активация модели, самопереписывание кода,
  обучение на записях с `privacy.allow_training=false`, автоматический запуск
  локальной практики без явного действия.

## Честные ограничения

- Полноценный LoRA-прогон на новых данных в этом окружении не выполнялся;
  тесты проверяют ledger, классификацию, курикулум, локальную практику со
  stub-runner, scheduler и API/gate. При этом **реальная локальная практика с
  настоящими весами** была выполнена как smoke в временном workspace:
  `Qwen/Qwen2.5-0.5B-Instruct`, один verified-пример с критерием
  `output_contains:READY` → ответ `READY`, `verification_status=passed`,
  `criteria_passed=1`, `exact_match=true`, `changes_weights=false` (~14 с CPU).
  Это доказывает работоспособность практики, но не качество обучения адаптера.
- `exact_match`/`token_overlap` в локальной практике — грубая диагностика;
  основной независимый сигнал — `verification_*` по исходным acceptance
  criteria (если они были у записи). Это не оценка смысла ответа.
- Ledger не заменяет `ExperienceStore` и не хранит сырые тексты; курикулум
  ссылается на канонические записи. Автономный тренер использует тот же
  verified-срез `ExperienceStore`, а не отдельный файл курикулума.
- Пространство изоляции — workspace (`.synapse/`), как у существующих
  `ExperienceStore`/`GrowthNetwork`; отдельного tenant-per-user разделения
  внутри growth-слоя нет (оно есть у `cognition` памяти/проектов).
- Автоматический reflection включён по умолчанию вне pytest; автоматическая
  локальная практика — **opt-in** (`SYNAPSE_AUTONOMY_LOCAL_PRACTICE=1`), потому
  что реальный инференс может быть дорогим. Ручные gated-действия остаются
  доступны всегда. При паузе autonomy (`paused=true`) ни reflection, ни
  практика не запускаются.

## Проверка

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests\unit\test_learning_cycle.py tests\api\test_learning_cycle_api.py
```

Тесты покрывают: классификацию источников (external teacher, local model,
grounded self-study), приоритет rejected/privacy_blocked, дедупликацию по
training identity, redaction превью, sync ledger, детерминированный
курикулум и исключения, локальную практику (exact/overlap, независимая
проверка по acceptance criteria, ошибки runner, blocked без локальной модели,
повторная практика, миграция старой схемы ledger), reflection в cognitive
memory, readiness/overview, автоматический scheduler в `AutonomyLoop`
(новый verified-опыт, cooldown, opt-in bounded local practice, state в
`autonomy_state.json`) и capability denial через HTTP. Отдельно проверяется,
что `POST /api/v1/tasks/{id}/feedback` (манифест `task/feedback`) проходит
через gate, требует `memory:write` и поддерживает идемпотентный replay.
