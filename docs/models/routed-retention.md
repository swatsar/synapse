# Routed Capability Retention

**Status:** Experimental aggregation of previously captured evidence, no new inference.
**Protocol:** 1.0 · **Date:** 2026-12-02

## Problem

Trajectory B showed that the B adapter alone regressed capability A from 0.65
to 0.50. The A adapter still exists, but an archived adapter is not proof that
the active adapter retained the skill. Retention must therefore be measured as
an explicit routing decision.

## Mechanism

`synapse/development/routing.py` provides a deterministic, first-match router:

| Capability | Marker | Adapter |
|---|---|---|
| `divisibility_verdict` | `делится` / `divisible` | B |
| `fraction_verdict` | `/` | A |

The router only names an already-approved adapter. It does not change
permissions, activate a model, or bypass Guardian/InvocationService.

## Aggregated evidence (n=40)

Derived by `scripts/evaluate_routed_retention.py` from the immutable raw rows of
the trajectory-A and trajectory-B result files. **No model was loaded and no
new inference was performed.**

| Strategy | A exam (n=20) | B exam (n=20) | Overall |
|---|---:|---:|---:|
| Frozen base | 0.50 | 0.55 | 0.525 |
| Single B adapter | 0.50 | 0.75 | 0.625 |
| Routed A/B adapters | 0.65 | 0.75 | **0.700** |

Routing restores capability A to its previously measured 0.65 while keeping
B's 0.75, giving +0.075 over a single B adapter and +0.175 over the base on
the combined 40-case suite. These are descriptive differences, not a new
significance test: the underlying runs were n=20 each and individually
non-significant.

**Replication note (n=80, 2026-12-02):** the A component did not replicate on
the full sealed exam. The same A adapter scores 0.6000 vs 0.5750 for the base
(+0.0250, p=0.8957), while the B adapter holds at 0.8500 vs 0.6125. The 0.700
routed figure above is therefore an n=20 composition, not a robust estimate.
See [`replay-ablation.md`](replay-ablation.md).

## Limitations

- Marker-based router, not a learned selector; it assumes task text exposes a
  capability marker.
- Not a sequential single-adapter continual-learning result (H4 strict form).
- This remains a modular-retention (H6/H8) result. The separate n=80 replay
  ablation ([`replay-ablation.md`](replay-ablation.md)) found no rehearsal
  retention benefit in its configuration.
- No adapter was activated in production; all artifacts remain candidates.

## Reproduction

```powershell
.\.venv\Scripts\python.exe scripts\evaluate_routed_retention.py `
  --a-result <trajectory-a-result.json> --b-result <trajectory-b-result.json> `
  --output <routed-retention-result.json>
```
