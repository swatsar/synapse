# 🧠 Synapse — Distributed Cognitive Agent Platform

[![PyPI version](https://badge.fury.io/py/synapse-agent.svg)](https://badge.fury.io/py/synapse-agent)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-blue.svg)](https://www.python.org/)
[![License](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Tests](https://img.shields.io/badge/Tests-166%20files-brightgreen.svg)](tests/)
[![Pre-Production](https://img.shields.io/badge/Status-Pre--Production-orange)](docs/production-readiness.md)
[![Protocol](https://img.shields.io/badge/Protocol-v1.0-orange.svg)](SPECIFICATION.md)

**Synapse** — платформа автономных агентов в стадии pre-production. Подтверждённые возможности и ограничения перечислены в [production-readiness.md](docs/production-readiness.md); неподтверждённые executor, training и promotion сценарии не выдаются за готовые.

> **v3.4.1** — в репозитории есть рабочие контуры security boundaries, isolated worker, provider registry, runtime container и web UI. Статус отдельных acceptance-критериев и блокеры (credentials/GPU/CLI/full-suite) ведутся в [production-readiness.md](docs/production-readiness.md).

---

## 📖 О проекте

**Synapse** — платформа автономных агентов с 8-шаговым когнитивным циклом, capability-based security, 4-уровневой моделью доверия к коду и поддержкой распределённого выполнения. Агенты умеют самостоятельно планировать, создавать новые навыки, откатываться на стабильные чекпоинты и работать в кластере.

Платформа построена на синтезе двух архитектурных парадигм: модульности OpenClaw и рекурсивного саморазвития Agent Zero.

### Ключевые возможности

| Возможность | Описание |
|-------------|----------|
| 🧬 **Саморазвитие** | Создание новых навыков через LLM + автотестирование + 6-статусный lifecycle |
| 🛡️ **4-Level Execution Trust Model** | Trusted → Verified → Unverified → Human-Approved с разной степенью изоляции |
| 🔐 **Capability-Based Security** | Токены доступа с wildcard scope, TTL и CapabilityScope enum |
| 🔄 **Checkpoint/Rollback** | Сохранение состояния перед каждым действием |
| 🌐 **Распределённое выполнение** | Кластер узлов с детерминированным планировщиком |
| 🔍 **Zero-Trust Fabric** | Верификация каждого узла (Phase 8) |
| 📊 **Полный аудит** | Каждое действие логируется с `protocol_version` |
| 🖥️ **Кроссплатформенность** | Адаптеры для Windows, Linux, macOS |
| 🔗 **Интеграции** | LangChain, LangGraph, LangSmith, AutoGPT, Agent Zero, OpenClaw, Anthropic, Claude Code, Codex, Browser-Use |

---

## 🚀 Быстрый старт

### Предварительные требования

- Python 3.11+
- 4 GB RAM (8 GB рекомендуется)
- Docker (для production)

### Установка из исходников

```bash
git clone https://github.com/swatsar/synapse.git
cd synapse
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
cp .env.example .env               # заполните ключи LLM
```

### Запуск (локально)

```powershell
# Задайте каталог, внутри которого разрешено чтение файлов.
$env:SYNAPSE_WORKSPACE_ROOT = "F:\synapse-main"
# Локальные данные: история интерфейса и память агента (каталоги создаются автоматически).
$env:SYNAPSE_UI_DB_PATH = "$PWD\.synapse\workspace.sqlite3"
$env:SYNAPSE_DB_PATH = "$PWD\.synapse\memory.sqlite3"
$env:SYNAPSE_VECTOR_DIR = "$PWD\.synapse\vectors"
# API-сервер + Web dashboard (только на этом компьютере)
python -m synapse.main --port 8000

# Dashboard: http://127.0.0.1:8000/

# Проверка здоровья
curl http://localhost:8000/health
```

Веб-интерфейс сохраняет сессии, сообщения, задачи и этапы выполнения в SQLite. В нём можно выбрать файл из `SYNAPSE_WORKSPACE_ROOT`, запустить чтение, наблюдать за восемью этапами цикла, повторить задачу и экспортировать историю в JSON. Без ключей LLM доступен встроенный локальный планировщик и навык чтения файлов; неподдерживаемые действия возвращают ошибку, а не имитируют выполнение. При обычном запуске на `127.0.0.1` ключ доступа не нужен. При сетевом запуске задайте `SYNAPSE_API_KEY` и передайте ключ пользователям сервера. Для защищённого доступа через прокси или туннель на loopback используйте `--require-api-key`.

### Запуск через Docker

```bash
cp .env.example .env
docker-compose -f docker/docker-compose.yml up -d
curl http://localhost:8000/health
```

---

## 🏗️ Архитектура

```
synapse/
├── core/                    # Оркестратор, security, checkpoint, determinism, audit
├── agents/                  # Planner, Critic, Developer, Forecaster, Guardian
│   ├── runtime/             # Базовый агент с когнитивным циклом
│   └── supervisor/          # Управляющий агент
├── skills/                  # Навыки: base, builtins, dynamic registry, lifecycle
│   ├── builtins/            # read_file, write_file, web_search
│   └── dynamic/             # 6-статусный реестр (GENERATED→ARCHIVED)
├── security/                # ExecutionGuard, CapabilityManager, MemorySeal
├── governance/              # CapabilityPolicyEngine, реестр capabilities
├── zero_trust/              # Identity, attestation, policy, enforcement (Phase 8)
├── llm/                     # LLMRouter с fallback, priority и timeout
├── memory/                  # MemoryStore (SQL) + VectorStore (SQLite + BM25)
├── environment/             # Кроссплатформенный слой: adapters/{windows,linux,macos}
├── transport/               # Channel, Message, Protocol
├── connectors/              # Telegram, Discord, REST
├── control_plane/           # ClusterManager, Scheduler, OrchestratorMesh
├── integrations/            # Human-in-the-loop, Code Generator, RAG, Browser
├── observability/           # Logger, Exporter (Prometheus), TraceClient
├── api/                     # FastAPI app, routes, middleware, storage
└── ui/                      # Web dashboard (HTML), Configurator
```

### Когнитивный цикл агента (8 шагов)

Реализация спецификации: Восприятие → Воспоминание → Планирование → Безопасность → Действие → Наблюдение → Оценка → Обучение

```
1. PERCEIVE   ← InputEvent от коннекторов (Telegram, Discord, REST)
2. RECALL     ← Memory retrieval (vector + SQL)
3. PLAN       ← ActionPlan через LLM + DeterministicPlanner
4. SECURITY   ← CapabilityManager.check_capabilities() + risk assessment
5. ACT        ← ExecutionGuard → Skill execution в sandbox/subprocess/container
6. OBSERVE    ← Результат + метрики
7. EVALUATE   ← CriticAgent оценивает качество
8. LEARN      ← Memory consolidation + self-improvement
```

---

## 🔒 Безопасность

### 4-уровневая модель доверия к коду (Execution Trust Model)

| Trust Level | Isolation | Описание | Права доступа |
|-------------|-----------|----------|---------------|
| `trusted` | subprocess | Встроенные навыки ядра | Полный доступ в рамках capability-токенов |
| `verified` | subprocess | Прошли автотесты + AST-анализ | Ограничен заявленными capabilities |
| `unverified` | sandbox | Только что сгенерированы LLM | Только вычисления, нет I/O |
| `human_approved` | subprocess | Одобрены пользователем после код-ревью | Расширенный доступ по запросу |

### Многоуровневая защита

1. **Sandbox Layer** — строгая изоляция для ненадёжного кода (нет сети, файлов, процессов)
2. **Capability Tokens** — wildcard-scope токены с TTL (`fs:read:/workspace/**`)
3. **CapabilityScope Enum** — `FILESYSTEM_READ`, `FILESYSTEM_WRITE`, `NETWORK_HTTP`, `PROCESS_SPAWN`, `DEVICE_IOT`, `SYSTEM_INFO`
4. **ExecutionGuard** — проверка capabilities перед каждым действием
5. **Policy Engine** — YAML-конфигурации политик безопасности
6. **Human-in-the-Loop** — одобрение для risk_level ≥ 3
7. **Zero-Trust Fabric** — верификация узлов кластера (Phase 8)
8. **AuditMechanism** — полное логирование с `event_type`, `agent_id`, `timestamp`

---

## 📦 Зависимости

Версии для установки закреплены в `requirements.txt` и `pyproject.toml`. Обе проверки Safety сверяют отчёт со всеми прямыми зависимостями и требуют ноль пропущенных записей.

Семантическая память хранит новые коллекции в `synapse_vectors.sqlite3` при заданном каталоге. Без каталога документы остаются в памяти процесса. Поиск использует косинусное сходство для векторов одной модели и BM25 для документов без совместимого вектора. Фильтр `where` поддерживает равенство по полям метаданных. Поиск рассчитан на небольшие коллекции.

При переходе с ChromaDB сохраните прежний каталог и повторно проиндексируйте исходные документы. Synapse не читает и не изменяет старую базу автоматически. Установка из нового манифеста не удаляет уже установленные пакеты. Для чистого развёртывания создайте новое окружение.

| Пакет | Версия | Назначение |
|-------|--------|------------|
| `fastapi` | 0.168.5 | REST API |
| `pydantic` | 2.14.4 | Валидация данных |
| `litellm` | 1.115.1 | LLM abstraction (100+ провайдеров) |
| `uvicorn` | 0.58.0 | ASGI сервер |
| `sqlalchemy` | 2.1.10 | ORM |
| `aiosqlite` | 0.22.1 | SQLite async |
| `sqlite3` | Python | Косинусный поиск по векторам и поиск BM25 |
| `redis` | 8.2.1 | Cache (краткосрочная память) |
| `asyncpg` | 0.32.0 | PostgreSQL async (долговременная) |
| `prometheus-client` | 0.27.0 | Метрики |
| `structlog` | 26.1.0 | Структурированные логи |

---

## 🧪 Тестирование

```bash
# Все тесты
pytest tests/ -v

# По маркеру
pytest -m unit -v
pytest -m security -v
pytest -m phase8 -v

# С coverage
pytest --cov=synapse --cov-report=term-missing
```

---

## 📊 Статус фаз

| Фаза | Статус | Описание |
|------|--------|----------|
| Phase 1 — Core Skeleton | ✅ Complete | Оркестратор, модели, базовые навыки |
| Phase 2 — Execution & Security | ✅ Complete | Capability security, ExecutionGuard, изоляция |
| Phase 3 — Perception & Memory | ✅ Complete | Коннекторы, MemoryStore, RAG |
| Phase 4 — Self-Evolution | ✅ Complete | Lifecycle навыков, Developer/Critic агенты |
| Phase 5 — Reliability & Observability | ✅ Complete | Checkpoint/Rollback, Prometheus, logging |
| Phase 6 — Deterministic Runtime | ✅ Complete | Детерминированное выполнение, Replay |
| Phase 7 — Control Plane | ✅ Complete | Cluster, Scheduler, OrchestratorMesh |
| Phase 7.1 — Orchestrator Control | ✅ Complete | OrchestratorControlAPI |
| Phase 7.2 — Ecosystem Layer | ✅ Complete | DomainPacks, Marketplace, API Gateway |
| Phase 8 — Zero-Trust Fabric | ✅ Complete | Identity, attestation, policy, enforcement |

---

## 📚 Документация

| Документ | Описание |
|----------|----------|
| [INSTALLATION](docs/user/installation.md) | Подробная установка |
| [QUICKSTART](docs/user/quickstart.md) | Старт за 5 минут |
| [CONFIGURATION](docs/user/configuration.md) | Все параметры конфигурации |
| [API Reference](docs/API_REFERENCE.md) | REST API эндпоинты |
| [SECURITY](docs/user/security.md) | Модель безопасности |
| [ARCHITECTURE](ARCHITECTURE.md) | Архитектура платформы |
| [TROUBLESHOOTING](docs/user/troubleshooting.md) | Решение проблем |
| [TDD Guide](docs/TDD.md) | TDD-процесс разработки |
| [CHANGELOG](CHANGELOG.md) | История изменений |
| [ROADMAP](docs/roadmap.md) | План развития |

### Интеграционные спецификации

| Документ | Описание |
|----------|----------|
| [LangChain](docs/integrations/LANGCHAIN_INTEGRATION.md) | LLM Router + Chains, SequentialChain, ParallelChain, RouterChain |
| [LangGraph](docs/integrations/LANGGRAPH_INTEGRATION.md) | State Graph, graph compilation, checkpoint integration |
| [LangSmith](docs/integrations/LANGSMITH_SDK_INTEGRATION.md) | Tracing + Observability, LLMEvaluator, span hierarchy |
| [Browser-Use](docs/integrations/BROWSER_USE_INTEGRATION.md) | Browser Automation, navigation, screenshots, form filling |
| [Claude Code](docs/integrations/CLAUDE_CODE_INTEGRATION.md) | Code Generation, AST security scan, multi-language templates |
| [OpenAI Codex](docs/integrations/CODEX_INTEGRATION.md) | Codex Integration, code completion, refactoring |
| [AutoGPT](docs/integrations/AUTOGPT_INTEGRATION.md) | AutoGPT Patterns, GoalManager, hierarchical sub-goals |
| [Anthropic Patterns](docs/integrations/ANTHROPIC_PATTERNS_INTEGRATION.md) | Anthropic Patterns, ToolDefinition, tool use API compat |
| [Agent Zero](docs/integrations/AGENT_ZERO_INTEGRATION.md) | Agent Zero Patterns, PromptManager, versioned templates |
| [OpenClaw](docs/integrations/OPENCLAW_INTEGRATION.md) | OpenClaw Integration, VectorMemoryStore, ChromaDB + SHA-512 fallback |

---

## 🤝 Вклад в проект

```bash
git clone https://github.com/swatsar/synapse.git
git checkout -b feature/my-feature
# ... изменения ...
pytest tests/ -v && flake8 synapse/
git commit -m "[Feature] Describe your change"
git push origin feature/my-feature
```

---

## 📄 Лицензия

MIT License — см. [LICENSE](LICENSE).

---

## 👤 Автор

**Евгений Савченко** — [evgeniisav@gmail.com](mailto:evgeniisav@gmail.com) · [@swatsar](https://github.com/swatsar)

---

**Версия:** 3.4.1 | **Protocol:** 1.0 | **Spec:** 3.1 | **Статус:** Pre-production (см. `docs/production-readiness.md`)
