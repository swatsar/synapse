"""Short, single-factor exploratory comparisons using a common byte stream."""

from collections import Counter
import time
import torch
from synapse.neural_core.architectures import VariantLM, ArchitectureSpec
from synapse.neural_core.optim import HybridMuonOptimizer
from scripts.phase12_lm import (
    build,
    encode_pairs,
    parallel,
    rate,
    save,
    score,
    session,
    stream,
    update,
    windows,
)

CONFIG = {
    "shared": dict(moe_shared_expert=True),
    "gqa": dict(kv_heads=2),
    "latent": dict(kv_latent_dim=16),
    "mtp": dict(mtp_steps=1),
    "rope": dict(rope=True),
    "clip_qk": dict(qk_clip_tau=2.0),
    "no_router": dict(moe_aux_weight=0.0),
    "z_loss": dict(moe_z_loss_weight=0.001),
    "no_world": dict(world_loss_weight=0.0),
    "pairs": dict(vocab_size=291),
}
ARMS = [
    "base",
    "lr",
    "flat",
    "batch",
    "context",
    "decay",
    "clip",
    "init",
    "no_attn",
    "no_ssm",
    "no_moe",
    "muon",
    *CONFIG,
]


def control(arm, device):
    if arm not in ARMS:
        raise ValueError(arm)
    base = build("hybrid", 1101, device)
    model = base
    if arm in ("no_attn", "no_ssm", "no_moe"):
        spec = ArchitectureSpec(
            name=arm,
            use_ssm=arm != "no_ssm",
            use_attention=arm != "no_attn",
            use_moe=arm != "no_moe",
            dense_hidden=256,
            experts=4,
            expert_hidden=64,
            top_k=1,
        )
        model = parallel(VariantLM(spec).to(device))
    elif arm in CONFIG:
        model = build("hybrid", 1101, device, **CONFIG[arm])
    if model is not base:
        # Reuse identical coordinates wherever the modules have the same shape.
        state = model.state_dict()
        for k, v in base.state_dict().items():
            if k in state and state[k].shape == v.shape:
                state[k] = v
            elif arm == "pairs" and k in ("token_embedding.weight", "lm_head.weight"):
                state[k][:259] = v
        model.load_state_dict(state)
    if arm == "init":
        with torch.no_grad():
            model.token_embedding.weight.mul_(2)
            model.position_embedding.weight.mul_(2)
    return model


def factor_data(data, arm):
    merges = {}
    if arm == "pairs":
        counts = Counter()
        for row in data[0].tolist():
            counts.update(zip(row[1:], row[2:]))
        merges = {pair: i + 259 for i, (pair, _) in enumerate(counts.most_common(32))}
        data = [encode_pairs(x, merges) for x in data]
    return data, list(merges)


def run(root, cache, tick):
    data = windows(cache, "stories")
    for arm in ARMS:
        tick()
        rows, merges = factor_data(data, arm)
        train, val, test = [x.cuda() for x in rows]
        model = control(arm, train.device)
        lr = 0.001 if arm == "lr" else 0.003
        optimizer = HybridMuonOptimizer if arm == "muon" else torch.optim.AdamW
        opt = optimizer(model.parameters(), lr=lr, weight_decay=0 if arm == "decay" else 0.01)
        clip = 0.1 if arm == "clip" else 1.0
        batch = 32 if arm == "batch" else 64
        steps = 120 * 64 // batch
        order = stream(train, steps, batch, 1101)
        torch.cuda.synchronize()
        start = time.perf_counter()
        curve = []
        for step, idx in enumerate(order, 1):
            tick()
            x = train[idx]
            if arm == "context":
                x = x.reshape(-1, 64)
            loss, norm = update(model, opt, x, rate(step, steps, lr, arm == "flat"), clip)
            if step % (steps // 4) == 0:
                curve.append(dict(step=step, loss=loss, norm=norm, validation=score(model, val)))
        save(
            root,
            "control-" + arm,
            dict(
                arm=arm,
                curve=curve,
                params=sum(p.numel() for p in model.parameters()),
                steps=steps,
                batch=batch,
                merges=merges,
                seconds=time.perf_counter() - start,
                test=score(model, test),
            ),
        )


if __name__ == "__main__":
    session(run)
