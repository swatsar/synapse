# P1.21 — Bonsai (Ternary-Bonsai-2.5-27B-GGUF) candidate analysis — plan

User-linked candidate: `https://huggingface.co/prism-ml/Ternary-Bonsai-2.5-27B-GGUF`.
Approved for read-only analysis only (no download, no production selection change).

## Hypothesis under test
The GGUF artifact can be used by the local stack: GGUF artifacts are registered
formally (`ModelRegistry.find_local_artifact`, `registry.py:104`), and an
OpenAI-compatible Ollama provider exists (`llm/providers/adapters.py:OllamaAdapter`,
`llm/omnirouter.py`). But there is **no native llama.cpp/GGUF inference engine**
in `synapse/llm/` — so GGUF "support" = registry artifact + Ollama provider (if
Ollama itself serves the GGUF). Verification evidence recorded, not assumed.

## Steps (all read-only; no download, no training, no activation)
1. **Local artifact check** — `ModelRegistry(root=...).find_local_artifact(MODEL_ID)`
   for local dirs; `synapse/models/p121_candidate.py::analyze()` composes this.
2. **Runtime presence** — Ollama probe via `synapse/llm/omnirouter.py`
   (`_probe_ollama`), `ollama_probe_available()` (HTTP GET on localhost:11434).
3. **Performance/quality measurement** — existing mechanisms: `local_transformers`
   (does NOT load GGUF), `OllamaAdapter` (OpenAI-compatible `/v1` — needs an
   Ollama server that has served the GGUF). Measure with existing benchmark/QA
   harness; do not compare against Bonsai if not actually run.
4. **Hard gates (auto-run)** — `tests/unit/test_p121_candidate.py`.
5. **P1.22 (owner decision needed before)** — download of the GGUF to
   `.synapse/models/prism-ml--Ternary-Bonsai-2.5-27B-GGUF` with origin receipt
   (URL + date + sha256 via `synapse/models/secure_download.py`), add to
   `ModelRegistry`, test local GGUF loading if a native engine is added.

## Restrictions
- No download, no ModelRegistry change, no production model selection change.
- No Stable release.

## Output
`docs/architecture/p121-candidate.md` + `.synapse/models/p121_candidate.json`.
