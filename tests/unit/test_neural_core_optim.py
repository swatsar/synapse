"""Unit tests for the experimental hybrid own-core optimizer primitives."""

from __future__ import annotations

import copy

import pytest

torch = pytest.importorskip("torch")

from synapse.neural_core.optim import (
    PROTOCOL_VERSION,
    HybridMuonOptimizer,
    newton_schulz_orthogonalize,
    qk_clip_scale,
)

pytestmark = pytest.mark.unit


def _quadratic_problem(seed: int = 7):
    torch.manual_seed(seed)
    model = torch.nn.Sequential(torch.nn.Linear(4, 4), torch.nn.LayerNorm(4))
    inputs = torch.randn(3, 4)
    targets = torch.randn(3, 4)
    return model, inputs, targets


def _quadratic_loss(model, inputs, targets):
    return ((model(inputs) - targets) ** 2).mean()


def _train_step(model, opt, inputs, targets):
    opt.zero_grad()
    loss = _quadratic_loss(model, inputs, targets)
    loss.backward()
    return opt.step()


def test_protocol_version_is_stable():
    assert PROTOCOL_VERSION == "1.0"


@pytest.mark.parametrize("shape", [(4, 4), (6, 3), (3, 6)])
@pytest.mark.parametrize("dtype", [torch.float32, torch.float64, torch.float16, torch.bfloat16])
def test_newton_schulz_preserves_shape_dtype_and_input(shape, dtype):
    torch.manual_seed(13)
    matrix = torch.randn(shape, dtype=dtype)
    original = matrix.clone()

    result = newton_schulz_orthogonalize(matrix, steps=5)

    assert result.shape == matrix.shape
    assert result.dtype == matrix.dtype
    assert result.device == matrix.device
    assert result.ndim == 2
    assert result.data_ptr() != matrix.data_ptr()
    assert torch.equal(matrix, original), "input must never be mutated in place"
    assert bool(torch.isfinite(result).all())


def test_newton_schulz_orthogonality_error_decreases_for_well_conditioned_matrix():
    torch.manual_seed(11)
    u, _, vh = torch.linalg.svd(torch.randn(4, 4))
    singular = torch.tensor([1.0, 0.8, 0.6, 0.4])
    matrix = (u * singular) @ vh

    errors = []
    for steps in (1, 2, 4, 8):
        out = newton_schulz_orthogonalize(matrix, steps=steps)
        gram = out.T @ out
        errors.append(float(torch.linalg.matrix_norm(gram - torch.eye(4), ord="fro")))

    assert all(later < earlier for earlier, later in zip(errors, errors[1:]))
    assert errors[-1] < errors[0] * 0.01


@pytest.mark.parametrize("steps", [0, 11, -1, True, 1.5])
def test_newton_schulz_rejects_out_of_bounds_or_non_integer_steps(steps):
    with pytest.raises(ValueError, match="steps must be an integer in 1..10"):
        newton_schulz_orthogonalize(torch.eye(3), steps=steps)
    assert torch.isfinite(newton_schulz_orthogonalize(torch.eye(3), steps=1)).all()
    assert torch.isfinite(newton_schulz_orthogonalize(torch.eye(3), steps=10)).all()


@pytest.mark.parametrize("eps", [0.0, -1e-7, float("nan"), float("inf")])
def test_newton_schulz_rejects_invalid_eps(eps):
    with pytest.raises(ValueError, match="eps"):
        newton_schulz_orthogonalize(torch.eye(3), eps=eps)


def test_newton_schulz_rejects_non_finite_and_invalid_inputs():
    for bad in (
        torch.tensor([[float("nan"), 0.0]]),
        torch.tensor([[1.0, float("inf")]]),
    ):
        with pytest.raises(ValueError, match="matrix contains non-finite values"):
            newton_schulz_orthogonalize(bad)
    with pytest.raises(ValueError, match="matrix must be 2D"):
        newton_schulz_orthogonalize(torch.zeros(2, 2, 2))
    with pytest.raises(ValueError, match="matrix must be a real floating-point tensor"):
        newton_schulz_orthogonalize(torch.ones(2, 2, dtype=torch.long))
    with pytest.raises(ValueError, match="matrix must be a torch.Tensor"):
        newton_schulz_orthogonalize([[1.0, 0.0], [0.0, 1.0]])


def test_newton_schulz_zero_and_empty_inputs_fail_closed_to_zeros():
    for matrix in (torch.zeros(3, 5), torch.empty(0, 3)):
        result = newton_schulz_orthogonalize(matrix)
        assert result.shape == matrix.shape
        assert result.dtype == matrix.dtype
        assert torch.equal(result, torch.zeros_like(matrix))


def test_hybrid_muon_step_reduces_quadratic_loss_and_keeps_params_finite():
    model, inputs, targets = _quadratic_problem()
    opt = HybridMuonOptimizer(model.parameters(), lr=0.02, weight_decay=0.0)
    before = float(_quadratic_loss(model, inputs, targets).item())

    for _ in range(10):
        assert _train_step(model, opt, inputs, targets) is None
    after = float(_quadratic_loss(model, inputs, targets).item())

    assert after < before
    for param in model.parameters():
        assert bool(torch.isfinite(param).all())
    assert len(opt.state) == len(list(model.parameters()))
    assert "momentum_buffer" in opt.state[model[0].weight]
    assert opt.state[model[0].weight]["step"] == 10
    for param in (model[0].bias, model[1].weight, model[1].bias):
        assert "exp_avg" in opt.state[param]
        assert "exp_avg_sq" in opt.state[param]
        assert opt.state[param]["step"] == 10


def test_hybrid_muon_state_dict_roundtrip():
    model, inputs, targets = _quadratic_problem()
    opt = HybridMuonOptimizer(model.parameters(), lr=0.02, weight_decay=0.0)
    for _ in range(3):
        _train_step(model, opt, inputs, targets)

    # state_dict() tensors alias the live optimizer state; deepcopy before loading
    # it into a second optimizer so the momentum buffers do not share storage.
    snapshot = copy.deepcopy(opt.state_dict())
    assert set(snapshot) == {"state", "param_groups"}
    assert snapshot["param_groups"][0]["lr"] == pytest.approx(0.02)
    assert snapshot["state"][0]["step"] == 3
    assert "qk_clip" not in snapshot["param_groups"][0]

    clone = torch.nn.Sequential(torch.nn.Linear(4, 4), torch.nn.LayerNorm(4))
    clone.load_state_dict(model.state_dict())
    restored = HybridMuonOptimizer(clone.parameters(), lr=0.02, weight_decay=0.0)
    restored.load_state_dict(snapshot)

    for _ in range(2):
        _train_step(model, opt, inputs, targets)
        _train_step(clone, restored, inputs, targets)
    for original, loaded in zip(model.parameters(), clone.parameters()):
        assert torch.allclose(original, loaded, atol=1e-6, rtol=1e-6)


def test_hybrid_muon_closure_loss_is_returned():
    model, inputs, targets = _quadratic_problem()
    opt = HybridMuonOptimizer(model.parameters(), lr=0.01)
    expected = float(_quadratic_loss(model, inputs, targets).item())

    def closure():
        opt.zero_grad()
        loss = _quadratic_loss(model, inputs, targets)
        loss.backward()
        return loss

    returned = opt.step(closure)

    assert torch.is_tensor(returned)
    assert returned.ndim == 0
    assert float(returned.item()) == pytest.approx(expected, abs=1e-6)
    assert opt.step() is None
    opt.zero_grad()
    assert all(
        param.grad is None or torch.count_nonzero(param.grad) == 0 for param in model.parameters()
    )


def test_hybrid_muon_skips_non_finite_gradients_without_touching_state():
    model, inputs, targets = _quadratic_problem()
    opt = HybridMuonOptimizer(model.parameters(), lr=0.02, weight_decay=0.0)
    opt.zero_grad()
    _quadratic_loss(model, inputs, targets).backward()
    bad = model[0].weight
    bad.grad.fill_(float("nan"))
    before = {param: param.detach().clone() for param in model.parameters()}

    opt.step()

    assert torch.equal(bad.detach(), before[bad])
    assert bad not in opt.state
    for param in model.parameters():
        assert bool(torch.isfinite(param).all())
        if param is not bad:
            assert not torch.equal(param.detach(), before[param])


def test_qk_clip_scale_is_a_detached_scalar_in_unit_interval():
    zero = qk_clip_scale(torch.zeros(2, 3))
    empty = qk_clip_scale(torch.empty(0))
    for scale in (zero, empty):
        assert scale.ndim == 0
        assert scale.dtype == torch.float32
        assert scale.device.type == "cpu"
        assert not scale.requires_grad
        assert 0.0 < float(scale) <= 1.0
        assert float(scale) == pytest.approx(1.0)

    large = torch.full((2, 3), 1000.0)
    scale = qk_clip_scale(large, max_logit=100.0)
    assert float(scale) == pytest.approx(0.1, abs=1e-6)
    assert 0.0 < float(scale) < 1.0
    assert float((large * scale).abs().max()) <= 100.0 + 1e-3

    for broken in (torch.tensor([float("nan")]), torch.tensor([1.0, float("inf")])):
        fail_closed = qk_clip_scale(broken)
        assert 0.0 < float(fail_closed) <= 1e-6
        assert float(fail_closed) < float(scale)


def test_qk_clip_scale_rejects_invalid_inputs():
    for max_logit in (0.0, -1.0, float("nan")):
        with pytest.raises(ValueError, match="max_logit"):
            qk_clip_scale(torch.ones(2), max_logit=max_logit)
    with pytest.raises(ValueError, match="logits must be a real floating-point"):
        qk_clip_scale(torch.ones(2, dtype=torch.long))
    with pytest.raises(ValueError, match="logits must be a real floating-point"):
        qk_clip_scale(None)


def test_hybrid_muon_max_update_norm_caps_matrix_updates():
    torch.manual_seed(3)
    model = torch.nn.Linear(4, 4)
    opt = HybridMuonOptimizer(model.parameters(), lr=0.02, weight_decay=0.0)
    opt.max_update_norm = 1e-3
    model.weight.grad = torch.randn(4, 4)
    model.bias.grad = torch.randn(4)
    before = model.weight.detach().clone()

    opt.step()
    delta_norm = float((model.weight - before).norm().item())

    assert 0.0 < delta_norm <= 1e-3 + 1e-6
    assert bool(torch.isfinite(model.weight).all())
    opt.max_update_norm = -1.0
    with pytest.raises(ValueError, match="max_update_norm"):
        opt.step()


def test_hybrid_muon_qk_clip_float_and_callable_provider_scale_updates():
    torch.manual_seed(5)
    base = torch.nn.Linear(4, 4)
    grad = torch.randn(4, 4)
    models = [base, copy.deepcopy(base), copy.deepcopy(base)]
    optimizers = [
        HybridMuonOptimizer(models[0].parameters(), lr=0.02, weight_decay=0.0),
        HybridMuonOptimizer(
            models[1].parameters(),
            lr=0.02,
            weight_decay=0.0,
            qk_clip=lambda: torch.full((2, 3), 1000.0),
        ),
        HybridMuonOptimizer(models[2].parameters(), lr=0.02, weight_decay=0.0, qk_clip=1e-4),
    ]
    norms = []
    for model, opt in zip(models, optimizers):
        model.weight.grad = grad.clone()
        model.bias.grad = torch.zeros(4)
        before = model.weight.detach().clone()
        opt.step()
        norms.append(float((model.weight - before).norm().item()))
        assert bool(torch.isfinite(model.weight).all())

    # Provider logits with max|logit| = 1000 give scale = 100 / 1000 = 0.1.
    assert norms[1] / norms[0] == pytest.approx(0.1, rel=1e-3)
    assert norms[2] < norms[0]
    assert "qk_clip" not in optimizers[1].state_dict()["param_groups"][0]


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"lr": 0.0}, "lr must be positive"),
        ({"momentum": 1.0}, "momentum must be in"),
        ({"betas": (1.0, 0.95)}, r"betas\[0\] must be in"),
        ({"eps": 0.0}, "eps must be positive"),
        ({"weight_decay": -0.1}, "weight_decay must be non-negative"),
        ({"ns_steps": 11}, "ns_steps must be"),
        ({"qk_clip": -1.0}, "qk_clip must be positive"),
    ],
)
def test_hybrid_muon_constructor_validates_hyperparameters(kwargs, message):
    model = torch.nn.Linear(2, 2)
    with pytest.raises(ValueError, match=message):
        HybridMuonOptimizer(model.parameters(), **kwargs)
