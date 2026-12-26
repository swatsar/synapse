# Собственное гибридное нейронное ядро (экспериментальный этап 1)

**Статус:** RESEARCH PROTOTYPE. Реализовано с нуля, обучается на CPU/GPU через
existing optional torch; не является предобученной LLM, не активируется, не
обслуживает запросы и не промотируется автоматически.
**Код:** `synapse/neural_core/` (`tokenizer.py`, `config.py`, `registry.py`,
`data.py`, `model.py`, `growth.py`, `weights.py`, `self_improvement.py`,
`compression.py`, `agents.py`, `replication.py`, `development.py`,
`optim.py`, `objectives.py`, `hardware.py`),
`synapse/api/neural_core_actions.py`, `synapse/api/core_development_actions.py`,
`synapse/api/routes/neural_core.py`.
**API:** `/api/v1/neural-core/*`. **Манифесты:** `neural_core/train`,
`neural_core/self_improve`, `neural_core/replicate`,
`neural_core/self_develop`, `core_agent/create|manage|replicate`.
Дополнительно: `docs/architecture/core-self-development.md`.
**Хранилище:** `.synapse/neural_core/versions/<version_id>/` + `versions.json`.
Новых зависимостей нет: используется уже объявленный в проекте optional
`training` extra (`torch`), импорт ленивый — status API работает без torch.

## Что именно создано

Миниатюрная **byte-level гибридная авторегрессионная модель** (107 073
параметра в конфигурации по умолчанию), написанная с нуля:

| Компонент | Реализация (`synapse/neural_core/model.py`) |
|---|---|
| Токенизация | `ByteTokenizer`: UTF-8 байты 0..255 + `PAD/BOS/EOS`, словарь 259; русский/код/эмодзи без внешнего словаря |
| Transformer | `CausalSelfAttention`: multi-head causal self-attention с key-padding mask |
| SSM / память | `GatedRecurrentStateSpace`: диагональная gated linear recurrence с причинным сканом по последовательности; состояние не течёт через pad |
| MoE | `SparseMixtureOfExperts`: top-k роутер, несколько MLP-экспертов, load-balancing auxiliary loss |
| Блок | `HybridBlock`: residual `SSM → CausalAttention → SparseMoE` с LayerNorm |
| Языковая цель | tied `lm_head`/`token_embedding`, causal cross-entropy по следующему байту; потери маскируются весами примеров и pad |
| Value Network (прототип) | `value_head`: скалярная оценка исхода последовательности; supervised по verified (=1) и rejected (=0) примерам |
| World Model (прототип) | `world_state_head`: вспомогательное предсказание эмбеддинга следующего токена из скрытого состояния (MSE) |
| Генерация | `generate(..., max_new_tokens)` — только greedy-диагностика, не serving |

Это **не** полный стек из видения ACA: здесь пока нет GNN, Vision Encoder,
полноценной планирующей world model, обученного роутера/планировщика, L4 MoE
экспертов как обучаемых модулей модели-гиганта и L5 изменения архитектуры.
Это первый реально обучаемый собственный прототип этапа 1.

## Откуда ядро растёт (взаимодействия пользователя)

Единственный источник обучающего опыта — канонический `ExperienceStore`
(`synapse/neural_core/data.py`):

- **Verified-взаимодействия** (пользовательские задачи, принятые по
  `acceptance_criteria` или через human feedback, а также ответы внешних
  провайдеров/локальной модели): дают языковую цель (`lm_target=True`,
  `value_target=1.0`).
- **Rejected-записи** с сохранённым текстом кандидата: дают **только value-цель
  `0.0`**; языковая потеря для них полностью замаскирована (`lm_weight=0`),
  чтобы ядро не имитировало неправильный ответ.
- **Candidate / ineligible / privacy_blocked / secret-like / слишком длинные**
  записи исключаются; в манифест попадают только counts/hash/keys, не сырые
  тексты.
- Детерминированный split по hash `example_key` на train/validation
  (`validation_fraction` 5–50%), пересечений нет; при малом корпусе split
  гарантирует хотя бы один train и validation.
- По мере поступления новых verified-взаимодействий корпус растёт; следующая
  версия ядра продолжает обучение с последнего кандидата (`base_version`), а не
  перезаписывает его.

Текущий corpus отражает смешанный опыт: ответы внешних учителей
(`external_teacher`), локальной модели (`local_model`) и grounded self-study;
`by_origin` сохраняется в манифесте.

## Контролируемый lifecycle роста

`synapse/neural_core/growth.py`:

1. **Owner approval обязателен**: `train_core(..., owner_approved=False)`
   fail-closed (`CoreGrowthBlocked("owner_approval_required")`); HTTP-действие
   требует consumed approval (`requires_approval=True`, risk 4).
2. **Проверка корпуса**: без минимума verified train/validation примеров
   возвращается `status="blocked"` с blockers, файлы версий не создаются.
3. **Изолированное обучение**: seed, AdamW, gradient clipping, батчи с padding
   mask; value/world/MoE auxiliary losses; при нечисловой потере — `blocked`.
4. **Holdout-оценка**: validation loss до и после шагов
   (`validation_loss_improved` — описательный флаг, не промоушен).
5. **Иммутабельная версия-кандидат**: `core_<timestamp>_<random>/` с
   `checkpoint.pt` (state_dict + config, загрузка `torch.load(...,
   weights_only=True)`) и `manifest.json`; SHA-256 чекпоинта; atomic rename,
   атомарное обновление `versions.json`.
6. **Никакой активации/промоушена**: в индексе всегда
   `activated_pointer: null`, у версии `status="candidate"`, `activated=false`,
   `promoted=false`, `changes_base_weights=false`. Предыдущие версии остаются
   для отката/сравнения; active-указателя для ядра не существует.
7. **Продолжение роста**: при `resume=True` загружается последний кандидат
   (проверяется совместимость архитектуры); несовпадение —
   `checkpoint_architecture_mismatch` (blocked). Никакие базовые/чужие веса
   (Qwen и т.п.) не изменяются.

## Доступ к собственным весам и контролируемое самосовершенствование

Ядро имеет доступ к своим весам и может изменять их для улучшения себя, но
только в рамках контролируемого lifecycle кандидатов:

- **Read-only доступ**: `SynapseHybridCore.own_weight_snapshot()` возвращает
  detached CPU-клоны собственных параметров; `own_weight_summary()` — сводку
  (число тензоров/параметров, per-tensor shape/norm, SHA-256). Сырые значения
  весов по HTTP не отдаются. `weights.py` также считает `compute_weight_delta`
  между родительским и дочерним снимками (изменённые тензоры, L2/relative
  delta, max abs delta, hashes, `in_place=false`).
- **Изменение весов для улучшения**: `self_improve_core(...)` требует
  `owner_approved=True` и уже существующего кандидата. Он читает последний
  кандидат (его собственные веса) и запускает `train_core(...,
  resume_required=True)`: bounded AdamW-шаги на verified-корпусе создают
  **новый иммутабельный кандидат** с `base_version`, `base_checkpoint_sha256`,
  `weight_update` и validation before/after. Если последний кандидат
  отсутствует/не загружается/повреждён (SHA-256 чекпоинта проверяется при
  загрузке), self-improvement fail-closed блокируется, а не начинает обучение
  с нуля.
- **Границы**: родительские, базовые и активные веса никогда не редактируются
  in-place; старый чекпоинт побайтово/по SHA-256 остаётся неизменным;
  автоматического self-improvement в фоне, активации, serving и промоушена
  нет; каждый запуск — явное owner-approved действие. `improved` — это
  описательный флаг `validation_loss_improved`, а не промоушен.
- **Честное ограничение**: это контролируемое дообучение кандидата на
  фиксированной функции потерь и verified-данных, а не автономная постановка
  целей, RL/online continual learning или изменение архитектуры/кода ядра.

## Саморазвитие, агенты и саморепликация

Stage-2 надстройка (`agents.py`, `replication.py`, `development.py`,
`docs/architecture/core-self-development.md`):

- **Декларативные агенты ядра**: `CoreAgentStore` + gated
  `core_agent/create|manage|replicate` создают и управляют scoped профилями
  (роль, запрошенные capabilities без выдачи, config/metadata, статус,
  generation, provenance, hash, события). Процессы не порождаются.
- **Контролируемая саморепликация**: `neural_core/replicate` с owner approval
  делает точную проверенную по SHA-256 копию чекпоинта кандидата в новую
  иммутабельную версию; `core_agent/replicate` копирует профиль агента.
- **Саморазвитие**: `neural_core/self_develop` (owner approval + idempotency)
  запускает `self_develop_core`: introspection собственных весов →
  обучение/self-improve нового кандидата из verified-опыта → создание/управление
  профилем `core_self_developer` → репликация профиля и candidate-весов →
  отчёт с `weight_update`, validation before/after, `improvement_status`,
  `agent_profiles`, `core_replication`, `parent_checkpoint_unchanged`.
- Фонового цикла, активации, промоушена, изменения базовых/Qwen весов и
  самокопирования процессов нет; все мутации идут через `InvocationService`.

## Гибридные подходы (stage-3, EXPERIMENTAL)

Обзор публичных математических/архитектурных подходов OpenAI, Anthropic,
Alibaba Qwen, DeepSeek и Moonshot Kimi вынесен в
`docs/architecture/hybrid-core-approaches.md`. Реализованный срез (проверка
собирается отдельными тестами):

- **Архитектурные флаги** (`config.py`/`model.py`, по умолчанию выключены,
  legacy `state_dict` и 107 073 параметра сохранены): `rope`, `rope_theta`,
  `kv_heads` (GQA), `kv_latent_dim` (MLA-подобное латентное KV), `mtp_steps`,
  `qk_clip_tau`, `moe_shared_expert`, `moe_z_loss_weight`.
- **Оптимизация** (`optim.py`): `HybridMuonOptimizer` с Newton–Schulz
  ортогонализацией матричных параметров, AdamW-fallback для остальных,
  `qk_clip_scale`; `CoreTrainConfig.optimizer="adamw"|"muonclip"`.
- **Цели и диагностика** (`objectives.py`): Bradley–Terry preference loss,
  GRPO-подобный group-relative advantage (диагностика), MTP loss, SAE/L1,
  pure-stdlib scaling-law fit, principle data gate; additive поля манифеста
  `objectives`, `diagnostics`, `scaling_law_report`, `preference_metrics`,
  `sae_metrics`, `optimizer`, `hardware`.
- **Аппаратная диагностика** (`hardware.py`): read-only `hardware_report()` в
  `/api/v1/neural-core/status` и манифесте — torch/CUDA/MPS, dtype-пробы,
  bounded recommended batch/precision; backend не выбирается автоматически.

Это исследовательский срез без новых зависимостей, без единой «формулы
интеллекта», без PPO/RLHF/GRPO-RL, дистилляции логитов Qwen, спекулятивного
MTP-serving, SAE-steering, распределённого обучения и без AGI-заявлений.
Долгосрочный облик универсальной платформы (Rust/HAL/бэкенды) описан отдельно
в `docs/architecture/universal-compute-platform.md` как roadmap, а не как код.
Read-only диагностики управляемой эволюции архитектуры (`J(a,θ)`) вынесены в
`docs/architecture/evolution-engine.md`. Полный аудит формул/градиентов и
классификация full/simplified/diagnostic/hypothesis —
`docs/architecture/neural-core-audit.md`; протокол Training Engine —
`docs/architecture/training-engine.md`; центральная целевая гипотеза и реестр
рисков — `docs/architecture/central-hypothesis.md`,
`docs/architecture/risk-register.md`.

## Сжатие памяти и низкое потребление ресурсов

Реализованы два независимых механизма экономии:

1. **Int8-квантизация чекпоинтов собственного ядра**
   (`synapse/neural_core/compression.py`): тензоры с `numel >= 64` сохраняются
   как симметричный `int8` + per-tensor FP32 scale (ошибка ≤ `scale/2`),
   маленькие LayerNorm/bias остаются FP32; загрузка деквантизует в FP32
   (`torch.load(..., weights_only=True)`). По умолчанию
   `CoreTrainConfig.checkpoint_quantization="int8"` (можно `"none"`). В
   манифесте: `checkpoint_format`, `checkpoint_bytes`,
   `checkpoint_fp32_tensor_bytes`, `checkpoint_compression_ratio`. Это сжатие
   хранения, не pruning и не изменение математики обучения/архитектуры.
2. **Bounded context pack когнитивной памяти**
   (`CognitiveMemoryStore.context_pack`, `GET /api/v1/cognition/context`):
   детерминированно упаковывает релевантные записи в лимит `max_chars`
   (заголовок `[kind|verification|memory_id]` + summary/сжатый фрагмент),
   возвращает `citations`, `included/dropped`, `original_chars`,
   `packed_chars`, `compression_ratio`. Операция lossy для контекста, но
   **read-only**: оригиналы и события не меняются.

Сам прототип ядра также намеренно компактный (107k параметров, byte-level,
CPU-тесты, без векторных БД/тяжёлых загрузок в status API; torch импортируется
лениво).

## API и gating

Read-only (ничего не создают на диске, если нет данных):
- `GET /api/v1/neural-core/status` — архитектура, список компонентов,
  `torch_available`, corpus summary, registry status (`activated=false`).
- `GET /api/v1/neural-core/versions?limit=` — версии-кандидаты.
- `GET /api/v1/neural-core/versions/{version_id}` — манифест кандидата.
- `GET /api/v1/neural-core/weights` — read-only сводка весов последнего
  кандидата + `weight_update` (или `available=false`, если кандидатов нет).
- `GET /api/v1/neural-core/versions/{version_id}/weights` — read-only сводка
  весов конкретного кандидата.
- `GET /api/v1/neural-core/agents`, `/agents/{id}`,
  `/agents/{id}/events` — read-only просмотр декларативных профилей агентов ядра.

Gated mutation:
- `POST /api/v1/neural-core/train?steps=&max_examples=&approval_id=`
  (header `Idempotency-Key` обязателен манифестом), capability `model:train`,
  risk 4, `requires_approval=True`, `idempotency_required=True`,
  `resource_scope="none"`. Без capability — 403; без approval — 403
  `approval_required`; после `service.approvals.approve(...)` и повторного
  вызова — создаётся кандидат, ответ несёт `invocation_receipt`; повтор с тем
  же `Idempotency-Key` возвращает кэшированный результат (`duplicate=true`).
  API ограничивает `steps` 1..100, `max_examples` 1..2000.
- `POST /api/v1/neural-core/self-improve?steps=&max_examples=&learning_rate=&approval_id=`
  (`Idempotency-Key` обязателен): `neural_core/self_improve`, capability
  `model:train`, risk 4, `requires_approval=True`, `idempotency_required=True`.
  API ограничивает `steps` 1..50, `max_examples` 1..2000,
  `learning_rate` 1e-6..1e-2. Без существующего кандидата или при
  повреждённом чекпоинте возвращает блокировку, новый кандидат не создаётся.
- `POST /api/v1/neural-core/agents`, `/agents/{id}/manage`,
  `/agents/{id}/replicate` — `core_agent/create|manage|replicate`
  (`agent:lifecycle`, risk 2, optional idempotency): декларативные профили и их
  контролируемая репликация.
- `POST /api/v1/neural-core/replicate?approval_id=&version_id=&note=`
  — `neural_core/replicate` (`replication:export`, risk 3, approval +
  idempotency required): точная копия чекпоинта кандидата.
- `POST /api/v1/neural-core/self-develop?approval_id=&steps=&max_examples=&learning_rate=`
  — `neural_core/self_develop` (`model:train`, risk 4, approval + idempotency
  required): полный цикл саморазвития с агентами и репликацией.

Манифесты:

| Action | Capability | Risk | Approval | Idempotency | Scope |
|---|---|---:|---|---|---|
| `neural_core/train` | `model:train` | 4 | yes | required | none |
| `neural_core/self_improve` | `model:train` | 4 | yes | required | none |
| `neural_core/replicate` | `replication:export` | 3 | yes | required | none |
| `neural_core/self_develop` | `model:train` | 4 | yes | required | none |
| `core_agent/create` | `agent:lifecycle` | 2 | no | optional | none |
| `core_agent/manage` | `agent:lifecycle` | 2 | no | optional | none |
| `core_agent/replicate` | `agent:lifecycle` | 2 | no | optional | none |

## Что автоматически, а что нет

- **Автоматически**: verified/rejected взаимодействия попадают в
  `ExperienceStore` штатным путём; learning cycle/автономный reflection их
  учитывают; corpus summary для ядра читает их без записи.
- **Только явно и с owner approval**: обучение/дообучение кандидата ядра
  (`neural_core/train`), контролируемое самосовершенствование из собственных
  весов (`neural_core/self_improve`), репликация весов кандидата
  (`neural_core/replicate`) и полный цикл саморазвития с агентами
  (`neural_core/self_develop`). Профили агентов создаются/управляются через
  gated `core_agent/*`. Автоматического обучения/self-improvement/self-develop
  ядра в `AutonomyLoop` нет.
- **Не делается**: активация/сервинг ядра, замена им Qwen/локального или
  внешнего провайдера, промоушен адаптеров, изменение promotion gate,
  переписывание кода, обучение на непроверенных/приватно-запрещённых данных.

## Честные ограничения

- 107 тыс. параметров и byte-level словарь — учебный/исследовательский
  прототип; он не конкурирует с Qwen и не заявляется как полезный ассистент.
- В тестах реально обучаются только крошечные конфигурации/1–3 шага в
  временных workspace; полноценного длительного обучения, GPU-прогона,
  масштабирования до 50–300M и сравнения качества с базовой LLM не было.
- Value/world-головы — минимальные прототипы (скаляр исхода и предсказание
  эмбеддинга следующего токена); planning/action/memory-компоненты
  комбинированной функции потерь из §11 видения не реализованы.
- Нет GNN, Vision Encoder, мультимодальности, полноценного learned
  router/planner; L4/L5 остаются research-only и заблокированы в
  `assess_evolution`.
- Реестр хранит кандидатов в workspace `.synapse/`; отдельного tenant-per-user
  разделения внутри реестра нет (изоляция — по workspace, как у growth/experience).
- Отдельного activation/promotion gate для собственного ядра пока нет:
  активация намеренно не реализована, а не «забыта». Для будущего включения
  потребуется отдельный owner-approved lifecycle с holdout/behavioral
  проверками, сравнением с существующей LLM и возможностью отката.
- Агенты ядра stage 2 — **декларативные профили**, а не порождение автономных
  процессов; саморепликация — точная копия чекпоинта/профиля под контролем, а
  не самокопирование работающих экземпляров или развёртывание.

## Проверка

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests\unit\test_neural_core_contracts.py tests\unit\test_neural_core_training.py tests\unit\test_neural_core_self_improvement.py tests\unit\test_neural_core_agents.py tests\unit\test_neural_core_self_development.py tests\api\test_neural_core_api.py tests\api\test_core_development_api.py
```

Покрыто: byte-tokenizer roundtrip/truncation; валидация конфигурации; атомарный
реестр версий без active pointer; сборка корпуса (verified → LM+value,
rejected → только value, исключение candidate/privacy/secret), детерминированный
split без утечек; forward/backward всех компонент (SSM, attention, MoE router,
value, world), причинность attention/SSM, greedy generate; owner-approval
fail-closed; blocked при нехватке данных; реальное обучение кандидата в
temp-workspace, SHA-256 чекпоинта, загрузка `weights_only`, продолжение от
предыдущей версии, architecture mismatch; HTTP status/versions/read-only,
capability/approval denial, утверждённое обучение 1 шаг, idempotent replay;
int8 roundtrip с ограниченной ошибкой квантования и реальным уменьшением файла,
поля манифеста `checkpoint_format/bytes/fp32_tensor_bytes/compression_ratio`;
read-only own-weight summary/snapshot без раскрытия сырых значений; self-improve
только под owner approval, создание нового кандидата от собственных весов,
`weight_update`/`base_checkpoint_sha256`, неизменность родительского
чекпоинта, fail-closed при отсутствии/повреждении последнего кандидата,
HTTP-доступ к weights/self-improve с approval/idempotency/replay;
декларативные профили агентов (lifecycle, изоляция, secret-валидация, события),
exact-copy репликация весов и профилей с provenance/проверкой хэша, полный
owner-approved self-develop цикл с созданием/управлением агентов, репликацией,
`weight_update` и HTTP gate/capability denial/idempotent replay.
