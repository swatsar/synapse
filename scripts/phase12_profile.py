"""P7 CUDA measurements and P8 local BabyLM decoder adaptation."""

import hashlib
import json
import statistics
import subprocess
import time
import zipfile
from pathlib import Path
from threading import Thread
import torch
from torch.nn import functional as F
from scripts.phase12_lm import build, save, session, windows, stream
from synapse.neural_core.model import GatedRecurrentStateSpace

BABY_SHA = "8536705c9bb432cc84a9746fe19dacea457b7e2280602fab01431167123dd0b8"


@torch.no_grad()
def likelihood(model, rows, device):
    size = max(map(len, rows))
    if size > 128:
        raise ValueError("sentence exceeds context")
    ids = torch.tensor([[257, *row] + [256] * (size - len(row)) for row in rows], device=device)
    logits = model(ids[:, :-1])["logits"]
    losses = F.cross_entropy(logits.transpose(1, 2), ids[:, 1:], ignore_index=256, reduction="none")
    return (-losses.sum(1)).tolist()


def baby(root, tick):
    path = root.parent / "filter_data.zip"
    if hashlib.sha256(path.read_bytes()).hexdigest() != BABY_SHA:
        raise ValueError("BabyLM data mismatch")
    model = build("hybrid", 1101, "cuda").eval()
    model.load_state_dict(
        torch.load(root / "stories-hybrid.pt", map_location="cpu", weights_only=True)
    )
    with zipfile.ZipFile(path) as archive:
        for name in sorted(archive.namelist()):
            if not name.startswith("filter-data/blimp_filtered/") or not name.endswith(".json"):
                continue
            pairs = []
            skipped = 0
            for line in archive.read(name).splitlines():
                row = json.loads(line)
                a, b = (row[k].encode() for k in ("sentence_good", "sentence_bad"))
                if max(len(a), len(b)) > 128:
                    skipped += 1
                else:
                    pairs.append((a, b))
            margins = []
            for j in range(0, len(pairs), 64):
                tick()
                scores = likelihood(model, [s for p in pairs[j : j + 64] for s in p], "cuda")
                margins.extend(a - b for a, b in zip(scores[::2], scores[1::2]))
            save(
                root,
                "baby-" + Path(name).stem,
                dict(
                    n=len(pairs),
                    excluded=skipped,
                    accuracy=sum(m > 0 for m in margins) / len(pairs),
                    ties=margins.count(0),
                    margins=margins,
                ),
            )


def measure(model, x, idx, opt):
    def sync():
        torch.cuda.synchronize()
        return time.perf_counter()

    t0 = sync()
    cpu = time.process_time()
    batch = x[idx]
    t1 = sync()
    opt.zero_grad(set_to_none=True)
    loss = model(batch, labels=batch)["loss"]
    t2 = sync()
    loss.backward()
    t3 = sync()
    torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0, error_if_nonfinite=True)
    opt.step()
    t4 = sync()
    return dict(
        data=t1 - t0,
        forward=t2 - t1,
        backward=t3 - t2,
        optimizer=t4 - t3,
        wall=t4 - t0,
        process_cpu=time.process_time() - cpu,
        loss=loss.item(),
    )


def profile(root, train, tick, width, serial):
    model = build("hybrid", 1101, "cuda", expert_hidden=width)
    if serial:
        for layer in model.modules():
            if isinstance(layer, GatedRecurrentStateSpace):
                del layer.forward
    opt = torch.optim.AdamW(model.parameters(), lr=0.001)
    order = stream(train, 14, 128, 1101)
    torch.cuda.reset_peak_memory_stats()
    samples = []
    process = subprocess.Popen(
        [
            "nvidia-smi",
            "--query-gpu=utilization.gpu,memory.used",
            "--format=csv,noheader,nounits",
            "--loop-ms=200",
        ],
        stdout=subprocess.PIPE,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )

    def read_gpu():
        for line in process.stdout:
            samples.append([time.perf_counter(), line.strip()])

    reader = Thread(target=read_gpu, daemon=True)
    reader.start()
    try:
        steps = []
        for j, idx in enumerate(order):
            tick()
            if j == 2:
                start = time.perf_counter()
            steps.append(measure(model, train, idx, opt))
        end = time.perf_counter()
    finally:
        process.terminate()
        process.wait(timeout=5)
        reader.join(timeout=2)
    gpu = [[t - start, s] for t, s in samples if start <= t <= end]
    mean = {k: statistics.mean(r[k] for r in steps[2:]) for k in steps[0]}
    save(
        root,
        f"profile-{width}-" + ("serial" if serial else "parallel"),
        dict(
            mean=mean,
            tps=128 * 127 / mean["wall"],
            peak=torch.cuda.max_memory_allocated(),
            gpu=gpu,
            steps=steps,
        ),
    )


def run(root, cache, tick):
    train = windows(cache, "stories")[0].cuda()
    for width in (64, 1215):
        for serial in (True, False):
            profile(root, train, tick, width, serial)
    baby(root, tick)


if __name__ == "__main__":
    session(run)
