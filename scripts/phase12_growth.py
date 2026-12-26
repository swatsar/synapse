"""Phase 12 G. Include transition cost, probe drift, and moment transport."""

import time
from dataclasses import replace

import torch
from scripts.phase12_lm import build, parallel, rate, save, score, session, stream, update, windows
from synapse.neural_core.growth_experiment import expand_expert_width
from synapse.neural_core.model import SynapseHybridCore


def prefix(p):
    return tuple(slice(0, d) for d in p.shape)


@torch.no_grad()
def expand(model, opt, width, depth, carry):
    """Identity residual paths for extra blocks, Phase 11 transfer for width."""
    device = next(model.parameters()).device
    config = replace(model.config, expert_hidden=width)
    if width != model.config.expert_hidden:
        target, _ = expand_expert_width(model, config)
    else:
        target = model
    if depth > config.layers:
        deeper = SynapseHybridCore(replace(config, layers=depth))
        for block in list(deeper.blocks)[config.layers :]:
            for branch in [
                block.ssm.out_proj,
                block.attn.proj,
                *[expert[3] for expert in block.moe.experts],
            ]:
                branch.weight.zero_()
                branch.bias.zero_()
        deeper.load_state_dict({**deeper.state_dict(), **target.state_dict()}, strict=True)
        target = deeper
    target = parallel(target.to(device))
    optimizer = torch.optim.AdamW(target.parameters(), lr=opt.param_groups[0]["lr"])
    if carry:
        params = dict(target.named_parameters())
        for name, p in model.named_parameters():
            if p not in opt.state:
                continue
            q = params[name]
            state = optimizer.state[q]
            for k, v in opt.state[p].items():
                if v.ndim == 0:
                    state[k] = v.clone()
                else:
                    state[k] = torch.zeros_like(q)
                    state[k][prefix(p)] = v
    return target, optimizer


def probe(model, x, old_params):
    model.zero_grad(set_to_none=True)
    out = model(x, labels=x, return_diagnostics=True)
    out["lm_loss"].backward()
    shared = []
    new = []
    for name, p in model.named_parameters():
        g = p.grad if p.grad is not None else torch.zeros_like(p)
        if name in old_params:
            old = old_params[name]
            shared.append(g[prefix(old)].flatten())
            if old.shape != p.shape:
                axis = next(i for i, d in enumerate(old.shape) if d != p.size(i))
                new.append(g.narrow(axis, old.size(axis), p.size(axis) - old.size(axis)).flatten())
        else:
            new.append(g.flatten())
    stats = {"ce": out["lm_loss"].item()}
    if new:
        g = torch.cat(new)
        stats.update(active=g.ne(0).float().mean().item(), added=g.numel())
    grad = torch.cat(shared)
    for label, t in (("grad", grad), ("hidden", out["hidden_states"])):
        stats[label] = [t.mean().item(), t.std().item(), t.abs().max().item()]
    model.zero_grad(set_to_none=True)
    return stats, out["logits"].detach(), grad


def transition(model, opt, width, depth, carry, x):
    old = dict(model.named_parameters())
    pre, a, g = probe(model, x, old)
    start = time.perf_counter()
    target, optimizer = expand(model, opt, width, depth, carry)
    if x.is_cuda:
        torch.cuda.synchronize()
    elapsed = time.perf_counter() - start
    post, b, h = probe(target, x, old)
    stats = dict(
        before=pre,
        after=post,
        logit_delta=(a - b).abs().max().item(),
        grad_cosine=torch.cosine_similarity(g, h, dim=0).item(),
        seconds=elapsed,
        carried=len(optimizer.state),
        previous_states=len(opt.state),
        lr=optimizer.param_groups[0]["lr"],
    )
    return target, optimizer, stats


SMALL = (64, 2)
LARGE = (1215, 2)
SCHEDULES = {
    "scratch": [LARGE] * 5,
    "staged": [(w, 2) for w in (64, 202, 478, 1029, 1215)],
    "direct": [SMALL] * 2 + [LARGE] * 3,
    "reset_adam": [SMALL] * 2 + [LARGE] * 3,
    "restart_lr": [SMALL] * 2 + [LARGE] * 3,
    "depth": [SMALL] * 2 + [(64, 23)] * 3,
    "combined": [SMALL] * 2 + [(586, 4)] * 3,
    "width": [SMALL, (478, 2), (478, 2), LARGE, LARGE],
}


def study(root, seed, arm, data, tick, phase=12):
    train, val, test = data
    schedule = SCHEDULES[arm]
    width, depth = schedule[0]
    tick()
    begin = time.perf_counter()
    model = build("hybrid", seed, train.device, expert_hidden=width, layers=depth)
    opt = torch.optim.AdamW(model.parameters(), lr=0.003)
    steps = phase * len(schedule)
    order = stream(train, steps, 32, seed)
    elapsed = 0.0
    proxy = 0
    curve = []
    transitions = []
    if train.is_cuda:
        torch.cuda.reset_peak_memory_stats()
    for i, (w, d) in enumerate(schedule):
        tick()
        changed = (w, d) != (width, depth)
        if changed:
            previous = dict(model.named_parameters())
            model, opt, audit = transition(model, opt, w, d, arm != "reset_adam", val[:8])
            elapsed += audit["seconds"]
            transitions.append(audit)
            width, depth = w, d
        params = sum(p.numel() for p in model.parameters())
        proxy += 6 * params * phase * 32 * (train.size(1) - 1)
        losses = []
        for k in range(phase):
            tick()
            step = i * phase + k
            offset = 2 * phase if arm == "restart_lr" and i >= 2 else 0
            lr = rate(step + 1 - offset, steps - offset)
            if k == 0:
                first_lr = lr
            t = time.perf_counter()
            loss, norm = update(model, opt, train[order[step]], lr)
            elapsed += time.perf_counter() - t
            losses.append(loss)
            if changed and k == 1:
                audit["after_two"] = probe(model, val[:8], previous)[0]
                del previous
        curve.append(
            dict(
                step=step + 1,
                params=params,
                loss=losses,
                grad=norm,
                first_lr=first_lr,
                validation=score(model, val),
                seconds=elapsed,
                proxy=proxy,
            )
        )
    result = dict(
        arm=arm,
        seed=seed,
        curve=curve,
        transitions=transitions,
        training_seconds=elapsed,
        proxy=proxy,
        test=score(model, test),
        peak=torch.cuda.max_memory_allocated() if train.is_cuda else 0,
        wall=time.perf_counter() - begin,
    )
    save(root, f"growth-{arm}-{seed}", result)
    return result


def run(root, cache, tick):
    data = [x[:, :64].contiguous().cuda() for x in windows(cache, "stories")]
    for seed in range(1201, 1213):
        for arm in (("scratch", "staged") if seed % 2 else ("staged", "scratch")):
            study(root, seed, arm, data, tick)
    for arm in list(SCHEDULES)[2:]:
        study(root, 1201, arm, data, tick)


if __name__ == "__main__":
    session(run)
