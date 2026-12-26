"""Train only on substitution, rescore all T3 tasks without rehearsal."""

import argparse
from concurrent.futures import ProcessPoolExecutor
import hashlib
import json
from pathlib import Path
import random
import torch
from scripts.phase12_lm import build, update
from scripts.phase13_tasks import TASKS, SEEDS, holdout, measure, tensors, evaluate

PLAN = "f93255bee45ae08e95805377c2dc7e227d47c12976b3bf796161640d3ce00b9c"
PARENT = "ab2eabb0c7b7a9980190c59a61473dacd60fe6ad4b6721d0ad9b2c1d691c7269"
RATES = {"slow": 0.0003, "fast": 0.001}


def substitute(x):
    return [[4, 1, 6, 8, 2, 7, 3, 5][v - 1] for v in x]


def draw(count, rng, blocked, *, reserve=False):
    rows = []
    for i in range(count):
        for _ in range(1024):
            x = rng.choices(range(1, 9), k=4 + i % 3)
            if tuple(x) not in blocked:
                if reserve:
                    blocked.add(tuple(x))
                rows.append((x, substitute(x)))
                break
        else:
            raise ValueError("exhausted split")
    return rows


def bank():
    banks, blocked = holdout("typed")
    rows = draw(384, random.Random(34100), blocked, reserve=True)
    return banks, rows, blocked


def batch(rows):
    x, labels = tensors((("copy", x, y) for x, y in rows), "typed")
    x[:, 0] = 87
    return x, labels


def retained(old, new):
    return len(old) == 7 and 346 <= new <= 384 and all(365 <= k <= 384 for k in old)


def check(model, banks, rows):
    old = measure(model, banks, "typed", "test")
    model.eval()

    def tagged(x, attention_mask):
        x = x.clone()
        x[:, 0] = 87
        return model(x, attention_mask=attention_mask)

    new = evaluate(tagged, "copy", rows, "typed")
    model.train()
    return dict(
        old=old, new=new, retained=retained([v["correct"] for v in old.values()], new["correct"])
    )


def restore(parent, seed):
    manifest = (parent / "SHA256SUMS").read_bytes()
    if hashlib.sha256(manifest).hexdigest() != PARENT:
        raise ValueError("wrong parent archive")
    name = f"joint-typed-{seed}.pt"
    hashes = {k: v for v, k in (s.split("  ", 1) for s in manifest.decode().splitlines())}
    if hashlib.sha256((parent / name).read_bytes()).hexdigest() != hashes[name]:
        raise ValueError("wrong parent checkpoint")
    model = build("hybrid", seed, "cpu", top_k=2)
    model.load_state_dict(torch.load(parent / name, weights_only=True, map_location="cpu"))
    return model


def validate_record(record, seed, arm, signature):
    history = record["history"]
    if (record["seed"], record["arm"], record["lr"], record["stream"]) != (
        seed,
        arm,
        RATES[arm],
        signature,
    ) or set(history) != {"0", "100", "400", "800"}:
        raise ValueError("inconsistent retention run")
    for result in history.values():
        if set(result["old"]) != set(TASKS):
            raise ValueError("incomplete task set")
        for stats in (*result["old"].values(), result["new"]):
            n = stats["correct"]
            if (
                stats["count"] != 384
                or not isinstance(n, int)
                or not 0 <= n <= 384
                or abs(n / 384 - stats["exact"]) > 1e-6
                or not 0 <= stats["acc"] <= 1
            ):
                raise ValueError("incorrect score")
        if result["retained"] != retained(
            [v["correct"] for v in result["old"].values()], result["new"]["correct"]
        ):
            raise ValueError("incorrect retention criterion")
    json.dumps(record, allow_nan=False)


def training_stream(seed, blocked):
    rng = random.Random(10000 + seed)
    for _ in range(800):
        yield batch(draw(24, rng, blocked))


def signature(seed, blocked):
    h = hashlib.sha256()
    for x, _ in training_stream(seed, blocked):
        h.update(x.numpy().tobytes())
    return h.hexdigest()


def run_seed(root, parent, seed, verify_only=False):
    records = {}
    torch.set_num_threads(1)
    banks, rows, blocked = bank()
    start = check(restore(parent, seed), banks, rows)
    if any(v["correct"] != 384 for v in start["old"].values()):
        raise ValueError("unexpected T3 baseline")
    expected = signature(seed, blocked)
    for arm, lr in RATES.items():
        base = root / f"r-{seed}-{arm}"
        model = restore(parent, seed)
        target = base.with_suffix(".json")
        if target.exists():
            existing = json.loads(target.read_bytes())
            model.load_state_dict(
                torch.load(base.with_suffix(".pt"), weights_only=True, map_location="cpu")
            )
            validate_record(existing, seed, arm, expected)
            history = existing["history"]
            if history["0"] != start or history["800"] != check(model, banks, rows):
                raise ValueError("inconsistent retention record")
            records[arm] = history["800"]
            continue
        if verify_only:
            raise FileNotFoundError(target)
        opt = torch.optim.AdamW(model.parameters(), lr=lr)
        stream_hash = hashlib.sha256()
        history = {0: start}
        for step, (x, labels) in enumerate(training_stream(seed, blocked), 1):
            stream_hash.update(x.numpy().tobytes())
            update(model, opt, x, lr, labels=labels)
            if step in (100, 400, 800):
                history[step] = check(model, banks, rows)
                print(seed, arm, step, flush=True)
        torch.save(model.state_dict(), base.with_suffix(".pt"))
        record = dict(seed=seed, arm=arm, lr=lr, history=history, stream=stream_hash.hexdigest())
        tmp = base.with_suffix(".tmp")
        tmp.write_text(json.dumps(record, indent=2, allow_nan=False), encoding="utf8")
        validate_record(json.loads(tmp.read_bytes()), seed, arm, expected)
        tmp.replace(target)
        records[arm] = history[800]
    return records


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("parent", type=Path)
    args = parser.parse_args()
    if hashlib.sha256((args.root / "phase14-r.md").read_bytes()).hexdigest() != PLAN:
        raise ValueError("wrong protocol")
    with ProcessPoolExecutor(3) as pool:
        jobs = [pool.submit(run_seed, args.root, args.parent, s) for s in SEEDS["typed"]]
        for job in jobs:
            job.result()
