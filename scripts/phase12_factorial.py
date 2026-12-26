"""Phase 12 v3. Fixed independent horizons and paired LR sensitivity."""

import hashlib

from scripts.phase12_lm import count_scores, fit, save, session, windows


def run(root, cache, tick):
    expected = "6c9490708c83f0fab4903a8f9f08415ce78adeae4a2350060bab86ac8edf455c"
    if hashlib.sha256((root / "phase12-v3.md").read_bytes()).hexdigest() != expected:
        raise ValueError("v3 protocol mismatch")
    data = windows(cache, "stories", test_offset=512)
    thresholds = [count_scores(data[0], x, 2) for x in data[1:]]
    save(
        root,
        "factorial-bigram",
        dict(
            validation=thresholds[0],
            test=thresholds[1],
            sha256=hashlib.sha256(data[2].numpy().tobytes()).hexdigest(),
        ),
    )
    samples = [x.cuda() for x in data]
    for seed in range(1102, 1105):
        for steps in (120, 480):
            for peak in (1, 3):
                tick()
                name = f"factorial-{seed}-{steps}-lr{peak}"
                fit(
                    root,
                    name,
                    "hybrid",
                    samples,
                    [steps],
                    tick,
                    thresholds[0]["ce"],
                    seed=seed,
                    lr=peak / 1000,
                )


if __name__ == "__main__":
    session(run)
