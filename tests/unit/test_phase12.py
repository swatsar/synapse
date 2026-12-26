"""Phase 12 research code. CPU fixtures, no remote datasets or active weights."""

import json
import math

import pytest

torch = pytest.importorskip("torch")
pytestmark = pytest.mark.unit


def test_archive_rejects_modified_content_and_traversal(tmp_path):
    from scripts.phase12_archive import verify

    (tmp_path / "a").write_bytes(b"x")
    manifest = tmp_path / "SHA256SUMS"
    manifest.write_text("0" * 64 + "  a\n")
    with pytest.raises(ValueError, match="mismatch"):
        verify(tmp_path)
    manifest.write_text("0" * 64 + "  ../a\n")
    with pytest.raises(ValueError, match="outside"):
        verify(tmp_path)


def test_parallel_recurrence_agrees_with_serial_on_masked_gradients():
    from synapse.neural_core.model import GatedRecurrentStateSpace
    from scripts.phase12_lm import scan

    layer = GatedRecurrentStateSpace(6).double()
    x = torch.randn(3, 13, 6, dtype=torch.double, requires_grad=True)
    mask = torch.rand(3, 13) > 0.25
    ref = layer(x, mask)
    out = scan(layer, x, mask)
    torch.testing.assert_close(out, ref)
    params = (x, *layer.parameters())
    a, b = (torch.autograd.grad(v.square().sum(), params) for v in (ref, out))
    for u, v in zip(a, b):
        torch.testing.assert_close(u, v)


def test_ngram_no_cross_window_transition_and_pair_roundtrip():
    from scripts.phase12_lm import count_scores, encode_pairs

    x = torch.tensor([[1, 2, 3, 4], [4, 2, 3, 4]])
    row = count_scores(x, x, 2)
    assert row["acc"] == 1
    assert row["ce"] == pytest.approx((2 * math.log(26.9 / 1.1) + 4 * math.log(27.9 / 2.1)) / 6)
    assert encode_pairs(x, {(2, 3): 259}).tolist() == [[1, 259, 4, 256], [4, 259, 4, 256]]


def test_budget_exhausted_and_locked(tmp_path):
    from scripts.phase12_lm import budget

    with budget(tmp_path) as tick:
        tick()
        with pytest.raises(FileExistsError):
            with budget(tmp_path):
                pass
    (tmp_path / "spent.txt").write_text("2700")
    with pytest.raises(TimeoutError):
        with budget(tmp_path):
            pass


def test_small_lm_study_writes_all_budgets(tmp_path):
    from scripts.phase12_lm import fit

    data = [torch.randint(0, 256, (5, 8)) for _ in range(3)]
    for arm in ("dense", "gru", "lstm", "hybrid"):
        r = fit(tmp_path, arm, arm, data, [1, 3], lambda: None, threshold=0, batch=2)
        assert [x["step"] for x in r["curve"]] == [1, 3]
        assert r["test"]["tokens"] == 35 and r["time_to_quality"] is None
        assert (tmp_path / (arm + ".pt")).is_file()


def test_synthetic_disjointness_curriculum_and_metrics():
    from scripts.phase12_tasks import corpus, curriculum_order, continual_metrics, TASKS

    banks = corpus()
    assert len(banks) == 7
    for name in TASKS:
        splits = banks[name]
        inputs = set()
        for x, y in splits.values():
            for row, target in zip(x.tolist(), y.tolist()):
                prefix = tuple(row[: next(i for i, v in enumerate(target) if v != -100)])
                assert prefix not in inputs
                inputs.add(prefix)
    c = curriculum_order(1401, False)
    m = curriculum_order(1401, True)
    assert c != m and sorted(c) == sorted(m) and len(m) == 210
    metrics = continual_metrics([[0, 0, 0], [0.8, 0, 0], [0.7, 0.2, 0.1], [0.6, 0.1, 0.9]])
    assert metrics["bwt"] == pytest.approx(-0.15)
    assert metrics["retention"][0] == pytest.approx(0.75)
    assert metrics["retention"][1] is None
    assert metrics["fwt"] == pytest.approx(0.05)


def test_replay_only_uses_past_tasks_and_delayed_greedy_exact():
    from scripts.phase12_tasks import train_ids, ABC, accuracy

    assert train_ids("replay", 0) == [ABC[0]] * 32
    assert train_ids("replay", 120).count(ABC[-1]) == 16
    assert set(train_ids("replay", 60)) == set(ABC[:2])
    y = torch.tensor([[-100, 1, 2], [-100, 1, 3]])
    p = torch.tensor([[1, 2], [1, 4]])
    assert accuracy(p, y) == {"acc": 0.75, "exact": 0.5}


@pytest.mark.parametrize("width,depth", [(202, 2), (64, 3), (100, 3)])
def test_expansion_keeps_function_and_moments(width, depth):
    from scripts.phase12_growth import expand
    from scripts.phase12_lm import build, update

    m = build("hybrid", 1201, "cpu")
    opt = torch.optim.AdamW(m.parameters(), lr=0.001)
    x = torch.randint(0, 256, (2, 12))
    update(m, opt, x, 0.002)
    n, no = expand(m, opt, width, depth, True)
    torch.testing.assert_close(n(x)["logits"], m(x)["logits"], atol=1e-6, rtol=0)
    for k, p in m.named_parameters():
        if p not in opt.state:
            continue
        q = dict(n.named_parameters())[k]
        assert no.state[q]["step"] == opt.state[p]["step"]
        for key in ("exp_avg", "exp_avg_sq"):
            values = no.state[q][key]
            assert torch.equal(values[tuple(slice(0, l) for l in p.shape)], opt.state[p][key])
            assert values.count_nonzero() == opt.state[p][key].count_nonzero()


def test_replay_all_epochs(monkeypatch, tmp_path):
    from scripts import phase12_tasks as tasks

    # Exercise real 180-step indexing without doing 180 training steps.
    monkeypatch.setattr(tasks, "update", lambda *args, **kwargs: (0.0, 0.0))
    monkeypatch.setattr(tasks, "evaluate", lambda *args: {"acc": 0.0})
    tasks.train_tasks(tmp_path, tasks.corpus(), "replay", 1301)

    data = json.loads((tmp_path / "replay-1301.json").read_text())
    assert data["history"][-1]["exposure"] == dict(modular=3360, copy=1440, associative_recall=960)


def test_growth_full_cost_includes_smaller_stages_and_step_continuity(tmp_path):
    from scripts.phase12_growth import study
    from scripts.phase12_lm import rate

    data = [torch.randint(0, 256, (32, 8)) for _ in range(3)]
    r = study(tmp_path, 1201, "staged", data, lambda: None, phase=2)
    stages = r["curve"]
    assert len(stages) == 5
    assert r["proxy"] == sum(s["params"] * 2 * 32 * 7 * 6 for s in stages)
    assert stages[-1]["params"] == 1000249
    assert stages[1]["first_lr"] == rate(3, 10)
    assert r["transitions"][0]["after"]["active"] > 0
    assert r["training_seconds"] >= sum(t["seconds"] for t in r["transitions"])


def test_one_factor_controls_keep_common_initialization_and_padding():
    from scripts.phase12_controls import control, factor_data, ARMS
    from scripts.phase12_lm import update

    x = torch.randint(0, 8, (32, 64))
    ref = control("base", "cpu")
    for arm in ARMS:
        model = control(arm, "cpu")
        if arm not in ("init", "pairs"):
            assert torch.equal(ref.token_embedding.weight, model.token_embedding.weight)
        if arm in (
            "pairs",
            "mtp",
            "no_attn",
            "no_ssm",
            "no_moe",
            "gqa",
            "latent",
            "clip_qk",
            "shared",
            "rope",
        ):
            batch = factor_data([x, x, x], arm)[0][0]
            assert update(model, torch.optim.AdamW(model.parameters()), batch, 0.001)[0] > 0
    assert ref.config.moe_aux_weight > 0 and control("no_router", "cpu").config.moe_aux_weight == 0


def test_blimp_total_likelihood_includes_first_byte_without_padding():
    from scripts.phase12_profile import likelihood

    class Uniform:
        def __call__(self, x):
            assert (x[:, 0] == 257).all()
            return {"logits": torch.zeros(*x.shape, 259)}

    scores = likelihood(Uniform(), [b"abc", b"ab"], "cpu")
    assert scores == pytest.approx([-3 * math.log(259), -2 * math.log(259)])
    with pytest.raises(ValueError):
        likelihood(Uniform(), [b"a" * 129], "cpu")


def test_registered_inference_handles_ties_incomplete_and_opposite():
    from scripts.phase12_analysis import inference

    r = inference([0.07] * 11 + [-0.03], [-0.04] * 12)
    assert r["G"]["raw_p"] == pytest.approx(26 / 4096)
    assert r["G"]["supported"] and not r["C"]["supported"]
    assert r["C"]["holm"] == pytest.approx(0.000977)
    assert r["G"]["median_interval"] == [0.07, 0.07]
    r = inference([0.1] * 11, [0.0] * 7 + [0.03] * 5)
    assert all(not t["supported"] for t in r.values())
    assert r["G"]["raw_p"] == 1 and r["C"]["minimum_p"] == 0.0625


def test_replication_preserves_training_and_replaces_holdout():
    from scripts.phase12_tasks import corpus, ABC
    from scripts.phase12_analysis import replication

    old = corpus()
    fresh = corpus(replication=True)
    for task in ABC:
        assert torch.equal(old[task]["train"][0], fresh[task]["train"][0])
        used = {tuple(v) for x, y in old[task].values() for v in x.tolist()}
        assert all(tuple(v) not in used for v in fresh[task]["test"][0].tolist())
    r = replication([0.03] * 23 + [-0.01] * 9)
    assert r["supported"] and r["median_interval"] == [0.03, 0.03]
    assert not replication([0.03] * 31)["supported"]


def test_factorial_test_windows_and_schedule_are_separate(tmp_path):
    from scripts.phase12_lm import windows, fit

    folder = tmp_path / "tinystories"
    folder.mkdir()
    for split in ("train", "valid"):
        docs = [f"{split} {i}".encode() * 32 for i in range(1000)]
        (folder / f"{split}_first_2000000.txt").write_bytes(b"<|endoftext|>".join(docs))
    orig = windows(tmp_path, "stories")
    data = windows(tmp_path, "stories", test_offset=512)
    assert torch.equal(data[0], orig[0]) and torch.equal(data[1], orig[1])
    assert not set(map(tuple, data[2].tolist())) & set(map(tuple, orig[2].tolist()))
    r = fit(
        tmp_path, "lr", "hybrid", [x[:2, :8] for x in data], [2], lambda: None, 0, batch=2, lr=0.001
    )
    assert r["lr"] == 0.001


def test_archive_rejects_shortened_manifest_even_if_pilot_refs_match(tmp_path):
    from scripts.phase12_archive import verify
    import hashlib

    pilot = {str(i): hashlib.sha256(b"x").hexdigest() for i in range(89)}
    for name in pilot:
        (tmp_path / name).write_bytes(b"x")
    (tmp_path / "provenance.json").write_text(json.dumps({"pilot_references": pilot}))
    (tmp_path / "SHA256SUMS").write_text("".join(f"{v}  {k}\n" for k, v in pilot.items()))
    with pytest.raises(ValueError, match="manifest"):
        verify(tmp_path)
