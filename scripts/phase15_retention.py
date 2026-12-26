"""Phase 15 R. Paired task readouts without rehearsal, using immutable T3 parents."""

from __future__ import annotations

import argparse
import hashlib
import json
import random
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import torch

from scripts.phase12_lm import update
from scripts.phase13_tasks import SEEDS, evaluate
from scripts.phase14_retention import bank, check, restore, substitute, training_stream
from synapse.neural_core.task_readout import TaskReadout

PROTOCOL = "f9dc1733f75cb0fd1a9b22ef00aee8a39bad0f1acda28369a6474732b8060003"
ROUTES = {"native": None, "reuse": 80}


def fingerprint(module):
    digest = hashlib.sha256()
    for key, tensor in sorted(module.state_dict().items()):
        digest.update(key.encode())
        digest.update(tensor.detach().cpu().contiguous().numpy().tobytes())
    return digest.hexdigest()


def longer_rows(blocked):
    used = set(blocked)
    rng = random.Random(45123)
    result = {}
    for n in (7, 8):
        rows = []
        while len(rows) < 128:
            x = rng.choices(range(1, 9), k=n)
            if tuple(x) not in used:
                used.add(tuple(x))
                rows.append((x, substitute(x)))
        result[str(n)] = rows
    return result


def build(parent, seed, route):
    core = restore(parent, seed)
    torch.manual_seed(seed + 15000)
    return TaskReadout(core, tag=87, source_tag=ROUTES[route], rank=32)


@torch.no_grad()
def assess(model, banks, rows, longer):
    result = check(model, banks, rows)
    model.eval()

    def new_task(x, attention_mask):
        tagged = x.clone()
        tagged[:, 0] = 87
        return model(tagged, attention_mask=attention_mask)

    result["long"] = {n: evaluate(new_task, "copy", data, "typed") for n, data in longer.items()}

    def ungated(x, attention_mask):
        return model(x, attention_mask=attention_mask, force_readout=True)

    result["ungated_old"] = {
        task: evaluate(ungated, task, splits["test"], "typed") for task, splits in banks.items()
    }
    return result


def run_seed(root, parent, seed, verify):
    torch.set_num_threads(1)
    banks, rows, blocked = bank()
    longer = longer_rows(blocked)
    paired_streams = set()
    results = {}
    for route in ROUTES:
        base = root / f"r-{seed}-{route}"
        weights, target = base.with_suffix(".pt"), base.with_suffix(".json")
        model = build(parent, seed, route)
        initial = fingerprint(model.core)
        start = check(model, banks, rows)
        if not all(t["correct"] == 384 for t in start["old"].values()):
            raise ValueError("T3 baseline mismatch")
        digest = hashlib.sha256()
        if not verify:
            if weights.exists() or target.exists():
                raise FileExistsError(base)
            opt = torch.optim.AdamW(model.readout.parameters(), lr=0.003, weight_decay=0.01)
        for step, (x, labels) in enumerate(training_stream(seed, blocked), 1):
            digest.update(x.numpy().tobytes())
            digest.update(labels.numpy().tobytes())
            if not verify:
                update(model, opt, x, 0.003, labels=labels)
        if step != 800 or fingerprint(model.core) != initial:
            raise ValueError("unexpected training length or changed core")
        paired_streams.add(digest.hexdigest())
        if not verify:
            torch.save(model.readout.state_dict(), weights)
            expected = fingerprint(model.readout)
        # Reconstruct a clean parent for all final measurements.
        reloaded = build(parent, seed, route)
        reloaded.readout.load_state_dict(torch.load(weights, weights_only=True, map_location="cpu"))
        if fingerprint(reloaded.core) != initial or (
            not verify and fingerprint(reloaded.readout) != expected
        ):
            raise ValueError("checkpoint mismatch")
        end = assess(reloaded, banks, rows, longer)
        record = dict(
            seed=seed,
            route=route,
            steps=step,
            stream=digest.hexdigest(),
            core=initial,
            head=fingerprint(reloaded.readout),
            protocol=PROTOCOL,
            head_parameters=sum(p.numel() for p in reloaded.readout.parameters()),
            core_parameters=sum(p.numel() for p in reloaded.core.parameters()),
            start=start,
            end=end,
        )
        if verify:
            if json.loads(target.read_bytes()) != record:
                raise ValueError(f"result mismatch: {target}")
        else:
            with target.open("x", encoding="utf-8") as handle:
                json.dump(record, handle, indent=2, allow_nan=False)
        print(seed, route, end["retained"], end["new"]["correct"], flush=True)
        results[route] = record
    if len(paired_streams) != 1:
        raise ValueError("unpaired data")
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("parent", type=Path)
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    protocol = (args.root / "phase15-r.md").read_bytes().replace(b"\r\n", b"\n")
    if hashlib.sha256(protocol).hexdigest() != PROTOCOL:
        raise ValueError("wrong protocol")
    with ProcessPoolExecutor(3) as pool:
        jobs = [
            pool.submit(run_seed, args.root, args.parent, s, args.verify) for s in SEEDS["typed"]
        ]
        for job in jobs:
            job.result()


if __name__ == "__main__":
    main()
