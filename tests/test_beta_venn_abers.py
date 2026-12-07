"""Issue #186: beta calibration, inductive Venn-Abers, the serving flag (default off) and the prereg ship rule."""

import json

import numpy as np
import pandas as pd
import pytest
from sklearn.metrics import log_loss

from nba_predictor import config
from nba_predictor.models.calibration import (
    CALIBRATION_FILE,
    fit_calibrator,
    served_win_probabilities,
)
from nba_predictor.models.evaluate.paired_bootstrap import paired_bootstrap
from nba_predictor.models.evaluate.ship_rule import calibrator_ship_decision, holm_adjust
from nba_predictor.models.evaluate.walk_forward_eval import walk_forward_metrics
from nba_predictor.models.probability import win_prob


def _miscalibrated(n=3000, seed=0):
    """True probability q; the 'model' reports an over-confident distortion of it."""
    rng = np.random.default_rng(seed)
    q = rng.uniform(0.2, 0.8, n)
    y = (rng.uniform(size=n) < q).astype(float)
    z = np.log(q / (1 - q))
    return y, 1 / (1 + np.exp(-2.0 * z))


@pytest.mark.parametrize("kind", ["beta", "venn_abers"])
def test_calibrator_fixes_overconfidence_out_of_sample(kind):
    y, p = _miscalibrated(seed=1)
    y2, p2 = _miscalibrated(seed=2)
    out = fit_calibrator(kind, y, p)(p2)
    assert np.all((out > 0) & (out < 1))
    assert log_loss(y2, out) < log_loss(y2, p2) - 0.01


@pytest.mark.parametrize("kind", ["beta", "venn_abers"])
def test_calibrator_is_monotone(kind):
    y, p = _miscalibrated(seed=3)
    grid = np.linspace(0.05, 0.95, 200)
    assert np.all(np.diff(fit_calibrator(kind, y, p)(grid)) >= -1e-12)


def test_beta_raises_when_anticorrelated():
    y, p = _miscalibrated(seed=4)
    with pytest.raises(ValueError):
        fit_calibrator("beta", 1 - y, p)


def test_venn_abers_merge_lies_between_the_two_isotonic_fits():
    # Tiny hand case: cal set {0.2:0, 0.8:1}; for s=0.5, p0 = iso({.2:0,.5:0,.8:1})(.5) = 0,
    # p1 = iso({.2:0,.5:1,.8:1})(.5) = 1, so the merge is 1 / (1 - 0 + 1) = 0.5.
    out = fit_calibrator("venn_abers", np.array([0.0, 1.0]), np.array([0.2, 0.8]))(np.array([0.5, 0.5]))
    assert out == pytest.approx([0.5, 0.5])


@pytest.mark.parametrize("kind", ["beta", "venn_abers"])
def test_walk_forward_fits_only_on_earlier_windows(kind):
    n = 1200
    dates = pd.date_range("2024-01-01", periods=300).strftime("%Y-%m-%d").repeat(4)
    y, p = _miscalibrated(n, seed=6)
    df = pd.DataFrame({"game_date": dates, "game_id": np.arange(n), "home_win": y.astype(int), "p": p})
    raw = walk_forward_metrics(df, lambda tr: (lambda X: X["p"].to_numpy()), windows=4)
    cal = walk_forward_metrics(df, lambda tr: (lambda X: X["p"].to_numpy()), windows=4, calibrator=kind)
    assert cal["calibrated_from_window"] == 2
    assert [r["calibrated"] for r in cal["calibration"]][:2] == [False, False]
    n01 = sum(w["n_test"] for w in raw["windows"][:2])
    assert cal["pooled"]["preds"][:n01] == raw["pooled"]["preds"][:n01]   # untouched before the threshold
    assert cal["pooled"]["log_loss"] < raw["pooled"]["log_loss"]


# --- serving flag ------------------------------------------------------------

def test_flag_defaults_off(monkeypatch):
    monkeypatch.delenv("NBA_WIN_CALIBRATION", raising=False)
    import importlib

    assert importlib.reload(config).WIN_CALIBRATION == "off"


def test_off_is_byte_identical_and_reads_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "WIN_CALIBRATION", "off")
    margins = np.array([-12.3, -0.4, 0.0, 3.7, 15.25])
    # A calibration file that would change everything if it were read.
    (tmp_path / CALIBRATION_FILE).write_text(json.dumps({"p": [0.1, 0.9], "y": [1, 0]}))
    got = served_win_probabilities(margins, 13.5, tmp_path)
    assert got == [win_prob(float(m), 13.5) for m in margins]
    assert served_win_probabilities(margins, 13.5, tmp_path / "missing") == got


def test_on_without_file_fails_loudly(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "WIN_CALIBRATION", "beta")
    with pytest.raises(FileNotFoundError):
        served_win_probabilities([1.0], 13.5, tmp_path)


def test_on_applies_the_calibrator(tmp_path, monkeypatch):
    y, p = _miscalibrated(seed=7)
    (tmp_path / CALIBRATION_FILE).write_text(json.dumps({"p": p.tolist(), "y": y.tolist()}))
    for mode in ("beta", "venn_abers"):
        monkeypatch.setattr(config, "WIN_CALIBRATION", mode)
        got = served_win_probabilities([5.0, -5.0], 13.5, tmp_path)
        raw = [win_prob(5.0, 13.5), win_prob(-5.0, 13.5)]
        assert got != raw and got[0] > got[1]


def test_unknown_mode_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "WIN_CALIBRATION", "platt")
    with pytest.raises(ValueError):
        served_win_probabilities([1.0], 13.5, tmp_path)


# --- the preregistered decision ---------------------------------------------

def test_holm_adjust():
    assert holm_adjust({"a": 0.01, "b": 0.04}) == pytest.approx({"a": 0.02, "b": 0.04})
    assert holm_adjust({"a": 0.03, "b": 0.02}) == pytest.approx({"b": 0.04, "a": 0.04})
    assert holm_adjust({"a": 0.6, "b": 0.7}) == pytest.approx({"a": 1.0, "b": 1.0})


def _ci(lo, hi):
    return {"ci_low": lo, "ci_high": hi}


def test_ship_decision_needs_all_three():
    good = dict(log_loss=_ci(-0.004, -0.001), brier=_ci(-0.001, 0.0005), auc=_ci(0.0, 0.002))
    assert calibrator_ship_decision(**good, holm_p=0.01)["ships"]
    assert not calibrator_ship_decision(**good, holm_p=0.06)["ships"]                      # Holm
    assert not calibrator_ship_decision(**{**good, "log_loss": _ci(-0.004, 0.0001)}, holm_p=0.01)["ships"]
    assert not calibrator_ship_decision(**{**good, "brier": _ci(0.0001, 0.001)}, holm_p=0.01)["ships"]
    assert not calibrator_ship_decision(**{**good, "auc": _ci(-0.0001, 0.002)}, holm_p=0.01)["ships"]


def test_bootstrap_p_value():
    y, p = _miscalibrated(seed=8)
    better = fit_calibrator("beta", y, p)(p)
    assert paired_bootstrap(y, p, better, "log_loss", n_resamples=300, seed=1)["p_value"] < 0.01
    assert paired_bootstrap(y, p, p, "log_loss", n_resamples=300, seed=1)["p_value"] == 1.0
