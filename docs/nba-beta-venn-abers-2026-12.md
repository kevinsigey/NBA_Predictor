# Beta calibration and inductive Venn-Abers on the served win probability (#186)

**Date:** 2026-12-05 · **Branch:** `feat/beta-venn-abers-186` · **Script:** `tools/nba186_beta_venn_abers.py`
**Outputs:** `docs/nba-beta-venn-abers-2026-12.json` (results), `docs/nba-beta-venn-abers-2026-12-predictions.csv` (raw and corrected per game, side by side)

**Result: both candidates FAIL. Each makes the served probability measurably worse on log loss, Brier and pooled AUC. The flag `NBA_WIN_CALIBRATION` stays `off`. Per the prereg, this null result closes rank 6 for NBA.**

## The preregistration (issue #186, quoted)

> - **Candidates:** beta calibration (Kull et al. 2017) and inductive Venn-Abers, each fitted per walk-forward window on earlier windows' out-of-fold predictions only.
> - **Baseline:** the served win probability.
> - **Primary metric:** paired per-game log loss.
> - **Secondary:** Brier, plus AUC per the existing AUC bar (the 95% CI must exclude a decline).
> - **Data:** every season the existing walk-forward evaluation uses.
> - **Family:** 2 candidates, Holm-adjusted.
> - **Expectation, stated now:** a plausible 0.001–0.003 gain is detectable here (the variant-vs-baseline sd is about 0.01 per game, so ~200–800 games are needed). A null result closes rank 6 for NBA.
>
> **Ship rule (binding)**
> - Walk-forward only.
> - The paired game-clustered bootstrap 95% CI (fixed seed, 2,000 resamples) must exclude zero in the candidate's favour on the primary metric.
> - No secondary metric may be worse (CI entirely on the bad side = worse).
> - Raw output is stored beside the corrected output.
> - Otherwise the change ships as docs plus code behind a flag that stays OFF.

## How the prereg was put into practice (fixed and committed before the run)

The code, seed and decision function were committed in `dcbc239` before the script was first run. Nothing was changed after the results came in.

- **Baseline = the served probability.** The site serves `Phi(ridge margin / sigma)`, not the logistic classifier, so the baseline is that. (The October Platt study calibrated the logistic, which nothing serves.)
- **Harness and data:** the existing walk-forward of the served probability, `tools/nba0_measure.py`. It uses seasons 2019-20 to 2024-25 from the frozen history, 7,289 games after feature building, 4 expanding date windows and **4,564 out-of-fold games**, with the leak-free first-window sigma (13.6213). The raw arm reproduces nba0's published figures exactly (log loss 0.6224, AUC 0.7027).
- **Per-window fitting** reuses `walk_forward_metrics(calibrator=...)`, the same hook the Platt study used. Window k's calibrator sees only the raw served out-of-fold predictions from windows before k. The harness default `MIN_WINDOWS_FOR_CALIBRATION = 2` is kept, so windows 0 and 1 stay raw and windows 2 and 3 (2,334 games) are calibrated, fitted on 2,230 and 3,404 earlier games.
- **Bootstrap:** paired, 2,000 resamples, seed 20261205, 95% percentile interval on `candidate - raw`. Every game is one row, so resampling rows is the same as resampling games (game-clustered).
- **Holm:** the two-sided bootstrap p on the log-loss difference, adjusted over the 2 candidates.
- **Decision** (`calibrator_ship_decision`): a candidate ships only if all three hold:
  - the log-loss CI lies wholly below 0 and its Holm p is under 0.05;
  - the Brier CI does not lie wholly above 0;
  - the AUC CI lower bound is at least 0 (the existing bar from `nba-calibration-decision-2026-10.md`).

## Results (4,564 games; diff = candidate − raw)

| candidate | metric | raw | candidate | diff | 95% CI | p (raw) | Holm p |
|---|---|---|---|---|---|---|---|
| beta | **log loss** | 0.6224 | 0.6233 | **+0.00087** | [+0.00017, +0.00157] | 0.015 | 0.015 |
| beta | Brier | 0.2166 | 0.2169 | +0.00037 | [+0.00005, +0.00068] | 0.017 | |
| beta | AUC | 0.7027 | 0.7015 | −0.00117 | [−0.00208, −0.00018] | 0.019 | |
| Venn-Abers | **log loss** | 0.6224 | 0.6248 | **+0.00243** | [+0.00110, +0.00376] | 0.002 | 0.004 |
| Venn-Abers | Brier | 0.2166 | 0.2176 | +0.00106 | [+0.00049, +0.00162] | 0.002 | |
| Venn-Abers | AUC | 0.7027 | 0.6976 | −0.00507 | [−0.00689, −0.00324] | 0.001 | |

The Holm p-values above are significant, but in the wrong direction: both candidates are significantly **worse**.

## Verdicts

| candidate | primary (log loss better, Holm) | Brier not worse | AUC bar (CI ≥ 0) | verdict |
|---|---|---|---|---|
| beta | no: significantly worse | no: worse | no: CI wholly below 0 | **FAIL** |
| Venn-Abers | no: significantly worse | no: worse | no: CI wholly below 0 | **FAIL** |

The flag stays OFF and nothing is recommended for flipping.

## Descriptive context (not part of the rule)

- **The 2,334 calibrated games alone:** log loss 0.6031 raw. Beta adds +0.0017 [+0.0003, +0.0030] and Venn-Abers adds +0.0048 [+0.0020, +0.0076]. The damage comes entirely from the windows the calibrators touched, as it should.
- **The raw served probability is already well calibrated.** Its max 5-bucket gap is 0.022, against the 0.0591 bar. Beta leaves the gap about the same (0.021) and Venn-Abers narrows it (0.016). Neither has much to correct, and maps fitted on earlier seasons carry their own noise and drift into later seasons. The logistic in October started at a 0.059 gap. This model does not.
- **Pooled-AUC subtlety.** Within each window, beta's AUC change is exactly 0.0000 because it is a strictly monotone map. Its whole pooled AUC decline (−0.0012) is the cross-window re-ordering that `nba-calibration-decision-2026-10.md` documents: two windows get two different maps, and pooling re-ranks games across them. This time the artefact came out negative. Venn-Abers also loses within-window AUC (−0.0028 and −0.0027 in windows 2 and 3) because it is isotonic-based and creates ties. That is the same tie artefact isotonic showed in October.

## Caveats

- Only windows 2 and 3 are calibrated (the harness's 2-window minimum), so the pooled differences are diluted by 2,230 unchanged games. The calibrated-only figures above remove that dilution, and they point the same way, more strongly.
- The sigma is nba0's leak-free first-window sigma (13.62). Production publishes the pooled walk-forward sigma (13.51 in the current manifest). The two differ by under 1%, and both arms share whichever sigma is used.
- Seasons are 2019-20 to 2024-25 (the frozen history). The 2025-26 window is not in the existing walk-forward evaluation, so it is not here either.
- The AUC bar (CI lower bound ≥ 0) is very hard for any per-window calibrator to pass: within a window it cannot raise AUC, and pooled it moves only by the cross-window artefact. That bar did not decide this result, since log loss and Brier fail by themselves. It is worth knowing before the next calibrator is preregistered.

## Code shipped (flag OFF)

- `models/calibration.py`: adds the `"beta"` and `"venn_abers"` fitters to `fit_calibrator`, plus `served_win_probabilities()`.
- `config.WIN_CALIBRATION`: read from `NBA_WIN_CALIBRATION`. It defaults to `off`, which is byte-identical to the previous `win_prob(margin, sigma)` and reads no file. A test pins this.
- `pipeline/retrain.py`: writes `models/win_calibration.json` only when the flag is on.
- `pipeline/ingest.py`: both scoring paths go through `served_win_probabilities()`.
- `paired_bootstrap` also returns a two-sided `p_value`, and `ship_rule.py` gains `holm_adjust` and `calibrator_ship_decision`.
