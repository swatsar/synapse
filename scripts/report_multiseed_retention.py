"""Read-only retention report from a multi-seed replay ablation result.

Reads ``replay-multiseed-result.json`` (the output of
``scripts/run_replay_ablation_multiseed.py``), takes ``aggregated`` /
``per_seed`` (and ``results`` if present), applies Holm-Bonferroni and
power/sample-size analysis via ``synapse.learning.retention_stats`` and emits a
Markdown report. It changes nothing, activates no adapter, and starts no
inference. Nothing is written back to any source file; ``--output`` writes only
the generated Markdown report.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from synapse.development import aggregate_multiseed
from synapse.learning.retention_stats import apply_holm_to_multiseed, retention_power_report

# Retention-focused keys (a subset is present depending on what `aggregate_multiseed` captures).
RETENTION_KEYS: tuple[str, ...] = (
    "replay_vs_no_replay_on_a",
    "replay_vs_no_replay_on_b",
    "no_replay_vs_adapter_a_on_a",
    "replay_vs_adapter_a_on_a",
    "no_replay_vs_base",
    "replay_vs_base",
    "b_vs_base_on_b",
    "routed_vs_no_replay",
    "routed_vs_replay",
    "routed_vs_base",
    "single_b_vs_base",
    "adapter_a_vs_base_on_a",
    "b_vs_base_on_a",
)


def _load_payload(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("top-level JSON must be an object")
    return data


def _fmt(value: object, digits: int = 4) -> str:
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, (int, float)):
        return f"{value:.{digits}f}" if isinstance(value, float) else str(value)
    return str(value)


def build_report(
    payload: dict,
    *,
    alpha: float = 0.05,
    power: float = 0.8,
    sigma_diff: float | None = None,
    n_cases: int | None = None,
) -> str:
    """Build a Markdown retention report from a multi-seed payload (read-only)."""
    results = list(payload.get("results") or [])
    aggregated = payload.get("aggregated")
    if not isinstance(aggregated, dict) or not aggregated.get("per_seed"):
        aggregated = aggregate_multiseed(results)
    per_seed = list(aggregated.get("per_seed") or [])
    seeds = payload.get("seeds") or [item.get("seed") for item in per_seed]
    n_seeds = aggregated.get("n_seeds", len(per_seed))

    holm = apply_holm_to_multiseed(aggregated, alpha=alpha)
    available = set(holm.get("keys") or [])
    requested = [k for k in RETENTION_KEYS if k in available]
    missing = [k for k in RETENTION_KEYS if k not in available]

    lines: list[str] = []
    lines.append("# Multi-seed retention report")
    lines.append("")
    lines.append(
        "Read-only re-analysis of captured per-seed evidence; no new inference; no adapter activated."
    )
    lines.append("")
    lines.append(f"- Seeds ({n_seeds}): {', '.join(str(s) for s in seeds) if seeds else '—'}")
    lines.append(f"- alpha: {alpha} · target power: {power}")
    lines.append(
        "- Multiplicity: Holm-Bonferroni · two separate families (across keys per seed; across seeds per key)"
    )
    lines.append(
        f"- Keys analysed ({len(requested)}): {', '.join(requested) if requested else '—'}"
    )
    if missing:
        lines.append(
            f"- Listed keys not present in `aggregated` (n={len(missing)}): {', '.join(missing)}"
        )
    lines.append("")

    # Per-seed accuracies table.
    lines.append("## Per-seed accuracies")
    lines.append("")
    lines.append(
        "| seed | no_replay A | replay A | no_replay B | replay B | adapter_a A | base A | base B |"
    )
    lines.append("|---:|---:|---:|---:|---:|---:|---:|---:|")
    for item in per_seed:
        lines.append(
            "| {seed} | {nra} | {ra} | {nrb} | {rb} | {aa} | {ba} | {bb} |".format(
                seed=item.get("seed"),
                nra=_fmt(item.get("no_replay_a")),
                ra=_fmt(item.get("replay_a")),
                nrb=_fmt(item.get("no_replay_b")),
                rb=_fmt(item.get("replay_b")),
                aa=_fmt(item.get("adapter_a_a")),
                ba=_fmt(item.get("base_a")),
                bb=_fmt(item.get("base_b")),
            )
        )
    lines.append("")

    # Across-seed aggregate + Holm-adjusted across seeds per key + power.
    lines.append("## Retention keys: aggregate, Holm, power")
    lines.append("")
    lines.append(
        "| key | n_seeds_with_data/total | mean Δ | sd_seeds | Holm rejected (n) | n_seeds_needed |"
    )
    lines.append("|---|---:|---:|---:|---:|---:|")
    across = holm.get("holm_across_seeds_per_key") or {}
    aggregates = aggregated.get("aggregates") or {}
    for key in requested:
        agg = aggregates.get(key) or {}
        holm_key = across.get(key) or {}
        rep = retention_power_report(
            aggregated, key, alpha=alpha, power=power, sigma_diff=sigma_diff, n_cases=n_cases
        )
        n_with = rep["n_seeds_with_data"]
        rejected = holm_key.get("rejected") or []
        n_rejected = sum(1 for r in rejected if r)
        lines.append(
            "| {key} | {w}/{t} | {mean} | {sd} | {nr} | {nseed} |".format(
                key=key,
                w=n_with,
                t=rep["n_seeds_total"],
                mean=_fmt(agg.get("mean_delta")),
                sd=_fmt(rep["sd_across_seeds"]),
                nr=n_rejected,
                nseed=_fmt(rep["n_seeds_needed"], 0) if rep["n_seeds_needed"] is not None else "—",
            )
        )
    lines.append("")
    lines.append(
        "`n_seeds_with_data` counts seeds with a numeric delta; `total` = all seeds. "
        "Full per-seed adjusted p-values are in `apply_holm_to_multiseed`."
    )
    lines.append("")

    # Per-case paired power (only when sigma_diff + n_cases are supplied).
    lines.append("## Per-case paired power (within-exam)")
    lines.append("")
    if sigma_diff is not None and n_cases is not None:
        lines.append(
            f"Assumed `sigma_diff={sigma_diff}`, `n_cases={n_cases}`; paired normal approximation, "
            "not exact McNemar power; `sigma_diff` should be inferred from saved raw rows when available."
        )
        lines.append("")
        lines.append("| key | power at observed n | n_cases needed |")
        lines.append("|---|---:|---:|")
        for key in requested:
            rep = retention_power_report(
                aggregated, key, alpha=alpha, power=power, sigma_diff=sigma_diff, n_cases=n_cases
            )
            cases = rep.get("cases") or {}
            lines.append(
                f"| {key} | {_fmt(cases.get('power_at_observed_n'))} | {_fmt(cases.get('n_cases_needed'), 0)} |"
            )
    else:
        lines.append(
            "Not computed. Provide `--sigma-diff` and `--n-cases`; per-case `sigma_diff` is not present in "
            "`aggregated`; infer it from saved raw rows with `sigma_diff_from_rows`."
        )
    lines.append("")

    # Holm across keys within each seed.
    lines.append("## Holm across comparison keys within each seed")
    lines.append("")
    lines.append("| seed | n_keys | n_rejected |")
    lines.append("|---:|---:|---:|")
    for block in holm.get("holm_across_comparisons_per_seed") or []:
        lines.append(
            f"| {block.get('seed')} | {block.get('n')} | {sum(1 for r in block.get('rejected', []) if r)} |"
        )
    lines.append("")
    lines.append(
        "Full adjusted p-values are in `apply_holm_to_multiseed` output; this table summarises."
    )
    lines.append("")
    lines.append("## Honesty")
    lines.append("")
    lines.append(
        "- Holm controls family-wise error rate; it does not create evidence or change effect size."
    )
    lines.append(
        "- `n_seeds_needed` uses across-seed SD; with few seeds SD is noisy and it is a rough plan, not a guarantee."
    )
    lines.append(
        "- Per-case power shown is a paired normal approximation; exact conditional "
        "McNemar power is available separately via `mcnemar_exact_power`."
    )
    lines.append(
        "- `n_seeds_total` counts all seeds; `n_seeds_with_data` counts seeds with a numeric delta."
    )
    lines.append("- No adapter is activated; no source file is modified.")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, help="path to replay-multiseed-result.json")
    parser.add_argument(
        "--output", default="", help="write Markdown here; always printed to stdout too"
    )
    parser.add_argument("--alpha", type=float, default=0.05)
    parser.add_argument("--power", type=float, default=0.8)
    parser.add_argument("--sigma-diff", type=float, default=None)
    parser.add_argument("--n-cases", type=int, default=None)
    args = parser.parse_args(argv)

    # Windows consoles default to cp125x; make stdout tolerant of non-ASCII (Δ, —, …).
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except Exception:
        pass

    payload = _load_payload(Path(args.input))
    report = build_report(
        payload,
        alpha=args.alpha,
        power=args.power,
        sigma_diff=args.sigma_diff,
        n_cases=args.n_cases,
    )
    print(report)
    if args.output:
        Path(args.output).write_text(report + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
