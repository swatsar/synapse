"""Evaluate saved Phase 14 models, never optimize on the resulting tests."""

import argparse
from concurrent.futures import ProcessPoolExecutor
import hashlib
import json
from pathlib import Path

import torch

from scripts import phase14_growth as g
from scripts import phase14_retention as r
from scripts import phase14_transfer as t
from scripts.phase12_lm import build, score, stream
from scripts.phase13_lm import digest

SHARP = "a39c0e5bca3f0888c8308402577874f8389f550089a28445ef436e0e24737444"


def verify_predictions(rows, rec):
    guesses = rec["predictions"]
    right = sum(a == b for a, (_, b) in zip(guesses, rows, strict=True))
    if rec["count"] != len(rows) or right != rec["correct"]:
        raise ValueError("recount mismatch")
    return right


def persist(path, data):
    encoded = json.dumps(data, allow_nan=False, separators=(",", ":"))
    if path.exists():
        if json.loads(path.read_bytes()) != json.loads(encoded):
            raise ValueError(f"inconsistent replay {path}")
    else:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(encoded, encoding="utf8")
        tmp.replace(path)


def load_reader(root, parent, seed, mode):
    name = f"t-{mode}-{seed}"
    info = json.loads((root / f"{name}.json").read_bytes())
    core, net = t.initialize(parent, seed, mode)
    net.load_state_dict(torch.load(root / f"{name}.pt", map_location="cpu", weights_only=True))
    net.eval()
    if (info["mode"], info["seed"]) != (mode, seed) or info["history"][-1]["step"] != 1800:
        raise ValueError(name)
    replay = t.evaluate(core, net, t.make_bank(False))
    if json.loads(json.dumps(replay)) != info["dev"]:
        raise ValueError("dev changed")
    return core, net, info["stream"]


@torch.no_grad()
def test_seed(root, parent, seed):
    torch.set_num_threads(1)
    bank = t.make_bank(True)
    readers = {mode: load_reader(root, parent, seed, mode) for mode in t.MODES}
    if len({v[2] for v in readers.values()}) != 1:
        raise ValueError("different training examples")
    results = {"direct": t.evaluate(readers["trained"][0], None, bank)}
    for mode, (core, net, _) in readers.items():
        for setting in ("soft", "sharp", "sharp_mix"):
            if setting == "sharp":
                net.keep.mul_(20)
            if setting == "sharp_mix":
                net.mix.mul_(20)
            results[f"{mode}_{setting}"] = t.evaluate(core, net, bank)
    for group in results.values():
        for task, splits in bank.items():
            for n, rows in splits.items():
                verify_predictions(rows, group[task][n])
    persist(root / f"answers-{seed}.json", results)
    print(seed, "predictions checked", flush=True)
    return {
        arm: {task: {n: v["correct"] for n, v in splits.items()} for task, splits in z.items()}
        for arm, z in results.items()
    }


def transfer(root, parent):
    persist(root / "transfer-inputs.json", t.make_bank(True))
    with ProcessPoolExecutor(3) as pool:
        jobs = [pool.submit(test_seed, root, parent, seed) for seed in t.SEEDS["typed"]]
        runs = [j.result() for j in jobs]
    passed = {
        arm: {task: t.passes([z[arm][task] for z in runs]) for task in t.TASKS} for arm in runs[0]
    }
    persist(root / "transfer-summary.json", dict(seeds=t.SEEDS["typed"], runs=runs, passed=passed))
    print(passed)


def growth(root, cache):
    train, val, test = g.corpus(cache)
    meta = json.loads((root / "device.json").read_bytes())
    if meta["windows"] != [digest([x]) for x in (train, val, test)]:
        raise ValueError("corpus changed")
    blocks = []
    drift = []
    for seed in g.SEEDS:
        rows = g.read_block(root, seed)
        expected = digest([stream(train, 400, 32, seed)])
        for arm, row in rows.items():
            if row["order"] != expected:
                raise ValueError("incorrect batches")
            model = build("hybrid", seed, "cpu", expert_hidden=1215)
            path = root / f"g-{seed}" / f"g-{seed}-{arm}.pt"
            model.load_state_dict(torch.load(path, map_location="cpu", weights_only=True))
            metrics = score(model, test)
            delta = metrics["ce"] - row["test"]["ce"]
            if abs(delta) > 1e-5 or metrics["tokens"] != 16128:
                raise ValueError("CE replay mismatch")
            drift.append(
                dict(
                    arm=arm, seed=seed, ce_diff=delta, acc_diff=metrics["acc"] - row["test"]["acc"]
                )
            )
        blocks.append({k: v["test"]["ce"] for k, v in rows.items()})
    decisions = g.compare(
        *[[row["staged"] - row[arm] for row in blocks] for arm in ("early", "lift")]
    )
    persist(
        root / "growth-summary.json",
        dict(seeds=list(g.SEEDS), metrics=blocks, replay=drift, decisions=decisions),
    )
    print(decisions)


def retention_group(runs):
    if set(runs) != set(t.SEEDS["typed"]):
        raise ValueError("incomplete retention group")
    losses = {
        seed: {task: 384 - v["old"][task]["correct"] for task in t.TASKS}
        for seed, v in runs.items()
    }
    minimum = min(384 - d for row in losses.values() for d in row.values())
    new = min(v["new"]["correct"] for v in runs.values())
    return dict(
        minimum_old=minimum,
        minimum_new=new,
        losses=losses,
        learned=new >= 346,
        retained=new >= 346 and minimum >= 365,
    )


def retention(root, parent):
    by_arm = {arm: {} for arm in r.RATES}
    for seed in t.SEEDS["typed"]:
        records = r.run_seed(root, parent, seed, verify_only=True)
        for arm, final in records.items():
            by_arm[arm][seed] = final
    groups = {arm: retention_group(data) for arm, data in by_arm.items()}
    persist(root / "retention-summary.json", groups)
    for arm, group in groups.items():
        print(arm, group["minimum_old"], group["minimum_new"], group["retained"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("source", type=Path)
    parser.add_argument("study", choices=["growth", "transfer", "retention"])
    a = parser.parse_args()
    torch.set_num_threads(1)
    for suffix, key in [("t", t.PLAN), ("t2", SHARP), ("g", g.PLAN), ("r", r.PLAN)]:
        if hashlib.sha256((a.root / f"phase14-{suffix}.md").read_bytes()).hexdigest() != key:
            raise ValueError("incorrect protocol")
    if a.study == "growth":
        growth(a.root, a.source)
    elif a.study == "retention":
        retention(a.root, a.source)
    else:
        transfer(a.root, a.source)
