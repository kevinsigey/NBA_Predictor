#!/usr/bin/env python
"""Issue #186 (preregistered): beta calibration and inductive Venn-Abers on the SERVED win probability.

Harness: the existing walk-forward of the served probability (tools/nba0_measure.py): seasons 2019-20 .. 2024-25
from the frozen history, 4 expanding date windows, ridge margin -> Phi(margin / sigma) with the leak-free
first-window sigma. Each calibrator is fitted per window by `walk_forward_metrics(calibrator=...)` on the earlier
windows' out-of-fold RAW served probabilities only (harness default: 2 earlier windows before any fit).

Writes, beside each other, the raw and corrected per-game predictions (CSV) and the results JSON.

Run:
    uv run --python 3.13 python tools/nba186_beta_venn_abers.py
"""

from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

import numpy as np
from scipy.stats import norm

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools"))

from nba0_measure import WINDOWS, load_history  # noqa: E402  the existing harness's data selection

from nba_predictor.features.build import build_training_frame  # noqa: E402
from nba_predictor.models.artifact_gate import calibration_gap  # noqa: E402
from nba_predictor.models.candidate_race import default_candidates  # noqa: E402
from nba_predictor.models.evaluate.paired_bootstrap import paired_bootstrap  # noqa: E402
from nba_predictor.models.evaluate.ship_rule import calibrator_ship_decision, holm_adjust  # noqa: E402
from nba_predictor.models.evaluate.walk_forward_eval import expanding_windows, walk_forward_metrics  # noqa: E402
from nba_predictor.models.game_outcome import train_margin_model  # noqa: E402
from nba_predictor.models.probability import MAE_TO_SIGMA  # noqa: E402

#: Preregistered in issue #186: 2,000 resamples, fixed seed, 95% interval, Holm over the 2 candidates.
N_RESAMPLES = 2000
SEED = 20261205
CANDIDATES = ("beta", "venn_abers")
OUT_JSON = ROOT / "docs" / "nba-beta-venn-abers-2026-12.json"
OUT_CSV = ROOT / "docs" / "nba-beta-venn-abers-2026-12-predictions.csv"


def first_window_sigma(df, feature_cols) -> float:
    """nba0_measure's sigma: in-sample ridge MAE on window 0's training games only, times MAE_TO_SIGMA."""
    first = df.iloc[expanding_windows(df["game_date"], WINDOWS)[0][0]]
    model = train_margin_model(first[feature_cols], first["home_margin"], candidate="ridge")
    return float(np.mean(np.abs(first["home_margin"].values - model.predict(first[feature_cols].values))) * MAE_TO_SIGMA)


def main() -> int:
    games, players = load_history()
    df, feature_cols = build_training_frame(games, players=players)
    df = df.assign(home_margin=df["home_pts"] - df["away_pts"])
    sigma = first_window_sigma(df, feature_cols)
    ridge = default_candidates(feature_cols)["ridge"]["margin"]
    print(f"{len(df)} games, sigma={sigma:.4f}")

    def served(tr):
        predict_margin = ridge(tr)
        return lambda X: norm.cdf(np.asarray(predict_margin(X), dtype=float) / sigma)

    arms = {name: walk_forward_metrics(df, served, windows=WINDOWS, calibrator=calib)
            for name, calib in (("raw", None), *((c, c) for c in CANDIDATES))}
    base = arms["raw"]["pooled"]
    for name in CANDIDATES:
        if arms[name]["pooled"]["game_ids"] != base["game_ids"]:
            raise AssertionError(f"{name}: games not aligned with the raw arm")
    y = np.asarray(base["y"])
    raw = np.asarray(base["preds"])
    window_of = np.repeat([w["window"] for w in arms["raw"]["windows"]], [w["n_test"] for w in arms["raw"]["windows"]])
    print(f"pooled n={len(y)}, windows={[w['n_test'] for w in arms['raw']['windows']]}")

    results = {}
    for name in CANDIDATES:
        cand = np.asarray(arms[name]["pooled"]["preds"])
        boot = {m: paired_bootstrap(y, raw, cand, m, n_resamples=N_RESAMPLES, seed=SEED)
                for m in ("log_loss", "brier", "auc")}
        calibrated = window_of >= (arms[name]["calibrated_from_window"] or 10**9)
        results[name] = {
            "bootstrap": boot,
            "calibration_record": arms[name]["calibration"],
            "calibrated_from_window": arms[name]["calibrated_from_window"],
            "n_calibrated_games": int(calibrated.sum()),
            # Descriptive only (not part of the rule): what the calibrator did on the games it touched,
            # and the within-window AUC change, which a monotone map leaves at zero (pooled-AUC subtlety).
            "calibrated_games_only": paired_bootstrap(y[calibrated], raw[calibrated], cand[calibrated], "log_loss",
                                                      n_resamples=N_RESAMPLES, seed=SEED) if calibrated.any() else None,
            "within_window_auc_diff": {int(w): float(_auc(y[window_of == w], cand[window_of == w])
                                                     - _auc(y[window_of == w], raw[window_of == w]))
                                       for w in np.unique(window_of)},
            "max_calibration_gap": {"raw": float(calibration_gap(y, raw, 5)), "candidate": float(calibration_gap(y, cand, 5))},
        }

    holm = holm_adjust({n: results[n]["bootstrap"]["log_loss"]["p_value"] for n in CANDIDATES})
    for name in CANDIDATES:
        b = results[name]["bootstrap"]
        results[name]["holm_p"] = holm[name]
        results[name]["decision"] = calibrator_ship_decision(b["log_loss"], b["brier"], b["auc"], holm[name])

    with OUT_CSV.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["game_id", "window", "home_win", "raw_served", *CANDIDATES])
        cands = [arms[n]["pooled"]["preds"] for n in CANDIDATES]
        for i, gid in enumerate(base["game_ids"]):
            w.writerow([gid, int(window_of[i]), int(y[i]), f"{raw[i]:.10f}", *(f"{c[i]:.10f}" for c in cands)])

    OUT_JSON.write_text(json.dumps({
        "issue": "kevinsigey/NBA_Predictor#186",
        "harness": "tools/nba0_measure.py walk-forward of the served probability; calibrator fitted per window on "
                   "earlier windows' out-of-fold raw served probabilities (walk_forward_metrics, min 2 windows)",
        "n_games": int(len(y)),
        "n_per_window": [w["n_test"] for w in arms["raw"]["windows"]],
        "sigma": sigma,
        "n_resamples": N_RESAMPLES,
        "seed": SEED,
        "bootstrap_unit": "game (one row per game, so resampling rows is game-clustered)",
        "raw": {k: base[k] for k in ("log_loss", "brier", "auc", "n")},
        "candidates": results,
    }, indent=2, default=float))

    print(f"\n{'arm':<11}{'metric':<9}{'raw':>9}{'cand':>9}{'diff':>10}{'95% CI':>22}{'p':>8}")
    for name in CANDIDATES:
        for m, o in results[name]["bootstrap"].items():
            print(f"{name:<11}{m:<9}{o['baseline']:>9.4f}{o['candidate']:>9.4f}{o['difference']:>+10.5f}"
                  f"  [{o['ci_low']:+.5f}, {o['ci_high']:+.5f}]{o['p_value']:>8.4f}")
        print(f"{name:<11}holm_p={results[name]['holm_p']:.4f} decision={results[name]['decision']}")
    print(f"\nwrote {OUT_JSON.relative_to(ROOT)} and {OUT_CSV.relative_to(ROOT)}")
    return 0


def _auc(y, p) -> float:
    from sklearn.metrics import roc_auc_score
    return float(roc_auc_score(y, p))


if __name__ == "__main__":
    raise SystemExit(main())
