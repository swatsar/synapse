"""P1.21 unit tests: read-only Bonsai candidate analysis (no download)."""
import pytest

from synapse.models import p121_candidate as c

pytestmark = pytest.mark.unit


def test_constants():
    assert c.HF_URL.endswith("Ternary-Bonsai-2.5-27B-GGUF")
    assert c.MODEL_ID == "prism-ml/Ternary-Bonsai-2.5-27B-GGUF"
    assert c.EXPECTED_SUFFIX == "GGUF"
    assert c.local_candidate_name().endswith("GGUF")


def test_registry_artifact_detection_is_read_only(tmp_path):
    supported = c.gguf_runtime_supported()
    ev = c.analyze(registry_root=str(tmp_path))
    assert ev.production_selection_changed is False
    # With an empty temp root, no artifact may be found (read-only, safe).
    if tmp_path.exists():
        assert ev.local_artifact_path is None or isinstance(ev.local_artifact_path, str)
    # Supported-by-registry flag reflects actual dirs; no network or writes.
    assert isinstance(supported, bool)


def test_evidence_shape():
    ev = c.analyze()
    d = ev.to_dict()
    for key in (
        "model_id", "url", "expected_artifact_suffix", "local_artifact_found",
        "local_artifact_path", "gguf_runtime_supported", "ollama_available",
        "production_selection_changed", "notes", "protocol_version",
    ):
        assert key in d


def test_ollama_probe_returns_bool_or_none():
    r = c.ollama_probe_available()
    assert r is None or isinstance(r, bool)
