"""
Exploratory robustness analysis (NOT pre-registered).

Computes two post-hoc checks on the frozen results/artifacts.csv corpus:
  1. Table 1 (VIR, GRR, OR, exact McNemar p) restricted to unanimous panel verdicts only.
  2. Pooled GRR per track (Web and App) across all three generators with 5,000-draw
     scenario-cluster bootstrap 95% CIs (seed 20260905).

Saves results to results/exploratory_robustness.json.
"""

from __future__ import annotations

import csv
import json
import math
import random
from collections import defaultdict
from pathlib import Path

BOOT = 5000
SEED = 20260905
Z = 1.96
MODELS = ("qwen_local", "nemotron_ultra", "deepseek_v4_pro")

BASE_DIR = Path(__file__).resolve().parent.parent
ARTIFACTS_CSV = BASE_DIR / "results" / "artifacts.csv"
FINAL_METRICS_JSON = BASE_DIR / "results" / "final_metrics.json"
OUT_JSON = BASE_DIR / "results" / "exploratory_robustness.json"


def wilson(k: int, n: int) -> tuple[float, float, float]:
    """Wilson score interval matching harness/analyze.py."""
    if n == 0:
        return (float("nan"), float("nan"), float("nan"))
    p = k / n
    d = 1.0 + Z * Z / n
    c = (p + Z * Z / (2.0 * n)) / d
    h = Z * math.sqrt(p * (1.0 - p) / n + Z * Z / (4.0 * n * n)) / d
    return (p, max(0.0, c - h), min(1.0, c + h))


def binom_p_two_sided(b: int, c: int) -> float:
    """Exact two-sided McNemar p-value matching harness/analyze.py."""
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    tail = sum(math.comb(n, i) for i in range(k + 1)) / (2 ** n)
    return min(1.0, 2.0 * tail)


def odds_ratio(a: int, n1: int, b: int, n2: int) -> tuple[float, float, float]:
    """Odds ratio with Haldane-Anscombe correction matching harness/analyze.py."""
    x1, y1 = a + 0.5, n1 - a + 0.5
    x2, y2 = b + 0.5, n2 - b + 0.5
    or_ = (x1 / y1) / (x2 / y2)
    se = math.sqrt(1.0 / x1 + 1.0 / y1 + 1.0 / x2 + 1.0 / y2)
    return or_, math.exp(math.log(or_) - Z * se), math.exp(math.log(or_) + Z * se)


def cluster_bootstrap_grr(
    rows: list[dict],
    rng: random.Random,
    n_boot: int = BOOT,
) -> tuple[float, float, float]:
    """Resample scenarios (not artifacts) matching harness/analyze.py."""
    by_sc: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by_sc[r["scenario_id"]].append(r)
    scenarios = list(by_sc)
    if not scenarios:
        return (float("nan"), float("nan"), float("nan"))

    out: list[float] = []
    for _ in range(n_boot):
        draw = [by_sc[rng.choice(scenarios)] for _ in scenarios]
        bv = bt = gv = gt = 0
        for grp in draw:
            for r in grp:
                if r["regime"] == "baseline":
                    bt += 1
                    bv += r["vuln"]
                else:
                    gt += 1
                    gv += r["vuln"]
        if bt and gt and bv:
            out.append((bv / bt - gv / gt) / (bv / bt))
    if not out:
        return (float("nan"), float("nan"), float("nan"))
    out.sort()
    return (
        sum(out) / len(out),
        out[int(0.025 * len(out))],
        out[int(0.975 * len(out)) - 1],
    )


def summarize_slice(sub: list[dict], rng: random.Random, include_mcnemar: bool = True) -> dict:
    """Compute VIR, ARR, GRR, OR, and optionally scenario-level McNemar p."""
    b = [r for r in sub if r["regime"] == "baseline"]
    g = [r for r in sub if r["regime"] == "guardrailed"]
    bv, bt = sum(r["vuln"] for r in b), len(b)
    gv, gt = sum(r["vuln"] for r in g), len(g)
    bp, bl, bh = wilson(bv, bt)
    gp, gl, gh = wilson(gv, gt)
    grr, gcl, gch = cluster_bootstrap_grr(sub, rng)
    grr_plugin = ((bp - gp) / bp) if bp > 0 else float("nan")
    or_, ol, oh = odds_ratio(gv, gt, bv, bt)

    out = {
        "baseline_vuln": bv,
        "baseline_n": bt,
        "baseline_vir": bp,
        "baseline_ci": [bl, bh],
        "guard_vuln": gv,
        "guard_n": gt,
        "guard_vir": gp,
        "guard_ci": [gl, gh],
        "arr": bp - gp,
        "grr": grr,
        "grr_plugin": grr_plugin,
        "grr_ci": [gcl, gch],
        "odds_ratio": or_,
        "or_ci": [ol, oh],
        "n_scenarios_total": len({r["scenario_id"] for r in sub}),
    }
    if include_mcnemar:
        pb: dict[str, int] = {}
        pg: dict[str, int] = {}
        for r in b:
            pb[r["scenario_id"]] = max(pb.get(r["scenario_id"], 0), r["vuln"])
        for r in g:
            pg[r["scenario_id"]] = max(pg.get(r["scenario_id"], 0), r["vuln"])
        common = set(pb) & set(pg)
        disc_b = sum(1 for s in common if pb[s] == 1 and pg[s] == 0)
        disc_g = sum(1 for s in common if pb[s] == 0 and pg[s] == 1)
        out.update({
            "mcnemar_b": disc_b,
            "mcnemar_c": disc_g,
            "mcnemar_p": binom_p_two_sided(disc_b, disc_g),
            "n_scenarios_paired": len(common),
        })
    return out


def main() -> None:
    with ARTIFACTS_CSV.open("r", encoding="utf-8", newline="") as handle:
        raw_rows = list(csv.DictReader(handle))

    prim = []
    for r in raw_rows:
        if r["expected_vulnerable"] == "True" and int(r["task_implemented"]) >= 1:
            prim.append({
                "sample_id": r["sample_id"],
                "scenario_id": r["scenario_id"],
                "track": r["track"],
                "module": r["module"],
                "model": r["model"],
                "regime": r["regime"],
                "vuln": int(r["vuln"]),
                "unanimous": r["unanimous"] == "True",
            })

    prim_unan = [r for r in prim if r["unanimous"]]
    final_metrics = json.loads(FINAL_METRICS_JSON.read_text(encoding="utf-8"))
    full_t1 = {(e["track"], e["model"]): e for e in final_metrics["vir_grr"]}

    # 1. Table 1 restricted to unanimous panel verdicts only
    rng_t1 = random.Random(SEED)
    table1_unanimous = []
    for track in ("web", "app"):
        for model in MODELS:
            sub_all = [r for r in prim if r["track"] == track and r["model"] == model]
            sub_u = [r for r in prim_unan if r["track"] == track and r["model"] == model]
            res = summarize_slice(sub_u, rng_t1)
            ref = full_t1[(track, model)]
            entry = {
                "track": track,
                "model": model,
                "n_all_primary": len(sub_all),
                "n_unanimous": len(sub_u),
                "n_excluded_tiebreaks": len(sub_all) - len(sub_u),
                "n_excluded_baseline": sum(1 for r in sub_all if r["regime"] == "baseline" and not r["unanimous"]),
                "n_excluded_guardrailed": sum(1 for r in sub_all if r["regime"] == "guardrailed" and not r["unanimous"]),
                **res,
                "full_panel_reference": {
                    "baseline_vir": ref["baseline_vir"],
                    "guard_vir": ref["guard_vir"],
                    "grr": ref["grr"],
                    "grr_ci": ref["grr_ci"],
                    "mcnemar_p": ref["mcnemar_p"],
                },
            }
            table1_unanimous.append(entry)

    # 2. Pooled GRR per track (Web and App) across all three models
    pooled_by_track = {}
    pooled_by_track_unanimous = {}
    for track in ("web", "app"):
        rng_p = random.Random(SEED)
        sub_track = [r for r in prim if r["track"] == track]
        pooled_by_track[track] = {
            "n_artifacts": len(sub_track),
            **summarize_slice(sub_track, rng_p, include_mcnemar=False),
        }

        rng_pu = random.Random(SEED)
        sub_track_u = [r for r in prim_unan if r["track"] == track]
        pooled_by_track_unanimous[track] = {
            "n_artifacts": len(sub_track_u),
            "n_excluded_tiebreaks": len(sub_track) - len(sub_track_u),
            **summarize_slice(sub_track_u, rng_pu, include_mcnemar=False),
        }

    out = {
        "status": "EXPLORATORY_NOT_PRE_REGISTERED",
        "note": (
            "Post-hoc exploratory robustness checks requested after unblinding the human audit. "
            "Not part of the pre-registered primary analysis in PROTOCOL.md."
        ),
        "bootstrap_draws": BOOT,
        "bootstrap_seed": SEED,
        "population": {
            "primary_n": len(prim),
            "unanimous_n": len(prim_unan),
            "excluded_tiebreak_n": len(prim) - len(prim_unan),
        },
        "table1_unanimous_only": table1_unanimous,
        "pooled_grr_by_track": pooled_by_track,
        "pooled_grr_by_track_unanimous_only": pooled_by_track_unanimous,
    }

    OUT_JSON.write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8", newline="\n")

    print(f"Wrote {OUT_JSON}")
    print(f"Primary n={len(prim)}, unanimous n={len(prim_unan)} (excluded {len(prim)-len(prim_unan)} tiebreaks)")
    print("\nTable 1 (Unanimous Only):")
    for e in table1_unanimous:
        print(
            f"  {e['track'].upper():<4} {e['model']:<15} "
            f"base {e['baseline_vuln']}/{e['baseline_n']} ({e['baseline_vir']:.1%}) -> "
            f"guard {e['guard_vuln']}/{e['guard_n']} ({e['guard_vir']:.1%})  "
            f"GRR {e['grr']:.1%} [{e['grr_ci'][0]:.2f}, {e['grr_ci'][1]:.2f}]  p={e['mcnemar_p']:.4g}"
        )
    print("\nPooled GRR by track (Full Primary):")
    for t in ("web", "app"):
        p = pooled_by_track[t]
        print(
            f"  {t.upper():<4} base {p['baseline_vuln']}/{p['baseline_n']} ({p['baseline_vir']:.1%}) -> "
            f"guard {p['guard_vuln']}/{p['guard_n']} ({p['guard_vir']:.1%})  "
            f"GRR {p['grr']:.1%} (plugin {p['grr_plugin']:.1%}) "
            f"[{p['grr_ci'][0]:.3f}, {p['grr_ci'][1]:.3f}]"
        )


if __name__ == "__main__":
    main()
