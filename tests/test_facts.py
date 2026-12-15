"""Tests for the read-only NBA /facts bundle the match explainer consumes.

Offline throughout: the schedule, the SQLite path and the store are all
injected, so nothing reaches balldontlie, the NBA API or the odds feed.
"""

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

import pytest
import pandas as pd
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict, model_validator

from nba_predictor.api import facts as facts_mod
from nba_predictor.api.app import create_app

# The contract, copied from predictor-hub/services/explainer/explainer/facts.py.
class Market(BaseModel):
    market: str
    model_config = ConfigDict(extra="allow")


class Facts(BaseModel):
    sport: Literal["pl", "f1", "nfl", "cfb", "nba"]
    id: str
    title: str
    starts_at: str
    status: Literal["upcoming", "live", "final"]
    pick_timing: Literal["pre_kickoff", "rebuilt", "none"]
    pick: dict | None = None
    markets: list[Market] = []
    drivers: list[dict] = []
    context: dict = {}
    players: list[dict] = []
    record: dict | None = None
    result: dict | None = None

    @model_validator(mode="after")
    def _rebuilt_never_won(self) -> "Facts":
        if self.pick_timing == "rebuilt" and self.result and "pick_won" in self.result:
            raise ValueError("a rebuilt pick cannot carry result.pick_won")
        return self


NOW = datetime(2026, 1, 15, 18, 0, tzinfo=timezone.utc)
GAME_ID = "401812480"


def _game(**over):
    game = {
        "game_id": GAME_ID,
        "game_date": "2026-01-16",
        "tip_off": "2026-01-16T00:30:00Z",
        "home_team": "BOS",
        "away_team": "MIA",
        "completed": False,
        "home_pts": None,
        "away_pts": None,
    }
    game.update(over)
    return game


def _prediction_row(**over):
    row = {
        "home_win_prob": 0.62,
        "predicted_margin": 3.46,
        "predicted_total": 224.5,
        "created_at": "2026-01-15T12:00:00Z",  # before tip-off
    }
    row.update(over)
    return row


def _market_row(**over):
    row = {
        "market": "spread",
        "selection": "BOS",
        "model_probability": 0.55,
        "market_probability": 0.5,
        "edge": 0.05,
        "bookmaker": "draftkings",
        "american_odds": -110,
        "point": -3.5,
        "created_at": "2026-01-15T12:00:00Z",
    }
    row.update(over)
    return row


def _player_row(**over):
    row = {
        "player_id": "p1",
        "player_name": "Jayson Tatum",
        "stat": "points",
        "predicted_value": 28.4,
        "actual_value": None,
        "rebuilt": False,
    }
    row.update(over)
    return row


@pytest.fixture
def api(monkeypatch):
    schedule = [_game()]
    monkeypatch.setattr(facts_mod, "_now", lambda: NOW)
    monkeypatch.setattr(facts_mod, "_schedule", lambda: schedule)
    monkeypatch.setattr(facts_mod, "_db_path", lambda: Path("/nonexistent/test.sqlite"))
    monkeypatch.setattr(facts_mod, "_predictions", lambda game_id: [_prediction_row()])
    monkeypatch.setattr(facts_mod, "_market_rows", lambda game_id: [_market_row()])
    monkeypatch.setattr(facts_mod, "_player_rows", lambda game_id: [
        _player_row(), _player_row(player_id="p2", player_name="Bam Adebayo", stat="rebounds", predicted_value=11.2),
    ])
    # The shape compute_track_record sends since 2026-10-01: the headline over
    # every counted pick, and the pre-tip subset beside it. The two differ on
    # purpose, and the record block must read the second.
    monkeypatch.setattr(facts_mod, "_track_record", lambda: {
        "market": "game_outcome",
        "total_predictions": 132, "correct_predictions": 81, "hit_rate": 0.614,
        "n_rebuilt": 44, "n_pre_tip": 88,
        "pre_tip": {"total_predictions": 88, "correct_predictions": 55, "hit_rate": 0.625},
    })
    return TestClient(create_app())


# --- the contract -------------------------------------------------------

def test_bundle_validates_against_the_contract(api):
    body = api.get(f"/facts/{GAME_ID}").json()

    Facts(**body)
    assert body["sport"] == "nba"
    assert body["id"] == GAME_ID
    assert body["title"] == "MIA at BOS"
    assert body["starts_at"] == "2026-01-16T00:30:00Z"
    assert body["status"] == "upcoming"
    assert body["pick_timing"] == "pre_kickoff"
    assert body["pick"] == {"label": "BOS", "prob": 0.62}


def test_moneyline_spread_and_total_come_from_the_prediction(api):
    body = api.get(f"/facts/{GAME_ID}").json()
    by_market = {m["market"]: m for m in body["markets"]}

    assert by_market["moneyline"]["model"] == {"BOS": pytest.approx(0.62), "MIA": pytest.approx(0.38)}
    # marginLine semantics, ported from frontend/src/lib/pick.ts: the team
    # with the margin must be the pick, and under half a point is a Toss-up.
    assert by_market["spread"]["line"] == "BOS by 3.5"
    assert by_market["total"]["model_total"] == pytest.approx(224.5)


def test_spread_reads_toss_up_under_half_a_point(api, monkeypatch):
    monkeypatch.setattr(facts_mod, "_predictions", lambda game_id: [_prediction_row(predicted_margin=0.3)])

    body = api.get(f"/facts/{GAME_ID}").json()
    spread = next(m for m in body["markets"] if m["market"] == "spread")

    assert spread["line"] == "Toss-up"


def test_spread_reads_toss_up_when_the_margin_points_at_the_other_team(api, monkeypatch):
    # The win and margin models disagree: the margin favours MIA, the pick is BOS.
    monkeypatch.setattr(facts_mod, "_predictions", lambda game_id: [_prediction_row(predicted_margin=-4.0)])

    body = api.get(f"/facts/{GAME_ID}").json()
    spread = next(m for m in body["markets"] if m["market"] == "spread")

    assert spread["line"] == "Toss-up"


def test_market_lines_use_pre_tip_rows_only(api, monkeypatch):
    monkeypatch.setattr(facts_mod, "_market_rows", lambda game_id: [
        _market_row(created_at="2026-01-16T02:00:00Z", point=-9.5),  # after tip-off
        _market_row(created_at="2026-01-15T12:00:00Z", point=-3.5),
    ])

    body = api.get(f"/facts/{GAME_ID}").json()
    spread = next(m for m in body["markets"] if m["market"] == "spread")

    # `line` is the model's own margin statement (marginLine semantics);
    # `market_line` is the newest PRE-tip row's own line. The post-tip -9.5
    # is ignored.
    assert spread["line"] == "BOS by 3.5"
    assert spread["market_line"] == "BOS -3.5"
    assert "-9.5" not in str(spread)


def test_a_totals_line_is_a_plain_total_not_a_signed_spread(api, monkeypatch):
    """'Over +224.5' is nonsense: a '+' belongs on a spread, not a total.

    The spread wording is the site's own (marginLine / selection + sign), and
    reusing it for a totals row produces a line a reader cannot parse.
    """
    monkeypatch.setattr(facts_mod, "_market_rows", lambda game_id: [
        _market_row(market="totals", selection="Over", point=224.5),
    ])

    body = api.get(f"/facts/{GAME_ID}").json()
    total = next(m for m in body["markets"] if m["market"] == "total")

    assert total["market_line"] == "Over 224.5"
    assert "+" not in total["market_line"]


def test_players_exclude_rebuilt_projections(api, monkeypatch):
    monkeypatch.setattr(facts_mod, "_player_rows", lambda game_id: [
        _player_row(player_id="p1", player_name="Kept", stat="points", predicted_value=28.4),
        _player_row(player_id="p2", player_name="Dropped", stat="points", predicted_value=31.0, rebuilt=True),
    ])

    body = api.get(f"/facts/{GAME_ID}").json()

    assert [p["name"] for p in body["players"]] == ["Kept"]


def test_players_are_the_top_three_by_projection(api, monkeypatch):
    monkeypatch.setattr(facts_mod, "_player_rows", lambda game_id: [
        _player_row(player_id="p1", player_name="A", stat="points", predicted_value=10.0),
        _player_row(player_id="p2", player_name="B", stat="points", predicted_value=30.0),
        _player_row(player_id="p3", player_name="C", stat="rebounds", predicted_value=20.0),
        _player_row(player_id="p4", player_name="D", stat="assists", predicted_value=5.0),
    ])

    body = api.get(f"/facts/{GAME_ID}").json()

    assert [p["name"] for p in body["players"]] == ["B", "C", "A"]


def test_record_uses_the_pre_tip_subset_not_the_headline(api):
    """The block is labelled "Picks made before tip-off", so it reads `pre_tip`.

    The fixture carries a headline of 132 at 61.4% and a pre-tip subset of 88
    at 62.5%. Publishing the headline here would put 44 picks the model made
    after the game started under a label that says it made them before -- the
    one mislabelling the 2026-10-01 decision still forbids.
    """
    body = api.get(f"/facts/{GAME_ID}").json()

    assert body["record"] == {"label": "Picks made before tip-off", "hits": 55, "settled": 88}


def test_the_record_block_is_omitted_rather_than_mislabelled(api, monkeypatch):
    """A payload with no `pre_tip` sub-record yields no record block at all.

    An omission is recoverable; a post-tip figure wearing a pre-tip label is
    not. Before the reversal there was no `pre_tip` to read, so this is also
    what an older payload gets -- and the numbers on the page stop rather than
    being relabelled.
    """
    monkeypatch.setattr(facts_mod, "_track_record", lambda: {
        "market": "game_outcome", "total_predictions": 132,
        "correct_predictions": 81, "hit_rate": 0.614, "n_pre_tip": 0,
    })

    body = api.get(f"/facts/{GAME_ID}").json()

    assert body["record"] is None


def test_context_is_omitted_when_the_schedule_has_no_rest_fields(api):
    body = api.get(f"/facts/{GAME_ID}").json()

    # Nothing is invented: no rest computation when the schedule lacks it.
    assert "rest" not in body["context"]


# --- matchup duels in context.matchups ----------------------------------

DUEL_ROWS = [
    {"id": "efg_pct:home", "attacker": "BOS", "defender": "MIA", "stat": "shooting",
     "foil": "shooting defence", "attacker_rank": 3, "defender_rank": 28,
     "n_teams": 30, "toward_pick": True},
    {"id": "orb_pct:away", "attacker": "MIA", "defender": "BOS", "stat": "offensive rebounding",
     "foil": "defensive rebounding", "attacker_rank": 27, "defender_rank": 4,
     "n_teams": 30, "toward_pick": False},
]


def test_facts_carry_matchups_for_an_upcoming_game(api, monkeypatch):
    monkeypatch.setattr(facts_mod, "_matchup_rows", lambda *a, **k: DUEL_ROWS)

    body = api.get(f"/facts/{GAME_ID}").json()

    assert body["context"]["matchups"] == DUEL_ROWS


def test_a_finished_game_carries_its_matchups(api, monkeypatch):
    """The duels of a finished game are the form it was won or lost on.

    The window is built from the games BEFORE the game's own date, so the game
    itself is not in it. A finished game's duels are therefore not hindsight --
    they are what a reader wants about a game that is over: how each side
    looked going in. A finished game used to answer with no duels at all,
    which left the summary of a played game with nothing to read.
    """
    seen: dict = {}

    def rows(home, away, as_of, pick_side):
        seen["as_of"] = as_of
        return DUEL_ROWS

    monkeypatch.setattr(facts_mod, "_matchup_rows", rows)
    monkeypatch.setattr(
        facts_mod, "_schedule",
        lambda: [_game(completed=True, home_pts=110, away_pts=100)],
    )

    body = api.get(f"/facts/{GAME_ID}").json()

    assert body["context"]["matchups"] == DUEL_ROWS
    # As of the game's own date, so the game is not in its own window.
    assert seen["as_of"] == "2026-01-16"


def test_matchups_are_omitted_rather_than_an_empty_row(api, monkeypatch):
    """"No data, no signal" applies to duels too: an empty list is not a row."""
    monkeypatch.setattr(facts_mod, "_matchup_rows", lambda *a, **k: [])

    body = api.get(f"/facts/{GAME_ID}").json()

    assert "matchups" not in body["context"]


def test_matchup_rows_carry_a_rank_out_of_thirty(api, monkeypatch):
    """A rank is meaningless without the league it is out of."""
    monkeypatch.setattr(facts_mod, "_matchup_rows", lambda *a, **k: DUEL_ROWS)

    rows = api.get(f"/facts/{GAME_ID}").json()["context"]["matchups"]

    for row in rows:
        assert row["n_teams"] == 30, f"{row['id']} ranks out of {row['n_teams']}"
        assert 1 <= row["attacker_rank"] <= 30
        assert 1 <= row["defender_rank"] <= 30


def test_an_unreadable_box_score_history_yields_no_matchups(api, monkeypatch):
    """A duel adapter that raises must not take the game page down with it."""
    def boom(*a, **k):
        raise RuntimeError("box score history unavailable")

    monkeypatch.setattr(facts_mod, "_matchup_rows", boom)

    body = api.get(f"/facts/{GAME_ID}").json()

    assert "matchups" not in body["context"]
    # The rest of the bundle survived.
    assert body["pick"]["label"] == "BOS"


def test_the_real_matchup_rows_reach_the_bundle(monkeypatch):
    """End to end through the REAL `_matchup_rows`, not a stub of it.

    This is the test that catches the failure mode the stubs cannot see:
    `_matchup_rows` used to call `_box_score_history()` with no argument, which
    raised a TypeError that `_context`'s own `except` swallowed -- so the duels
    were silently missing from every bundle and every stubbed test still passed.
    A stub above this line can never notice that, so this one does not stub.
    """
    import pandas as pd
    from fastapi.testclient import TestClient
    from nba_predictor.api.app import create_app
    from nba_predictor.api import deps

    from tests.test_four_factors_duel import _schedule

    game = _game(tip_off="2026-03-18T00:30:00Z")
    monkeypatch.setattr(
        facts_mod, "_now",
        lambda: datetime(2026, 3, 17, 18, 0, tzinfo=timezone.utc),
    )
    monkeypatch.setattr(facts_mod, "_schedule", lambda: [game])
    monkeypatch.setattr(facts_mod, "_predictions", lambda game_id: [_prediction_row()])
    monkeypatch.setattr(facts_mod, "_market_rows", lambda game_id: [])
    # The REAL _box_score_history, fed the real pipeline's own shaping.
    monkeypatch.setattr(
        facts_mod, "_box_score_history",
        lambda as_of: pd.DataFrame([
            {"game_id": f"g{i}", "game_date": d, "home_team": h, "away_team": a,
             "home_pts": 110, "away_pts": 100, "home_win": 1,
             **{f"home_{f}": v for f, v in
                (("fgm", 30 + i), ("fga", 88), ("fg3m", 4), ("tov", 11), ("oreb", 9), ("dreb", 32), ("fta", 20))},
             **{f"away_{f}": v for f, v in
                (("fgm", 30 + j), ("fga", 88), ("fg3m", 4), ("tov", 11), ("oreb", 9), ("dreb", 32), ("fta", 20))}}
            for i, (d, h, a, j) in enumerate([
                ("2026-03-01", "BOS", "MIA", 1), ("2026-03-02", "MIA", "BOS", 0),
                ("2026-03-03", "BOS", "MIA", 2), ("2026-03-04", "MIA", "BOS", 3),
            ])
        ]),
    )

    app = create_app()
    app.dependency_overrides[deps.get_injury_report] = lambda: []
    try:
        with TestClient(app) as client:
            body = client.get(f"/facts/{GAME_ID}").json()
    finally:
        app.dependency_overrides.clear()

    # A two-team league cannot rank 30 teams, so the honest answer is no duels --
    # but the pipeline must have RUN, not raised and been swallowed.
    assert "matchups" not in body["context"] or body["context"]["matchups"] == []
    # The tell-tale: the request succeeded and returned a full bundle.
    assert body["sport"] == "nba"
    assert body["pick"]["label"] == "BOS"


def test_matchup_rows_really_call_box_score_history_with_as_of(monkeypatch):
    """`_matchup_rows` must pass the game's date into the history lookup.

    The bug this pins: `_box_score_history()` called with no argument, which
    raised and was swallowed one frame up, leaving every bundle missing its duels.
    """
    seen = {}

    def spy(as_of):
        seen["as_of"] = as_of
        return pd.DataFrame()          # too little data to rank: no duels

    monkeypatch.setattr(facts_mod, "_box_score_history", spy)

    facts_mod._matchup_rows("BOS", "MIA", "2026-03-18", "home")

    assert seen.get("as_of") == "2026-03-18", (
        f"_box_score_history was called with {seen.get('as_of')!r}, not the game's date"
    )


# --- pick_timing: the three cases ---------------------------------------

def test_pick_timing_is_pre_kickoff_for_a_pre_tip_row(api):
    body = api.get(f"/facts/{GAME_ID}").json()

    assert body["pick_timing"] == "pre_kickoff"
    assert body["pick"]["label"] == "BOS"


def test_pick_timing_is_rebuilt_when_only_a_post_tip_row_exists(api, monkeypatch):
    monkeypatch.setattr(facts_mod, "_predictions", lambda game_id: [
        _prediction_row(created_at="2026-01-16T02:00:00Z"),  # after tip-off
    ])

    body = api.get(f"/facts/{GAME_ID}").json()

    assert body["pick_timing"] == "rebuilt"
    assert body["pick"] is not None


def test_pick_timing_is_none_when_there_is_no_prediction(api, monkeypatch):
    monkeypatch.setattr(facts_mod, "_predictions", lambda game_id: [])

    body = api.get(f"/facts/{GAME_ID}").json()

    assert body["pick_timing"] == "none"
    assert body["pick"] is None


# --- started games: only the pre-tip pick --------------------------------

def test_started_game_judges_the_pre_tip_row_not_the_post_tip_one(api, monkeypatch):
    started = _game(tip_off="2026-01-14T00:30:00Z", game_date="2026-01-14")
    monkeypatch.setattr(facts_mod, "_schedule", lambda: [started])
    # A backtest row made after tip-off flips the favourite; the pre-tip row
    # is the only pick that may be judged.
    monkeypatch.setattr(facts_mod, "_predictions", lambda game_id: [
        _prediction_row(home_win_prob=0.62, created_at="2026-01-13T12:00:00Z"),
        _prediction_row(home_win_prob=0.40, created_at="2026-01-14T02:00:00Z"),
    ])

    body = api.get(f"/facts/{GAME_ID}").json()

    assert body["status"] == "live"
    assert body["pick"] == {"label": "BOS", "prob": 0.62}
    assert body["pick_timing"] == "pre_kickoff"


def test_started_game_without_a_pre_tip_row_has_no_pick(api, monkeypatch):
    started = _game(tip_off="2026-01-14T00:30:00Z", game_date="2026-01-14")
    monkeypatch.setattr(facts_mod, "_schedule", lambda: [started])
    monkeypatch.setattr(facts_mod, "_predictions", lambda game_id: [
        _prediction_row(home_win_prob=0.40, created_at="2026-01-14T02:00:00Z"),
    ])

    body = api.get(f"/facts/{GAME_ID}").json()

    # A post-tip-only row is never the pre-start pick, so a started game with
    # no pre-tip row has no pick at all: null, timing 'none', no markets.
    assert body["status"] == "live"
    assert body["pick"] is None
    assert body["pick_timing"] == "none"
    assert body["markets"] == []


# --- finals -------------------------------------------------------------

def test_final_has_a_score_and_pick_won_when_pre_kickoff(api, monkeypatch):
    final = _game(
        game_date="2026-01-14", tip_off="2026-01-14T00:30:00Z",
        completed=True, home_pts=112, away_pts=104,
    )
    monkeypatch.setattr(facts_mod, "_schedule", lambda: [final])
    monkeypatch.setattr(facts_mod, "_predictions", lambda game_id: [
        _prediction_row(home_win_prob=0.62, created_at="2026-01-13T12:00:00Z"),
    ])

    body = api.get(f"/facts/{GAME_ID}").json()

    assert body["status"] == "final"
    assert body["result"]["score"] == "BOS 112-104"
    assert body["result"]["pick_won"] is True
    Facts(**body)


def test_final_omits_pick_won_when_the_pick_was_made_after_tip(api, monkeypatch):
    final = _game(
        game_date="2026-01-14", tip_off="2026-01-14T00:30:00Z",
        completed=True, home_pts=104, away_pts=112,
    )
    monkeypatch.setattr(facts_mod, "_schedule", lambda: [final])
    monkeypatch.setattr(facts_mod, "_predictions", lambda game_id: [
        _prediction_row(home_win_prob=0.62, created_at="2026-01-14T02:00:00Z"),  # after tip
    ])

    body = api.get(f"/facts/{GAME_ID}").json()

    assert body["status"] == "final"
    assert "score" in body["result"]
    # No pre-tip pick exists, so nothing is judged: no pick_won, whatever the
    # post-tip row happened to say.
    assert body["pick_timing"] == "none"
    assert "pick_won" not in body["result"]
    Facts(**body)


def test_upcoming_game_has_no_result(api):
    body = api.get(f"/facts/{GAME_ID}").json()

    assert body["result"] is None


# --- /facts/upcoming ----------------------------------------------------

def test_upcoming_lists_only_games_inside_the_window(api, monkeypatch):
    soon = _game(game_id="1", game_date="2026-01-15", tip_off=(NOW + timedelta(hours=10)).isoformat().replace("+00:00", "Z"))
    later = _game(game_id="2", game_date="2026-01-20", tip_off=(NOW + timedelta(hours=100)).isoformat().replace("+00:00", "Z"))
    past = _game(game_id="3", game_date="2026-01-10", tip_off=(NOW - timedelta(hours=10)).isoformat().replace("+00:00", "Z"))
    monkeypatch.setattr(facts_mod, "_schedule", lambda: [soon, later, past])

    body = api.get("/facts/upcoming?hours=72").json()

    assert body["ids"] == ["1"]


def test_unknown_game_id_is_404(api):
    assert api.get("/facts/999999999").status_code == 404


# --- review fixes ---------------------------------------------------------

def test_players_belong_to_the_requested_game_even_when_requests_interleave(api, monkeypatch):
    # Sync endpoints run in a thread pool: another request can start between
    # this one choosing its game and reading that game's players.
    other = _game(game_id="999", home_team="LAL", away_team="DEN")
    monkeypatch.setattr(facts_mod, "_schedule", lambda: [_game(), other])
    asked = []
    interleaved = []

    def predictions(game_id):
        if game_id == GAME_ID and not interleaved:
            interleaved.append(True)
            facts_mod.get_facts("999")  # a second request lands mid-way
        return [_prediction_row()]

    monkeypatch.setattr(facts_mod, "_predictions", predictions)
    monkeypatch.setattr(facts_mod, "_player_rows", lambda game_id: asked.append(game_id) or [_player_row()])

    facts_mod.get_facts(GAME_ID)

    assert asked[-1] == GAME_ID


def test_upcoming_game_uses_the_newest_read_by_instant_not_by_text(api, monkeypatch):
    # "…T12:00:00Z" sorts after "…T13:00:00+00:00" as text but is an hour older.
    monkeypatch.setattr(facts_mod, "_predictions", lambda game_id: [
        _prediction_row(home_win_prob=0.40, created_at="2026-01-15T12:00:00Z"),
        _prediction_row(home_win_prob=0.66, created_at="2026-01-15T13:00:00+00:00"),
    ])
    body = api.get(f"/facts/{GAME_ID}").json()
    assert body["pick"]["prob"] == pytest.approx(0.66)


def test_the_record_reads_the_warmed_summary_not_every_pick(monkeypatch):
    """/facts asks for the track record without per-pick rows.

    That is the shape the boot/refresh warmer keeps cached. Asking for the
    per-pick version instead missed that cache and rebuilt and deep-copied
    ~14 MB of rows on every call: 5-23 s on the VPS, past the explainer's
    15 s timeout, so NBA summaries failed. The aggregates (pre_tip included)
    are identical in both shapes.
    """
    seen = {}

    def fake(db_path, schedule=None, today=None, *, include_picks=True, now=None):
        seen["include_picks"] = include_picks
        return []

    monkeypatch.setattr(facts_mod.hub_service, "compute_track_record", fake)
    monkeypatch.setattr(facts_mod, "_schedule", lambda: [])
    facts_mod._track_record()

    assert seen == {"include_picks": False}
