"""Offline integrity and strict CPU restore audit of the published Phase 11 archive."""

import argparse
import hashlib
import json
from pathlib import Path

import torch
from synapse.neural_core.config import CoreConfig

from scripts.phase11_experiments import (
    CONFIG_107K,
    CONFIG_1M,
    SynapseHybridCore,
    _build_p1_model,
    build_architecture,
    sha256_file,
)

# Anchor all 249 entries, including diagnostics outside the 89 pilot references.
ARCHIVE_SHA256 = "e9deb2644fcfc6883d8b13c28ff9111049fb505f6a36c1c0109a585bbf79dee7"


@torch.no_grad()
def restore(path: Path, parts: tuple[str, ...]) -> dict:
    stage = parts[1]
    if stage == "p1":
        model = _build_p1_model(parts[-2].removesuffix("_uninterrupted"), 0, "cpu")
    elif stage == "p3":
        model = build_architecture(parts[2])
    else:
        large = stage == "p5" and ("1m" in str(parts) or "expand_transfer" in parts[-2])
        config = CONFIG_1M if large else CONFIG_107K
        if parts[0] == "phase11_smoke_run" and stage == "p5":
            config = CoreConfig(
                dim=16, layers=1, heads=2, experts=2, expert_hidden=64 if large else 16
            )
        model = SynapseHybridCore(config)
    state = torch.load(path, map_location="cpu", weights_only=True)["model_state"]
    model.load_state_dict(state, strict=True)
    if not all(
        torch.equal(v, state[k]) and torch.isfinite(v).all() for k, v in model.state_dict().items()
    ):
        raise ValueError(f"state mismatch {path}")
    logits = model.eval()(torch.tensor([[257, 65, 32, 66, 10]]))["logits"]
    if not torch.isfinite(logits).all():
        raise ValueError(f"invalid logits {path}")
    return {
        "params": sum(p.numel() for p in model.parameters()),
        "logits_max_abs": logits.abs().max().item(),
    }


def verify(root: Path) -> dict:
    root = root.resolve()
    files = {}
    manifest = (root / "SHA256SUMS").read_bytes()
    for line in manifest.decode("utf8").splitlines():
        expected, rel = line.split("  ", 1)
        path = (root / rel).resolve()
        if not path.is_relative_to(root):
            raise ValueError("path outside archive")
        if rel in files or sha256_file(path) != expected:
            raise ValueError(f"hash mismatch {rel}")
        files[rel] = expected
    if hashlib.sha256(manifest).hexdigest() != ARCHIVE_SHA256:
        raise ValueError("published archive manifest mismatch")
    pilot = json.loads((root / "provenance.json").read_bytes())["pilot_references"]
    if len(pilot) != 89 or any(files.get(k) != v for k, v in pilot.items()):
        raise ValueError("pilot manifest mismatch")
    restored = {k: restore(root / k, Path(k).parts) for k in files if k.endswith(".pt")}
    return {
        "verified": len(files),
        "pilot_references": len(pilot),
        "pilot_models": len(restored.keys() & pilot.keys()),
        "restored": restored,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    args = parser.parse_args()
    torch.set_num_threads(2)
    print(json.dumps(verify(args.archive), indent=2))
