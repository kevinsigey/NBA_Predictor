"""Probability calibrators, and the rule for when they may be fitted.

The calibration gap on this model is a bias, not noise: in the middle of the
probability range it over-predicts home wins by about 7 points. That is what a
calibrator is for. What a calibrator is also for, if fitted carelessly, is
making a number look better than it is.

**The rule.** A calibrator is fitted inside the walk-forward. For window k it
sees out-of-fold predictions from windows *strictly before* k and nothing else;
it then maps window k's test predictions. No test game's own prediction is ever
part of the data that calibrates it.

**The first windows.** Window 0 has no earlier out-of-fold predictions to fit
on, and window 1 has only one window's worth. Both are left as
`IDENTITY_CALIBRATION` and the fact is recorded in the returned summary
(`calibrated_from_window`), so a pooled figure that mixes calibrated and
uncalibrated windows says which is which instead of quietly averaging them.
"""

from __future__ import annotations

import numpy as np
from sklearn.isotonic import IsotonicRegression
from sklearn.linear_model import LogisticRegression

#: How many earlier windows a calibrator needs before it is trusted. Below this
#: the fit is on too few games to be worth more than the bias it removes: at 250
#: games a two-parameter Platt fit carries roughly +/-0.03 of its own noise, and
#: isotonic is worse still because its effective degrees of freedom grow as the
#: steps get finer.
MIN_WINDOWS_FOR_CALIBRATION = 2


def IDENTITY_CALIBRATION(y: np.ndarray, p: np.ndarray) -> np.ndarray:  # noqa: N802
    """The calibrator that does nothing. Returned as a callable so every other
    calibrator and this one are interchangeable at the call site."""
    return np.asarray(p, dtype=float)


def _logit(p: np.ndarray) -> np.ndarray:
    p = np.clip(np.asarray(p, dtype=float), 1e-12, 1 - 1e-12)
    return np.log(p / (1 - p))


def _sigmoid(z: np.ndarray) -> np.ndarray:
    return 1.0 / (1.0 + np.exp(-np.clip(z, -60, 60)))


def _fit_platt(y: np.ndarray, p: np.ndarray):
    """Logistic regression on the logit of the prediction.

    Platt's method, and deliberately the two-parameter version. An intercept-only
    fit would only remove a constant offset; the slope is what also corrects a
    model that is too flat or too steep across the range.
    """
    lr = LogisticRegression(C=1e6, solver="lbfgs")
    lr.fit(_logit(p).reshape(-1, 1), y)
    slope = float(lr.coef_[0][0])
    intercept = float(lr.intercept_[0])

    # A negative slope INVERTS the ranking: the calibrator would rank the games
    # backwards. That is not a calibration, it is a second opinion about which
    # end of the scale means "likely", and it would silently change AUC -- the
    # one metric a monotone recalibration is supposed to leave alone. It happens
    # when the fitting window's predictions are anti-correlated with its
    # outcomes, which is a real possibility on an early window with few games.
    #
    # Raising (rather than falling back to the identity) means the walk-forward
    # catches it, scores that window uncalibrated, and records why. Silently
    # substituting the identity would hide a sign error behind a passing run.
    if slope <= 0:
        raise ValueError(
            f"Platt fit produced a non-positive slope ({slope:.4f}); the model is "
            "anti-correlated with outcomes on this fitting window, so a "
            "calibration would invert the ranking rather than correct it"
        )

    def apply(scores: np.ndarray) -> np.ndarray:
        return np.clip(_sigmoid(slope * _logit(scores) + intercept), 1e-12, 1 - 1e-12)

    return apply


def _fit_isotonic(y: np.ndarray, p: np.ndarray):
    """A step function from prediction to observed rate.

    More flexible than Platt and correspondingly more able to fit noise: with
    `out_of_bounds="clip"` it is flat outside the fitted range, so it cannot
    extrapolate a wild probability from a narrow one.
    """
    iso = IsotonicRegression(y_min=0.0, y_max=1.0, out_of_bounds="clip")
    iso.fit(np.asarray(p, dtype=float), y)

    def apply(scores: np.ndarray) -> np.ndarray:
        return np.clip(iso.predict(np.asarray(scores, dtype=float)), 1e-12, 1 - 1e-12)

    return apply


def _fit_beta(y: np.ndarray, p: np.ndarray):
    """Beta calibration (Kull, Silva Filho & Flach 2017), the three-parameter form.

    Logistic regression on [ln p, -ln(1 - p)]: q = sigmoid(a ln p - b ln(1 - p) + c).
    Platt is the special case a = b. Both slopes are kept non-negative, as in the
    reference implementation: when one comes out negative it is dropped and the fit
    is redone on the other, so the map stays monotone. If what remains is still
    non-positive the window cannot be calibrated and this raises, like Platt does.
    """
    p = np.clip(np.asarray(p, dtype=float), 1e-12, 1 - 1e-12)
    feats = np.column_stack([np.log(p), -np.log1p(-p)])

    def _lr(cols):
        lr = LogisticRegression(C=1e6, solver="lbfgs").fit(feats[:, cols], y)
        return lr.coef_[0].tolist(), float(lr.intercept_[0])

    (a, b), c = _lr([0, 1])
    if a < 0:
        (b,), c = _lr([1])
        a = 0.0
    elif b < 0:
        (a,), c = _lr([0])
        b = 0.0
    if a < 0 or b < 0 or (a == 0 and b == 0):
        raise ValueError(
            f"beta fit produced non-monotone slopes (a={a:.4f}, b={b:.4f}); the model is "
            "anti-correlated with outcomes on this fitting window"
        )

    def apply(scores: np.ndarray) -> np.ndarray:
        s = np.clip(np.asarray(scores, dtype=float), 1e-12, 1 - 1e-12)
        return np.clip(_sigmoid(a * np.log(s) - b * np.log1p(-s) + c), 1e-12, 1 - 1e-12)

    return apply


def _fit_venn_abers(y: np.ndarray, p: np.ndarray):
    """Inductive Venn-Abers (Vovk & Petej 2014), merged to one probability.

    For a test score s, isotonic regression is refitted on the calibration set plus
    (s, 0) and plus (s, 1); its values at s are p0 <= p1. They are merged with
    p1 / (1 - p0 + p1), the log-loss-minimising single probability (Vovk et al.
    2015). The calibration set is the earlier windows' out-of-fold predictions,
    exactly as for the other calibrators.
    """
    cal_p = np.asarray(p, dtype=float)
    cal_y = np.asarray(y, dtype=float)

    def _iso_at(s: float, label: float) -> float:
        iso = IsotonicRegression(y_min=0.0, y_max=1.0, out_of_bounds="clip")
        iso.fit(np.append(cal_p, s), np.append(cal_y, label))
        return float(iso.predict([s])[0])

    def apply(scores: np.ndarray) -> np.ndarray:
        scores = np.asarray(scores, dtype=float)
        uniq, inv = np.unique(scores, return_inverse=True)
        merged = np.empty(len(uniq))
        for k, s in enumerate(uniq):
            p0, p1 = _iso_at(s, 0.0), _iso_at(s, 1.0)
            merged[k] = p1 / (1.0 - p0 + p1)
        return np.clip(merged[inv].reshape(scores.shape), 1e-12, 1 - 1e-12)

    return apply


_FITTERS = {
    "platt": _fit_platt,
    "isotonic": _fit_isotonic,
    "beta": _fit_beta,
    "venn_abers": _fit_venn_abers,
    "identity": None,
}


def platt_calibrator():
    """Factory for the Platt calibrator, matching `isotonic_calibrator`'s shape."""
    return lambda y, p: fit_calibrator("platt", y, p)


def isotonic_calibrator():
    """Factory for the isotonic calibrator."""
    return lambda y, p: fit_calibrator("isotonic", y, p)


def fit_calibrator(kind: str, y: np.ndarray, p: np.ndarray):
    """Return a callable mapping scores to calibrated probabilities.

    `kind` is "platt", "isotonic", "beta", "venn_abers" or "identity". A degenerate fit set -- one
    class of outcome -- raises rather than quietly returning the identity: a
    window that cannot be calibrated should be visible, and a silently
    uncalibrated window is the exact thing that makes a pooled number
    uninterpretable.
    """
    if kind not in _FITTERS:
        raise ValueError(f"unknown calibrator {kind!r}; expected one of {sorted(_FITTERS)}")

    y = np.asarray(y, dtype=float)
    p = np.asarray(p, dtype=float)
    if y.shape != p.shape:
        raise ValueError(f"y and p must align: {y.shape} vs {p.shape}")
    if len(np.unique(y)) < 2:
        raise ValueError(
            "cannot calibrate on one class of outcome; a window with no home wins "
            "(or none away) has nothing to fit a monotone map to"
        )

    fitter = _FITTERS[kind]
    return IDENTITY_CALIBRATION if fitter is None else fitter(y, p)


# --- serving gate (issue #186) ----------------------------------------------
#: Values `NBA_WIN_CALIBRATION` may take. "off" is the default and serves the raw
#: Phi(margin / sigma) through exactly the code path that existed before.
SERVING_MODES = ("off", "beta", "venn_abers")
#: Written by the retrain only when the flag is on: the walk-forward out-of-fold
#: served probabilities and outcomes the serving calibrator is fitted on.
CALIBRATION_FILE = "win_calibration.json"


def serving_mode(mode: str | None = None) -> str:
    """The configured serving mode, validated. Read at call time so a test or a
    deploy can change it without re-importing."""
    if mode is None:
        from nba_predictor import config

        mode = config.WIN_CALIBRATION
    if mode not in SERVING_MODES:
        raise ValueError(f"NBA_WIN_CALIBRATION={mode!r}; expected one of {SERVING_MODES}")
    return mode


def served_win_probabilities(margins, sigma: float, models_dir, mode: str | None = None) -> list[float]:
    """The home-win probabilities to store for these predicted margins.

    Off (the default): `[win_prob(m, sigma) for m in margins]`, byte for byte what
    was served before the flag existed, and no file is read. On: the same raw
    values mapped by a calibrator fitted on the retrain's out-of-fold served
    probabilities; a missing calibration file raises rather than silently serving raw.
    """
    import json
    from pathlib import Path

    from nba_predictor.models.probability import win_prob

    raw = [win_prob(float(m), sigma) for m in margins]
    mode = serving_mode(mode)
    if mode == "off" or not raw:
        return raw
    path = Path(models_dir) / CALIBRATION_FILE
    if not path.exists():
        raise FileNotFoundError(f"NBA_WIN_CALIBRATION={mode} but {path} is missing; retrain with the flag on")
    data = json.loads(path.read_text())
    fitted = fit_calibrator(mode, np.asarray(data["y"]), np.asarray(data["p"]))
    return [float(v) for v in fitted(np.asarray(raw))]
