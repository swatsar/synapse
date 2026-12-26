"""Phase 12 local, bounded Core Only studies. Run with python -m scripts.phase12_lm."""

import argparse
import hashlib
import json
import math
import random
import time
from contextlib import contextmanager
from pathlib import Path
from types import MethodType

import torch
from torch import nn
from torch.nn import functional as F
from synapse.neural_core.architectures import build_architecture
from synapse.neural_core.config import CoreConfig
from synapse.neural_core.experiments import _read_parquet_text
from synapse.neural_core.model import GatedRecurrentStateSpace, SynapseHybridCore

PROTOCOL = "25a89f65f2668830ff9c718306379991fa67681855d614b380ce7afd26e48328"


@contextmanager
def budget(root):
    """One shared, exclusive ledger. Crash leaves a lock for manual reconciliation."""
    lock = root / "running"
    lock.touch(exist_ok=False)
    ledger = root / "spent.txt"
    start = time.perf_counter()
    spent = float(ledger.read_text()) if ledger.exists() else 0

    def tick():
        if not 0 <= spent + time.perf_counter() - start < 2660:
            raise TimeoutError("45 minute Phase 12 limit (40s shutdown reserve)")

    try:
        tick()
        yield tick
    finally:
        ledger.write_text(str(spent + time.perf_counter() - start))
        lock.unlink()


def scan(layer, x, attention_mask=None):
    """Parallel prefix composition of the same diagonal affine maps s -> a*s+b."""
    a = layer.gate_proj(x).sigmoid()
    if attention_mask is not None:
        a = a.masked_fill(~attention_mask.unsqueeze(-1), 1.0)
    b = (1 - a) * layer.candidate_proj(x).tanh()
    i = 1
    while i < x.size(1):
        b = torch.cat((b[:, :i], b[:, i:] + a[:, i:] * b[:, :-i]), 1)
        a = torch.cat((a[:, :i], a[:, i:] * a[:, :-i]), 1)
        i *= 2
    if attention_mask is not None:
        b = b * attention_mask.unsqueeze(-1)
    return layer.dropout(layer.out_proj(b))


def parallel(model):
    for layer in model.modules():
        if isinstance(layer, GatedRecurrentStateSpace):
            layer.forward = MethodType(scan, layer)
    return model


def count_scores(train, x, order):
    """Back off to the longest available prefix at a window's left edge."""
    start = time.perf_counter()

    def index(t, k):
        ids = t[:, k - 1 :].clone()
        for j in range(1, k):
            ids += 259**j * t[:, k - 1 - j : -j]
        return ids.flatten()

    total = hits = 0
    rows = x.shape[0]
    for k in range(min(order, 2), order + 1):
        counts = torch.bincount(index(train, k), minlength=259**k).view(-1, 259)
        # No model scores the first byte. Only position 1 needs bigram backoff.
        targets = x[:, 1:] if k == 1 else x
        if k < order:
            targets = x[:, :k]
        ids = index(targets, k)
        ctx = ids // 259
        total -= (
            ((counts.flatten()[ids] + 0.1) / (counts.sum(1)[ctx] + 25.9))
            .double()
            .log()
            .sum()
            .item()
        )
        hits += (counts.argmax(1)[ctx] == ids % 259).sum().item()
    n = rows * (x.shape[1] - 1)
    return {
        "ce": total / n,
        "bpb": total / n / math.log(2),
        "acc": hits / n,
        "seconds": time.perf_counter() - start,
    }


def encode_pairs(x, merges):
    result = []
    for row in x.tolist():
        out = [row[0]]
        i = 1
        while i < len(row):
            pair = tuple(row[i : i + 2])
            out.append(merges.get(pair, row[i]))
            i += 2 if pair in merges else 1
        result.append(out + [256] * (len(row) - len(out)))
    return torch.tensor(result)


def windows(cache, dataset, test_offset=0):
    if dataset == "stories":

        def stories(name):
            raw = (cache / "tinystories" / (name + "_first_2000000.txt")).read_bytes()
            return [t.strip() for t in raw.split(b"<|endoftext|>")[1:-1]]

        docs = stories("train")
        random.Random(42).shuffle(docs)
        valid = stories("valid")
        groups = [docs[300:], docs[:300], valid[len(valid) // 2 :]]
    else:
        groups = [
            [
                row.encode()
                for row in _read_parquet_text(
                    cache / "wikitext2" / f"{split}-00000-of-00001.parquet"
                )
            ]
            for split in ("train", "validation", "test")
        ]
    seen = set()
    chunks = set()
    result = []
    for docs in groups:
        fresh = []
        for d in docs:
            key = b" ".join(d.lower().split())
            if not key or key in seen:
                continue
            seen.add(key)
            fresh.append(d)
        stream = b"\n".join(fresh)
        rows = []
        for pos in range(0, len(stream) - 127, 128):
            row = stream[pos : pos + 128]
            if row not in chunks:
                rows.append(row)
                chunks.add(row)
        if result:
            offset = test_offset if len(result) == 2 else 0
            if len(rows) < offset + 256:
                raise ValueError("insufficient evaluation rows")
            rows = rows[offset : offset + 256]
        result.append(
            torch.frombuffer(bytearray(b"".join(rows)), dtype=torch.uint8).long().view(-1, 128)
        )
    return result


class Recurrent(nn.Module):
    def __init__(self, kind):
        super().__init__()
        size = 116 if kind == "gru" else 100
        self.embedding = nn.Embedding(259, 48)
        self.rnn = (nn.GRU if kind == "gru" else nn.LSTM)(48, size, batch_first=True)
        self.head = nn.Linear(size, 259)

    def forward(self, input_ids, labels=None, attention_mask=None):
        logits = self.head(self.rnn(self.embedding(input_ids))[0])
        out = {"logits": logits}
        if labels is not None:
            out["loss"] = F.cross_entropy(logits[:, :-1].flatten(0, 1), labels[:, 1:].flatten())
        return out


def build(arm, seed, device, **config):
    torch.manual_seed(seed)
    if arm in ("gru", "lstm"):
        model = Recurrent(arm)
    elif arm == "dense":
        model = build_architecture("dense_transformer")
    else:
        model = parallel(SynapseHybridCore(CoreConfig(**config)))
    return model.to(device)


def rate(step, steps, lr=0.003, constant=False):
    warm = max(1, steps // 10)
    if step <= warm:
        return lr * step / warm
    if constant:
        return lr
    return lr * (0.55 + 0.45 * math.cos(math.pi * (step - warm) / (steps - warm)))


def update(model, opt, x, lr, clip=1.0, labels=None):
    for group in opt.param_groups:
        group["lr"] = lr
    opt.zero_grad(set_to_none=True)
    if labels is None:
        labels = x.masked_fill(x == 256, -100)
    out = model(x, attention_mask=x != 256, labels=labels)
    loss = out["loss"]
    if out.get("mtp_logits"):
        loss = loss + 0.1 * F.cross_entropy(
            out["mtp_logits"][0][:, :-2].flatten(0, 1), labels[:, 2:].flatten()
        )
    loss.backward()
    norm = nn.utils.clip_grad_norm_(model.parameters(), clip, error_if_nonfinite=True)
    opt.step()
    value = loss.item()
    if not math.isfinite(value):
        raise ArithmeticError("nonfinite loss")
    return value, norm.item()


@torch.no_grad()
def score(model, x):
    model.eval()
    total = hits = tokens = 0
    for batch in x.split(64):
        y = batch[:, 1:]
        valid = y != 256
        logits = model(batch, attention_mask=batch != 256)["logits"][:, :-1]
        total += F.cross_entropy(logits[valid], y[valid], reduction="sum").item()
        hits += ((logits.argmax(2) == y) & valid).sum().item()
        tokens += valid.sum().item()
    model.train()
    return dict(
        ce=total / tokens,
        acc=hits / tokens,
        bpb=total / (x.size(0) * (x.size(1) - 1) * math.log(2)),
        tokens=tokens,
    )


def stream(train, steps, batch, seed):
    g = torch.Generator().manual_seed(seed)
    order = torch.cat(
        [torch.randperm(len(train), generator=g) for _ in range(1 + steps * batch // len(train))]
    )
    return order[: batch * steps].view(steps, batch).to(train.device)


def save(root, name, row):
    with (root / (name + ".json")).open("x", encoding="utf8") as f:
        json.dump(row, f, indent=2, allow_nan=False)
    print(name, str(row.get("test", ""))[:140], flush=True)


def fit(root, name, arm, data, points, tick, threshold, batch=128, seed=1101, lr=0.003):
    train, val, test = data
    model = build(arm, seed, train.device)
    opt = torch.optim.AdamW(model.parameters(), lr=lr)
    steps = points[-1]
    order = stream(train, steps, batch, seed)
    elapsed = 0.0
    curve = []
    if train.is_cuda:
        torch.cuda.reset_peak_memory_stats()
    start = time.perf_counter()
    for step, idx in enumerate(order, 1):
        tick()
        loss, norm = update(model, opt, train[idx], rate(step, steps, lr))
        if step in points:
            elapsed += time.perf_counter() - start
            tokens = batch * (train.size(1) - 1) * step
            item = dict(
                step=step,
                tokens=tokens,
                seconds=elapsed,
                tps=tokens / elapsed,
                loss=loss,
                grad=norm,
                validation=score(model, val),
                test=score(model, test),
            )
            curve.append(item)
            save(root, f"{name}-{step}", item)
            start = time.perf_counter()
    with (root / (name + ".pt")).open("xb") as file:
        torch.save(model.state_dict(), file)
    out = dict(
        arm=arm,
        seed=seed,
        lr=lr,
        batch=batch,
        steps=steps,
        params=sum(p.numel() for p in model.parameters()),
        curve=curve,
        peak=torch.cuda.max_memory_allocated() if train.is_cuda else 0,
        time_to_quality=next(
            (p["seconds"] for p in curve if p["validation"]["ce"] <= threshold), None
        ),
        threshold=threshold,
        test=curve[-1]["test"],
    )
    save(root, name, out)
    return out


def run(root, cache, tick):
    for ds in ("stories", "wiki"):
        data = windows(cache, ds)
        results = {
            "sizes": [len(x) for x in data],
            "sha256": [hashlib.sha256(x.numpy().tobytes()).hexdigest() for x in data],
        }
        for split, x in zip(("validation", "test"), data[1:]):
            results[split] = {"uniform": dict(ce=math.log(259), acc=1 / 259, bpb=math.log2(259))}
            for k, name in enumerate(("unigram", "bigram", "trigram"), 1):
                results[split][name] = count_scores(data[0], x, k)
        save(root, ds, results)
        samples = [x.cuda() for x in data]
        for arm in ("hybrid", "dense", "gru", "lstm"):
            fit(
                root,
                ds + "-" + arm,
                arm,
                samples,
                [120, 240, 480, 960, 1920] if ds == "stories" else [100],
                tick,
                results["validation"]["bigram"]["ce"],
            )


def session(main):
    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("cache", type=Path)
    args = parser.parse_args()
    root = args.root.resolve()
    if hashlib.sha256((root / "phase12-v1.md").read_bytes()).hexdigest() != PROTOCOL:
        raise ValueError("protocol mismatch")
    torch.set_num_threads(3)
    with budget(root) as tick:
        try:
            main(root, args.cache, tick)
        except BaseException as exc:
            with (root / "errors.log").open("a") as f:
                print(main.__module__, time.time(), repr(exc), file=f)
            raise


if __name__ == "__main__":
    session(run)
