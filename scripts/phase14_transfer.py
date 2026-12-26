"""Length transfer using a trained shared reader and a recurrent interface to T3."""

import argparse
from concurrent.futures import ProcessPoolExecutor
import hashlib
import json
from pathlib import Path
import random
import torch
from torch import nn
from torch.nn import functional as F
from scripts.phase12_lm import build
from scripts.phase13_tasks import TASKS, SEEDS, example, holdout, problem_keys, samples, tensors
from scripts.phase14_retention import restore

PLAN = "63440389c364512379df6a3b22c514c448cb4ccc2b6a33a0d79f118a6a46c334"
LENGTHS = (7, 8, 10, 12, 16)
MODES = ("trained", "random")


def passes(series):
    sizes = {0: 384, **{n: 128 for n in LENGTHS}}
    return len(series) == 3 and all(
        set(row) == set(sizes) and all(0.9 * s <= row[n] <= s for n, s in sizes.items())
        for row in series
    )


def pack(inputs):
    """Extract query tokens and output counts from the problem format. No labels."""
    tags, memories, queries = [], [], []
    for task, x in inputs:
        tags.append(TASKS.index(task))
        q = {"associative_recall": 1, "mqar": 2, "induction": 1}.get(task, 0)
        if q:
            memories.append(x[:-q])
            queries.append(x[-q:])
        else:
            memories.append(x)
            queries.append([0] * (len(x) // 2 if task == "selective_copy" else len(x)))

    def padded(rows):
        n = max(map(len, rows))
        return torch.tensor([row + [256] * (n - len(row)) for row in rows])

    return torch.tensor(tags), padded(memories), padded(queries)


class Reader(nn.Module):
    """Task chooses its own mixture. No direction, alignment or skip labels."""

    def __init__(self, features):
        super().__init__()
        self.register_buffer("features", features, persistent=False)
        self.mix = nn.Parameter(torch.zeros(6, 4))
        self.keep = nn.Parameter(torch.zeros(259))
        self.keys = nn.Embedding(259, 32)
        self.decode = nn.Sequential(
            nn.Linear(features.shape[-1], 64), nn.SiLU(), nn.Linear(64, 259)
        )

    def forward(self, tags, memory, queries):
        valid = memory.ne(256)
        pos = torch.arange(memory.size(1))
        rank = torch.arange(queries.size(1))[None, :, None]
        gate = self.keep[memory].sigmoid() * valid
        soft = gate.cumsum(1) - gate
        prev = F.pad(memory[:, :-1], (1, 0), value=256)
        content = self.keys(queries) @ self.keys(prev).transpose(1, 2) / 4
        left = -8.0 * (pos - rank).square()
        right = -8.0 * (valid.sum(1)[:, None, None] - 1 - pos - rank).square()
        select = (
            -8.0 * (soft[:, None, :] - rank).square()
            + 4 * F.logsigmoid(self.keep[memory])[:, None, :]
        )
        scores = torch.stack([left.expand_as(right), right, select, content], dim=1)
        attn = scores.masked_fill(~valid[:, None, None, :], -torch.inf).softmax(-1)
        weights = (attn * self.mix[tags].softmax(1)[:, :, None, None]).sum(1)
        return self.decode(weights @ self.features[memory])


@torch.no_grad()
def recurrent(core, xs):
    n = max(map(len, xs))
    inputs = torch.tensor([x + [0] * (n - len(x)) for x in xs])
    state = inputs[:, 0]
    for operand in inputs[:, 1:].T:
        prompt = torch.stack([torch.full_like(state, 86), state, operand + 100], dim=1)
        prediction = core(prompt)["logits"][:, -1].argmax(-1)
        state = torch.where(operand != 0, prediction, state)
    return state.view(-1, 1).tolist()


def initialize(parent, seed, mode):
    if mode not in MODES:
        raise ValueError("unknown mode")
    core = restore(parent, seed) if mode == "trained" else build("hybrid", seed, "cpu", top_k=2)
    core.eval().requires_grad_(False)
    features = core(torch.arange(259)[:, None], return_diagnostics=True)["hidden_states"][:, 0]
    torch.manual_seed(30000 + seed)
    return core, Reader(features)


def make_bank(final):
    known, blocked = holdout("typed")
    rng = random.Random(36100)
    prefixes = sorted(x for x in blocked if len(x) == 4 and all(1 <= v <= 8 for v in x))
    rng.shuffle(prefixes)
    bank = {task: {} for task in TASKS}
    for n in ((9, *LENGTHS) if final else (9,)):
        for task in TASKS:
            rows = []
            for _ in range(64 if n == 9 else 128):
                for _ in range(256):
                    x, y = example(task, n, rng)
                    if task == "modular":
                        x[:4] = prefixes.pop()
                        y = [sum(v - 1 for v in x) % 8 + 1]
                        keys = {tuple(x)}
                    else:
                        keys = problem_keys(task, x)
                    if blocked.isdisjoint(keys):
                        blocked.update(keys)
                        rows.append((x, y))
                        break
                else:
                    raise ValueError("cannot draw unique transfer example")
            bank[task][n] = rows
    if final:
        for task in TASKS:
            del bank[task][9]
            bank[task][0] = known[task]["test"]
    return bank


@torch.no_grad()
def direct(core, task, rows):
    # Only the shape of target slots is used, all their values are removed.
    x, labels = tensors(((task, a, b) for a, b in rows), "typed")
    slots = labels.ne(-100)
    x[slots] = 256
    mask = x.ne(256)
    rank = slots.cumsum(1)
    for j in range(1, int(rank.max()) + 1):
        batch, pos = torch.where(slots & rank.eq(j))
        logits = core(x[batch], attention_mask=mask[batch])["logits"]
        x[batch, pos] = logits[torch.arange(len(batch)), pos - 1].argmax(-1)
        mask[batch, pos] = True
    if task == "modular":
        slots &= rank == rank[:, -1:]
    return [a[m].tolist() for a, m in zip(x, slots)]


@torch.no_grad()
def predict(core, net, task, rows):
    if net is None:
        return direct(core, task, rows)
    xs = [x for x, _ in rows]
    if task == "modular":
        return recurrent(core, xs)
    args = pack([(task, x) for x in xs])
    guesses = net(*args).argmax(2)
    return [a[q != 256].tolist() for a, q in zip(guesses, args[2])]


def evaluate(core, net, bank):
    result = {}
    for task, splits in bank.items():
        result[task] = {}
        for n, rows in splits.items():
            predictions = predict(core, net, task, rows)
            correct = sum(a == b for a, (_, b) in zip(predictions, rows, strict=True))
            result[task][n] = dict(correct=correct, count=len(rows), predictions=predictions)
    return result


def fit(root, parent, seed, mode):
    torch.set_num_threads(1)
    base = root / f"t-{mode}-{seed}"
    core, net = initialize(parent, seed, mode)
    dev = make_bank(False)
    if base.with_suffix(".json").exists():
        net.load_state_dict(
            torch.load(base.with_suffix(".pt"), weights_only=True, map_location="cpu")
        )
        results = json.loads(base.with_suffix(".json").read_bytes())
        if json.loads(json.dumps(evaluate(core, net, dev))) != results["dev"]:
            raise ValueError("incorrect saved reader")
        return
    _, blocked = holdout("typed")
    rng = random.Random(40000 + seed)
    opt = torch.optim.AdamW(net.parameters(), lr=0.01)
    stream = hashlib.sha256()
    history = []
    for step in range(1, 1801):
        batch = [(t, x, y) for t in TASKS[:-1] for x, y in samples(t, 8, rng, blocked)]
        data = pack([(t, x) for t, x, _ in batch])
        labels = torch.tensor([y + [-100] * (data[2].size(1) - len(y)) for _, _, y in batch])
        for tensor in (*data, labels):
            stream.update(tensor.numpy().tobytes())
        opt.zero_grad(set_to_none=True)
        loss = F.cross_entropy(net(*data).transpose(1, 2), labels)
        loss.backward()
        nn.utils.clip_grad_norm_(net.parameters(), 1.0, error_if_nonfinite=True)
        opt.step()
        if step % 300 == 0:
            history.append(dict(step=step, loss=loss.item()))
    result = dict(
        seed=seed,
        mode=mode,
        params=sum(v.numel() for v in net.parameters()),
        stream=stream.hexdigest(),
        history=history,
        dev=evaluate(core, net, dev),
    )
    print(mode, seed, [r[9]["correct"] for r in result["dev"].values()], flush=True)
    torch.save(net.state_dict(), base.with_suffix(".pt"))
    tmp = base.with_suffix(".tmp")
    tmp.write_text(json.dumps(result, allow_nan=False))
    tmp.replace(base.with_suffix(".json"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("parent", type=Path)
    args = parser.parse_args()
    if hashlib.sha256((args.root / "phase14-t.md").read_bytes()).hexdigest() != PLAN:
        raise ValueError("wrong protocol")
    with ProcessPoolExecutor(3) as pool:
        jobs = [
            pool.submit(fit, args.root, args.parent, s, m) for m in MODES for s in SEEDS["typed"]
        ]
        for job in jobs:
            job.result()
