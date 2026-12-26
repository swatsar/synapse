# Phase 11 — pre-registration экспериментов P1–P5

**Статус:** зафиксировано до запуска resource-heavy прогонов (2026-12-26).
**Бюджет:** владелец подтвердил режим «~60–90 мин GPU» на RTX 3060 12.8 GB.
**Гипотеза Phase 10** `max_{θ,a} Q(θ,a)·R(θ,a)/C(θ,a)` остаётся недоказанной;
этот документ не меняет базовую модель, активные адаптеры и security-механизмы.
Все обученные модели — изолированные кандидаты в памяти/внешнем каталоге;
артефакты и чекпоинты пишутся только вне репозитория.

## 0. Общие правила

- Окружение: Python 3.12.10, torch 2.8.0+cu126, CUDA доступна, `dtype=float32`,
  без mixed precision/offloading/distributed/новых зависимостей.
- Токенизатор: byte-level `ByteTokenizer` (vocab 259), `max_seq_len=128`.
- Оптимизатор: AdamW, `weight_decay=0.01`, `grad_clip=1.0`, линейный warmup +
  cosine decay до `min_lr_ratio=0.1` (если не указано иное).
- Seed фиксирует инициализацию модели и порядок данных.
- Единая статистика: `synapse.learning.retention_stats` (`holm_bonferroni`,
  `apply_global_holm`), `synapse.learning.p117_stats.wilson_interval`,
  точный paired sign-flip permutation test и paired bootstrap CI (stdlib, без scipy).
- При малом `n` seeds (2–6) тесты имеют дискретную минимальную достижимую
  p-value; незначимые/отрицательные результаты публикуются как есть.
- `TinyStories`/`WikiText-2` прогоны — bounded local subsets официальных
  сплитов, не полный официальный benchmark-протокол. Локальные synthetic-задачи
  имеют статус `LOCAL_IMPLEMENTATION_NOT_OFFICIAL_HARNESS`.
- Pre-registered primary metric: token-weighted held-out cross-entropy (CE,
  nats/token); дополнительные метрики — PPL, bits/byte, next-byte accuracy,
  top-5 accuracy, loss curves, grad_norm, logits stats, tokens/s, wall-clock,
  peak VRAM/RSS, `6*P*D` FLOPs proxy и SHA-256 чекпоинтов.

## 1. P1 — reproducible real/synthetic LM runs

### Данные
- **TinyStories V2 GPT-4** (`roneneldan/TinyStories`, revision
  `f54c09fd23315a6f9c86f9dc80f725de7d8f9c64`, license `cdla-sharing-1.0`):
  первые 2,000,000 байт официального train (HTTP Range) → hash-дедупликация и
  детерминированный split документов 85/15 (seed 42) на train/validation;
  первые 2,000,000 байт официального valid — held-out test (только финальная
  оценка, без выбора гиперпараметров). Это bounded local subset.
- **WikiText-2 raw** (`Salesforce/wikitext`, revision
  `b08601e04326c79dfdd32d625aee71d232d685c3`, license `cc-by-sa-3.0 OR gfdl`):
  официальные train/validation/test; для bounded-прогона train ограничен
  первыми 2,000,000 символов, validation и test — первыми 1,000,000 символов.
- **Synthetic procedural docs** (`make_synthetic_lm_documents(seed=7,count=3000)`):
  hash split 80/10/10 (seed 42). Проверка memorization vs generalization.
- Утечка: `split_documents_no_leakage` проверяет 0 hash-overlap; официальные
  splits WikiText-2 не смешиваются; test не используется для настройки.

### Протокол
- `batch_size=128`, `seq_len=128`, `learning_rate=1e-3`, `grad_clip=1.0`,
  `weight_decay=0.01`, eval `max_chunks=256`; `logit_every=10`.
- **TinyStories**: seeds `[11, 12]`, 120 шагов (warmup 12); arms:
  `core_107k` (107,073), `core_1m` (1,000,249), `dense_107k` (h=333, 107,035),
  `dense_1m` (h=4937, 1,000,211).
- **WikiText-2**: seeds `[11, 12]`, 100 шагов (warmup 10); те же 4 arms.
- **Synthetic**: seed `[31]`, 60 шагов (warmup 6); arms `core_107k`,
  `dense_107k`. Для `core_107k` реальный запуск выполняется как 30 шагов +
  checkpoint + resume ещё 30 шагов на том же 60-шаговом LR-горизонте; результат
  сверяется с uninterrupted прогоном (checkpoint/resume evidence).
- Baselines на тех же eval-сплитах: uniform (ln 259), unigram и bigram
  (smoothing 0.1, bigram считает переходы только внутри чанков).

### Гипотезы/критерии P1
- P1 — descriptive/engineering: подтвердить finite loss/grad, падение train и
  held-out CE относительно baselines, корректный resume, собрать кривые и
  стоимость. Никакое превосходство 1M над 107K или core над Dense не
  заявляется без отдельного статистического теста (P3).

## 2. P2 — mandatory local tasks и real text benchmarks

- Локальные byte-level задачи (статус `LOCAL_IMPLEMENTATION_NOT_OFFICIAL_HARNESS`):
  `mqar`, `copy`, `selective_copy`, `associative_recall`, `induction`,
  `modular_arithmetic` (последняя с disjoint train/eval парами `(a,b)`).
- Модель: `SynapseHybridCore(DEFAULT_CORE_CONFIG)` (107,073).
- Seeds `[401, 402]`; 150 шагов на задачу; `batch_size=64`,
  `seq_len=spec.seq_len` (7–35), `learning_rate=3e-3`, warmup 15,
  cosine `min_lr_ratio=0.1`, `weight_decay=0.01`, `grad_clip=1.0`.
- Eval: 256 примеров, фиксированные eval-seeds `12345 + task_offset*101`,
  batch 64; метрики CE/PPL/bits-per-target, next-byte accuracy,
  exact-match accuracy.
- Baselines: uniform, empirical answer-unigram, context→answer bigram
  (`num_train_examples=1024`, `num_eval_examples=256`, seeds 777/888).
- TinyStories и WikiText-2 результаты берутся из P1 (те же splits/metrics).
- Второй этап (BabyLM, BLiMP, RULER, LongMemEval, BFCL): только проверенные
  metadata (source/license/commit/methodology) со статусом
  `verified_not_run`; локальные замены никогда не называются официальными
  результатами.

## 3. P3 — controlled architecture competition

- 5 реальных trainable arms из `synapse.neural_core.architectures`:
  `dense_transformer` (h=333, 107,035), `transformer_moe` (experts=4,
  h=82, 106,737), `ssm` (h=356, 107,081), `transformer_ssm` (h=260,
  107,177), `synapse_hybrid` (107,073). Одинаковые dim=48, layers=2, heads=4,
  max_seq_len=128, vocab/head/value/world losses, без padding-параметров.
- Данные: TinyStories train/validation chunks из P1 (одинаковый поток для
  каждого seed и каждой arm); seeds `[101..106]` (n=6); 80 шагов,
  `batch_size=128`, `seq_len=128`, `learning_rate=1e-3`, warmup 8,
  `min_lr_ratio=0.1`, `weight_decay=0.01`, `grad_clip=1.0`.
- Равенство: одинаковые параметры (±0.032% отклонение), одинаковые токены
  (80×128×127 = 1,300,480 supervised tokens на arm/seed), одинаковые
  инициализационные seed-потоки, одинаковый `6*P*D` proxy. Фактическое
  wall-clock/throughput различие фиксируется честно (SSM-цикл медленнее
  Dense при том же объёме).
- Primary hypothesis **H3a**: held-out CE `synapse_hybrid` <
  `dense_transformer`; two-sided paired exact sign-flip, α=0.05,
  pre-registered min effect = 0.05 nats, n=6 (минимальная достижимая
  two-sided p = 0.03125). Заявление о превосходстве допускается только при
  p<0.05 и средней разности ≥0.05 nats; иначе честно «не подтверждено /
  недостаточно мощности».
- Secondary exploratory **H3b**: описательное сравнение всех 5 arms
  (mean±std, paired differences, bootstrap CI); 4 контраста против dense
  с Holm-поправкой (`holm_bonferroni`), но без claims при n=6.
- **H3c**: все 5 arms реальны, без stub-модулей, finite loss/grad, logits.

## 4. P4 — continual learning A → B → C

- Задачи: `modular_arithmetic` → `copy` → `associative_recall`; 60 шагов на
  задачу (всего 180), `batch_size=64`, padded `seq_len=27`, модель 107K,
  `learning_rate=3e-3`, warmup 18, cosine `min_lr_ratio=0.1`,
  `weight_decay=0.01`, `grad_clip=1.0`.
- Arms: `sequential`, `joint` (равномерная round-robin mixture), `replay`
  (50% текущей задачи + 50% replay предыдущих, детерминированно).
  Одинаковые optimizer steps и total input tokens; task exposure
  фиксируется и различается у replay по определению.
- Eval: на границах 0/60/120/180, 256 примеров на задачу, фиксированные
  eval-seed `9001 + task_offset*101`; seeds `[201,202,203]`.
- Метрики: per-task accuracy/CE matrix, average accuracy, forgetting,
  backward transfer, forward transfer proxy, retention, mean CE,
  learning efficiency (CE reduction и accuracy per 1M input tokens).
- Статистика: paired exact sign-flip по seeds (n=3, min two-sided p=0.25),
  mean±std и bootstrap CI; выводы только описательные/underpowered.

## 5. P5 — controlled growth 107K → 1M

- Конфигурации: source `CoreConfig()` 107,073 → target
  `CoreConfig(dim=48,layers=2,heads=4,max_seq_len=128,experts=4,expert_hidden=1215,top_k=1)`
  1,000,249; расширение только expert hidden 64→1215, top-left copy,
  новые координаты zero-padded (точное сохранение функции SiLU MLP).
- Данные: TinyStories train/validation chunks из P1; test — official valid
  prefix (held-out, только финальная оценка); seeds `[301,302]`.
- `pretrain_steps=60`, `continuation_steps=60`, `batch_size=128`,
  `seq_len=128`, `learning_rate=1e-3`, warmup 6 на фазу, cosine min 0.1,
  `weight_decay=0.01`, `grad_clip=1.0`, eval_every=20, eval max_chunks=256.
- Arms:
  - `expand_transfer`: 107K фаза 1 → expand+transfer → 1M фаза 2;
  - `1m_scratch`: 1M обе фазы (120 шагов);
  - `107k_continued`: 107K обе фазы (120 шагов).
  Фаза 2 использует один и тот же stream offset 60 и одинаковый seed для
  всех arm; суммарные supervised tokens равны.
- Проверки/гипотезы:
  - **H5a** (детерминированная): немедленное сохранение функции после
    expansion (max abs logit diff ≤ 1e-6, eval CE diff ≤ 1e-6).
  - **H5b**: expanded arm тратит меньше суммарного compute (`6*P*D` proxy и
    wall-clock), чем 1M scratch, при равных токенах.
  - **H5c**: final held-out CE expanded ≤ scratch; n=2, только описательно,
    exact sign-flip p≥0.5 — inferential claim невозможен, фиксируем как
    underpowered/exploratory.
  - **H5d** (retention): immediate CE expanded == final phase-1 CE 107K
    (в пределах 1e-6); кривые и convergence steps до target CE scratch.

## 6. Бюджет и остановка

Оценка по замерам RTX 3060 (batch 128×128): core_107k ≈0.95 с/шаг,
core_1m ≈0.88 с/шаг, dense_107k ≈0.05 с/шаг; локальные задачи ≈0.12–0.30 с/шаг;
continual ≈0.25 с/шаг.

| Stage | Оценка GPU | Факт (заполняется после прогона) |
|---|---:|---:|
| P1 | ~16 мин | TBD |
| P2 | ~7 мин | TBD |
| P3 | ~22 мин | TBD |
| P4 | ~8 мин | TBD |
| P5 | ~12 мин | TBD |
| Итого | ~65 мин (лимит 60–90) | TBD |

Остановка: при превышении 90 мин суммарного GPU/процессного времени новые
тяжёлые этапы не запускаются; уже полученные результаты публикуются с
фактическим покрытием и честными ограничениями. Сбои/non-finite не
скрываются.
