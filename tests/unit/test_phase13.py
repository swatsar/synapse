"""Small CPU checks for Phase 13. No benchmark downloads or CUDA needed."""

import pytest

torch = pytest.importorskip("torch")
pytestmark = pytest.mark.unit


def test_ledger_persists_on_failure_and_blocks_reentry(tmp_path):
    from scripts.phase13_lm import ledger

    with pytest.raises(RuntimeError):
        with ledger(tmp_path) as tick:
            tick()
            with pytest.raises(FileExistsError):
                with ledger(tmp_path):
                    pass
            raise RuntimeError
    assert float((tmp_path / "spent.txt").read_text()) >= 0
    (tmp_path / "spent.txt").write_text("3241")
    with pytest.raises(TimeoutError):
        with ledger(tmp_path):
            pass


def test_disjoint_evaluation_rejects_repeated_prefix():
    from scripts.phase13_lm import check_windows

    x = torch.arange(192).view(3, 64)
    check_windows([x[:1], x[1:]])
    with pytest.raises(ValueError):
        check_windows([x, x[:1]])


def test_ssm_fp32_masked_gradients_and_aligned_batches(tmp_path):
    from scripts.phase13_lm import equivalence, benchmark

    gen = torch.Generator().manual_seed(7)
    data = [torch.randint(0, 256, (32, 13), generator=gen) for _ in range(3)]
    check = equivalence(data[0])
    assert check["grad_max"] < 1e-5 and check["logits_max"] < 1e-5
    rows = [benchmark(tmp_path, data, 2101, a, lambda: None, steps=5) for a in ("serial", "scan")]
    assert rows[0]["initial"] == rows[1]["initial"]
    assert rows[0]["order"] == rows[1]["order"]
    for row in rows:
        assert len(row["curve"]) == 5
        assert row["test"]["tokens"] == 384
        assert row["training_seconds"] > 0
        assert row["params"] == 107073


def test_growth_signs_and_ties():
    from scripts.phase13_lm import growth_result

    assert growth_result([0.06] * 15 + [-0.01] * 5)["advantage"]
    assert not growth_result([0.06] * 14 + [-0.01] * 6)["advantage"]
    assert not growth_result([0.04] * 20)["advantage"]
    assert not growth_result([-0.06] * 20)["advantage"]
    assert not growth_result([0.0] * 20)["advantage"]
    with pytest.raises(ValueError):
        growth_result([0.08] * 19)


def test_raw_and_trace_share_problems_and_hide_heldout_inputs():
    from scripts.phase13_tasks import samples, holdout, encode, TASKS
    import random

    banks, reserved = holdout()
    for task in TASKS:
        splits = banks[task]
        assert len({tuple(x) for part in splits.values() for x, _ in part}) == 672
        for x, y in samples(task, 200, random.Random(31), reserved):
            assert tuple(x) not in reserved
            seq, labels = encode(task, x, y, "direct")
            assert [a for a in labels if a != -100] == y
            assert len(seq) == len(labels) == 24
            seq, labels = encode(task, x, y, "trace")
            out = [a for a in labels if a != -100]
            assert (out[-1:] if task == "modular" else out) == y


def test_free_decoding_feeds_back_predictions_and_hides_answers():
    from scripts.phase13_tasks import evaluate

    class Fake:
        def __call__(self, x, attention_mask):
            # First guess is intentionally wrong. Second must see the wrong guess.
            if x[:, 6].eq(256).all():
                assert x[:, 7:10].eq(256).all()
            logits = torch.zeros((*x.shape, 259))
            logits[:, :, 3] = 1
            if x[:, 6].ne(256).any():
                assert x[:, 6].eq(3).all()
                logits[:, 6, 4] = 2
            return {"logits": logits}

    out = evaluate(Fake(), "copy", [([1, 4, 3, 3], [1, 4, 3, 3])], "direct")
    assert out["exact"] == 0
    assert out["acc"] == 0.75


def test_heldout_modular_prefix_is_never_a_subproblem():
    import random
    from scripts.phase13_tasks import holdout, samples

    banks, reserved = holdout()
    prefixes = [tuple(x[:4]) for part in banks["modular"].values() for x, _ in part]
    assert len(prefixes) == len(set(prefixes))
    assert set(prefixes).isdisjoint(
        tuple(x[:4]) for x, _ in samples("modular", 5000, random.Random(5), reserved)
    )
    keys = {tuple(x[:-1]) for part in banks["mqar"].values() for x, _ in part}
    assert len(keys) == 672 and keys <= reserved


def test_predicted_pad_is_a_real_generated_token():
    from scripts.phase13_tasks import evaluate

    class PadPrediction:
        calls = 0

        def __call__(self, x, attention_mask):
            if self.calls:
                assert attention_mask[:, 6].all()
                assert x[:, 6].eq(256).all()
            logits = torch.zeros((*x.shape, 259))
            logits[:, :, 256] = 1
            self.calls += 1
            return {"logits": logits}

    assert evaluate(PadPrediction(), "copy", [([2] * 4, [2] * 4)], "direct")["exact"] == 0


def test_reject_wrong_arm_in_analysis(tmp_path):
    from scripts.phase13_lm import analyze
    import json

    row = dict(arm="scan", seed=2101, initial="1", order="1", training_seconds=1, test=dict(ce=1))
    for label in ("scan", "serial"):
        (tmp_path / f"ssm-{label}-2101.json").write_text(json.dumps(row))
    with pytest.raises(ValueError, match="arm"):
        analyze(tmp_path)


def test_complete_set_required_for_mastery():
    from scripts.phase13_tasks import stable

    rows = [
        dict(
            seed=i,
            arm="trace",
            test={"copy": {"exact": 1}},
            history=[dict(step=j, val={"copy": {"exact": 1}}) for j in (4800, 6000)],
        )
        for i in range(2401, 2404)
    ]
    assert stable(rows, "copy")
    with pytest.raises(ValueError):
        stable(rows[:2], "copy")
    with pytest.raises(ValueError):
        stable([rows[0], rows[0], rows[1]], "copy")
    rows[-1]["history"][0]["val"]["copy"]["exact"] = 0.89
    assert not stable(rows, "copy")
    assert not stable(iter(rows), "copy")


def test_growth_rejects_empty_transitions_or_invalid_cost(tmp_path):
    import json
    from scripts.phase13_lm import record
    from scripts.phase12_lm import rate

    sizes = (107073, 214161, 428337, 855913, 1000249)
    point = dict(ce=2.3, acc=0.34, bpb=3.3, tokens=16128)
    curve = [
        dict(
            params=n,
            step=80 * k,
            validation=point,
            loss=[2.3] * 80,
            first_lr=rate(80 * (k - 1) + 1, 400),
            seconds=k,
            proxy=6 * 80 * 32 * 63 * sum(sizes[:k]),
        )
        for k, n in enumerate(sizes, 1)
    ]
    row = dict(
        seed=2201,
        arm="staged",
        training_seconds=5,
        wall=6,
        curve=curve,
        proxy=curve[-1]["proxy"],
        test=point,
        transitions=[None] * 4,
    )
    path = tmp_path / "growth-staged-2201.json"
    path.write_text(json.dumps(row))
    with pytest.raises(ValueError):
        record(tmp_path, "growth", "staged", 2201)
    row.update(arm="scratch", transitions=[], training_seconds=4)
    for k, stage in enumerate(curve, 1):
        stage.update(params=sizes[-1], proxy=6 * 80 * 32 * 63 * k * sizes[-1])
    row["proxy"] = curve[-1]["proxy"]
    path = tmp_path / "growth-scratch-2201.json"
    path.write_text(json.dumps(row))
    with pytest.raises(ValueError):
        record(tmp_path, "growth", "scratch", 2201)
    row["training_seconds"] = 5
    path.write_text(json.dumps(row))
    assert record(tmp_path, "growth", "scratch", 2201) == row


def test_typed_uses_new_prompts_and_even_coverage():
    import random
    from scripts.phase13_tasks import holdout, encode, samples, problem_keys

    _, old = holdout()
    banks, used = holdout("typed")
    for task, parts in banks.items():
        for rows in parts.values():
            for x, y in rows:
                keys = problem_keys(task, x)
                assert keys.isdisjoint(old) and keys <= used
    rng = random.Random(2501)
    pairs = []
    for step in range(1, 33):
        for x, y in samples("modular", 6, rng, used, first_pair=6 * (step - 1)):
            assert problem_keys("modular", x).isdisjoint(used)
            pairs.append(tuple(x[:2]))
            seq, labels = encode("modular", x, y, "typed")
            assert seq[1] == x[0] and seq[2 : 2 * len(x) : 2] == [v + 100 for v in x[1:]]
            assert [v for v in labels if v != -100][-1:] == y == [1 + sum(v - 1 for v in x) % 8]
    assert len(set(pairs)) == 64 and all(pairs.count(x) == 3 for x in pairs)
