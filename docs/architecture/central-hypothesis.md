# Центральная целевая гипотеза проекта

**Статус:** предложенная исследовательская гипотеза, **не** установленная
математическая закономерность и не доказательство интеллекта. EXPERIMENTAL,
без заявлений AGI / COMPLETE / industrial readiness. Сохраняются ограничения
`AGENTS.md`: малые срезы, **no new deps**, без ослабления тестов, честные
отрицательные результаты, отчёт владельцу по-русски.

## Формулировка

Владелец предложил целевую функцию развития собственного ядра:

\[
\max_{\theta,a} \frac{Q(\theta,a)\cdot R(\theta,a)}{C(\theta,a)}
\]

где:

- \(Q(\theta,a)\) — качество решения задач (не сведено к одному loss);
- \(R(\theta,a)\) — сохранение ранее приобретённых знаний (retention);
- \(C(\theta,a)\) — вычислительные затраты (compute/memory/latency);
- \(\theta\) — веса нейросети, \(a\) — её архитектура.

Это **целевая гипотеза**, которую надо проверять, а не теорема. Проверка её
(в духе §58 `tasks.md`: сначала центральное доказательство, потом расширение)
могла бы стать центральной научной задачей проекта.

## Соотношение с уже реализованными формулами

| Формула | Статус в Synapse |
|---|---|
| \(P(x)=\prod_t P(x_t\mid x_{<t})\), causal cross-entropy | математическое тождество/стандартная цель, реализована в `model.forward` |
| \(L(N,D)=E+A/N^\alpha+B/D^\beta\), \(L(C)=aC^b+c\) | **эмпирические** scaling laws; в `objectives.py` только stdlib-fit диагностика по шагам одного tiny-прогона |
| \(J(a,\theta)=L_{task}+\lambda_1C_{compute}+\lambda_2C_{memory}+\lambda_3L_{regression}+\lambda_4C_{latency}\) | bounded **диагностика** в `evolution.py` (`evolution_objective`), не процедура принятия архитектуры |
| \(\max_{\theta,a} Q\cdot R / C\) | **целевая гипотеза проекта**, не реализована как оптимизатор; проверка требует отдельного экспериментального протокола |

Различия принципиальны: аддитивная \(J\) смешивает разнородные единицы и
честно помечена как диагностика; мультипликативная \(Q\cdot R/C\) предполагает,
что качество и retention компенсируют друг друга и делятся на стоимость. Ни
одно из этих предположений не доказано. \(Q\) и \(R\) для общего интеллекта
не имеют общепринятой операционализации; \(C\) объединяет FLOPs, память и
задержку разных устройств. Поэтому численный «скор» по манифесту кандидата
не является проверкой гипотезы.

## Что измеряется сегодня (честно)

Read-only инженерные прокси в `synapse/neural_core/`:

- `validation_before/after.loss`, `step_history` → частичный суррогат \(Q\)
  только для задачи «предсказание следующего байта» на синтетическом tiny-корпусе;
- `validation_loss_improved`, `weight_update.relative_l2_delta` →
  эвристический суррогат \(R\) (не поведенческий retention-экзамен);
- `steps * parameter_count`, `checkpoint_bytes`, `hardware_report()`,
  `duration_ms` (если есть) → прокси \(C\), **не** измеренные FLOPs/VRAM;
- `evolution_objective`/`compare_candidates` (`evolution.py`) и
  `GET /api/v1/neural-core/evolution/report` → ранжирование кандидатов по
  диагностическому \(J\), без acceptance/активации/промоушена;
- `scripts/neural_core_baseline.py` (операторский CLI, проверен) →
  воспроизводимый **tiny-run** отчёт: validation loss/perplexity/throughput,
  кривая потерь, hardware-диагностика. Фактический результат первого прогона
  (`--steps 3 --verified-examples 8 --rejected-examples 2`, seed 42):
  `val_loss(mean CE)=12.295184`, `perplexity≈218640`, `next-byte accuracy=0.0`,
  `validation_before/after = 12.702576 / 12.546572`, 3.81 s, 0.79 steps/s,
  int8-сжатие ×1.72. 6-шаговый прогон аудита: `mean_cross_entropy=12.152993`
  (хуже `ln(259)≈5.557`), `next_byte_accuracy=0.0`,
  `validation_loss_improved=True`, `relative_l2_delta=0.002409`. Это честный
  отрицательный/шумный результат tiny диагностики, **не** доказательство
  \(Q\), \(R\) или масштабируемости; открытые проблемы перечислены в
  `docs/architecture/neural-core-audit.md`.

## Что потребовалось бы для реальной проверки

1. Зафиксировать операциональные определения \(Q\) (задачи/метрики), \(R\)
   (независимый holdout на ранее приобретённом навыке A после обучения B),
   \(C\) (нормализованный compute/память/latency на одном устройстве).
2. Pre-registered \(\alpha\), минимальный эффект, \(n\),/power; sealed exam
   без tuning'а на holdout; multiplicity через `apply_global_holm`,
   `mcnemar_exact`, `wilson`, `retention_power_report` (уже есть в
   `synapse/learning/`, без scipy).
3. Equal compute/data/seed сравнение Dense Transformer, +MoE, SSM,
   Transformer+SSM, hybrid с learned routing, AdamW vs MuonClip, MTP vs без:
   1M → 10M → 50M → 150–300M при наличии GPU-бюджета и явного owner approval.
4. Независимая оценка, проверка регрессий/безопасности, подтверждение
   владельцем, отдельный activation/rollback lifecycle. Сейчас его нет.
5. Отчёт: фактические кривые потерь, аппаратные бенчмарки, сравнение
   архитектур, честный список ограничений; отрицательный/противоречивый
   результат публикуется как отрицательный.

Ни один из пунктов 3–5 для собственного ядра **не выполнен**; ранее в
проекте были честно отрицательные/противоречивые retention-результаты на
других траекториях, и powered GPU-факториал остаётся owner-blocked.

## Границы и совместимость

- Единый `InvocationService` gate, capability intersection, approval binding,
  idempotency, аудит и deny-by-default сохраняются.
- Обучение/развитие — только owner-approved immutable candidate versions;
  нет активации, промоушена, изменения promotion gate, правки базовых/Qwen
  весов, скрытого фонового самообучения.
- Additive флаги stage‑3 по умолчанию выключены: 107 073 параметра,
  int8-формат чекпоинтов и прежние ключи манифеста сохранены.
- Диагностики ≠ полноценные алгоритмы обучения; пройденные тесты ≠
  доказательство интеллектуальных способностей; scaling laws ≠ теорема;
  единой формулы интеллекта нет; глобальный минимум и неограниченное
  самообучение без деградации не гарантируются.

## Проверка / следующий шаг

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests\unit\test_neural_core_evolution.py tests\api\test_neural_core_evolution_api.py tests\unit\test_neural_core_training_engine.py
.\.venv\Scripts\python.exe -m pytest -q tests\unit\test_neural_core_training.py tests\unit\test_neural_core_stage3_growth.py
.\.venv\Scripts\python.exe scripts\neural_core_baseline.py --steps 3 --verified-examples 8 --rejected-examples 2
```

Реестр рисков владельца и заморозка расширения функциональности —
`docs/architecture/risk-register.md`.

Связанные документы: `docs/architecture/neural-core-audit.md`,
`docs/architecture/training-engine.md`, `docs/architecture/evolution-engine.md`,
`docs/architecture/risk-register.md`,
`docs/architecture/hybrid-core-approaches.md`,
`docs/architecture/universal-compute-platform.md`, `docs/handoff.md`,
`docs/architecture/current-state.md`.
