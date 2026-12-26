# Phase 11 — Neural Genesis & Experimental Validation (фактический отчёт P0–P5)

**Статус:** EXPERIMENTAL, честный промежуточный отчёт. **Не COMPLETE, не AGI,
не доказательство интеллекта, retention, превосходства hybrid-архитектуры или
промышленной готовности.** Центральная гипотеза
`max_{theta,a} Q(theta,a)·R(theta,a)/C(theta,a)` остаётся **не доказанной**.
Архитектура/оптимизаторы/зависимости не менялись; базовые/Qwen-веса и active
adapters не затрагивались; три режима оценки (`Core Only`, `Core + Tools`,
`Full System`) сохранены; внешний LLM не выдаётся за capability собственного
ядра. Все артефакты прогонов и checkpoint'ы лежат **вне репозитория** (внешний
временный каталог), в репозиторий не добавлялись; `git push` не выполнялся.

**Протокол:** pre-registration `docs/models/phase11-preregistration.md`
(SHA-256 `566a005276cb042daa9c6ade0c7a82c6629c7916850cc35fed27f6f36d1236d2`)
заморожена до GPU-прогонов и **не редактировалась после них**. Все условия,
seed'ы, α/min-effect/n и метрики — из неё; единственное раскрытое отклонение
реализации в P5 описано в §6 (исправление dead-unit инициализации до
повторного прогона P5, с сохранением исходного дефектного JSON как
диагностики).

**Окружение прогона:** NVIDIA GeForce RTX 3060 (12.88 GB, compute capability
8.6), torch 2.8.0+cu126, CUDA 12.6, Python 3.12.10, 64 CPU, 51.4 GB RAM,
float32 без mixed precision, matmul TF32 отключён, cuDNN TF32 включён;
git HEAD `3f04f3020ee9a7695b16d6990e5bd837583fd791`. Прогон:
`C:\Users\TimeBronx\AppData\Local\Temp\opencode\phase11_run1`
(внешний каталог; summary `phase11_summary.json`, статус `completed`).

---

## 1. P0 — математическая корректность и диагностика

P0-проверки и helper'ы остаются в силе; в Phase 11 добавлены/выполнены
независимые проверки:

- FP64 finite-difference gradient checks: лучшая относительная ошибка
  `7.14e-10`; FP32-проверка даёт `0.013064` (ожидаемая точность float32).
- QK-Clip классифицирован и проверен отдельно от MuonClip (QK-Clip применяется
  к attention logits, не к matrix updates оптимизатора); parity reference
  `max_abs_diff = 0.0`.
- Проверены tied embeddings, residual paths, нормализации, attention mask
  (right-padding), MoE auxiliary/z-loss и token-weighted gradient accumulation.
- Next-byte accuracy `0.0` на 189 позициях объяснена почти равномерным
  случайным предсказанием: `P(accuracy=0 | 189) ≈ 0.4814`, а не «скрытым»
  качеством или поломкой модели.
- Исправление process-tree flake в `synapse/llm/opencode_provider.py`
  сохранено; targeted `tests/unit/test_phase11_p0_validation.py` (5 passed) и
  `tests/unit/test_neural_core_math_reference.py` (9 passed).

## 2. P1 — реальное обучение 107K/1M core и Dense baselines

### 2.1 Данные и протокол

- **TinyStories V2 GPT-4**, revision
  `f54c09fd23315a6f9c86f9dc80f725de7d8f9c64`, license `cdla-sharing-1.0`:
  первые 2 MB `train` (HTTP Range, sha256 `6e0c5361…77286`) и первые 2 MB
  `valid` (`8f217b89…40d50`). Из train-среза 13 129 документов, удалено 2 453
  дубля, осталось 10 676 уникальных; локальный hash-split 85/15 (seed 42):
  train 9 090 / validation 1 586 документов, hash overlap train/validation
  `0`; официальный valid-префикс — только held-out test (7 920 чанков).
  Чанки: train 13 091, validation 2 336, test 7 920; `seq_len=128`.
  Это **локальный bounded-срез**, а не полный официальный протокол TinyStories.
- **WikiText-2 raw v1**, revision
  `b08601e04326c79dfdd32d625aee71d232d685c3`, license `cc-by-sa-3.0 OR gfdl`:
  официальные parquet-сплиты с ограничением префиксов (train 2M символов,
  validation/test по 1M); чанки train 15 726, validation 7 861, test 7 859;
  `seq_len=128`. Это bounded-подмножество, не полный официальный benchmark.
- **Synthetic procedural LM**: 3 000 документов (seed 7), hash-split 80/10/10
  (seed 42), дублей 0, hash overlap `0` во всех парах; чанки 1 568 / 189 / 196;
  локальный диагностический набор.
- Реальные прогоны: TinyStories — seeds `[11,12]`, 120 шагов; WikiText-2 —
  seeds `[11,12]`, 100 шагов; synthetic — seed `[31]`, 60 шагов; batch 128,
  seq 128, lr 1e-3, warmup 10%, cosine min 0.1, weight_decay 0.01, grad_clip
  1.0; eval `max_chunks=256`.
- Все 18 training runs завершились с finite loss/grad; `finite_problems=[]`.
- Resume-проверка: `core_107k`, 30 шагов → checkpoint → resume до 60 на том же
  60-шаговом LR-горизонте; loss и LR совпали с uninterrupted (`True/True`),
  `validation_ce_diff = 0.0`, `test_ce_diff = 0.0`. RNG-состояние
  восстанавливается из checkpoint.

### 2.2 Локальные baselines (held-out сплиты)

| Dataset | Split | Uniform CE | Unigram CE / acc | Bigram CE / acc |
|---|---|---:|---:|---:|
| TinyStories | val | 5.5568 | 3.0710 / 0.1933 | **2.2688** / **0.3225** |
| TinyStories | test | 5.5568 | 3.1387 / 0.1896 | **2.3005** / **0.3213** |
| WikiText-2 | val | 5.5568 | 3.1934 / 0.1878 | **2.4511** / **0.2921** |
| WikiText-2 | test | 5.5568 | 3.1788 / 0.1889 | **2.4572** / **0.2901** |
| Synthetic | val | 5.5568 | 3.1695 / 0.1983 | **1.5703** / **0.4564** |
| Synthetic | test | 5.5568 | 3.1646 / 0.1977 | **1.5789** / **0.4542** |

Локальный bigram-бейзлайн сильнее обученных за 100–120 шагов нейросетей по CE
на всех трёх наборах; это ограничение бюджета шагов, а не свойство архитектуры.
Uniform CE совпадает с `ln(259) = 5.5568`.

### 2.3 Результаты P1 (mean по seed'ам; validation CE ± std)

| Dataset | Arm | Params | Val CE | Test CE | Val acc | Wall, s | Tok/s | Peak VRAM, MB |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| TinyStories | `core_107k` | 107 073 | 3.0721 ± 0.0129 | 3.0971 | 0.1943 | 89.8 | 21 757 | 484.8 |
| TinyStories | `core_1m` | 1 000 249 | **2.8173 ± 0.0002** | **2.8418** | **0.3034** | 88.2 | 22 392 | 1690.4 |
| TinyStories | `dense_107k` | 107 035 | 3.0767 ± 0.0739 | 3.1027 | 0.1946 | 5.7 | 342 757 | 442.1 |
| TinyStories | `dense_1m` | 1 000 211 | 2.8899 ± 0.0329 | 2.9150 | 0.2666 | 9.6 | 202 456 | 1883.4 |
| WikiText-2 | `core_107k` | 107 073 | 3.3273 ± 0.0012 | 3.2584 | 0.1902 | 74.1 | 21 967 | 476.8 |
| WikiText-2 | `core_1m` | 1 000 249 | 3.1900 ± 0.0087 | 3.1314 | 0.2103 | 79.4 | 20 488 | 1682.4 |
| WikiText-2 | `dense_107k` | 107 035 | 3.3115 ± 0.0321 | 3.2466 | 0.1902 | 4.7 | 344 568 | 434.1 |
| WikiText-2 | `dense_1m` | 1 000 211 | 3.1761 ± 0.0353 | **3.1107** | 0.2067 | 7.8 | 207 942 | 1882.6 |
| Synthetic | `core_107k` | 107 073 | 3.7122 | 3.7089 | 0.1983 | 45.8 | 21 317 | 478.2 |
| Synthetic | `dense_107k` | 107 035 | 3.6937 | 3.6900 | 0.1983 | 3.0 | 326 947 | 434.1 |

Наблюдения (описательные, n=2 или n=1): `core_1m` лучше `core_107k` по CE на
TinyStories и WikiText-2 и лучше `dense_1m` на TinyStories, но `dense_1m`
чуть лучше на WikiText-2/synthetic; n=2 не позволяет делать вывод о
превосходстве архитектуры. Все модели существенно отстают от локального
bigram по CE. Dense-армы примерно на порядок быстрее по wall-clock в этой
реализации, что отражает накладные расходы Python/MoE-цикла, а не
доказательство архитектурной эффективности.

**Hardware P1:** 18 training runs, training wall `810.4 s`, stage wall
`898.5 s` (14.98 мин), supervised tokens `31 536 640`, dense-equivalent FLOPs
proxy `9.692e13` (6·P·D), peak VRAM `1 883 430 400` байт (~1.88 GB).

## 3. P2 — обязательные локальные задачи и официальный реестр

Шесть локальных byte-level задач (`LOCAL_IMPLEMENTATION_NOT_OFFICIAL_HARNESS`),
не официальные harness'ы: `associative_recall`, `copy`, `induction`,
`modular_arithmetic`, `mqar`, `selective_copy`. Протокол: `SynapseHybridCore`
107 073 параметра, seeds `[401,402]`, 150 шагов, batch 64, `seq_len=27`
(padded), lr 3e-3, warmup 15, cosine min 0.1, wd 0.01, grad_clip 1.0; baselines
(uniform, unigram answer marginal, bigram context-to-answer) оценены на тех же
held-out примерах (train 1024 / eval 256).

| Задача | Uniform CE | Unigram CE / acc | Bigram CE / acc | Model CE (mean±std) | Model acc | Exact | Wall, s |
|---|---:|---:|---:|---:|---:|---:|---:|
| associative_recall | 5.5568 | 1.8149 / 0.1914 | 1.9486 / 0.1602 | 1.7952 ± 0.0029 | 0.1602 | 0.1602 | 28.4 |
| copy | 5.5568 | 2.0809 / 0.1276 | 2.0992 / 0.1250 | 1.2672 ± 1.0664 | 0.5599 | 0.1641 | 41.0 |
| induction | 5.5568 | 2.1026 / 0.1523 | 2.1370 / 0.1289 | 2.0798 ± 0.0046 | 0.1230 | 0.1230 | 26.0 |
| modular_arithmetic | 5.5568 | 2.2983 / 0.0000 | 2.2983 / 0.0000 | 2.9500 ± 0.2077 | 0.0684 | 0.0684 | 19.8 |
| mqar | 5.5568 | 2.0981 / 0.1016 | 2.1729 / 0.1348 | 1.7891 ± 0.1589 | 0.2490 | 0.0508 | 29.7 |
| selective_copy | 5.5568 | 1.6963 / 0.5181 | 1.7145 / 0.5181 | 1.7292 ± 0.0001 | 0.5027 | 0.0000 | 49.2 |

Честная интерпретация: ни одна локальная задача не решена. `copy` сильно
нестабилен между seed'ами (seed 401: CE 0.5131, acc 0.9186, exact 0.3281;
seed 402: CE 2.0212, acc 0.2012, exact 0.0). `modular_arithmetic` хуже
unigram/bigram по CE (2.950 vs 2.298), точность 6.8% (seed 401: 0.0%, seed
402: 13.7%); `induction` немного лучше по CE, но acc 12.3% ниже unigram
15.2%; `selective_copy` по acc близка к unigram (50.3% vs 51.8%), но exact 0;
`mqar` показывает частичный прогресс (acc 24.9%, exact 5.1%) относительно
baselines, но не решён. Wilson 95% интервалы по каждому seed'у и
supervised positions сохранены в `p2.json`.

**Текстовые бенчмарки P2:** `p2.json` прикладывает результаты P1 TinyStories и
WikiText-2 как bounded-локальные (со ссылкой на `p1.json`), не как официальные
оценки.

**Официальные метаданные (проверены, но не запускались):**

| Benchmark | Pinned version | License | Status |
|---|---|---|---|
| BabyLM | BabyLM 2026; eval repo `6f825c291e…`, dataset `BabyLM-community/BabyLM-2026-Strict-Small@c92ab16b4f08…` | dataset MIT; у eval repo нет LICENSE-файла | `verified_not_run` |
| BLiMP | commit `3e56b06fcabc…`, 67 парадигм × 1000 пар | CC-BY-4.0 | `verified_not_run` |
| RULER | commit `db43f92ff634…`, 13 задач | Apache-2.0 | `verified_not_run` |
| LongMemEval | code `9e0b455f4ef0…`, dataset `xiaowu0162/longmemeval-cleaned@98d7416c24c7…` | MIT | `verified_not_run` |
| BFCL (gorilla) | commit `6ea57973c7a6…` (BFCL v4) | Apache-2.0 | `verified_not_run` |

Причины не-запуска зафиксированы в реестре (Word-level tokenizer/protocol,
fine-tuning pipeline, chat/tool stack, long-context 128K/115K tokens и т.п.
выходят за рамки bounded Phase 11 собственного 128-byte ядра). Официальные
числа не заявляются.

**Hardware P2:** 12 training runs, training wall `388.1 s`, stage wall
`406.8 s` (6.78 мин), tokens `633 600`, FLOPs proxy `4.070e11`, peak VRAM
`66 537 984` байт.

## 4. P3 — архитектурная конкуренция (реальные trainable arms)

Пять реальных trainable архитектур, parameter-matched в пределах 0.32%
(точные числа ниже), одинаковые `dim=48`, `layers=2`, `heads=4`,
`max_seq_len=128`, `vocab=259`, потери LM/value/world/MoE aux; TinyStories
train/validation, held-out official valid prefix; seeds `[101..106]` (n=6),
80 шагов, batch 128, `seq_len=128`, lr 1e-3, warmup 8, cosine min 0.1,
wd 0.01, grad_clip 1.0, `1 300 480` supervised tokens на arm/seed, eval
`max_chunks=256`. Все 30 runs finite.

| Arm | Params | Val CE | Test CE | Val acc | Wall, s | Tok/s | Peak MB | Max grad |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `dense_transformer` | 107 035 | 3.3128 ± 0.0046 | 3.3352 ± 0.0048 | 0.1928 | 4.2 | 314 494 | 426.2 | 2.399 |
| `ssm` | 107 081 | **3.2143 ± 0.0111** | **3.2345 ± 0.0114** | **0.2378** | 66.4 | 19 607 | 278.0 | 1.749 |
| `synapse_hybrid` | 107 073 | 3.3031 ± 0.0136 | 3.3250 ± 0.0131 | 0.1928 | 69.6 | 18 717 | 475.8 | 1.856 |
| `transformer_moe` | 106 737 | 3.3337 ± 0.0229 | 3.3553 ± 0.0222 | 0.1928 | 6.9 | 188 438 | 443.1 | 2.014 |
| `transformer_ssm` | 107 177 | 3.2788 ± 0.0131 | 3.3009 ± 0.0130 | 0.1998 | 69.0 | 18 853 | 462.1 | 2.605 |

**Primary H3a (pre-registered):** `synapse_hybrid < dense_transformer` по
validation CE, α=0.05, min-effect ≥0.05 натс, two-sided exact sign-flip.
Парные разности `dense − hybrid`:
`[+0.01988, +0.01948, -0.01957, +0.02418, +0.01219, +0.00184]`, mean
`+0.00967` натс (гибрид в среднем лучше на 0.0097), 95% bootstrap CI
`[-0.00298, +0.01997]`, exact sign-flip `p=0.1875` (минимально возможный
two-sided p при n=6 — `0.03125`). **H3a не подтверждена**
(`supported_by_preregistered_rule=false`):
`not_confirmed_underpowered_or_effect_below_threshold`.

**Secondary contrasts vs dense (Holm по 4 контрастам, ни один не
отвергнут):**

| Contrast (CE difference) | Mean | 95% bootstrap CI | Exact p | Holm p |
|---|---:|---:|---:|---:|
| `transformer_moe − dense` | +0.0209 | [+0.0031, +0.0412] | 0.0625 | 0.125 |
| `ssm − dense` | −0.0986 | [−0.1091, −0.0897] | 0.03125 | 0.125 |
| `transformer_ssm − dense` | −0.0340 | [−0.0449, −0.0231] | 0.03125 | 0.125 |
| `synapse_hybrid − dense` | −0.0097 | [−0.0200, +0.0030] | 0.1875 | 0.1875 |

Описательно: `ssm` имеет лучший point estimate (3.2143 vs hybrid 3.3031), но
после multiplicity-коррекции и при n=6 значимых различий нет; `dense` в этой
реализации на порядок быстрее по wall-clock, чем MoE/hybrid/SSM-arms; ни одна
архитектура не доказала превосходства. **Никакого заявления о hybrid
superiority нет.**

**Hardware P3:** 30 runs, training wall `1296.1 s`, stage wall `1334.8 s`
(22.25 мин), tokens `39 014 400`, FLOPs proxy `2.505e13`, peak VRAM
`475 776 512` байт.

## 5. P4 — continual learning A→B→C

Протокол: порядок `modular_arithmetic → copy → associative_recall`; 60 шагов
на задачу (всего 180), batch 64, padded `seq_len=27`, default `107K` core, lr
3e-3, warmup 18, cosine min 0.1, wd 0.01, grad_clip 1.0; eval 256 примеров,
eval seed 9001; seeds `[201,202,203]` (n=3). Arms: `sequential`, `joint`
(сбалансированная round-robin смесь), `replay` (50% текущей задачи + 50%
replay предыдущих). Всего 9 runs; 2 799 360 input tokens, 452 160 supervised
tokens; peak VRAM 55.4 MB; stage wall `477.6 s` (7.96 мин), training wall sum
`458.4 s`.

| Arm | Avg acc | Forgetting | Backward transfer | Forward transfer proxy | Retention | Retention (prior tasks) | Final CE | CE red / 1M tok | Acc / 1M tok |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `joint` | **0.1080 ± 0.0180** | 0.0233 ± 0.0202 | −0.0099 ± 0.0235 | **0.1472 ± 0.0062** | 0.7694 ± 0.2001 | 0.6541 ± 0.3002 | **2.0878 ± 0.0220** | **11.1676 ± 0.1351** | 0.3473 ± 0.0580 |
| `replay` | 0.0930 ± 0.0061 | **0.0018 ± 0.0017** | **−0.0018 ± 0.0018** | −0.0004 ± 0.0008 | **0.9903 ± 0.0087** | **0.9855 ± 0.0131** | 2.4294 ± 0.0263 | 10.0694 ± 0.1782 | 0.2991 ± 0.0196 |
| `sequential` | 0.0982 ± 0.0060 | 0.0116 ± 0.0197 | −0.0012 ± 0.0034 | −0.0004 ± 0.0008 | 0.8803 ± 0.2058 | 0.8204 ± 0.3088 | 3.8092 ± 0.2112 | 5.6334 | 0.3157 |

Task exposure (input tokens): `joint`/`sequential` — по 3840 на задачу;
`replay` — AR 1920, copy 2880, modular 6720 (отличается по дизайну).

Парные exact sign-flip сравнения (n=3; минимально возможный two-sided
p=0.25; **ни одно различие не значимо**):

| Comparison | Avg acc diff (p) | Final CE diff (p) | Forgetting diff (p) | Retention diff (p) |
|---|---:|---:|---:|---:|
| `joint − replay` | +0.0150 (0.50) | −0.3416 (0.25) | +0.0214 (0.50) | −0.2209 (0.50) |
| `sequential − joint` | −0.0098 (0.75) | +1.7213 (0.25) | −0.0117 (0.75) | +0.1109 (1.00) |
| `sequential − replay` | +0.0052 (0.25) | +1.3798 (0.25) | +0.0097 (1.00) | −0.1101 (1.00) |

Описательно: `joint` даёт лучший final CE/среднюю точность/learning
efficiency, `replay` — минимальное forgetting и высокий retention, но при
другом распределении exposure; `sequential` имеет худший final CE. Выборка
n=3 underpowered, поэтому **никаких inferential-заявлений о continual
learning нет**; это локальный bounded-прогон на трёх синтетических задачах.

## 6. P5 — контролируемое расширение 107K → 1M

### 6.1 Протокол и раскрытое исправление dead-unit инициализации

Source `CoreConfig()` = 107 073 параметра; target
`CoreConfig(dim=48,layers=2,heads=4,max_seq_len=128,experts=4,expert_hidden=1215,top_k=1)`
= 1 000 249 параметров; расширяется только expert hidden 64→1215, top-left
copy. Данные TinyStories train/validation; test — official valid prefix;
seeds `[301,302]` (n=2); pretrain 60 + continuation 60 шагов, batch 128,
`seq_len=128`, lr 1e-3, warmup 6 на фазу, cosine min 0.1, wd 0.01,
grad_clip 1.0, eval_every 20, eval `max_chunks=256`; arms `expand_transfer`,
`1m_scratch`, `107k_continued`; одинаковый stream offset 60 и seed для фазы 2;
равные supervised tokens `1 950 720` на arm/seed.

**Раскрытое отклонение реализации:** первичный прогон P5 использовал чистое
zero-padding новых координат (как буквально записано в pre-registration).
Аудит показал, что это создаёт **мёртвые новые hidden-юниты**: для SiLU MLP
новые входящие строки и исходящие столбцы равны нулю, поэтому новые юниты
имеют тождественно нулевой градиент навсегда; кривая `expand_transfer`
совпала с `107k_continued` до всех знаков. Это дефект инициализации, а не
проверка гипотезы, поэтому инициализация была исправлена: новые входящие
строки/биасы остаются нулевыми, а новые исходящие столбцы 2D-проекций
получают детерминированные малые `N(0, 0.02)` значения (seed производный от
имени параметра), что **точно сохраняет функцию на инициализации**
(`SiLU(0)=0`), но даёт ненулевой градиент на первом шаге и выводит юниты из
saddle. P5 был перезапущен; исходный дефектный JSON сохранён как
`p5_zero_padding_bug.json` (SHA-256 `025fbced…9806b`) и не используется в
результатах. Pre-registration **не редактировалась**; отклонение и его причина
раскрыты здесь. Аудит: padded 893 176 = zero-init 451 192 + symmetry-break
441 984; function preservation при этом точная.

### 6.2 Результаты P5 (после исправления)

Function preservation (оба seed'а): `max_abs_logit_diff = 4.768e-7 ≤ 1e-6`,
`abs_loss_diff = 0.0`, `function_preserved = true`; немедленный eval CE
совпал с phase-1 CE 107K (seed 301: `3.64997623`, seed 302: `3.58819496`);
`expansion_immediate_ce_equals_107k_phase1_ce = true`; tied embeddings
сохранены.

| Arm | Params | Val CE seed 301 / 302 | Val CE mean±std | Test CE mean±std | Val acc | Total wall, s (mean) | FLOPs proxy | Tokens |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `107k_continued` | 107 073 | 3.0012 / 2.9350 | 2.9681 ± 0.0468 | 2.9932 ± 0.0468 | 0.2345 | 107.6 | 1.253e12 | 1 950 720 |
| `1m_scratch` | 1 000 249 | **2.8150 / 2.7869** | **2.8009 ± 0.0199** | **2.8246 ± 0.0212** | **0.3078** | 106.2 | 1.171e13 | 1 950 720 |
| `expand_transfer` | 1 000 249 | 2.9745 / 2.9277 | 2.9511 ± 0.0331 | 2.9763 ± 0.0320 | 0.2479 | 110.7 | 6.480e12 | 1 950 720 |

Проверки/гипотезы:

- **H5a (function preservation) — подтверждена:** logit diff ≤1e-6 и
  immediate eval CE равен phase-1 CE на обоих seed'ах.
- **H5b (меньше compute при равных токенах) — частично:** по dense-equivalent
  FLOPs proxy expanded = 55.3% от scratch (`6.480e12` vs `1.171e13`, меньше на
  обоих seed'ах); по **wall-clock expanded не быстрее** (110.7 s vs 106.2 s,
  и на seed 301 114.8 vs 106.7, и на seed 302 106.7 vs 105.7). Причина: в
  этой реализации 107K-фаза почти не экономит wall-clock относительно 1M
  (53–58 s vs 52–55 s), а фаза 2 у обоих 1M. Итог: `h5b_expand_less_flops =
  true`, `h5b_expand_less_wall = false`; заявлять wall-clock выигрыш нельзя.
- **H5c (expanded final CE ≤ scratch) — не подтверждена:** expanded хуже
  scratch на обоих seed'ах: разности `+0.1595` и `+0.1408` (mean `+0.1502`
  натс), final val CE 2.9511 vs 2.8009; n=2 exact sign-flip p=0.5
  (минимально возможный), только описательно/underpowered. Относительно
  `107k_continued` expanded немного лучше (2.9511 vs 2.9681, улучшение 0.017
  натс), то есть symmetry-break дал ограниченный эффект, но далеко не уровень
  1M scratch при равных токенах.
- **H5d (retention/convergence):** немедленное сохранение CE/функции —
  подтверждено; при этом ни `expand_transfer`, ни `107k_continued` не
  достигли target CE scratch за 60 continuation-шагов (в `convergence` оба
  `null`; `1m_scratch` достигает target на финальном шаге 120 по
  определению). Преимущество в convergence steps не продемонстрировано.

**Hardware P5:** 6 arm runs (3 arms × 2 seeds), stage wall `561.6 s`
(9.36 мин), суммарный arm-compute wall `649.0 s` (включает разделяемую
phase-1 стоимость в нескольких arms), peak VRAM `1 699 381 760` байт
(~1.70 GB).

## 7. Бюджет, артефакты и воспроизводимость

| Stage | Оценка, мин | Факт, мин (официальный) | Training wall, s | Runs | Supervised tokens | Peak VRAM, MB |
|---|---:|---:|---:|---:|---:|---:|
| P1 | ~16 | 14.98 | 810.4 | 18 | 31 536 640 | 1883.4 |
| P2 | ~7 | 6.78 | 388.1 | 12 | 633 600 | 66.5 |
| P3 | ~22 | 22.25 | 1296.1 | 30 | 39 014 400 | 475.8 |
| P4 | ~8 | 7.96 | 458.4 | 9 | 452 160 | 55.4 |
| P5 (исправленный) | ~12 | 9.36 | 649.0 (arm sum) | 6 | 3 × 2 × 1 950 720 | 1699.4 |
| **Итого** | **~65** | **61.32** | — | **75** | — | — |

Официальные этапы уложились в лимит 60–90 мин: **61.32 мин**. Если учитывать
первый дефектный прогон P5 (10.13 мин, отброшен и сохранён только как
диагностика dead-unit), фактическое суммарное процессорное/GPU-время всех
запусков составило **71.45 мин**, также внутри лимита. Остановка по
превышению 90 мин не потребовалась.

Артефакты (вне репозитория, `phase11_run1/`):

| Файл | SHA-256 |
|---|---|
| `environment.json` | `17db0730280122268127d35d68b7655c3c3dd447f2aec1a1a0e9b77a75869bc3` |
| `p1.json` | `fb1c3182173110e6bb2a3c417aaa27cb63ff87c8bc4867489186b2fd0ba1f9af` |
| `p2.json` | `593ab5ff64dc824ca9fcf668487a4cdbcfbf60a3e34b499aa5dc80bd01138af6` |
| `p3.json` | `f596c7751e30e07b3197542d19abe9062481ecf8de59f88545d0af8560f427fd` |
| `p4.json` | `50cec742430bfa192360dd582130fa4d5fd6a4354a67b7727e93fe6664ca089d` |
| `p5.json` | `95ab1a5fd3c93929dae3af72957e1466b72de7c62b04caf5087f01dbe60fc47c` |
| `phase11_summary.json` | `ea2799ccb0aefa6ebd7fada93b808c86bf412afb3af47ad874a48d4b1ea1751c` |
| `p5_zero_padding_bug.json` (диагностика, не результат) | `025fbcedb934b68e0a5398e7974d951156d698c50a2a87cf5bdfb7fe8799806b` |

Проверка checkpoint-хешей (скрипт-анализ по `p1..p5.json`): **115 записей,
89 уникальных путей, 89 verified, 0 missing, 0 mismatched**, суммарный размер
`283 818 096` байт (~270.7 MiB). Все checkpoint-пути находятся в внешнем
каталоге и в репозиторий не коммитились.

## 8. Верификация кода и тестов

- Targeted Phase 11 (6 файлов): **41 passed in 18.68 s**.
- `pytest -q -m unit`: **938 passed, 1 skipped, 2 warnings in 321.52 s**
  (3068 collected, 2129 deselected).
- `pytest -q -m api`: **67 passed, 3001 deselected in 385.53 s**.
- Полный нефильтрованный `pytest -q -n 8 --basetemp=<вне репозитория>`:
  **3018 passed, 50 skipped, 3 warnings in 273.75 s (4:33)** (3068 collected;
  временный каталог вынесен за пределы git-дерева, чтобы тестовые workspace'ы
  не оказывались внутри рабочего репозитория).
- `black --check` на 16 проверенных файлах (15 файлов Phase 11 + math
  reference/`opencode_provider.py` + compliance test): `16 files would be left
  unchanged`; `flake8 --max-line-length=100 --select=F` на них же: clean
  (exit 0).
- Новые зависимости не добавлялись; тесты не ослаблялись; generated-артефакты
  в репозиторий не добавлялись.

## 9. Итоговая таблица гипотез и честные ограничения

| Гипотеза/утверждение | Результат | Статус |
|---|---|---|
| P0 математика/градиенты/mask/MoE/grad-accum | Проверки и reference/gradient-тесты проходят | подтверждено в объёме тестов |
| P1 finite training, held-out CE, resume equivalence | Все 18 runs finite; resume loss/LR exact, CE diff 0.0; 1M core лучше 107K на TinyStories/WikiText-2 | инженерный/описательный результат; n=2, не доказательство архитектуры |
| P1 превосходство над local baselines | Bigram сильнее 100–120-шаговых моделей по CE на всех наборах | **не подтверждено** |
| P2 локальные задачи | Ни одна из 6 задач не решена; copy нестабилен, modular хуже baseline | **не подтверждено** |
| P2 официальные бенчмарки | Метаданные 5 бенчмарков проверены, запусков нет | `verified_not_run`, официальных чисел нет |
| P3 H3a: hybrid < dense (val CE, ≥0.05, p<0.05) | mean diff 0.0097 натс, p=0.1875, CI включает 0 | **не подтверждена** (underpowered/effect below threshold) |
| P3 secondary Holm contrasts | Ни один Holm-adjusted contrast не отвергнут | **не подтверждено** |
| P4 continual learning (joint/replay/sequential) | n=3, все p≥0.25; описательно joint лучше CE/acc, replay — retention | **underpowered, inferential-выводов нет** |
| P5 H5a function preservation | logit diff 4.77e-7 ≤1e-6, immediate CE равен phase-1 CE | **подтверждена** |
| P5 H5b меньше compute | FLOPs proxy 55.3% от scratch (да), wall-clock 110.7 vs 106.2 s (нет) | **частично, wall-clock нет** |
| P5 H5c expanded ≤ scratch CE | expanded хуже на 0.1502 натс, n=2 p=0.5 | **не подтверждена** |
| P5 H5d retention/convergence | immediate retention да; convergence target CE не достигнут | **частично; convergence нет** |
| Центральная гипотеза `max Q·R/C` | Нет доказательства Q·R/C-превосходства | **не доказана** |

**Ограничения:** малые бюджеты шагов (60–150), n=2–6, только 107K/1M
own-core и 128-байтовый контекст; локальные задачи и bounded-срезы не
являются официальными бенчмарками; P4 underpowered (n=3); P5 n=2 и
раскрытое post-hoc исправление dead-unit инициализации; FLOPs proxy не равен
реальному wall-clock; bigram-бейзлайны сильнее на P1; официальные harness'ы
не запускались; retention/quality/AGI/промышленная готовность не доказаны.
Следующие шаги требуют отдельного owner approval/бюджета: более длинное
обучение и большие n для проверки эффектов, интеграция официальных harness'ов
вне 128-byte контекста, проверка P5 на нескольких длинах и с более широкой
continuation-фазой, отдельный протокол continual learning с power-расчётом.
