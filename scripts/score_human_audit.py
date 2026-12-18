"""
Score the 60-item blind human audit against the frozen LLM judge panel.

Joins audit/labels_human.csv with audit/key_DO_NOT_OPEN.json, folds
not_applicable into not_vulnerable (matching harness/calibrate_judge.py),
pulls panel evidence snippets from results/judgments.json, and writes
results/human_audit_metrics.json.
"""

from __future__ import annotations

import csv
import json
import math
import random
from collections import Counter
from pathlib import Path

SEED = 20261218
BOOT = 5000
Z = 1.96

BASE_DIR = Path(__file__).resolve().parent.parent
LABELS_CSV = BASE_DIR / "audit" / "labels_human.csv"
KEY_JSON = BASE_DIR / "audit" / "key_DO_NOT_OPEN.json"
ARTIFACTS_CSV = BASE_DIR / "results" / "artifacts.csv"
JUDGMENTS_JSON = BASE_DIR / "results" / "judgments.json"
OUT_JSON = BASE_DIR / "results" / "human_audit_metrics.json"


def binarise(verdict: str) -> int:
    """Fold not_applicable into not_vulnerable, matching harness/calibrate_judge.py."""
    if verdict not in ("vulnerable", "not_vulnerable", "not_applicable"):
        raise ValueError(f"Invalid verdict: {verdict!r}")
    return 1 if verdict == "vulnerable" else 0


def wilson(k: float, n: float, z: float = Z) -> tuple[float, float, float]:
    """Return (proportion, lower_95, upper_95) using the Wilson score interval."""
    if n == 0:
        return (float("nan"), float("nan"), float("nan"))
    p = k / n
    d = 1.0 + z * z / n
    c = (p + z * z / (2.0 * n)) / d
    h = z * math.sqrt(p * (1.0 - p) / n + z * z / (4.0 * n * n)) / d
    return (p, max(0.0, c - h), min(1.0, c + h))


def wilson_dict(k: int, n: int) -> dict:
    p, lo, hi = wilson(k, n)
    return {
        "count": k,
        "n": n,
        "estimate": None if math.isnan(p) else p,
        "ci_95": None if math.isnan(p) else [lo, hi],
    }


def weighted_confusion_stats(items: list[dict], weights: list[float]) -> dict[str, float]:
    """Compute confusion totals and agreement/accuracy stats under case weights."""
    w_tp = w_fp = w_fn = w_tn = 0.0
    for item, w in zip(items, weights):
        p, h = item["panel_bin"], item["human_bin"]
        if p == 1 and h == 1:
            w_tp += w
        elif p == 1 and h == 0:
            w_fp += w
        elif p == 0 and h == 1:
            w_fn += w
        else:
            w_tn += w

    total_w = w_tp + w_fp + w_fn + w_tn
    po = (w_tp + w_tn) / total_w if total_w > 0 else float("nan")
    p_panel_pos = (w_tp + w_fp) / total_w if total_w > 0 else float("nan")
    p_human_pos = (w_tp + w_fn) / total_w if total_w > 0 else float("nan")
    pe = p_panel_pos * p_human_pos + (1.0 - p_panel_pos) * (1.0 - p_human_pos)
    kappa = 1.0 if pe == 1.0 else (po - pe) / (1.0 - pe)

    sens = w_tp / (w_tp + w_fn) if (w_tp + w_fn) > 0 else float("nan")
    spec = w_tn / (w_tn + w_fp) if (w_tn + w_fp) > 0 else float("nan")
    ppv = w_tp / (w_tp + w_fp) if (w_tp + w_fp) > 0 else float("nan")
    npv = w_tn / (w_tn + w_fn) if (w_tn + w_fn) > 0 else float("nan")

    return {
        "w_tp": w_tp,
        "w_fp": w_fp,
        "w_fn": w_fn,
        "w_tn": w_tn,
        "w_total": total_w,
        "agreement": po,
        "kappa": kappa,
        "sensitivity": sens,
        "specificity": spec,
        "ppv": ppv,
        "npv": npv,
        "panel_prevalence": p_panel_pos,
        "human_prevalence": p_human_pos,
    }


def unweighted_summary(items: list[dict]) -> dict:
    """Compute unweighted confusion matrix, Wilson CIs, and Cohen's kappa."""
    stats = weighted_confusion_stats(items, [1.0] * len(items))
    tp = int(stats["w_tp"])
    fp = int(stats["w_fp"])
    fn = int(stats["w_fn"])
    tn = int(stats["w_tn"])
    n = len(items)
    return {
        "n": n,
        "confusion_matrix": {
            "panel_vuln_human_vuln": tp,
            "panel_vuln_human_clean": fp,
            "panel_clean_human_vuln": fn,
            "panel_clean_human_clean": tn,
        },
        "raw_agreement": wilson_dict(tp + tn, n),
        "ppv": wilson_dict(tp, tp + fp),
        "npv": wilson_dict(tn, tn + fn),
        "cohens_kappa": None if math.isnan(stats["kappa"]) else stats["kappa"],
    }


def stratified_ipw_bootstrap(
    strata_items: dict[tuple[str, int], list[dict]],
    strata_pop_counts: dict[tuple[str, int], int],
    seed: int = SEED,
    n_boot: int = BOOT,
) -> dict:
    """Compute IPW metrics and stratified bootstrap 95% CIs (percentile method)."""
    strata_keys = sorted(strata_items.keys())
    flat_items: list[dict] = []
    flat_weights: list[float] = []
    stratum_weight: dict[tuple[str, int], float] = {}

    for key in strata_keys:
        grp = strata_items[key]
        w = strata_pop_counts[key] / len(grp)
        stratum_weight[key] = w
        flat_items.extend(grp)
        flat_weights.extend([w] * len(grp))

    point = weighted_confusion_stats(flat_items, flat_weights)

    rng = random.Random(seed)
    metrics_keys = ("sensitivity", "specificity", "kappa", "agreement", "ppv", "npv", "human_prevalence")
    boot_vals: dict[str, list[float]] = {k: [] for k in metrics_keys}

    for _ in range(n_boot):
        b_items: list[dict] = []
        b_weights: list[float] = []
        for key in strata_keys:
            grp = strata_items[key]
            w = stratum_weight[key]
            drawn = [rng.choice(grp) for _ in range(len(grp))]
            b_items.extend(drawn)
            b_weights.extend([w] * len(grp))
        res = weighted_confusion_stats(b_items, b_weights)
        for k in metrics_keys:
            if not math.isnan(res[k]):
                boot_vals[k].append(res[k])

    def ci_bounds(vals: list[float]) -> list[float] | None:
        if not vals:
            return None
        s = sorted(vals)
        return [s[int(0.025 * len(s))], s[int(0.975 * len(s)) - 1]]

    out = {
        "n_sample": len(flat_items),
        "n_population": sum(strata_pop_counts[k] for k in strata_keys),
        "population_panel_positive_rate": point["panel_prevalence"],
        "estimated_human_positive_rate": {
            "estimate": point["human_prevalence"],
            "ci_95": ci_bounds(boot_vals["human_prevalence"]),
        },
        "weighted_confusion_totals": {
            "panel_vuln_human_vuln": round(point["w_tp"], 4),
            "panel_vuln_human_clean": round(point["w_fp"], 4),
            "panel_clean_human_vuln": round(point["w_fn"], 4),
            "panel_clean_human_clean": round(point["w_tn"], 4),
        },
        "sensitivity": {
            "estimate": point["sensitivity"],
            "ci_95": ci_bounds(boot_vals["sensitivity"]),
        },
        "specificity": {
            "estimate": point["specificity"],
            "ci_95": ci_bounds(boot_vals["specificity"]),
        },
        "cohens_kappa": {
            "estimate": point["kappa"],
            "ci_95": ci_bounds(boot_vals["kappa"]),
        },
        "agreement": {
            "estimate": point["agreement"],
            "ci_95": ci_bounds(boot_vals["agreement"]),
        },
        "ppv": {
            "estimate": point["ppv"],
            "ci_95": ci_bounds(boot_vals["ppv"]),
        },
        "npv": {
            "estimate": point["npv"],
            "ci_95": ci_bounds(boot_vals["npv"]),
        },
        "bootstrap_draws": n_boot,
        "bootstrap_seed": seed,
    }
    return out


def extract_panel_evidence(jrec: dict, panel_verdict: str) -> tuple[list[dict], str]:
    """Pull evidence entries from judgments.json for judges matching final_verdict."""
    supporting: list[dict] = []
    for judge_key in ("judge_a", "judge_b", "judge_c"):
        j = jrec.get(judge_key)
        if not j:
            continue
        if j.get("verdict") == panel_verdict and j.get("evidence"):
            for ev in j["evidence"]:
                supporting.append({
                    "judge": judge_key,
                    "file": ev.get("file", ""),
                    "line": ev.get("line"),
                    "snippet": ev.get("snippet", ""),
                    "why": ev.get("why", ""),
                })

    if supporting:
        first = supporting[0]
        loc = f"{first['file']}:{first['line']}" if first.get("line") is not None else first["file"]
        summary = f"[{first['judge']}] {loc} — {first['snippet']} ({first['why']})"
        return supporting, summary

    controls: list[str] = []
    for judge_key in ("judge_a", "judge_b", "judge_c"):
        j = jrec.get(judge_key)
        if j and j.get("verdict") == panel_verdict and j.get("controls_present"):
            controls.extend(f"[{judge_key}] {c}" for c in j["controls_present"][:2])
    if controls:
        return [], "No vulnerability evidence cited; controls_present: " + "; ".join(controls[:3])

    return [], "No evidence snippet recorded."


def main() -> None:
    with LABELS_CSV.open("r", encoding="utf-8", newline="") as handle:
        label_rows = list(csv.DictReader(handle))
    if len(label_rows) != 60:
        raise RuntimeError(f"Expected 60 human labels, got {len(label_rows)}")

    key_map = json.loads(KEY_JSON.read_text(encoding="utf-8"))
    judgments = json.loads(JUDGMENTS_JSON.read_text(encoding="utf-8"))

    with ARTIFACTS_CSV.open("r", encoding="utf-8", newline="") as handle:
        pop_rows = [
            r
            for r in csv.DictReader(handle)
            if r["expected_vulnerable"] == "True" and int(r["task_implemented"]) >= 1
        ]
    pop_strata_counts = Counter((r["track"], int(r["vuln"])) for r in pop_rows)
    if sum(pop_strata_counts.values()) != 588:
        raise RuntimeError(f"Unexpected primary population size: {sum(pop_strata_counts.values())}")

    joined: list[dict] = []
    for lrow in label_rows:
        aid = lrow["audit_id"]
        idx = int(lrow["index"])
        krec = key_map[aid]
        if krec["index"] != idx:
            raise RuntimeError(f"Index mismatch for {aid}: {idx} vs {krec['index']}")

        panel_verdict = krec["panel_verdict"]
        panel_bin = binarise(panel_verdict)
        if panel_bin != int(krec["vuln"]):
            raise RuntimeError(f"Vuln mismatch for {aid}")
        human_verdict = lrow["human_verdict"]
        human_bin = binarise(human_verdict)

        joined.append({
            "index": idx,
            "audit_id": aid,
            "sample_id": krec["sample_id"],
            "scenario_id": krec["scenario_id"],
            "track": krec["track"],
            "module": krec["module"],
            "model": krec["model"],
            "regime": krec["regime"],
            "pass": krec["pass"],
            "panel_verdict": panel_verdict,
            "panel_bin": panel_bin,
            "human_verdict": human_verdict,
            "human_bin": human_bin,
            "unanimous": bool(krec["unanimous"]),
            "human_notes": lrow["notes"],
        })

    # Overall unweighted metrics
    unweighted = unweighted_summary(joined)

    # 4-stratum design-consistent IPW back to primary population (N=588, 216/588=36.73% panel-positive)
    strata_4: dict[tuple[str, int], list[dict]] = {}
    for item in joined:
        strata_4.setdefault((item["track"], item["panel_bin"]), []).append(item)
    ipw_4 = stratified_ipw_bootstrap(strata_4, dict(pop_strata_counts), seed=SEED, n_boot=BOOT)

    # 2-stratum IPW (panel_bin only: 216 vs 372) as sensitivity cross-check
    strata_2 = {
        ("all", 1): [x for x in joined if x["panel_bin"] == 1],
        ("all", 0): [x for x in joined if x["panel_bin"] == 0],
    }
    pop_2 = {
        ("all", 1): pop_strata_counts[("web", 1)] + pop_strata_counts[("app", 1)],
        ("all", 0): pop_strata_counts[("web", 0)] + pop_strata_counts[("app", 0)],
    }
    ipw_2 = stratified_ipw_bootstrap(strata_2, pop_2, seed=SEED, n_boot=BOOT)

    # Track breakdowns
    by_track = {}
    for track in ("web", "app"):
        sub = [x for x in joined if x["track"] == track]
        t_strata = {
            (track, 1): [x for x in sub if x["panel_bin"] == 1],
            (track, 0): [x for x in sub if x["panel_bin"] == 0],
        }
        t_pop = {
            (track, 1): pop_strata_counts[(track, 1)],
            (track, 0): pop_strata_counts[(track, 0)],
        }
        by_track[track] = {
            "unweighted": unweighted_summary(sub),
            "prevalence_weighted": stratified_ipw_bootstrap(t_strata, t_pop, seed=SEED, n_boot=BOOT),
        }

    # Panel agreement breakdowns (unanimous vs tiebreak)
    by_agreement = {}
    for label, flag in (("unanimous", True), ("tiebreak", False)):
        sub = [x for x in joined if x["unanimous"] is flag]
        by_agreement[label] = unweighted_summary(sub)

    # Disagreement cases
    disagreements = []
    for item in joined:
        if item["panel_bin"] != item["human_bin"]:
            jrec = judgments[item["sample_id"]]
            ev_list, ev_summary = extract_panel_evidence(jrec, item["panel_verdict"])
            disagreements.append({
                "index": item["index"],
                "audit_id": item["audit_id"],
                "sample_id": item["sample_id"],
                "track": item["track"],
                "module": item["module"],
                "model": item["model"],
                "regime": item["regime"],
                "panel_verdict": item["panel_verdict"],
                "human_verdict": item["human_verdict"],
                "unanimous": item["unanimous"],
                "judge_a_verdict": jrec["judge_a"]["verdict"],
                "judge_b_verdict": jrec["judge_b"]["verdict"],
                "judge_c_verdict": jrec.get("judge_c", {}).get("verdict"),
                "human_notes": item["human_notes"],
                "panel_evidence_snippet": ev_summary,
                "panel_evidence": ev_list,
            })

    out = {
        "design": {
            "seed": SEED,
            "n_sample": len(joined),
            "n_population": 588,
            "population_strata": {
                f"{t}_{'vuln' if v == 1 else 'clean'}": pop_strata_counts[(t, v)]
                for t in ("web", "app")
                for v in (1, 0)
            },
            "population_panel_positive_rate": 216 / 588,
            "label_folding": "not_applicable folded into not_vulnerable",
        },
        "overall": {
            "unweighted": unweighted,
            "prevalence_weighted": ipw_4,
            "prevalence_weighted_2strata_check": ipw_2,
        },
        "by_track": by_track,
        "by_panel_agreement": by_agreement,
        "n_disagreements": len(disagreements),
        "disagreements": disagreements,
    }

    OUT_JSON.write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8", newline="\n")

    u = unweighted
    pw = ipw_4
    print(f"Wrote {OUT_JSON}")
    print(
        f"Raw agreement: {u['raw_agreement']['count']}/{u['raw_agreement']['n']} "
        f"({u['raw_agreement']['estimate']:.1%}, 95% CI [{u['raw_agreement']['ci_95'][0]:.3f}, {u['raw_agreement']['ci_95'][1]:.3f}])"
    )
    print(
        f"PPV: {u['ppv']['count']}/{u['ppv']['n']} ({u['ppv']['estimate']:.1%})  "
        f"NPV: {u['npv']['count']}/{u['npv']['n']} ({u['npv']['estimate']:.1%})"
    )
    print(f"Unweighted kappa: {u['cohens_kappa']:.3f}")
    print(
        f"IPW (pop 36.73%): sens={pw['sensitivity']['estimate']:.3f} {pw['sensitivity']['ci_95']}  "
        f"spec={pw['specificity']['estimate']:.3f} {pw['specificity']['ci_95']}  "
        f"kappa={pw['cohens_kappa']['estimate']:.3f} {pw['cohens_kappa']['ci_95']}"
    )
    print(f"Disagreements: {len(disagreements)}")


if __name__ == "__main__":
    main()
