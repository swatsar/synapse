"""Disjoint local tasks. CPU only. Each input includes a task tag and a separator."""

import argparse
from concurrent.futures import ProcessPoolExecutor
import random
import statistics
import time
from pathlib import Path

import torch

from scripts.phase12_lm import build, rate, save, update, parallel
from synapse.neural_core.growth_experiment import expand_expert_width

TASKS = ("copy", "reverse", "selective_copy", "associative_recall", "mqar", "induction", "modular")
ABC = ("modular", "copy", "associative_recall")


def example(task, n, rng):
    values = rng.choices(range(1, 9), k=n)
    if task == "copy":
        return values, values
    if task == "reverse":
        return values, values[::-1]
    if task == "selective_copy":
        keep = set(rng.sample(range(n), n // 2))
        return [v if i in keep else v + 10 for i, v in enumerate(values)], [
            values[i] for i in sorted(keep)
        ]
    if task == "modular":
        return values, [1 + sum(v - 1 for v in values) % 8]
    if task == "induction":
        j = rng.randrange(n - 1)
        key = rng.randrange(40, 56)
        values[j] = key
        return values + [key], [values[j + 1]]
    keys = rng.sample(range(20, 36), n)
    queries = rng.sample(keys, 2 if task == "mqar" else 1)
    return [v for pair in zip(keys, values) for v in pair] + [60] + queries, [
        values[keys.index(k)] for k in queries
    ]


def corpus(replication=False):
    banks = {}
    splits = [("train", 960), ("validation", 128), ("test", 128), ("long", 128)]
    if replication:
        # Generate the first holdout into 'seen' before replacing it with C2.
        splits.append(("test", 128))
    for i, task in enumerate(TASKS):
        rng = random.Random(9000 + i)
        seen = set()
        banks[task] = {}
        for split, count in splits:
            xs, ys = [], []
            for j in range(count):
                length = 8 if split == "long" else 4 + j * 3 // count
                while True:
                    x, y = example(task, length, rng)
                    if tuple(x) not in seen:
                        seen.add(tuple(x))
                        break
                x = [80 + i] + x + [61]
                padding = 24 - len(x) - len(y)
                xs.append(x + y + [256] * padding)
                ys.append([-100] * len(x) + y + [-100] * padding)
            banks[task][split] = (torch.tensor(xs), torch.tensor(ys))
    return banks


def curriculum_order(seed, mixed):
    order = [(task, j) for j in range(30) for task in TASKS]
    if mixed:
        random.Random(seed).shuffle(order)
    return order


def continual_metrics(matrix):
    after = [matrix[i + 1][i] for i in range(3)]
    final = matrix[-1]
    return dict(
        average=statistics.mean(final),
        acquisition=after,
        final=final,
        plasticity=[v - matrix[i][i] for i, v in enumerate(after)],
        bwt=statistics.mean(final[i] - after[i] for i in range(2)),
        fwt=statistics.mean(matrix[i][i] - matrix[0][i] for i in (1, 2)),
        forgetting=statistics.mean(
            max(r[i] for r in matrix[i + 1 : -1]) - final[i] for i in range(2)
        ),
        retention=[final[i] / v if v >= 0.5 else None for i, v in enumerate(after[:2])],
    )


def train_ids(arm, step):
    stage = step // 60
    if arm == "joint":
        return [ABC[(step * 32 + j) % 3] for j in range(32)]
    if arm == "replay" and stage:
        return [ABC[stage]] * 16 + [ABC[j % stage] for j in range(16)]
    return [ABC[stage]] * 32


def accuracy(predictions, labels):
    y = labels[:, 1:]
    valid = y != -100
    correct = predictions == y
    return dict(
        acc=correct[valid].float().mean().item(),
        exact=(correct | ~valid).all(1).float().mean().item(),
    )


@torch.no_grad()
def evaluate(model, bank, split):
    x, y = bank[split]
    x, y = x[:128], y[:128]
    model.eval()
    pred = model(x, attention_mask=x != 256)["logits"][:, :-1].argmax(-1)
    model.train()
    return accuracy(pred, y)


def train_tasks(root, banks, arm, seed):
    name = f"{arm}-{seed}"
    start = time.perf_counter()
    model = build("hybrid", seed, "cpu")
    opt = torch.optim.AdamW(model.parameters(), lr=0.003)
    curriculum = arm in ("curriculum", "mixed")
    tasks = TASKS if curriculum else ABC

    def test():
        return [evaluate(model, banks[t], "test")["acc"] for t in tasks]

    matrix = [test()]
    history = []
    order = curriculum_order(seed, arm == "mixed")
    steps = 210 if curriculum else 180
    pools = {}
    for t in tasks:
        rng = random.Random(seed + TASKS.index(t) * 10000)
        size = len(banks[t]["train"][0])
        pools[t] = [rng.sample(range(size), size) for _ in range(0, steps * 32, size)]
    exposure = {t: 0 for t in tasks}
    for i in range(steps):
        if curriculum:
            task, j = order[i]
            x, y = (a[j * 32 : j * 32 + 32] for a in banks[task]["train"])
            exposure[task] += 32
        else:
            ids = train_ids(arm, i)
            rows = []
            for task in ids:
                epoch, pos = divmod(exposure[task], len(pools[task][0]))
                idx = pools[task][epoch][pos]
                rows.append([a[idx] for a in banks[task]["train"]])
                exposure[task] += 1
            x, y = map(torch.stack, zip(*rows))
        loss, norm = update(model, opt, x, rate(i + 1, steps), labels=y)
        if (i + 1) % (70 if curriculum else 60) == 0:
            matrix.append(test())
            history.append(
                dict(
                    step=i + 1,
                    loss=loss,
                    grad=norm,
                    exposure=exposure.copy(),
                    validation=[evaluate(model, banks[t], "validation") for t in tasks],
                )
            )
    result = dict(
        arm=arm,
        seed=seed,
        tasks=tasks,
        history=history,
        matrix=matrix,
        scores={t: {split: evaluate(model, banks[t], split) for split in banks[t]} for t in tasks},
    )
    if not curriculum:
        result["metrics"] = continual_metrics(matrix)
        expanded, _ = expand_expert_width(model)
        model = parallel(expanded)
        result["post_growth"] = test()
    result["seconds"] = time.perf_counter() - start
    save(root, name, result)


def run_seed(job):
    root, seed, replication = job
    torch.set_num_threads(1)
    data = corpus(replication)
    arms = ("sequential", "replay", "joint") if seed < 1400 else ("curriculum", "mixed")
    for arm in arms:
        train_tasks(root, data, arm, seed)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--replication", action="store_true")
    args = parser.parse_args()
    seeds = range(1351, 1383) if args.replication else [*range(1301, 1313), *range(1401, 1404)]
    with ProcessPoolExecutor(max_workers=4) as pool:
        list(pool.map(run_seed, [(args.root, s, args.replication) for s in seeds]))
