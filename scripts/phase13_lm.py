"""Phase 13. Bounded CUDA replication, separate from all production paths."""

import argparse
from concurrent.futures import ProcessPoolExecutor
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import statistics
import time

import torch

from scripts.phase12_analysis import sign_test
from scripts.phase12_growth import study
from scripts.phase12_lm import build, rate, save, score, stream, update, windows
from synapse.neural_core.model import GatedRecurrentStateSpace

REGISTRY = {
    "phase13-v1.2.md": "a4e9732b4c653c30f49c9890bf2f80f644b2386af43a8fba68ce67f5d8f112be",
    "phase13-v1.md": "1b2a3547d14060eb5746b5c00c1efb9c345242e663b0ae31b76bb8ca5ac58f23",
    "phase13-v1.1.md": "809719e05d617e9572158b562b9a3d151114afde9b19d398ac58505137fd9c17",
}


@contextmanager
def ledger(root):
    lock = root / "running"
    with lock.open("x") as f:
        f.write(str(time.time()))
    path = root / "spent.txt"
    if (root / "device.json").exists() and not path.exists():
        raise ValueError("existing GPU series without ledger")
    spent = float(path.read_text()) if path.exists() else 0
    started = time.perf_counter()

    def tick():
        if not 0 <= spent <= spent + time.perf_counter() - started < 3240:
            raise TimeoutError("Phase 13 GPU limit, 60 s reserved")

    try:
        tick()
        yield tick
    finally:
        temp = root / "spent.tmp"
        temp.write_text(str(spent + time.perf_counter() - started))
        temp.replace(path)
        lock.unlink()


def check_windows(groups):
    seen = set()
    for group in groups:
        for row in group.tolist():
            key = bytes(row)
            if key in seen:
                raise ValueError("repeated prefix")
            seen.add(key)


def inputs(cache):
    for split, sha in (
        ("train", "6e0c5361bb48430653a2e6e47e307f1da961761796278cf6e53f969a2a677286"),
        ("valid", "8f217b89605cc30146ba3348b236b79866c5e177cf55dfa5099c6151d4460d50"),
    ):
        path = cache / "tinystories" / f"{split}_first_2000000.txt"
        if hashlib.sha256(path.read_bytes()).hexdigest() != sha:
            raise ValueError("unexpected TinyStories source")
    original, valid, s = windows(cache, "stories", 1024)
    g = windows(cache, "stories", 1536)[2][:, :64].contiguous()
    seen = {}
    for i, row in enumerate(original[:, :64].tolist()):
        seen.setdefault(bytes(row), i)
    train = original[list(seen.values()), :64].contiguous()
    valid, s = valid[:, :64].contiguous(), s[:, :64].contiguous()
    if len(train) != 13439:
        raise ValueError("unexpected training corpus")
    check_windows((train, valid, s, g))
    for offset in (0, 512):
        check_windows((windows(cache, "stories", offset)[2][:, :64], s, g))
    return train, valid, s, g


def digest(tensors):
    result = hashlib.sha256()
    for x in tensors:
        result.update(x.detach().cpu().numpy().tobytes())
    return result.hexdigest()


def candidate(seed, device, arm):
    model = build("hybrid", seed, device)
    if arm == "serial":
        for layer in model.modules():
            if isinstance(layer, GatedRecurrentStateSpace):
                del layer.forward
    elif arm != "scan":
        raise ValueError(arm)
    return model


def equivalence(train):
    batch = train[:8].clone()
    batch[::2, -3:] = 256
    batch[1::2, 3:5] = 256
    mask = batch != 256

    def probe(arm):
        model = candidate(2100, train.device, arm)
        model.eval()
        result = model(batch, attention_mask=mask, labels=batch.masked_fill(~mask, -100))
        result["loss"].backward()
        grads = torch.cat([p.grad.flatten() for p in model.parameters() if p.grad is not None])
        return result["logits"].detach(), grads

    a, b = probe("serial"), probe("scan")
    out = {}
    for name, x, y in zip(("logits", "grad"), a, b):
        torch.testing.assert_close(x, y, atol=1e-5, rtol=1e-4)
        out[name + "_max"] = (x - y).abs().max().item()
    return out


def benchmark(root, data, seed, arm, tick, steps=400):
    train, val, test = data
    model = candidate(seed, train.device, arm)
    opt = torch.optim.AdamW(model.parameters(), lr=0.003)
    order = stream(train, steps, 32, seed)
    row = dict(
        arm=arm,
        seed=seed,
        params=model.parameter_count(),
        initial=digest(model.state_dict().values()),
        order=digest([order]),
    )
    if train.is_cuda:
        torch.cuda.reset_peak_memory_stats()
    elapsed = 0.0
    curve = []
    for step, idx in enumerate(order, 1):
        tick()
        start = time.perf_counter()
        loss, grad = update(model, opt, train[idx], rate(step, steps))
        elapsed += time.perf_counter() - start
        if step % (steps // 5) == 0:
            tick()
            curve.append(
                dict(step=step, seconds=elapsed, loss=loss, grad=grad, validation=score(model, val))
            )
            json.dumps(curve[-1], allow_nan=False)
    tick()
    row.update(
        curve=curve,
        training_seconds=elapsed,
        test=score(model, test),
        peak=torch.cuda.max_memory_allocated() if train.is_cuda else 0,
    )
    name = f"ssm-{arm}-{seed}"
    with (root / (name + ".pt")).open("xb") as f:
        torch.save(model.state_dict(), f)
    save(root, name, row)
    return row


def growth_result(deltas):
    if len(deltas) != 20:
        raise ValueError("need all twenty paired seeds")
    result = sign_test(deltas, 0.05, 0.06, 20, 5, 6)
    result["advantage"] = result["raw_p"] <= 0.05 and result["median"] >= 0.05
    return result


def check_growth(row):
    sizes = [107073, 214161, 428337, 855913, 1000249] if row["arm"] == "staged" else [1000249] * 5
    transitions = row["transitions"]
    if len(transitions) != len(set(sizes)) - 1:
        raise ValueError("incomplete growth schedule")
    for i, stage in enumerate(row["curve"]):
        if (
            stage["params"] != sizes[i]
            or len(stage["loss"]) != 80
            or stage["first_lr"] != rate(80 * i + 1, 400)
            or stage["proxy"] != 6 * 80 * 32 * 63 * sum(sizes[: i + 1])
        ):
            raise ValueError("invalid stage")
    for i, t in enumerate(transitions, 1):
        if (
            not isinstance(t, dict)
            or not 0 < t["previous_states"] == t["carried"]
            or t["lr"] != rate(80 * i, 400)
            or t["seconds"] <= 0
            or t["after"]["added"] != sizes[i] - sizes[i - 1]
            or not 0 <= t["after_two"]["active"] <= 1
        ):
            raise ValueError("invalid transition")
    if (
        row["proxy"] != row["curve"][-1]["proxy"]
        or not sum(t["seconds"] for t in transitions) < row["training_seconds"] <= row["wall"]
    ):
        raise ValueError("invalid growth cost")


def record(root, kind, arm, seed):
    path = root / f"{kind}-{arm}-{seed}.json"
    row = json.loads(path.read_bytes())
    if (row["arm"], row["seed"]) != (arm, seed):
        raise ValueError("wrong arm or seed")
    if [x["step"] for x in row["curve"]] != [80, 160, 240, 320, 400]:
        raise ValueError("wrong evaluation steps")
    if not 0 < row["training_seconds"] == row["curve"][-1]["seconds"]:
        raise ValueError("invalid training duration")
    if any(
        m["tokens"] != 16128 or not 0 <= m["acc"] <= 1 or m["ce"] < 0
        for m in [row["test"]] + [s["validation"] for s in row["curve"]]
    ):
        raise ValueError("incomplete training")
    if kind == "growth":
        check_growth(row)
    elif row["params"] != 107073:
        raise ValueError("wrong SSM size")
    json.dumps(row, allow_nan=False)
    return row


def analyze_ssm(root):
    ratios = []
    diffs = []
    for seed in range(2101, 2107):
        a, b = [record(root, "ssm", arm, seed) for arm in ("serial", "scan")]
        if any(a[k] != b[k] for k in ("initial", "order")):
            raise ValueError("unpaired SSM trial")
        ratios.append(a["training_seconds"] / b["training_seconds"])
        diffs.append(b["test"]["ce"] - a["test"]["ce"])
    return dict(
        speedups=ratios,
        ce_costs=diffs,
        ssm_practical=statistics.median(ratios) >= 1.5 and max(diffs) <= 0.05,
    )


def analyze_growth(root):
    g = []
    savings = []
    for seed in range(2201, 2221):
        a, b = [record(root / "cpu", "growth", arm, seed) for arm in ("scratch", "staged")]
        g.append(a["test"]["ce"] - b["test"]["ce"])
        savings.append(a["training_seconds"] - b["training_seconds"])
    growth = growth_result(g)
    growth["saved_seconds"] = savings
    growth["practical"] = growth["advantage"] and statistics.median(savings) > 0
    return growth


def analyze(root):
    return dict(**analyze_ssm(root), growth=analyze_growth(root))


def run_pair(root, seed, data, tick=lambda: None):
    torch.set_num_threads(1)
    for arm in (("scratch", "staged") if seed % 2 else ("staged", "scratch")):
        if not (root / f"growth-{arm}-{seed}.json").exists():
            study(root, seed, arm, data, tick, phase=80)
        record(root, "growth", arm, seed)
        tick()


def run_cuda(root, cpu):
    gpu = root / "gpu"
    gpu.mkdir(exist_ok=True)
    with ledger(root) as tick:
        train, val, s, g = [x.cuda() for x in cpu]
        probe = equivalence(train)
        device = root / "device.json"
        if not device.exists():
            save(
                root,
                "device",
                dict(
                    torch=torch.__version__,
                    gpu=torch.cuda.get_device_name(),
                    cuda=torch.version.cuda,
                    data=[digest([x]) for x in cpu],
                    probe=probe,
                ),
            )
        else:
            meta = json.loads(device.read_bytes())
            if meta["gpu"] != torch.cuda.get_device_name() or meta["torch"] != torch.__version__:
                raise ValueError("different CUDA environment")
        for seed in range(2101, 2107):
            for arm in (("serial", "scan") if seed % 2 else ("scan", "serial")):
                stem = f"ssm-{arm}-{seed}"
                if not (root / (stem + ".json")).exists():
                    benchmark(root, (train, val, s), seed, arm, tick)
                record(root, "ssm", arm, seed)
                if not (root / (stem + ".pt")).is_file():
                    raise FileNotFoundError(stem)
                tick()
        for seed in (2201, 2202):
            run_pair(gpu, seed, (train, val, g), tick)
        torch.cuda.synchronize()
        tick()


def run(root, cache, mode, workers):
    for name, sha in REGISTRY.items():
        if hashlib.sha256((root / name).read_bytes()).hexdigest() != sha:
            raise ValueError("protocol mismatch")
    data = inputs(cache)
    if (root / "device.json").exists():
        meta = json.loads((root / "device.json").read_bytes())
        if meta["data"] != [digest([x]) for x in data]:
            raise ValueError("window digest mismatch")
    if mode == "gpu":
        run_cuda(root, data)
    elif mode == "cpu":
        path = root / "cpu"
        path.mkdir(exist_ok=True)
        train, val, _, g = data
        with ProcessPoolExecutor(max_workers=workers) as pool:
            jobs = [
                pool.submit(run_pair, path, seed, (train, val, g)) for seed in range(2201, 2221)
            ]
            for job in jobs:
                job.result()
    else:
        print(json.dumps(analyze(root), indent=2, allow_nan=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("cache", type=Path)
    parser.add_argument("mode", choices=("cpu", "gpu", "analyze"))
    parser.add_argument("--workers", type=int, choices=range(1, 9), default=6)
    args = parser.parse_args()
    run(args.root, args.cache, args.mode, args.workers)
