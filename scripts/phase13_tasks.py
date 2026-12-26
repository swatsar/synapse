"""Phase 13 T2/T3. Learn seven skills in one shared core, evaluate free answers."""

import argparse
from concurrent.futures import ProcessPoolExecutor
import hashlib
from pathlib import Path
import random
import time

import torch
from scripts.phase12_growth import expand
from scripts.phase12_lm import build, rate, save, update
from scripts.phase12_tasks import TASKS, example

PROTOCOLS = {
    "trace": ("phase13-t2.md", "1e0a2a2f1d69cf6e897cd32b2cd1c6036d23a5ddfe13da216654aa80de904ac2"),
    "typed": ("phase13-t3.md", "2bcbb2b4639e30833380159d5df4ba013a9585a410f6b97af7892ddffac22756"),
}
SEEDS = {"trace": (2401, 2402, 2403), "typed": (2501, 2502, 2503)}


def problem_keys(task, x):
    # A longer running sum and a second query can share an earlier answer.
    keys = {tuple(x)}
    if task == "modular":
        keys.add(tuple(x[:4]))
    if task == "mqar":
        keys.add(tuple(x[:-1]))
    return keys


def _bank(offset, reserved):
    banks = {}
    for i, task in enumerate(TASKS):
        rng = random.Random(13100 + offset + i)
        splits = {}
        for split, count in (("val", 144), ("test", 384), ("long", 144)):
            rows = []
            while len(rows) < count:
                n = 8 if split == "long" else 4 + len(rows) % 3
                x, y = example(task, n, rng)
                keys = problem_keys(task, x) if offset else {tuple(x)}
                if reserved.isdisjoint(keys):
                    reserved.update(keys)
                    rows.append((x, y))
            splits[split] = rows
        banks[task] = splits
    return banks


def holdout(arm="trace"):
    old = _bank(0, set())
    reserved = set()
    for task, splits in old.items():
        for rows in splits.values():
            for x, _ in rows:
                reserved.update(problem_keys(task, x))
    banks = _bank(1000, reserved)
    if arm == "typed":
        banks = _bank(2000, reserved)
    return banks, reserved


def samples(task, count, rng, reserved, first_pair=None):
    for j in range(count):
        for _ in range(512):
            x, y = example(task, rng.randrange(4, 7), rng)
            if task == "modular" and first_pair is not None:
                left, right = divmod((first_pair + j) % 64, 8)
                x[:2] = [1 + left, 1 + right]
                y = [1 + sum(v - 1 for v in x) % 8]
            if reserved.isdisjoint(problem_keys(task, x)):
                yield x, y
                break
        else:
            raise ValueError("no disjoint training sample")


def encode(task, x, y, arm):
    tag = 80 + TASKS.index(task)
    if arm in PROTOCOLS and task == "modular":
        seq = [tag, x[0]]
        labels = [-100, -100]
        total = x[0]
        for v in x[1:]:
            total = (total + v - 2) % 8 + 1
            seq.extend([v + 100 if arm == "typed" else v, total])
            labels.extend([-100, total])
    elif arm in PROTOCOLS and task == "mqar":
        seq = [tag] + x[:-2] + [x[-2], y[0], x[-1], y[1]]
        labels = [-100] * (len(seq) - 3) + [y[0], -100, y[1]]
    else:
        delimiter = [] if arm in PROTOCOLS and task in ("associative_recall", "induction") else [61]
        prefix = [tag] + x + delimiter
        seq = prefix + y
        labels = [-100] * len(prefix) + y
    return seq + [256] * (24 - len(seq)), labels + [-100] * (24 - len(seq))


def tensors(task_rows, arm):
    encoded = [encode(t, x, y, arm) for t, x, y in task_rows]
    a, b = zip(*encoded)
    return torch.tensor(a), torch.tensor(b)


@torch.no_grad()
def evaluate(model, task, rows, arm):
    x, labels = tensors(((task, a, b) for a, b in rows), arm)
    slots = labels.ne(-100)
    x[slots] = 256
    visible = x.ne(256)
    rank = slots.cumsum(1)
    for j in range(1, int(rank.max()) + 1):
        batch, pos = torch.where(slots & rank.eq(j))
        logits = model(x[batch], attention_mask=visible[batch])["logits"]
        x[batch, pos] = logits[torch.arange(len(batch)), pos - 1].argmax(-1)
        visible[batch, pos] = True
    if task == "modular":
        slots &= rank == rank[:, -1:]
    right = x.eq(labels)
    return dict(
        acc=right[slots].float().mean().item(),
        exact=(right | ~slots).all(1).float().mean().item(),
        count=len(rows),
        correct=int((right | ~slots).all(1).sum()),
    )


def measure(model, banks, arm, split):
    model.eval()
    result = {t: evaluate(model, t, splits[split], arm) for t, splits in banks.items()}
    model.train()
    return result


def train(root, arm, seed):
    torch.set_num_threads(1)
    banks, reserved = holdout(arm)
    protocol = PROTOCOLS[arm][1]
    rng = random.Random(seed)
    model = build("hybrid", seed, "cpu", top_k=2)
    opt = torch.optim.AdamW(model.parameters(), lr=0.003)
    name = f"joint-{arm}-{seed}"
    start = time.perf_counter()
    history = []
    result = dict(arm=arm, seed=seed, params=model.parameter_count(), history=history)
    checkpoint = root / (name + "-progress.pt")
    first = 1
    if checkpoint.exists():
        saved = torch.load(checkpoint, map_location="cpu", weights_only=True)
        if (saved["seed"], saved["protocol"]) != (seed, protocol):
            raise ValueError("wrong training checkpoint")
        model.load_state_dict(saved["weights"])
        opt.load_state_dict(saved["opt"])
        rng.setstate(saved["rng"])
        torch.set_rng_state(saved["torch_rng"])
        history.extend(saved["history"])
        first = history[-1]["step"] + 1
        start -= history[-1]["seconds"]
    for step in range(first, 6201):
        first_pair = 6 * (step - 1) if arm == "typed" else None
        batch = ((t, x, y) for t in TASKS for x, y in samples(t, 6, rng, reserved, first_pair))
        x, labels = tensors(batch, arm)
        lr = rate(step, 6000) if step <= 6000 else 0.0003
        loss, grad = update(model, opt, x, lr, labels=labels)
        if step % 600 == 0:
            val = measure(model, banks, arm, "val")
            stamp = time.perf_counter() - start
            history.append(dict(step=step, loss=loss, grad=grad, val=val, seconds=stamp))
            if step < 6000:
                temp = checkpoint.with_suffix(".tmp")
                torch.save(
                    dict(
                        seed=seed,
                        protocol=protocol,
                        weights=model.state_dict(),
                        opt=opt.state_dict(),
                        rng=rng.getstate(),
                        torch_rng=torch.get_rng_state(),
                        history=history,
                    ),
                    temp,
                )
                temp.replace(checkpoint)
            print(
                name,
                step,
                round(stamp, 1),
                [round(v["exact"], 3) for v in val.values()],
                flush=True,
            )
        if step == 6000:
            result["test"] = measure(model, banks, arm, "test")
            result["long"] = measure(model, banks, arm, "long")
            with (root / (name + ".pt")).open("xb") as f:
                torch.save(model.state_dict(), f)
            old = len(opt.state)
            model, opt = expand(model, opt, 1215, 2, True)
            result["growth"] = dict(
                before=old,
                carried=len(opt.state),
                params=model.parameter_count(),
                immediate=measure(model, banks, arm, "test"),
            )
    result["growth"]["continued"] = measure(model, banks, arm, "test")
    result["seconds"] = time.perf_counter() - start
    with (root / (name + "-1m.pt")).open("xb") as f:
        torch.save(model.state_dict(), f)
    save(root, name, result)


def stable(rows, task, arm="trace"):
    rows = tuple(rows)
    if sorted((r["seed"], r["arm"]) for r in rows) != [(s, arm) for s in SEEDS[arm]]:
        raise ValueError("three distinct registered seeds required")
    scores = []
    for row in rows:
        tail = [x for x in row["history"] if x["step"] in (4800, 6000)]
        if [x["step"] for x in tail] != [4800, 6000]:
            raise ValueError("missing or duplicated validation")
        scores.extend(x["val"][task]["exact"] for x in tail)
        scores.append(row["test"][task]["exact"])
    return all(0.90 <= x <= 1 for x in scores)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("--arm", choices=tuple(PROTOCOLS), default="trace")
    args = parser.parse_args()
    root, arm = args.root, args.arm
    filename, protocol = PROTOCOLS[arm]
    if hashlib.sha256((root / filename).read_bytes()).hexdigest() != protocol:
        raise ValueError("protocol mismatch")
    with ProcessPoolExecutor(max_workers=3) as pool:
        jobs = [
            pool.submit(train, root, arm, s)
            for s in SEEDS[arm]
            if not (root / f"joint-{arm}-{s}.json").exists()
        ]
        for f in jobs:
            f.result()
