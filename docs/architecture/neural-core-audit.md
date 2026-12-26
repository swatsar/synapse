# Аудит собственного нейронного ядра: формулы, градиенты, оптимизаторы, качество весов

**Статус:** EXPERIMENTAL, source-level audit. Не COMPLETE, не AGI, не autonomous
self-development, не industrial readiness и не доказательство эффективности
собственной архитектуры. Владелец принял stage-3 как **промежуточный
инженерный результат**, а не как доказательство качества; этот документ
фиксирует именно такую границу.

**Граница состояния:** исходники прочитаны 2026-12-25 ≈15:20–15:25 +04:00 в
`F:\synapse-main`. Во время чтения `synapse/neural_core/growth.py` и
`synapse/neural_core/model.py` параллельно дополнялись аддитивным срезом
`gradient_accumulation_steps` / `gradient_checkpointing` / `stability_checks` и
`training_engine` в манифесте, а `scripts/neural_core_baseline.py` появился в
ходе аудита. Все утверждения ниже относятся к **прочитанному исходному коду**,
а не к будущему состоянию репозитория; наличие/отсутствие тестов этого
in-flight-среза оговорено отдельно. Код этим документом не менялся.

**Краткий вывод.** Реализованные математические узлы в основном корректны
относительно *того, что заявлено в их собственных docstring*, но большинство
«подходов stage-3» — это `simplified analogue` или `diagnostic`, а не полные
опубликованные алгоритмы обучения. Пройденные тесты подтверждают контракты и
вычислимые градиенты, но не сходимость, не retention и не качество. Фактический
tiny-прогон (см. §5) дал `mean_cross_entropy = 12.152993` при
`ln(VOCAB_SIZE) = ln(259) ≈ 5.557` и `next_byte_accuracy = 0.0`, при этом
`validation_loss_improved = True`: описательный флаг улучшения и качество весов
— разные вещи.

---

## 1. Метод и воспроизводимые команды

**Метод:** просмотр исходников (source-level review), без внешней валидации, без
заявки на независимую проверку моделей/статей и без изменения кода. Прочитаны:

- `synapse/neural_core/`: `config.py`, `model.py`, `tokenizer.py`, `data.py`,
  `growth.py`, `weights.py`, `compression.py`, `optim.py`, `objectives.py`,
  `hardware.py`, `self_improvement.py`, `agents.py`, `replication.py`,
  `development.py`, `evolution.py`, `registry.py`;
- `synapse/api/`: `neural_core_actions.py`, `core_development_actions.py`,
  `agent_run_actions.py`, `gated_action.py`, `routes/neural_core.py`;
- `tests/unit/test_neural_core_*.py`, `tests/api/test_neural_core_api.py`,
  `tests/api/test_neural_core_evolution_api.py`,
  `tests/api/test_core_development_api.py`;
- `docs/architecture/`: `neural-core.md`, `hybrid-core-approaches.md`,
  `core-self-development.md`, `universal-compute-platform.md`,
  `evolution-engine.md`, `training-engine.md`, `security-controls.md`;
  `docs/handoff.md`, `AGENTS.md`; `scripts/neural_core_baseline.py` (появился в
  ходе аудита).

**Воспроизводимые команды (из `AGENTS.md` и профильных документов):**

```powershell
# целевые тесты ядра
.\.venv\Scripts\python.exe -m pytest -q tests\unit\test_neural_core_contracts.py tests\unit\test_neural_core_training.py tests\unit\test_neural_core_optim.py tests\unit\test_neural_core_objectives.py tests\unit\test_neural_core_stage3_architecture.py tests\unit\test_neural_core_stage3_growth.py tests\unit\test_neural_core_evolution.py
# маркеры и полный прогон (этим аудитом НЕ запускались)
.\.venv\Scripts\python.exe -m pytest -q -m unit
.\.venv\Scripts\python.exe -m pytest -q -m api
.\.venv\Scripts\python.exe -m pytest -q
# стиль/статические проверки изменённых файлов
.\.venv\Scripts\python.exe -m black --check <changed files>
.\.venv\Scripts\python.exe -m flake8 --max-line-length=100 --select=F <changed files>
# воспроизводимый tiny baseline (операторский CLI, вне репозитория по умолчанию)
.\.venv\Scripts\python.exe scripts\neural_core_baseline.py --help
```

**Что реально запущено этим аудитом:**

1. `pytest -q tests\unit\test_neural_core_stage3_growth.py tests\unit\test_neural_core_stage3_architecture.py tests\unit\test_neural_core_optim.py`
   → **49 passed in 26.53s** (Python 3.12.10, pytest 9.1.1, torch 2.8.0+cu126).
2. `scripts/neural_core_baseline.py` с фиксированным seed → фактические числа в §5.

Полный прогон, `-m unit`, `-m api`, `black --check`, `flake8` **не
запускались** этим аудитом; зафиксированные в `docs/` числа
(**2954 passed / 49 skipped / 1 failed, 3004 collected**) приводятся как
документированная база, а не как evidence этого документа. Обратить внимание на
расхождение учёта: `AGENTS.md` указывает `-m unit` 754 passed / 1 skipped и
`-m api` 38 passed, а `docs/architecture/hybrid-core-approaches.md` —
`-m unit` 902 passed / 1 skipped и `-m api` 67 passed. Это расхождение записей
о прогонах, требующее сверки, а не доказательство регрессии.

---

## 2. Формула за формулой: корректность и статус реализации

Статусы: **full** — полная реализация заявленной операции; **simplified
analogue** — упрощённый/идеализированный аналог опубликованного подхода;
**diagnostic** — измеритель/отчёт, не обучающий алгоритм; **hypothesis** —
research-only формулировка без реализации. «Где» указано как
`файл::объект` (номера строк намеренно не фиксируются из-за параллельных
правок).

| № | Формула / узел | Статус | Где в коде | Корректность и известное отклонение от опубликованных версий |
|---|---|---|---|---|
| 1 | `P(x) = ∏ P(x_t \| x_<t)`, chain rule → causal next-token CE | full | `model.py::SynapseHybridCore.forward` | Авторегрессионная факторизация реализована сдвигом `shift_logits = logits[:, :-1, :]`, `shift_labels = labels[:, 1:]`. Верно: последний logit и первый label не участвуют. Отклонения: нет label smoothing, packing/cross-document mask, KV-cache; `ids = input_ids.clamp(0, vocab_size-1)` молча приводит невалидные id к `EOS_ID`, вместо ошибки. |
| 2 | `F.cross_entropy(..., ignore_index=-100, reduction="none")` | full | `model.py::SynapseHybridCore.forward` | Токенные потери считаются через `log_softmax`-CE torch, затем усредняются вручную; `reshape(-1, vocab_size)` / `reshape(-1)` согласованы по `[B,T-1]`. Отклонение: усреднение по `weight_mask.sum().clamp_min(1.0)` вместо деления на число токенов — это взвешенное среднее, см. №3. |
| 3 | `lm_weight` masking: `weight_mask = valid * weights`, `valid = (shift_labels != -100) & attention_mask[:, :-1]` | full | `model.py::SynapseHybridCore.forward`, `growth.py::_collate` | `lm_weight` — скаляр на пример (`reshape(batch,1).expand`), `lm_target=False` (rejected) даёт `0.0`, убирает языковую потерю, но не `value`/`world`/`moe_aux`. `clamp_min(1.0)` даёт конечный ноль при всех нулевых весах. Отклонение: нет per-token весов; `moe_aux_loss` считается по `attention_mask`, а не по `lm_weight`, поэтому rejected-примеры всё ещё влияют на роутер через load-balancing. |
| 4 | `value_loss = MSE(values[isfinite(targets)], targets[isfinite(targets)])` | full (для этой головы) | `model.py::SynapseHybridCore.forward`, `growth.py::_collate` | `value_targets` с `NaN` при отсутствии цели; маска `torch.isfinite` корректна; `values = value_head(normalized[:, -1, :])`. Отклонение/риск: при right-padding `_collate` короткий пример имеет `PAD_ID` на позиции `-1`, а `values` берётся именно оттуда — **нет gather по последней валидной позиции**; `LayerNorm`/линейные слои с bias делают hidden на pad-позициях ненулевыми. Тестами не покрыто, влияние на `value_loss` не измерено. |
| 5 | `world_loss`: `MSE(world_state_head(h[:, :-1]), token_embedding(ids[:, 1:]).detach())`, взвешенное `weight_mask` | simplified analogue | `model.py::SynapseHybridCore.forward` | Вспомогательная цель «предсказать эмбеддинг следующего токена», а не планирующая world model; считается только при `steps > 1`, маскируется тем же `weight_mask`. Отклонение: target `.detach()`, но `token_embedding` сам обучается LM-потерей, т.е. цель **нестационарна** между шагами; нет action/planning/reward-членов из §11 видения. |
| 6 | MoE aux: `aux = experts_count * Σ(mean_probs * fractions)` | full (по форме Switch Transformer), simplified analogue (по механизму) | `model.py::SparseMixtureOfExperts.forward` | `fractions = bincount(top1)/count` по валидным токенам, `mean_probs = probs[valid].mean(dim=0)` — совпадает с published `N·Σ(f_i·P_i)`, где `f_i` из жёсткой маршрутизации, а градиент идёт через `P_i`. Отклонения: `top1 = top_idx[:, 0]` даже при `top_k > 1`; нет capacity factor/dropped tokens/per-example aux; `aux_loss = aux_total / max(1, len(blocks))`; см. №3 по `lm_weight`. |
| 7 | Router z-loss: `(logsumexp(logits))²` + `z_loss_weight` | simplified analogue | `model.py::SparseMixtureOfExperts.forward`, `config.py::CoreConfig.moe_z_loss_weight` | Форма `logsumexp(logits).square()[valid].mean()` близка к published router z-loss. Отклонение: добавлен **внутрь** `aux`, затем умножается на `config.moe_aux_weight` и усредняется по блокам; эффективный коэффициент ≈ `moe_aux_weight · moe_z_loss_weight`, а не независимый published коэффициент. |
| 8 | Tied `lm_head.weight = token_embedding.weight` | full | `model.py::SynapseHybridCore.__init__` | Один и тот же `Parameter` без bias; `parameter_count()` (через `parameters()`) считает его один раз, а `state_dict()` содержит оба ключа (75 ключей в дефолтной конфигурации). Отклонение: `mtp_heads` **не** tied — отдельные `Linear(dim, vocab_size, bias=False)`. |
| 9 | `softmax(QKᵀ/sqrt(head_dim))V`, causal mask + key padding mask | full (для dense attention) | `model.py::CausalSelfAttention.forward` | `torch.tril` non-persistent buffer `causal_mask`; `scores.masked_fill(~causal, -inf)` и `masked_fill(~key_mask, -inf)`; масштабирование `1/sqrt(head_dim)`; `weights = softmax`, `nan_to_num(weights, nan=0.0)` как fail-closed для полностью замаскированных строк; dropout по весам, не по logits. Отклонения: нет additive bias/ALiBi, FlashAttention, attention-logit clipping в самом attention; `last_max_logit` считается под `torch.no_grad()` только для диагностики, обратной связи в модель нет. |
| 10 | Gated SSM recurrence: `s_t = g_t·s_{t-1} + (1-g_t)·c_t`, `g=sigmoid(gate_proj(x))`, `c=tanh(candidate_proj(x))` | simplified analogue | `model.py::GatedRecurrentStateSpace.forward` | Диагональная gated linear recurrence с причинным Python-сканом, константная память на шаг; `attention_mask` обнуляет выход на pad и сохраняет состояние (`update = torch.where(valid>0, update, state)`), как заявлено. Отклонения от S4/Mamba: нет learned `A`, `B`, `C`, Δ-дискретизации, свёрточного/параллельного scan, selective mechanism; `out_proj` с bias может делать pad-позиции ненулевыми (см. №4); O(T) последовательный цикл, не hardware-aware kernel. |
| 11 | RoPE: `even·cos − odd·sin`, `even·sin + odd·cos`, `angles = outer(positions, 1/theta^(2·freq/head_dim))` | full (interleaved RoPE) | `model.py::CausalSelfAttention.__init__`, `_apply_rope` | `rope_cos`/`rope_sin` — non-persistent buffers, не попадают в `state_dict`; применяется к Q и K после проекции до `matmul`; `config.rope` требует чётный `head_dim`. Отклонения: interleaved (GPT-J-style) пары `(2i, 2i+1)`, а не half-rotation LLaMA/GPT-NeoX-style; нет dynamic NTK/YaRN/interpolation; `self._pos_scale = 0.0 if config.rope else 1.0` обнуляет **масштаб** learned `position_embedding`, но сами параметры остаются в `state_dict` (нулевой градиент). |
| 12 | GQA: `repeat_interleave(heads // kv_heads, dim=1)` | simplified analogue | `model.py::CausalSelfAttention.forward`, `config.py::CoreConfig.kv_heads` | Семантика группировки верна (`kv_proj` → `2*kv_heads*head_dim`, повтор K/V до числа query-голов); `kv_heads` должен делить `heads`. Отклонение: **нет KV-cache и нет экономии памяти/вычислений** при обучении — `repeat_interleave` материализует полные K/V; нет GQA-специфичных kernels. |
| 13 | Latent-KV: `kv_down(dim→kv_latent_dim)` → `kv_up(kv_latent_dim→2·heads·head_dim)` | simplified analogue | `model.py::CausalSelfAttention.forward`, `config.py::CoreConfig.kv_latent_dim` | MLA-подобная низкоранговая латентная проекция с последующим up-projection в K/V; `kv_latent_dim` и `kv_heads` взаимоисключающи. Отклонения от DeepSeek MLA: нет decoupled RoPE, absorbed-matrix трюка, per-head norm,joint compression с query, и главное — нет сжатия KV-cache при инференсе (up-projection сразу даёт полные K/V). |
| 14 | MTP: `mtp_heads[i](normalized)` → `multi_token_prediction_loss(head, labels, offsets=(i+1,))` | simplified analogue (головы) + full (loss) | `model.py::SynapseHybridCore.forward`, `objectives.py::multi_token_prediction_loss`, `growth.py::train_core` | Loss корректен: `logits[:, :-offset]` против `labels[:, offset:]`, `reduction="sum"` с `ignore_index`, деление на `valid_count` = token-weighted mean по всем offset'ам; `offsets` сортируются/дедуплицируются; пустые/все-ignored случаи дают дифференцируемый ноль. Отклонения: независимые линейные головы на **одних и тех же** `normalized`, без последовательных MTP-блоков, shared output head, спекулятивного decoding; `mtp_logits` **не входят в `model.forward["loss"]`**, а добавляются только в `growth.py::train_core` при `mtp_loss_weight > 0`. |
| 15 | Newton–Schulz `X ← ½ X (3I − XᵀX)`, `X₀ = X / max(σ_max, eps)` | simplified analogue (идеализированный) | `optim.py::newton_schulz_orthogonalize` | Кубическая карта `s → ½s(3−s²)` реализована верно; wide-матрицы транспонируются для меньшего Gram, fp16/bf16 считаются в float32, `steps ∈ 1..10`, fail-closed на ноль/нечисловые/несошедшийся SVD (Frobenius fallback). Отклонения от Muon/MuonClip, явно указанные в docstring: нет проприетарных `a/b/c`-коэффициентов, aspect-ratio scaling, fused kernel; нормировка spectral norm (SVD), а не обычная `‖X‖_F`; при малом `steps` близкие к нулю сингулярные значения сходятся медленно. |
| 16 | AdamW-like fallback | full | `optim.py::HybridMuonOptimizer._step_adamw` | `exp_avg`, `exp_avg_sq`, bias correction `1−β^step`, `denom = sqrt(v)/sqrt(bc2) + eps`, decoupled `param.mul_(1 − lr·wd)`, `addcdiv_(..., value=−lr/bc1)` — совпадает с published/torch AdamW по форме (включая место `eps`). `torch.optim.AdamW` намеренно не используется как база. Отклонения: нет AMSGrad/fused/foreach/capturable, sparse-градиенты запрещены, LR-schedule вынесен наружу; 2D-параметры идут не сюда, а в NS-ветку. |
| 17 | Momentum в NS-ветке: `buffer = momentum·buffer + grad` | simplified analogue | `optim.py::HybridMuonOptimizer._step_matrix` | Отклонение от типичного Muon `buf = momentum·buf + (1−momentum)·grad` (lerp): множитель `(1−momentum)` на градиенте отсутствует, что меняет эффективный масштаб накопления; это инспектируемая реализация прототипа, а не воспроизведение коэффициентов MuonClip. |
| 18 | Bradley–Terry `−log σ(r⁺ − r⁻)` | full (loss tensor) + diagnostic (пары) | `objectives.py::bradley_terry_preference_loss`, `growth.py::train_core` | `probability = sigmoid(pos − neg).clamp_min(eps)`, `−log(probability).mean()`; тесты сверяют closed form, монотонность, `log(2)` при нулевом margin и градиент. Отклонения: **cap через `clamp_min` обнуляет градиент** в насыщенной области (в отличие от `softplus(r⁻ − r⁺)`); `r` — это `value_head` выходы, а не отдельно обученная reward model; пары синтезируются из verified/rejectedExperienceStore (`pair_count = min(..., 8)`), нет RLHF/PPO/KL/β-члена. |
| 19 | GRPO `A_i = (r_i − mean(r)) / (std(r) + eps)`, `unbiased=False` | diagnostic | `objectives.py::group_relative_advantages`, `growth.py::train_core` | Формула реализована точно (population std, `eps=1e-8`, float64, JSON-safe floats, честный отказ на нечисловые данные). Отклонение от published GRPO: нет policy gradient, ratio/clip, KL, сэмплирования действий, learned critic и обновления весов; в `growth.py` вызывается на `output["values"].detach()` — то есть на предсказаниях value head, а не на reward-сэмплах; используется только как `grpo_advantage_abs_mean`. |
| 20 | SAE `MSE(x, x̂) + λ‖z‖₁` (`λ·latent.abs().mean()`) | full (для крошечного SAE), diagnostic (как проба) | `objectives.py::SparseAutoencoder.loss`, `sae_interpretability_report`, `growth.py::train_core` | Encoder `Linear`→ReLU→decoder `Linear`; loss дифференцируем и конечен; `l1_weight ≥ 0`; report отдаёт только агрегаты (`active_fraction`, `mean_l1`, `top_activations`), без сырых активаций. Отклонения: `mean(abs(z))` вместо per-sample `‖z‖₁`; нет unit-norm decoder, tied init, TopK/JumpReLU, dead-feature resampling, steering; SAE обучается **своим** `AdamW(lr=1e-3)` на `hidden_states = normalized.detach()` и `in_core_loss=False`. |
| 21 | `L(C) = a·C^b + c` fit (`c ≥ 0`, 16-шаговая детерминированная сетка) | diagnostic | `objectives.py::fit_power_law`, `scaling_law_report`, `growth.py::train_core` | pure-stdlib log-log OLS по `log(C)`, `b = slope`, `a = exp(intercept)`, выбор `c` по `R²` в пространстве потерь (R² не клэмпится), честный `fitted: False` с `reason`; `C = 6·N·D` — объявленный proxy, не измеренные FLOPs. Отклонение/важно: в `growth.py` все `N` равны `parameter_count` одного прогона, а `D = step·batch_size·max_seq_len` — **не реальное число токенов** и не умножается на `gradient_accumulation_steps`; это fit кривой step-loss одного запуска, а не scaling-law исследование. |
| 22 | `J(a,θ) = L_task + λ1·C_compute + λ2·C_memory + λ3·L_regression + λ4·C_latency` | diagnostic | `evolution.py::evolution_objective`, `compare_candidates`, `architecture_search_report` | Score по полям уже существующего `manifest.json`: `L_task = validation_after.loss`, `C_compute = log1p(steps·parameter_count)/log1p(1e9)`, `C_memory = checkpoint_bytes/fp32_tensor_bytes`, `L_regression` = эвристика от `validation_loss_improved` + bounded `relative_l2_delta`, `C_latency` = `duration_ms`/step-count proxy; `EvolutionWeights` задаются вызывающим. Отклонения отresearch-цели владельца: **нет оптимизатора по `a`**, нет измеренных FLOPs/латентности/behavioral exam, единицы разнородны, члены обрезаны `[0,1]`; `architecture_search_report` явно отдаёт `"architecture_search": "not implemented"`; `duration_ms` в манифест `growth.py` не пишет, поэтому работает step-count fallback. |
| 23 | QK-Clip helper `scale = min(1, max_logit / max\|logits\|)`, floor `1e-6` | simplified analogue | `optim.py::qk_clip_scale`, `HybridMuonOptimizer` | Математика bound'а верна, нечисловые logits fail-closed к `1e-6`, detached float32 scalar. Отклонения от published QK-Clip: нет per-head/per-layer/per-query статистик и переписывания весов Q/K; в `growth.py::_build_optimizer` `qk_clip=qk_clip_tau if >0 else 100.0` — это **float-форма**, т.е. `_qk_on_updates=True` и `qk_clip_scale` применяется к **ортогонализованным матричным обновлениям**, а не к attention logits; `config.qk_clip_tau` в `model.py` не используется вообще, `last_max_logit` только репортится. Callable-форма ( logits provider) существует в `optim.py`, но `growth.py` её не передаёт. |
| 24 | int8 symmetric: `scale = max_abs/127`, `q = clamp(round(x/scale), −127, 127)`, `x̂ = q·scale` | full (storage quantization) | `compression.py::quantize_state_dict`, `dequantize_state_dict`, `growth.py::load_candidate` | Верная симметричная per-tensor схема без zero-point; только float-тензоры с `numel ≥ min_numel(64)`, малые LayerNorm/bias остаются FP32; ошибка ≤ `scale/2` проверяется тестами (`≤ scale·0.5001 + 1e-6`); `FORMAT_INT8 = "int8_quantized_v1"`, загрузка `torch.load(weights_only=True)` + `load_state_dict(strict)`. Отклонения: нет QAT, per-channel scales, INT4/FP8, квантизации активаций и квантизованного инференса — веса восстанавливаются в FP32; `checkpoint_compression_ratio` считается по размеру всего файла (включая overhead контейнера), поэтому меньше идеальных 4×. |
| 25 | Gradient accumulation `(loss / accumulation).backward()` → один `optimizer.step()` | full (in-flight additive slice) | `growth.py::CoreTrainConfig.gradient_accumulation_steps`, `growth.py::train_core` (inner loop `for _ in range(accumulation)`) | Нормировка на число micro-batches корректна, `optimizer.zero_grad(set_to_none=True)` перед накоплением; `1 ≤ gradient_accumulation_steps ≤ 64`; `step_history` хранит средние по micro-batches. Отклонения: `steps` теперь = числу optimizer-шагов, а не micro-batches; `scaling_law_report` token proxy **не учитывает** `accumulation`; на момент чтения в `tests/unit/test_neural_core_*.py` не было тестов именно на этот срез. |
| 26 | `torch.utils.checkpoint.checkpoint(block, ..., use_reentrant=False)` | simplified analogue / opt-in engineering slice | `model.py::SynapseHybridCore.enable_gradient_checkpointing`, `growth.py::CoreTrainConfig.gradient_checkpointing` | Используется встроенный torch-механизм при `self.training and torch.is_grad_enabled()`, по блокам; это trade compute↔activation memory, **не** полный «gradient checkpointing + offloading» стек. Отклонения: `block.attn.last_max_logit` внутри checkpoint-ветки обновляется как side effect при повторном forward, что делает `attn_max_logit` диагностикой с нетривиальной семантикой; mixed precision/offloading/distributed отсутствуют (`training_engine.mixed_precision = "none"`, `offloading = "none"`). |

Дополнительно: `principle_gate` (детерминированный case-insensitive substring-фильтр с `max_chars`, без regex/модельных вызовов), `hardware_report()` (read-only), `compute_weight_delta`, `state_dict_sha256`, `preference_accuracy` — относятся к `diagnostic` и разобраны в §4.

---

## 3. Аудит градиентов и оптимизаторов

### 3.1 Что тесты действительно утверждают

| Проверка | Где |
|---|---|
| `output["loss"].backward()` и ненулевые `.grad` у `token_embedding`, `blocks[0].ssm.gate_proj`, `attn.qkv`, `moe.router`, `value_head[-1]`, `world_state_head`; конечность `loss/lm_loss/value_loss/world_loss/moe_aux_loss` | `tests/unit/test_neural_core_training.py::test_hybrid_core_forward_causality_gradients_and_generate` |
| Причинность: изменение последнего токена не меняет `logits[:, :-1]` (`atol=1e-5`), но меняет `logits[:, -1]` | там же; `tests/unit/test_neural_core_stage3_architecture.py::test_rope_gqa_mtp_shared_expert_and_zloss_forward_backward_and_causality` |
| Градиенты на `q_proj`/`kv_proj`, всех `mtp_heads`, `shared_expert[0]`, `kv_down`/`kv_up` | `tests/unit/test_neural_core_stage3_architecture.py` |
| Newton–Schulz: сохранение shape/dtype/device, неизменность входа, уменьшение `‖XᵀX − I‖_F` при росте `steps`, fail-closed zeros, валидация аргументов | `tests/unit/test_neural_core_optim.py` |
| `HybridMuonOptimizer`: уменьшение quadratic loss за 10 шагов, конечность параметров, `state_dict` roundtrip, closure, пропуск non-finite grads, `max_update_norm`, `qk_clip` float/callable | там же |
| `qk_clip_scale`: detached scalar в `(0,1]`, `1000 → 0.1`, fail-closed floor | там же |
| Bradley–Terry closed form/`log(2)`/cap/градиент; GRPO advantage как plain floats; MTP token-weighted mean; SAE loss/градиенты; `fit_power_law` восстановление `b≈−0.3`; `principle_gate` без эха текста | `tests/unit/test_neural_core_objectives.py` |
| Реальный `train_core` на 3 шагах в temp-workspace: `status="completed"`, `weight_update`, `checkpoint_sha256`, `int8_quantized_v1`, `activation_pointer: null`, resume/архитектурный mismatch, owner-approval fail-closed | `tests/unit/test_neural_core_training.py`, `tests/unit/test_neural_core_stage3_growth.py` |
| Детерминизм `step_history` между workspace **при явном `torch.manual_seed(1234)` снаружи** `train_core` | `tests/unit/test_neural_core_stage3_growth.py::test_train_core_stage3_step_history_is_deterministic_across_workspaces` |
| int8 roundtrip, `fp32_tensor_bytes`, сжатие > 1.5×, strict `load_state_dict` в flag-on конфигурации | `tests/unit/test_neural_core_training.py`, `tests/unit/test_neural_core_stage3_architecture.py` |

### 3.2 Что НЕ доказано

- **Сходимость** оптимизатора/обучения: тесты проверяют 10 шагов на quadratic
  problem и 1–3 шага крошечного кандидата, а не оптимизацию LM-цели.
- **Retention / отсутствие деградации / отсутствие catastrophic forgetting:**
  нет sealed holdout, frozen behavioral exam, pre-registered `α / min-effect /
  n`, multiplicity и power — обязательных по `AGENTS.md`
  (`synapse.learning.p117_stats`, `retention_stats`).
- **Численная эквивалентность между устройствами/dtype:** все прочитанные тесты
  CPU/FP32; `hardware_report()` лишь сообщает `dtype_support`, `cuda_available`,
  `mps_available`; `newton_schulz_orthogonalize` тестируется на fp16/bf16 только
  на сохранение dtype/shape, а не на совпадение результатов с FP32.
- **Точные коэффициенты MuonClip/QK-Clip:** `optim.py` прямо заявляет, что не
  воспроизводит проприетарные `a/b/c`, aspect-ratio scaling, fused kernels и
  per-head QK-Clip; `ns_steps=5` и `qk_clip_max_logit` — параметры прототипа.
- **Global minimum / оптимальность архитектуры:** `J(a,θ)` — bounded
  diagnostic score по манифестам, `architecture_search: "not implemented"`.
- **Качество весов / рассуждение / интеллект:** см. фактический замер в §5;
  зелёный `pytest` доказывает только прохождение кодовых путей и контрактов.

### 3.3 Известные проблемы из design notes (с подтверждением по коду)

1. `torch.manual_seed(train_cfg.seed)` вызывается в `growth.py::train_core`
   **после** создания `model` (`model = loaded_model or SynapseHybridCore(config)`),
   поэтому инициализация весов `seed` не контролируется до явной фиксации
   внешнего RNG. Комментарий в
   `tests/unit/test_neural_core_stage3_growth.py` это прямо оговаривает;
   `scripts/neural_core_baseline.py` обходит проблему вызовом
   `torch.manual_seed(args.seed)` до `train_core`.
2. `_evaluate` в `growth.py` считает **только базовый objective**
   (`model(...)` с `labels/lm_weight/value_targets`, ключи `loss`, `lm_loss`,
   `value_loss`, `world_loss`, `moe_aux_loss`). `validation_before` /
   `validation_after` и `validation_loss_improved` не учитывают
   `preference_weight*bradley_terry + mtp_weight*mtp_loss` из
   `objectives["total_loss_formula"]`.
3. Пары для preference loss могут быть равны нулю: `verified_items` и
   `rejected_items` берутся только из `train_items`,
   `pair_count = min(len(verified_items), len(rejected_items), 8)`; если все
   rejected-примеры попали в validation split из-за hash split,
   `preference_items = []` и BT-член молча пропускается при
   `preference_loss_weight > 0` (`preference_metrics.pairs = 0`; тест
   утверждает лишь `pairs >= 0`).
4. `mtp_heads` не входят в `model.forward["loss"]`: они возвращаются как
   `mtp_logits` и используются только в `growth.py::train_core` при
   `mtp_loss_weight > 0` (плюс дополнительный forward-расход при
   `mtp_steps > 0`).
5. SAE-проба никогда не входит в core loss: свой `AdamW`, detached
   `hidden_states`, `sae_diagnostic.in_core_loss = False`, только
   `sae_metrics`/`sae_interpretability_report`.
6. `hardware_report()` не выбирает backend/precision/batch:
   `recommended` — bounded heuristic («the candidate lifecycle does not
   automatically apply it»), обучение остаётся CPU/FP32.
7. `qk_clip_tau` не применяется к attention logits (см. №23 таблицы §2):
   это bound на матричные обновления в `HybridMuonOptimizer`, а
   `attn_max_logit` — только отчёт.
8. `scaling_law_report` в манифесте использует прокси
   `step·batch_size·config.max_seq_len` как «токены», без фактических длин
   последовательностей и без множителя `gradient_accumulation_steps`;
   `parameter_count` постоянен в пределах прогона (§2, №21).
9. `moe_aux_loss` не умножается на `lm_weight` (§2, №3/№6): rejected-примеры
   не участвуют в LM-цели, но участвуют в load-balancing роутера.
10. `values` берётся из `normalized[:, -1, :]` при right-padding (§2, №4):
    нет выборки последней валидной позиции; влияние на `value_mse` тестами не
    измерено.

---

## 4. Классификация: полные реализации / упрощённые аналоги / диагностики / гипотезы

| Категория | Что входит | Почему так классифицировано |
|---|---|---|
| **full** | `ByteTokenizer` (UTF-8 bytes 0..255 + `PAD_ID/BOS_ID/EOS_ID`, `VOCAB_SIZE=259`); `SynapseHybridCore.forward` + `.backward()`; causal CE с масками; `lm_weight`/`ignore_index`/finite mask; `tied lm_head`; causal + key padding mask; `torch.optim.AdamW` и явный AdamW-like fallback; `Bradley-Terry` loss tensor; `multi_token_prediction_loss`; int8 checkpoint storage (`FORMAT_INT8`); immutable версии `CoreRegistry`; детерминированный hash `split_corpus`; owner-approved `train_core`/`self_improve_core`/`self_develop_core`; `clip_grad_norm_`; `gradient_accumulation_steps` (in-flight срез); `torch.utils.checkpoint` opt-in (in-flight срез) | Операция реализована целиком в рамках собственной заявленной формулировки и проверена целевыми тестами (для in-flight среза тесты на момент чтения отсутствуют — это оговорка, а не утверждение покрытия). |
| **simplified analogue** | GQA `repeat_interleave` и `kv_latent_dim` up-projection **без KV-cache savings**; dense `expert_outputs = torch.stack([expert(flat) for expert in self.experts])` (все эксперты считаются для всех токенов, градиент получают только выбранные); идеализированный Newton–Schulz без коэффициентов MuonClip; эвристический `qk_clip_scale`; `_pos_scale = 0.0` для learned `position_embedding` при RoPE (параметры остаются); `GatedRecurrentStateSpace` как diagonal gated recurrence вместо S4/Mamba; `value_head`/`world_state_head` как прототипы голов; MTP как независимые линейные головы; `SparseMixtureOfExperts` top-k router без capacity factor; router z-loss внутри `aux` | Математический жест публичного подхода сохранён, но опущены ключевые механизмы (кэш, sparse dispatch, kernel, дискретизация, коэффициенты, sequential MTP modules). Это рабочий код, **не** воспроизведение опубликованного алгоритма/масштаба. |
| **diagnostic** | `group_relative_advantages`; `sae_interpretability_report` / `sae_metrics` / `SparseAutoencoder` probe; `fit_power_law` / `scaling_law_report`; `principle_gate`; `hardware_report`; `evolution_objective` / `compare_candidates` / `architecture_search_report` (`J(a,θ)`); `step_history`; `weight_update` / `compute_weight_delta` / `own_weight_summary`; `validation_before` / `validation_after` / `validation_loss_improved`; `checkpoint_compression_ratio`; `attn_max_logit`; `preference_accuracy`; `training_engine.stability` | Читают/агрегируют уже существующие данные и поля `manifest.json`, не изменяют политику, не сэмплируют RL rollout'ы, не обновляют `λ`, не принимают решений, не активируют/промотируют. Диагностическая реализация **не** выдаётся за полный алгоритм обучения. |
| **hypothesis** | learned router / `h_{t+1}=h_t+Σ g_i F_i` / Fusion Layer; GNN, Vision Encoder, мультимодальность, полноценная планирующая world model; RL/PPO/RLHF/GRPO policy-gradient update; distillation из Qwen; SFT/pretraining своего ядра в масштабе; 50–300M и 150–300M прогоны; distributed/elastic training, NCCL/RCCL/MPI, FlashAttention/fused kernels; mixed precision, offloading, INT4; Rust core/HAL/backends/PyO3; activation/promotion/rollback lifecycle; independent holdout behavioral exam для собственного ядра; equal-compute сравнение `Dense Transformer` / `MoE` / `SSM` / `hybrid` на 1M/10M/50M | Research-only/roadmap, явно помечено `blocked`/`research_only`/`not implemented` в `docs/architecture/universal-compute-platform.md`, `training-engine.md`, `evolution-engine.md`, `synapse/cognition/development.py::assess_evolution` (L4/L5). Расширение до центрального доказательства (§58) не производится. |

---

## 5. Воспроизводимый baseline и фактическая проверка качества весов

### 5.1 Точная команда

`scripts/neural_core_baseline.py` — операторский CLI (появился в ходе аудита).
По умолчанию создаёт изолированные `tempfile.mkdtemp()` для workspace и
output-dir **вне репозитория**, пишет `baseline.json` и `loss_curve.svg`, не
коммитит/не пушит, передаёт `owner_approved=True` как явное локальное согласие
оператора (платформенный gate `InvocationService` не обходится), `resume=False`
— обучение с нуля.

```powershell
.\.venv\Scripts\python.exe scripts\neural_core_baseline.py --steps 6 --batch-size 2 --seed 42 --learning-rate 3e-4 --optimizer adamw --verified-examples 12 --rejected-examples 3
```

Дополнительные флаги: `--gradient-accumulation 1..16`,
`--gradient-checkpointing`, `--workspace <вне репозитория>`,
`--output-dir <вне репозитория>`; `--help` — источник истины по флагам.
Ограничения CLI: `steps 1..50`, `batch-size 1..16`,
`verified-examples 4..128`, `rejected-examples 0..32`,
`learning-rate 1e-6..1e-2`; `TINY_CONFIG` = `CoreConfig(dim=16, layers=2,
heads=2, max_seq_len=64, experts=2, expert_hidden=24, top_k=1)` со всеми
additive-флагами выключенными; `validation_fraction=0.25`.

### 5.2 Фактический результат одного запуска (evidence этого tiny прогона)

Команда выше была выполнена при аудите; числа — из
`C:\Users\TimeBronx\AppData\Local\Temp\synapse-core-baseline-out-hffltqzv\baseline.json`:

| Поле | Значение |
|---|---|
| `status` / `version_id` / `parameter_count` / `steps` / `seed` | `completed` / `core_20261225T112301_0a2449` / `12961` / `6` / `42` |
| `quality.mean_cross_entropy` (validation) | `12.152993` |
| `quality.perplexity` (`exp(min(loss, 20))`) | `189660.807321` |
| `quality.next_byte_accuracy` | `0.0` |
| `quality.validation_examples` / `valid_lm_positions` | `5` / `189` |
| `validation_before.loss` / `validation_after.loss` | `12.702576` / `12.407479` |
| `validation_loss_improved` | `True` |
| `training.wall_clock_seconds` / `steps_per_second` | `4.336019` / `1.383758` |
| `checkpoint_sha256` | `ff4f8899ff463af59a7c8f490b4fd2c33314e1d6e52fcf94d2618a8f995659ec` |
| `checkpoint_bytes` / `checkpoint_fp32_tensor_bytes` / `checkpoint_compression_ratio` | `39797` / `68420` / `1.72` |
| `memory_proxy.fp32_parameter_bytes_estimate` / `actual_peak_memory_measured` | `51844` / `False` |
| `weight_update.relative_l2_delta` / `l2_delta` / `max_abs_delta` / `changed_fraction` / `in_place` | `0.002409` / `0.178184` / `0.001855` / `1.0` / `False` |
| `weight_update.parent_weight_sha256` → `child_weight_sha256` | `9bf6a8c12865683bb85558ef90db28f130f5190cd2cf71d4c88341d7af0aa141` → `c6052a0f6d4cb8e9c4eea2eca9d859886f6db35a5eb9b9635248add58c80051a` |
| `versions` | `torch 2.8.0+cu126`, `python 3.12.10`, все `protocol_version = "1.0"` |

**Честная интерпретация.** Это доказательство **одного реального, но крошечного**
прогона: 6 шагов на 12 синтетических verified-примерах, 12961 параметр,
детерминированный synthetic next-byte holdout. `mean_cross_entropy = 12.153`
существенно хуже равномерного базового уровня `ln(259) ≈ 5.557`,
`next_byte_accuracy = 0.0`, perplexity ≈ `1.9·10⁵`. При этом
`validation_loss_improved = True` — флаг описывает уменьшение **базового
objective** на holdout, а не качество ассистента. `steps_per_second` —
wall-clock вокруг `train_core`; память — только прокси размера
чекпоинта/параметров, **не** измеренный пик VRAM/RSS. Вывод CLI честно
помечает прогон как «НЕ экзамен на интеллект». Никаких выводов о
масштабировании, retention, рассуждении или пригодности архитектуры из него не
следует; отрицательные/шумные результаты публикуются как есть.

### 5.3 Как проверять чекпоинт, `weight_update`, validation и поля манифеста

- При запуске **без** `--workspace` CLI удаляет временный workspace в `finally`,
  поэтому сверить `checkpoint_sha256` с файлом можно, только указав явный
  `--workspace` вне репозитория (или вызвав `train_core` в своём workspace):

```powershell
$ws = "<workspace>"
$ver = "<version_id>"
$h = (Get-FileHash -Algorithm SHA256 "$ws\.synapse\neural_core\versions\$ver\checkpoint.pt").Hash.ToLower()
$j = Get-Content "$ws\.synapse\neural_core\versions\$ver\manifest.json" -Raw -Encoding UTF8 | ConvertFrom-Json
$h -eq $j.checkpoint_sha256            # ожидается True
$j.checkpoint_format                   # int8_quantized_v1 (или float32_v1)
$j.status; $j.activated; $j.promoted; $j.changes_base_weights; $j.owner_approved
$j.corpus.train_keys_sha256; $j.corpus.validation_keys_sha256
$j.architecture; $j.train_config; $j.optimizer
$j.objectives; $j.diagnostics; $j.scaling_law_report; $j.training_engine
$j.hardware; $j.sae_metrics; $j.preference_metrics
(Get-Content "$ws\.synapse\neural_core\versions.json" -Raw | ConvertFrom-Json).activated_pointer  # null
```

- `load_candidate()` в `growth.py` уже делает эту проверку fail-closed:
  `core_checkpoint_hash_mismatch` / `core_checkpoint_invalid`, затем
  `torch.load(..., map_location="cpu", weights_only=True)`,
  `dequantize_state_dict` и `model.load_state_dict(state)`.
- `weight_update` из `compute_weight_delta`: `weights_changed=True` подтверждает,
  что веса реально сдвинулись; `parent_weight_sha256 ≠ child_weight_sha256`,
  `in_place=False`, `changed_tensors=58`, `tensor_count=58`,
  `relative_l2_delta=0.002409` — небольшое, но ненулевое изменение. Само по себе это
  **не** доказательство улучшения, а доказательство отсутствия «заглушки»
  (no-op) в обучении.
- `validation_before`/`validation_after` — базовые objective до/после шагов;
  `validation_loss_improved` — описательный булев флаг `<`, не промоушен и не
  acceptance-решение. `step_history` даёт per-step `loss`, `lm_loss`,
  `value_loss`, `world_loss`, `moe_aux_loss`, `preference_loss`, `mtp_loss`,
  `grpo_advantage_abs_mean`, `attn_max_logit`.
- В `baseline.json` те же поля дублируются в `evidence`, плюс `quality`,
  `training`, `memory_proxy`, `versions`, `optional_capabilities`,
  `ignored_options`; `loss_curve.svg` — pure-stdlib график step-loss для этого
  tiny synthetic прогона.

**Честное утверждение:** пройденные тесты (`49 passed` целевого прогона,
документированные 2954 passed полного прогона с одним транзиентным падением) доказывают только прохождение
кодовых путей и контрактов; качество обученных весов проверяется отдельно и в
данном tiny прогоне оказалось **низким** (см. таблицу выше).

---

## 6. Ограничения и разрывы

- Нет pretraining/SFT собственного ядра в масштабе: только owner-approved
  кандидаты из verified `ExperienceStore` и tiny/1–3-шаговые тесты; реальный
  `train_lora` относится к зафиксированному `Qwen/Qwen3-1.7B`, а не к своему
  ядру.
- Нет mixed precision (BF16/FP16/FP8, `autocast`, `GradScaler`), offloading,
  RAM/VRAM/SSD budget, INT4, distributed/elastic, NCCL/RCCL/MPI,
  FlashAttention/fused kernels. **Уточнение по текущему коду:** additive
  opt-in `gradient_checkpointing` (torch built-in) и
  `gradient_accumulation_steps` появились в in-flight срезе, но
  `training_engine.mixed_precision = "none"` и `offloading = "none"`;
  `hardware_report()` остаётся read-only диагностикой.
- Нет equal-compute сравнения архитектур (`Dense Transformer` / `MoE` / `SSM` /
  `Transformer+SSM` / hybrid with learned routing) на 1M/10M/50M, нет
  150–300M прогона, нет факториала `AdamW` vs `MuonClip` × `MTP` vs no MTP при
  equal data/tokens/seeds; `docs/architecture/training-engine.md` фиксирует это
  как sketch/протокол, а не как результаты.
- Нет learned router / Fusion Layer, GNN, Vision, полноценной world model,
  RL/PPO/GRPO policy update, distillation из Qwen, спекулятивного MTP-serving,
  SAE-steering.
- Нет Rust core / HAL / CUDA/ROCm/Metal/Vulkan/Triton-бэкендов / PyO3-Maturin;
  `docs/architecture/universal-compute-platform.md` — roadmap.
- Нет activation/promotion/rollback lifecycle для своего ядра:
  `activated_pointer: null`, `activated=false`, `promoted=false`, откат — выбор
  предыдущего иммутабельного кандидата оператором; `assess_evolution` L4/L5
  `research_only`.
- Нет независимого holdout behavioral exam для собственного ядра, нет frozen
  extended A exam / multitask quality / retention-измерения; отрицательные и
  незначимые retention-результаты по LoRA-траекториям зафиксированы в
  `docs/handoff.md`, `docs/models/*` и **не переносятся** на своё ядро как
  доказательство.
- Нет графиков потерь и hardware-бенчмарков для больших моделей: есть только
  `loss_curve.svg` tiny synthetic прогона, `step_history`, `hardware_report`,
  прокси `checkpoint_bytes`/`checkpoint_compression_ratio` и
  `C_compute = steps·parameter_count` (не FLOPs, не wall-clock latency).
- Нет доказательств reasoning, retention, обобщения, глобального минимума,
  «формулы интеллекта», AGI или unlimited self-learning without degradation;
  центральная гипотеза (§58) остаётся недоказанной и не подменяется этим
  аудитом.

---

## 7. Совместимость (что сохранено)

- **Additive flags, defaults off:** `CoreConfig` — `rope=False`,
  `rope_theta=10_000.0`, `kv_heads=0`, `kv_latent_dim=0`, `mtp_steps=0`,
  `qk_clip_tau=0.0`, `moe_shared_expert=False`, `moe_z_loss_weight=0.0`;
  `CoreTrainConfig` — `preference_loss_weight=0.0`, `mtp_loss_weight=0.0`,
  `sae_diagnostic=False`, `optimizer="adamw"`,
  `gradient_accumulation_steps=1`, `gradient_checkpointing=False`,
  `stability_checks=True`; `checkpoint_quantization="int8"`. Тест
  `test_legacy_and_default_cores_keep_their_parameter_contract` фиксирует
  **107073 параметров**, **75 `state_dict` keys**, наличие
  `blocks.0.attn.qkv.weight` и отсутствие `q_proj`/`kv_proj`/`mtp_heads` в
  legacy-конфигурации.
- **Формат чекпоинта:** `FORMAT_INT8 = "int8_quantized_v1"` (или
  `FORMAT_FLOAT32 = "float32_v1"`), `quantize_state_dict`/
  `dequantize_state_dict`, `torch.load(weights_only=True)`,
  `checkpoint_sha256`, `checkpoint_format`, `checkpoint_bytes`,
  `checkpoint_fp32_tensor_bytes`, `checkpoint_compression_ratio`.
  `CoreConfig.from_dict` отфильтровывает `protocol_version` и незнакомые ключи,
  поэтому старые манифесты читаются с defaults off; `resume` проверяет
  равенство конфигураций и даёт `checkpoint_architecture_mismatch`.
- **`InvocationService` gate / deny-by-default:** `neural_core/train`,
  `neural_core/self_improve` (`model:train`, risk 4, `requires_approval=True`,
  `idempotency_required=True`), `neural_core/replicate`
  (`replication:export`, risk 3), `neural_core/self_develop` (risk 4),
  `core_agent/create|manage|replicate` (`agent:lifecycle`, risk 2);
  `invoke_gated_action` превращает `DENIED`/`APPROVAL_REQUIRED` в HTTP 403 и
  добавляет `invocation_receipt` только при успехе; `request.approval is None`
  → `denied`. `owner_approved=False` → `CoreGrowthBlocked("owner_approval_required")`.
- **Owner approval, idempotency, audit:** approval reference привязан к
  `action_fingerprint`; replay по `Idempotency-Key` возвращает кэшированный
  результат; `invocation_receipt` и аудит остаются в trusted core.
- **Иммутабельность/безопасность:** `CoreRegistry.record_version` запрещает
  повторный `version_id`, проверяет `_VERSION_RE` и защиту от path escape,
  атомарно пишет `versions.json` с `activated_pointer: None`; temp-dir →
  atomic rename, rollback при ошибке `record_version`; `CoreRegistry.status()`
  отдаёт `activated=false`, `promoted=false`; `own_weight_snapshot()`/
  `own_weight_summary()` — detached read-only, `raw_values_exposed=False`;
  `compute_weight_delta` не мутирует снимки, `in_place=False`;
  `self_improvement.py` проверяет `parent_checkpoint_unchanged`;
  `replication.py` копирует чекпоинт побайтово с проверкой хэша.
- **Границы данных:** `ExperienceStore` только verified (LM + value) и
  rejected-for-value (`lm_weight=0`, `value_target=0.0`); candidate/ineligible/
  privacy_blocked/secret-like/oversize исключаются; в манифест попадают
  counts/hash/keys, не сырые тексты; `principle_gate` — дополнительный фильтр,
  а не источник данных.
- **No new deps:** optional `torch` из `training` extra (ленивый импорт в
  status API), stdlib для `objectives.py`/`evolution.py`/`hardware.py`;
  base/revision `Qwen/Qwen3-1.7B` `70d244cc…` / SHA256 `693978c7…0169b`,
  `tie_word_embeddings`, активные adapters, `init_adapter_path`-родитель и
  promotion gate не изменяются.

---

## 8. Находки, требующие внимания владельца

1. **Качество ≠ зелёные тесты.** Фактический tiny baseline: CE `12.153` хуже
   uniform `ln(259)≈5.557`, `next_byte_accuracy=0.0`, perplexity `≈1.9·10⁵`,
   при `validation_loss_improved=True` и `weights_changed=True`. Это не баг
   тестов, а честный отрицательный/шумный результат 6 шагов на 12961 параметре.
2. **`qk_clip_tau` неклиппует attention logits.** В `growth.py` он попадает
   float-аргументом в `HybridMuonOptimizer`, где `qk_clip_scale` ограничивает
   ортогонализованные матричные обновления; `model.py` о `qk_clip` не знает,
   `last_max_logit` только репортится в `diagnostics`/`step_history`.
3. **`scaling_law_report` — не scaling law.** Он fit'ит step-loss одного
   прогона с постоянным `parameter_count` и прокси «токенов»
   `step·batch_size·max_seq_len`; при `gradient_accumulation_steps > 1` прокси
   занижает число micro-батчей. `C = 6·N·D` объявлен как approximate FLOPs, не
   измеренные FLOPs.
4. **Router z-loss и MoE aux имеют неожиданные коэффициенты/маски:** z-loss
   умножается ещё и на `moe_aux_weight`; `aux` считается по `attention_mask` без
   `lm_weight`, поэтому rejected-примеры влияют на роутер.
5. **Value head читает последнюю, возможно PAD-позицию** при right-padding;
   gather по `attention_mask` отсутствует, а hidden на pad-позициях ненулевой
   из-за bias в `out_proj`/`proj`/`LayerNorm` и `shared_expert`.
6. **`clamp_min(eps)` в Bradley–Terry** ограничивает loss ценой нулевого
   градиента в насыщенной области (в отличие от `softplus`-формы).
7. **In-flight срез во время аудита:** `gradient_accumulation_steps`,
   `gradient_checkpointing`, `stability_checks`, `training_engine` в манифесте и
   `scripts/neural_core_baseline.py` добавлялись параллельно. После стабилизации
   среза добавлены `tests/unit/test_neural_core_training_engine.py` (5 passed) и
   `tests/unit/test_neural_core_evolution.py` (15 passed); остаётся открытым,
   что `stability_report` при `status="blocked"` теряется (возвращается
   `_blocked_result` без него).
8. **Расхождение учёта прогонов** между `AGENTS.md` (754/1 и 38) и
   `docs/architecture/hybrid-core-approaches.md` (902/1 и 67) при общем
   документированном полном прогоне 2954/49/1 — сверить перед любыми
   утверждениями о «текущем» количестве тестов.

**Итог:** аудит не нашёл оснований называть stage-3 полной реализацией
опубликованных алгоритмов обучения или доказательством эффективности
собственной архитектуры; корректно говорить о наборе полных малых операций,
упрощённых аналогов и честных диагностик с сохранёнными гейтами
безопасности. Все выводы об улучшении качества/retention требуют
pre-registered сравнения на sealed holdout с multiplicity и power, а не
зелёного `pytest` и не tiny-run CLI.

---

## 9. Post-audit P0/P1 resolution (2026-12-25, Phase 10)

Раздел добавлен после закрытия P0/P1; §§1–8 выше — исторический снимок
исходного аудита до исправлений, а не текущее состояние кода.

**P0 исправления (все с independent reference + gradient tests,
`tests/unit/test_neural_core_math_reference.py`, 9 passed):**
1. **QK-Clip correspondence:** `qk_clip_tau > 0` теперь применяет
   `qk_clip_scale` к конечным causal/key-valid attention logits в
   `CausalSelfAttention.forward` (detached scalar, `last_max_logit` /
   `last_pre_clip_max_logit` / `last_clip_scale` — диагностика);
   `growth.py::_build_optimizer` больше не передаёт `qk_clip_tau` в
   `HybridMuonOptimizer`; `optimizer.qk_clip_max_logit` отражает attention
   target, `qk_clip_applied_to_matrix_updates=False`; matrix-update API
   сохранён для совместимости и честно документирован как не attention-logit
   clipping.
2. **Bradley–Terry:** `F.softplus(neg − pos).mean()`, finite loss и ненулевой
   градиент в насыщенной области; устаревшее утверждение о clamp обновлено в
   `test_neural_core_objectives.py`, добавлены reference/finite-difference
   тесты.
3. **Value head right-padding:** gather последней валидной позиции по
   `attention_mask` (clamp-min 0 для полностью замаскированных строк);
   reference-тест доказывает инвариантность к PAD-токенам и конечный градиент.
4. **MoE aux / router z-loss:** независимые коэффициенты
   `moe_aux_weight * load_balance + moe_z_loss_weight * z_loss`; z-loss
   возвращается как `moe_z_loss`; aux/z-loss взвешиваются по `attention_mask *
   lm_weight` (rejected/`lm_weight=0` не влияют на роутер) через
   `token_weights`; `return_components=True` для диагностики.
5. **HybridMuon momentum:** lerp `buf = momentum * buf + (1 − momentum) * grad`
   (initial buffer zero), reference-тест сверяет обновления параметров и
   буфера с ручной формулой.
6. **Token/accumulation accounting:** `train_core` нормирует
   `model_component` по доле supervised LM токенов micro-batch в суммарных
   токенах шага (эквивалент combined-batch token mean; градиенты совпадают с
   combined-batch в пределах `atol=1e-5`), `step_history` и
   `training_engine.tokens` содержат реальные `lm_tokens`,
   `cumulative_lm_tokens`; `scaling_law_report` получает фактические
   cumulative supervised tokens; `_evaluate` взвешивает по токенам; extra
   objectives усредняются по micro-batches.
7. **Blocked training:** `_blocked_result` сохраняет `training_engine` со
   `stability` (`steps_completed`, `loss_finite`, `non_finite_gradient_events`,
   `blocked`, `blocked_reason`) для всех причин блокировки; тест проверяет
   early-corpus block и non-finite loss с сохранённым отчётом.

**P1 root cause `CE > ln(vocab_size)`:** tied `token_embedding` инициализировался
`nn.Embedding` по умолчанию `N(0, 1)`, из-за чего начальные logits имели
`std ≈ 4.05`, `max |logit| ≈ 16.97` и CE `≈ 12.33` вместо `ln(259) ≈ 5.557`.
Добавлен `SynapseHybridCore._init_parameters()`: `N(0, 0.02)` для tied
embedding, position embedding и MTP heads (имена/формы/число параметров/формат
не изменены, strict load сохранён). После исправления init CE `≈ 5.56`.
`scripts/neural_core_diagnostics.py` (6 диагностик, 7 тестов passed) дал:
uniform `5.556828`, unigram `3.756061`, reference parity `max_abs_diff = 0.0`,
finite-difference grad rel err `0.01306`, single-batch overfit `5.531138 →
2.66715` за 40 шагов, tiny-dataset overfit `5.567328 → 2.325984` за 40 шагов
(CPU, seed 42, lr 0.005; диагностики, не обобщение). Повторный baseline CLI
(6 шагов, 12 verified, 3 rejected, seed 42, lr 3e-4) дал
`validation_before/after = 5.749794 / 5.627707` (`improved=True`), средний
validation CE `5.528776`, perplexity `251.835429`, `next_byte_accuracy = 0.0`
(189 позиций) — CE теперь ниже uniform, но accuracy остаётся нулевой, это
по-прежнему крошечный синтетический прогон, не качество ассистента.

**Остаётся открытым:** finding §3.3 №1 (seed инициализации задаётся до
создания модели не внутри `train_core` — определяется вызывающим), §3.3 №2
(`_evaluate` не включает preference/MTP члены в validation_before/after),
§3.3 №3–6 (preference pairs, MTP вне forward loss, SAE probe, hardware_report
read-only) — не входили в P0; finding №8 про расхождение `AGENTS.md` не
исправлялся в этом срезе. P2–P4 реестры — `N/A` (официальные версии/лицензии
не проверялись), P5/P6 — `[B]`, P7 — `docs/architecture/phase10-report.md`.
