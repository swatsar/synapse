"""Matched forks of Phase 13 training. Run in a fresh Phase 14 experiment root."""

import argparse
import copy
import hashlib
import json
import math
from pathlib import Path
import statistics
import torch

from scripts.phase12_growth import expand
from scripts.phase12_lm import build, rate, score, stream, update, windows
from scripts.phase13_lm import check_windows, digest, inputs, ledger

PLAN = "cf87c73026a4f01242e85fd143be6cb0ed4c5449c7a5597fe7b3d102678cea78"
SEEDS = range(3101, 3109)
WIDTHS = (64, 202, 478, 1029, 1215)
SCHEDULE = {"staged": WIDTHS, "early": (64,) + (1215,) * 4, "lift": WIDTHS, "scratch": (1215,) * 5}


def compare(early, lift):
    results = {}
    for name, x in (("early", early), ("lift", lift)):
        if len(x) != 8 or not all(map(math.isfinite, x)):
            raise ValueError("invalid pairs")
        wins = sum(t > 0 for t in x)
        n = sum(t != 0 for t in x)
        p = min(1.0, 2 * sum(math.comb(n, k) for k in range(min(wins, n - wins) + 1)) / 2**n)
        results[name] = dict(
            n=n, wins=wins, median=statistics.median(x), raw=p, interval=[min(x), max(x)], deltas=x
        )
    adjusted = 0
    for i, r in enumerate(sorted(results.values(), key=lambda t: t["raw"])):
        adjusted = max(adjusted, min(1.0, (2 - i) * r["raw"]))
        r.update(holm=adjusted, accepted=adjusted <= 0.05 and r["median"] >= 0.02)
    return results


def validate(rows, seed, span=80):
    if set(rows) != set(SCHEDULE) or len({r["order"] for r in rows.values()}) != 1:
        raise ValueError("mismatched arms or batches")
    for arm, widths in SCHEDULE.items():
        r = rows[arm]
        if (r["seed"], r["arm"]) != (seed, arm) or len(r["curve"]) != 5:
            raise ValueError("wrong record")
        for i, c in enumerate(r["curve"]):
            lr = rate((i + 1) * span, 5 * span) * (2 if arm == "lift" and i >= 3 else 1)
            if (c["params"], c["step"], len(c["loss"]), c["lr"]) != (
                107073 + 776 * (widths[i] - 64),
                span * (i + 1),
                span,
                lr,
            ):
                raise ValueError("incorrect schedule")
            switched = i > 0 and widths[i] != widths[i - 1]
            after = c["post_expand"]
            if switched != (after is not None):
                raise ValueError("missing or unexpected transition")
            if switched and abs(after - r["curve"][i - 1]["validation"]) > 1e-5:
                raise ValueError("unverified function preservation")
        if not math.isfinite(r["test"]["ce"]):
            raise ValueError("invalid score")
    for arm, k in [("early", 1), ("lift", 3)]:
        if rows[arm]["curve"][:k] != rows["staged"]["curve"][:k]:
            raise ValueError("inconsistent fork")
    staged, lift = (rows[k]["curve"][3] for k in ("staged", "lift"))
    if any(
        abs(a - b) > 1e-5
        for a, b in (
            (staged["post_expand"], lift["post_expand"]),
            (staged["loss"][0], lift["loss"][0]),
        )
    ):
        raise ValueError("different initial conditions before LR change")
    json.dumps(rows, allow_nan=False)


def block(root, data, seed, tick, span=80):
    train, val, test = data
    order = stream(train, 5 * span, 32, seed)
    signature = digest([order])
    forks = {}
    rows = {}
    for arm, widths in SCHEDULE.items():
        tick()
        if arm in forks:
            model, opt, curve, cpu_rng, gpu_rng = forks.pop(arm)
            torch.set_rng_state(cpu_rng)
            if train.is_cuda:
                torch.cuda.set_rng_state(gpu_rng)
        else:
            model = build("hybrid", seed, train.device, expert_hidden=widths[0])
            opt = torch.optim.AdamW(model.parameters(), lr=0.003)
            curve = []
        for i in range(len(curve), 5):
            tick()
            change = None
            if i and widths[i] != widths[i - 1]:
                model, opt = expand(model, opt, widths[i], 2, True)
                change = score(model, val)["ce"]
            losses = []
            for j in range(i * span, (i + 1) * span):
                tick()
                lr = rate(j + 1, 5 * span) * (2 if arm == "lift" and i >= 3 else 1)
                loss, norm = update(model, opt, train[order[j]], lr)
                losses.append(loss)
            curve.append(
                dict(
                    params=model.parameter_count(),
                    step=j + 1,
                    loss=losses,
                    lr=lr,
                    grad=norm,
                    post_expand=change,
                    validation=score(model, val)["ce"],
                    weights=digest(model.state_dict().values()),
                )
            )
            if arm == "staged" and i in (0, 2):
                branch = "early" if i == 0 else "lift"
                forks[branch] = (
                    *copy.deepcopy((model, opt, curve)),
                    torch.get_rng_state(),
                    torch.cuda.get_rng_state() if train.is_cuda else None,
                )
        rows[arm] = dict(seed=seed, arm=arm, order=signature, curve=curve, test=score(model, test))
        torch.save(model.state_dict(), root / f"g-{seed}-{arm}.pt")
        print(seed, arm, "finished", flush=True)
    validate(rows, seed, span)
    return rows


def corpus(cache):
    train, val, s, g = inputs(cache)
    test = windows(cache, "stories", 2048)[2][:, :64].contiguous()
    check_windows((train, val, s, g, test))
    for offset in (0, 512):
        check_windows((windows(cache, "stories", offset)[2][:, :64], test))
    return train, val, test


def read_block(root, seed):
    path = root / f"g-{seed}"
    rows = json.loads((path / "results.json").read_bytes())
    validate(rows, seed)
    for arm in rows:
        state = torch.load(path / f"g-{seed}-{arm}.pt", map_location="cpu", weights_only=True)
        if digest(state.values()) != rows[arm]["curve"][-1]["weights"]:
            raise ValueError("incorrect weights")
    return rows


def run(root, cache):
    import tempfile

    torch.set_num_threads(1)
    if hashlib.sha256((root / "phase14-g.md").read_bytes()).hexdigest() != PLAN:
        raise ValueError("wrong protocol")
    data = corpus(cache)
    with ledger(root) as tick:
        tick()
        data = tuple(x.cuda() for x in data)
        meta = dict(
            device=torch.cuda.get_device_name(),
            version=str(torch.__version__),
            windows=[digest([x]) for x in data],
        )
        info = root / "device.json"
        if info.exists() and json.loads(info.read_bytes()) != meta:
            raise ValueError("environment changed")
        if not info.exists():
            info.write_text(json.dumps(meta), encoding="utf8")
        for seed in SEEDS:
            target = root / f"g-{seed}"
            if not target.exists():
                work = Path(tempfile.mkdtemp(prefix=f"pending-{seed}-", dir=root))
                rows = block(work, data, seed, tick)
                (work / "results.json").write_text(
                    json.dumps(rows, allow_nan=False), encoding="utf8"
                )
                work.rename(target)
            read_block(root, seed)
            print("verified", seed, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("cache", type=Path)
    args = parser.parse_args()
    run(args.root, args.cache)
