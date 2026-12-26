"""Phase 14, no external models or accelerators."""

import pytest

torch = pytest.importorskip("torch")
pytestmark = pytest.mark.unit


def test_growth_branches_share_prefix_and_batches(tmp_path):
    from scripts.phase14_growth import block, validate

    data = [torch.randint(0, 200, (32, 8)) for _ in range(3)]
    r = block(tmp_path, data, 3101, lambda: None, span=2)
    validate(r, 3101, 2)
    assert r["staged"]["curve"][:3] == r["lift"]["curve"][:3]
    assert r["staged"]["curve"][:1] == r["early"]["curve"][:1]
    assert r["lift"]["curve"][3]["lr"] == 2 * r["staged"]["curve"][3]["lr"]
    assert r["early"]["curve"][1]["params"] == 1000249
    assert len(list(tmp_path.glob("*.pt"))) == 4
    original = r["lift"]["curve"][3]["loss"][0]
    r["lift"]["curve"][3]["loss"][0] += 0.5
    with pytest.raises(ValueError):
        validate(r, 3101, 2)
    r["lift"]["curve"][3]["loss"][0] = original
    r["early"]["curve"][1]["post_expand"] = None
    with pytest.raises(ValueError):
        validate(r, 3101, 2)
    r["early"]["curve"][1]["post_expand"] = r["early"]["curve"][0]["validation"]
    r["lift"]["order"] = "bad"
    with pytest.raises(ValueError):
        validate(r, 3101, 2)


def test_holm_signs_with_ties():
    from scripts.phase14_growth import compare

    out = compare([0.03] * 8, [0.01] * 7 + [0.0])
    assert out["early"]["accepted"] and not out["lift"]["accepted"]
    assert out["early"]["holm"] == 0.015625
    assert out["lift"]["n"] == 7
    with pytest.raises(ValueError):
        compare([0.1] * 7, [0.0] * 8)


def test_substitution_disjoint_and_tagged():
    from scripts.phase14_retention import bank, draw, batch, substitute
    import random

    assert substitute(list(range(1, 9))) == [4, 1, 6, 8, 2, 7, 3, 5]
    banks, rows, blocked = bank()
    assert len(banks) == 7 and len(set(tuple(x) for x, y in rows)) == 384
    assert all(tuple(x) in blocked for x, y in rows)
    fresh = draw(24, random.Random(25), blocked)
    assert all(tuple(x) not in blocked for x, y in fresh)
    tokens, labels = batch(fresh)
    assert tokens[:, 0].eq(87).all()
    for i, (x, y) in enumerate(fresh):
        assert labels[i][labels[i] != -100].tolist() == substitute(x)
        assert torch.equal(tokens[i, 1 : 1 + len(x)], torch.tensor(x))


def test_retention_requires_learning_and_individual_minimum():
    from scripts.phase14_retention import retained

    assert retained([384] * 7, 346)
    assert not retained([384] * 7, 345)
    assert not retained([384] * 6 + [364], 384)
    assert not retained([384] * 6, 384)


def test_reader_gets_only_inputs_and_queries():
    from scripts.phase14_transfer import pack, Reader

    rows = [("mqar", [23, 3, 20, 5, 60, 20, 23]), ("reverse", [6, 1, 2, 7])]
    data = pack(rows)
    assert data[1].tolist() == [[23, 3, 20, 5, 60], [6, 1, 2, 7, 256]]
    assert data[2][0, :2].tolist() == [20, 23]
    net = Reader(torch.randn(259, 48))
    assert net(*data).shape == (2, 4, 259)
    # Query two must not leak into query one.
    before = net(*data)[0, 0]
    data[2][0, 1] = 22
    assert torch.equal(before, net(*data)[0, 0])


def test_recurrent_sum_feeds_back_own_errors():
    from scripts.phase14_transfer import recurrent

    class Fake:
        def __call__(self, x):
            assert x[:, 0].eq(86).all()
            if x[0, 2] == 103:
                assert x[0, 1] == 256
            y = torch.zeros((len(x), 3, 259))
            y[:, :, 256] = 1
            return {"logits": y}

    assert recurrent(Fake(), [[2, 1, 3]]) == [[256]]


def test_transfer_counts_require_all_lengths_and_seeds():
    from scripts.phase14_transfer import passes, LENGTHS

    series = [{n: (384 if n == 0 else 116) for n in (0, *LENGTHS)} for _ in range(3)]
    assert passes(series)
    assert not passes(series[:2])
    series[1][16] = 115
    assert not passes(series)
    del series[1][16]
    assert not passes(series)


def test_development_data_and_direct_decoding():
    from scripts.phase14_transfer import make_bank, direct, TASKS

    dev = make_bank(False)
    assert set(dev) == set(TASKS)
    assert all(len(dev[t][9]) == 64 for t in TASKS)

    class Fake:
        def __call__(self, x, attention_mask):
            if x[0, 6] == 256:
                assert x[0, 6:10].eq(256).all()
            else:
                assert x[0, 6] == 5
            return {"logits": torch.nn.functional.one_hot(torch.full_like(x, 5), 259).float()}

    assert direct(Fake(), "copy", [([1, 2, 3, 4], [1, 2, 3, 4])]) == [[5] * 4]


def test_recurrent_handles_mixed_lengths_without_advancing_on_padding():
    from scripts.phase14_transfer import recurrent

    class Last:
        def __call__(self, x):
            logits = torch.nn.functional.one_hot((x - 100).clamp_min(0), 259).float()
            return {"logits": logits}

    assert recurrent(Last(), [[1, 3, 2], [1, 2, 3, 4], [4, 5, 7]]) == [[2], [4], [7]]


def test_negative_control_and_recomputed_answers():
    from scripts.phase14_assess import verify_predictions

    rows = [([1, 3, 2], [1, 3, 2]), ([3, 3, 2], [3, 3, 2])]
    rec = dict(predictions=[[1, 3, 2], [3, 3, 1]], correct=1, count=2)
    assert verify_predictions(rows, rec) == 1
    with pytest.raises(ValueError):
        verify_predictions(rows, dict(rec, correct=2))
    with pytest.raises(ValueError):
        verify_predictions(rows, dict(rec, predictions=[[1, 3, 2]]))


def test_retention_records_require_rate_stream_and_history():
    from scripts.phase14_retention import validate_record
    from scripts.phase13_tasks import TASKS

    perfect = dict(count=384, correct=384, exact=1.0, acc=1.0)
    item = dict(old={k: perfect for k in TASKS}, new=perfect, retained=True)
    hist = {str(i): item for i in (0, 100, 400, 800)}
    rec = dict(history=hist, seed=2501, arm="fast", lr=0.001, stream="abc")
    validate_record(rec, 2501, "fast", "abc")
    for patch in [dict(lr=0.3), dict(stream="xyz"), dict(history={"0": item, "800": item})]:
        with pytest.raises(ValueError):
            validate_record({**rec, **patch}, 2501, "fast", "abc")


def test_retention_group_requires_all_seeds():
    from scripts.phase14_assess import retention_group
    from scripts.phase13_tasks import TASKS

    result = dict(old={task: dict(correct=384) for task in TASKS}, new=dict(correct=384))
    runs = {2501: result, 2502: result}
    with pytest.raises(ValueError):
        retention_group(runs)
    runs[2503] = dict(result, old={**result["old"], "copy": dict(correct=364)})
    group = retention_group(runs)
    assert group["learned"] and not group["retained"]
    assert group["minimum_old"] == 364 and group["losses"][2503]["copy"] == 20
