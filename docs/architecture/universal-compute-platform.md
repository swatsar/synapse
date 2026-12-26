# Universal Compute Platform — архитектурный roadmap

**Статус:** PLANNED / roadmap, EXPERIMENTAL. Это заметка о долгосрочном
направлении, **не** описание поставленного кода: в репозитории нет Rust-крейта,
PyO3-моста, HAL, вычислительных бэкендов или распределённого обучения. Владелец
явно указал: прототип сейчас не переписывается, выбор Rust/бэкендов
предварительный, стоимость железа для большого обучения никуда не исчезает.
Документ согласован с §10 staged migration владельца, §45 «Технологический
стек» и §59 «Поэтапный Roadmap» `tasks.md`, с приоритетом центрального
доказательства (§58) и с `AGENTS.md`: малые срезы, **no new deps**, никаких
заявлений COMPLETE/AGI без evidence. Сейчас не добавляется ни зависимостей, ни
toolchain'ов, ни правок существующих файлов.

## 1. Карта слоёв: `neural-platform/*` → текущий Synapse → честный разрыв

Предложенная раскладка `neural-platform/{core,backends,architectures,training,cognition,agents,evolution,security,sdk,benchmarks,tests,docs}`
— это целевая схема, а не существующие директории.

| Proposed слой | Текущий модуль Synapse | Честный разрыв |
|---|---|---|
| `core` (Rust/Tokio) | `synapse/api/invocation_service.py`, `synapse/core/invocation.py`, FastAPI `synapse/api/app.py` | Ядро — Python, единый `InvocationService` gate; Rust core, Tokio runtime и typed errors отсутствуют |
| `backends` (HAL/kernels) | `synapse/llm/providers/*`, `synapse/models/registry.py`, `synapse/neural_core/hardware.py` | Нет CUDA/HIP/Metal/Vulkan/Triton/WGSL/Mojo-кернелов, wgpu/WASM/Wasmtime, MLIR/LLVM; есть только read-only `torch` diagnostics |
| `architectures` | `synapse/neural_core/model.py`, `config.py`, `optim.py`, `objectives.py` | 107k-прототип attention+SSM+MoE+value/world; `CoreConfig` flags `rope`, `kv_heads` (GQA), `kv_latent_dim` (MLA-latent), `mtp_steps`, `qk_clip_tau`, MuonClip-style optimizer и Bradley-Terry/MTP/SAE/scaling/GRPO diagnostics; нет learned router, GNN, Vision, Reasoning, Fusion |
| `training` (distributed) | `synapse.training.train_lora`, `synapse/neural_core/growth.py`, `synapse/development/powered_runner.py` | Только single-node LoRA/кандидаты; нет NCCL/RCCL/MPI, distributed/elastic training, Flash Attention, gradient checkpointing, offloading, profiling/kernel selection |
| `cognition` | `synapse/cognition/*`, `synapse/horizon/*`, `synapse/learning/*` | Durable шестивидная память, проекты/чекпоинты/resume, horizon plans на Python+SQLite; Neural Memory и World Model как обучаемые компоненты не реализованы |
| `agents` | `synapse/agents/`, `synapse/taskboard/`, `synapse/neural_core/agents.py`, `synapse/api/agent_runs.py` | Декларативные профили и gated managed agent tasks; нет запускаемых агентов ядра, OS-level desktop control |
| `evolution` | `synapse/cognition/development.py` (`assess_evolution` L1–L5), `synapse/neural_core/self_improvement.py`, `development.py` | `J(a,theta)` не реализован; L4/L5 `research_only`; нет отдельного activation/rollback lifecycle |
| `security` | `synapse/security/*`, `InvocationService`, `docs/architecture/security-controls.md` | Dev-mode auth, Python-level sandbox, in-memory/unkeyed audit chain; нет CVE scan/penetration test, нет Rust-изоляции |
| `sdk` | `synapse/api/routes/*`, `docs/architecture/invocation-service.md`, `product-contract.md` | Только FastAPI/manifest-контракты; PyO3/Maturin SDK и typed cross-language API отсутствуют |
| `benchmarks` | `tests/`, `docs/models/*`, `synapse/development/powered_experiment.py` | Нет cross-backend/kernel benchmarks и профилировщика; powered GPU-run заблокирован owner/budget |
| `tests` | `tests/unit`, `tests/api`, маркеры `-m unit` / `-m api` | Нет Rust/wgpu/kernel tests и hardware-matrix CI; не ослаблять тесты ради зелёного прогона |
| `docs` | `docs/architecture/*`, `docs/handoff.md`, `docs/roadmap.md`, `tasks.md` | Этот файл — roadmap, а не спецификация реализованного кода |

## 2. §10 staged migration: 12 шагов

`[~]` частично, `[ ]` не начато, `[B]` требуется явное разрешение владельца
и/или новый toolchain. Шаги 1–3 частично закрыты Python-прототипом; начиная с 4
— **owner-approval/toolchain-gated**.

| № | Шаг §10 | Что уже сделано | Что остаётся / gate |
|---|---|---|---|
| 1 | Stabilize Python prototype | `[~]` Python/FastAPI, `-m unit`/`-m api`, `InvocationService`, EXPERIMENTAL status | Известный transient full-suite timeout; центральная гипотеза (§58) не доказана |
| 2 | Reference tests/benchmarks | `[~]` `tests/`, `synapse.learning.p117_stats`, `retention_stats`, `docs/models/*`, pre-registered powered-factorial protocol | GPU-run, 4-arm runner, frozen extended A exam — `[B]` owner approval + GPU budget |
| 3 | Design interfaces | `[~]` `ActionManifest`/capabilities/approval/idempotency/audit, `CoreConfig` flags, диагностики `objectives.py` | Stable typed cross-language contracts, learned router — `[ ]` |
| 4 | Rust core | `[ ]` | `[B]` Rust toolchain + явная авторизация владельца; прототип не переписывается |
| 5 | PyO3 bridge | `[ ]` | `[B]` PyO3/Maturin, новая зависимость/сборка |
| 6 | Move profiled hot spots | `[ ]` | `[B]` нужен честный profiler и evidence выигрыша, прежде чем переносить |
| 7 | Hardware backends | `[ ]` | `[B]` CUDA/ROCm/Metal/Vulkan/XPU, kernels, kernel selection — не реализованы |
| 8 | Distributed execution | `[~]` только `docs/architecture/distributed-node-runtime.md` и P1 node slice (mTLS, fenced dispatch) | `[B]` data/tensor/pipeline/expert parallelism, elastic training, NCCL/RCCL/MPI |
| 9 | Agent system / long-term memory | `[~]` `synapse/cognition`, `synapse/horizon`, `synapse/taskboard`, declarative `CoreAgentStore` | `[ ]` learned planner/router, OS-level control, автономные процессы |
| 10 | Controlled evolution | `[~]` owner-approved immutable candidates, `weight_update`, `assess_evolution` L1–L5 | `[B]` отдельный activation/rollback lifecycle; `J(a,theta)` как research-only цель |
| 11 | Consumer-hardware optimization | `[~]` `checkpoint_quantization="int8"` (`compression.py`), bounded `context_pack`, read-only `hardware_report()` | `[ ]` memory budget RAM/VRAM/SSD, offloading, auto batch size, INT4 — исследования |
| 12 | GPU-cluster validation | `[ ]` | `[B]` кластер, бюджет, воспроизводимые отчёты; без этого масштабирование — оценки, не гарантии |

## 3. Аппаратная абстракция и масштабирование

**Предварительный стек (не обязательный список зависимостей, ср. §45):**
Rust как systems language (Tokio, PyO3/Maturin, Burn/Candle, wgpu/WASM/Wasmtime,
MLIR/LLVM), Python/PyTorch для research, C++/CUDA/HIP/Metal/Vulkan/Triton/WGSL/Mojo
для compute kernels. Ни один из этих компонентов в репозитории не подключён;
выбор Rust/бэкендов preliminary.

| Класс HAL | Сегодня | Планируется (research) |
|---|---|---|
| CPU x86/ARM | `platform.machine()`, `logical_cpu_count` в read-only отчёте | SIMD/kernel selection, memory budget |
| NVIDIA CUDA | `cuda_available`, `cuda_device_count`, `device_memory` как диагностика | CUDA kernels, FP8/INT8/INT4, Flash Attention |
| AMD ROCm | нет | HIP kernels, RCCL |
| Apple Metal | `mps_available` как диагностика | Metal kernels |
| Vulkan / Intel XPU | нет | portable compute backend, wgpu/WGSL |

Текущее состояние по железу: read-only доступность `torch` (`torch_available`,
`cuda_available`, `mps_available`), `_dtype_probe` для
`float32/float16/bfloat16/float8_e4m3fn/float8_e5m2/int8/uint8`, bounded heuristic
`recommended` (device/precision/batch_size) в `synapse/neural_core/hardware.py`,
подключённый к read-only `GET /api/v1/neural-core/status`. Это **диагностика**:
она не выбирает бэкенд, не меняет precision, не оффлоадит веса и не запускает
обучение. Обучение кандидатов остаётся CPU/FP32, чекпоинты хранятся в int8
(`checkpoint_quantization="int8"`), `weights_only=True` на загрузке.

Как **исследования будущего**, а не реализованные возможности: FP32/BF16/FP16/FP8/INT8/INT4
policy и диагностики (INT4 отсутствует), динамический budget RAM/VRAM/SSD,
gradient checkpointing, LoRA/QLoRA, offloading, Flash Attention,
data/tensor/pipeline/expert parallelism, auto hardware detection/batch size,
checkpoint/restart, elastic distributed training, profiling/kernel selection.
Классы laptop → multi-GPU → cluster → datacenter — **оценки масштаба, не
гарантии**; стоимость железа и энергии для большого обучения не исчезает от
смены языка или абстракции.

## 4. Модульная гибридная архитектура и Evolution Engine

Две формулы владельца фиксируются как **research-only**, не как реализованный код
и не как «единая формула интеллекта»:

- Модульный гибрид: `h_{t+1}=h_t+sum_i g_i(h_t,s_t)F_i(h_t,s_t)`, где `F_i` —
  Transformer/SSM/MoE/Recurrent/GNN/Neural Memory/World Model/Reasoning/Fusion,
  а `g_i` — learned router. Реализованы только attention, gated SSM, sparse MoE,
  value/world heads; learned router и большинство `F_i` отсутствуют.
- Цель Evolution Engine: `J(a,theta)=L_task+λ1C_compute+λ2C_memory+λ3L_regression+λ4C_latency`.
  Это шаблон multi-objective цели; оптимизатора архитектуры, автоматического
  выбора `a` и измерения `C_latency`/`C_compute` в коде нет.

**Separation of concerns.** Trusted core — `InvocationService` с `ActionManifest`,
capabilities, approval, idempotency, `invocation_receipt` и audit; он не
переписывается и не обходится встроенными инструментами новых runtime'ов.
Experimental контур — архитектурные flags `CoreConfig`, диагностики и
иммутабельные кандидаты `.synapse/neural_core/versions/<version_id>/` с
`checkpoint.pt`, `manifest.json`, SHA-256, `activated_pointer: null`. Мутации
`neural_core/train`, `neural_core/self_improve`, `neural_core/replicate`,
`neural_core/self_develop` требуют `owner_approved` (fail-closed), risk 4,
`requires_approval=True`, `idempotency_required=True`; результат содержит
`weight_update`, `base_version`, `base_checkpoint_sha256`,
`parent_checkpoint_unchanged`, `improvement_status`. Старые версии сохраняются для
сравнения, но **отдельного activation/rollback endpoint нет**: откат — это выбор
предыдущего кандидата оператором, а не автоматическая процедура.

Контролируемые experiment с rollback означают отделение experimental компонентов
от trusted core: L4/L5 в `assess_evolution` всегда `blocked`/`research_only`,
фонового цикла самоизменения в `AutonomyLoop` нет, **автономного
self-modification доверенного ядра нет**, базовые/`Qwen/Qwen3-1.7B` веса и
`init_adapter_path`-родитель не изменяются.

## 5. Честные ограничения

- Единой формулы/теоремы интеллекта нет; `h_{t+1}` и `J(a,theta)` — research
  формулировки; scaling laws эмпиричны и используются только как диагностический
  fit на собственных точках.
- Нет доказательств reasoning, retention или обобщения; отрицательные и
  незначимые retention-результаты зафиксированы в `docs/handoff.md` и
  `docs/models/*`; pre-registered α/min-effect/n, holdout без tuning'а и
  multiplicity (`synapse.learning.p117_stats`, `retention_stats`) обязательны.
- Собственное ядро — **107 073 параметра**, byte-level прототип, обучение в
  тестах 1–3 шага; нет 50–300M core, активации, promotion, serving.
- Нет Rust/CUDA/HIP/Metal/Vulkan/Triton/MLIR/WASM/NCCL/RCCL/MPI/SafeTensors/GGUF
  бэкендов, нет distributed training, нет OS-level desktop control, нет
  Docker/production smoke; `EXPERIMENTAL`, не COMPLETE, не AGI.
- Без разрешения владельца не меняются base/revision, `Qwen/Qwen3-1.7B`,
  `70d244cc…` / SHA256 `693978c7…0169b`, `tie_word_embeddings`, активные
  adapters; **no new deps** и никаких новых toolchain'ов сейчас.

## Проверка / следующий шаг

Эта заметка — только документация: тесты не запускались, код не менялся,
evidence ниже не заявлено. Минимальный **Python-only** срез, совместимый с
`AGENTS.md`:

1. Read-only hardware capability report: расширить `hardware_report()` и его
   вывод в `GET /api/v1/neural-core/status` (без выбора бэкенда, без записи
   состояния, без новых зависимостей) + docs по честным границам диагностики.
2. Reference benchmarks на уже собранных evidence (`docs/models/*`,
   `powered_experiment.py` pre-registration) без GPU-прогонов и без tuning'а на
   holdout; результаты описывать с multiplicity и power.
3. Документационные уточнения интерфейсов (шаг 3 §10): manifest/контракты и
   граница trusted core ↔ experimental candidates.

При появлении кода — обычные проверки из `AGENTS.md`
(`pytest -q -m unit`, `pytest -q -m api`, `black --check`, `flake8 --select=F`),
без удаления/ослабления тестов. **Rust crate + PyO3/Maturin bridge (шаги 4–5),
новые бэкенды и распределённое выполнение требуют явной авторизации владельца,
нового toolchain'а и отдельного плана срезов**; до этого они остаются PLANNED, а
центральное доказательство (§58) не подменяется переписыванием прототипа на Rust.
