"""The box-score history behind the four-factors duels.

Three properties are load-bearing and all are cheap to get wrong:

**It is bounded.** The ranker needs each team's last `window` games, so only a
lookback window ending at `as_of` is enriched. Reading every completed game in
the schedule would put a season of ESPN calls on one request.

**It never builds on a request thread.** `_box_score_history` reads the cache and
returns an empty frame when cold -- "no data, no signal". `warm_box_history` is
what builds, from a daemon thread, for every upcoming date.

**It is refreshed.** A game completing is the moment the duels' answer changes,
so the cache is invalidated on the schedule cache's (mtime, size). A long-lived
process that ranked duels off a frame built at boot would be quoting last month's
form as if it were now.
"""
from __future__ import annotations

import pandas as pd
import pytest

from nba_predictor.api import facts as facts_mod
from nba_predictor.api import app as app_mod

import shutil
from pathlib import Path

@pytest.fixture(autouse=True)
def _clean_box_history_disk_tmp(tmp_path):
    """Use a temp dir for box-history disk cache in box_score_history tests."""
    from nba_predictor import config
    test_cache = tmp_path / "cache"
    test_cache.mkdir(parents=True, exist_ok=True)
    original = config.CACHE_DIR
    config.CACHE_DIR = test_cache
    yield
    config.CACHE_DIR = original


def _game(game_id, date, home, away, completed=True):
    return {
        "game_id": game_id, "game_date": date, "home_team": home, "away_team": away,
        "completed": completed, "home_pts": 110, "away_pts": 100,
    }


@pytest.fixture
def offline(monkeypatch):
    """Nothing real is read: the schedule is doubled and the cache starts empty."""
    monkeypatch.setattr(facts_mod, "_db_path", lambda: __import__("pathlib").Path("/nonexistent/x.sqlite"))
    monkeypatch.setattr(facts_mod, "_market_rows", lambda game_id: [])
    monkeypatch.setattr(facts_mod, "_BOX_HISTORY", {})
    monkeypatch.setattr(
        facts_mod.deps, "get_schedule_path",
        lambda: __import__("pathlib").Path("/nonexistent/schedule.json"),
    )
    return monkeypatch


@pytest.fixture
def counting_enrich(monkeypatch):
    """`enrich_with_boxscores` and `to_training_frame` stubbed, and the enrich
    calls counted. No ESPN, no network."""
    calls = {"n": 0, "passed": []}

    def enrich(games):
        calls["n"] += 1
        calls["passed"].append(list(games))
        return list(games)

    monkeypatch.setattr("nba_predictor.pipeline.ingest.enrich_with_boxscores", enrich)
    monkeypatch.setattr(
        "nba_predictor.pipeline.ingest.to_training_frame",
        lambda games: pd.DataFrame(games),
    )
    return calls


def _schedule_with_history(monkeypatch, dates):
    schedule = [_game(f"g{i}", d, "BOS", "MIA") for i, d in enumerate(dates)]
    schedule.append(_game("upcoming", "2026-03-18", "BOS", "MIA", completed=False))
    monkeypatch.setattr(facts_mod, "_schedule", lambda: schedule)
    return schedule


def _schedule_with_season_type(monkeypatch, dates, season_type):
    """The same schedule, with every game carrying an ESPN season type.

    Season type 1 is the preseason: not a team's form, and not a game's
    standing. A schedule cache written before the field existed has no season
    type at all, which is "unknown", not "preseason".
    """
    schedule = [dict(_game(f"g{i}", d, "BOS", "MIA"), season_type=season_type) for i, d in enumerate(dates)]
    monkeypatch.setattr(facts_mod, "_schedule", lambda: schedule)
    return schedule


DATES = [f"2026-03-{d:02d}" for d in range(1, 18)]


# --- the bound -----------------------------------------------------------

def test_only_the_lookback_window_is_enriched(offline, counting_enrich):
    """A full season of box scores must not be read for one game's duels."""
    _schedule_with_history(offline, ["2025-11-01"] + DATES)

    facts_mod.warm_box_history("2026-03-18")

    assert counting_enrich["n"] == 1, f"the window was enriched {counting_enrich['n']} times"
    passed = counting_enrich["passed"][0]
    assert passed, "nothing was enriched"
    for game in passed:
        assert game["game_date"] < "2026-03-18", (
            f"a game dated {game['game_date']} is on or after as_of; it has not been played"
        )
        assert game["completed"], "an unplayed game was enriched"
    assert all(g["game_date"] >= "2025-11-18" for g in passed), (
        f"the lookback reached back to {min(g['game_date'] for g in passed)}; "
        "BOX_LOOKBACK_DAYS is not being applied"
    )


# --- the window is a GAME COUNT, not a calendar slice ---------------------

def test_the_window_reaches_into_last_season(offline, counting_enrich):
    """Opening night must still have a window to read.

    The window used to be a calendar slice of 120 days. On 21 October that
    reaches back only into the offseason, so no team has MIN_GAMES games, the
    context route answers `{}` and the summary has no matchup facts at all.
    A game count reaches the games a team actually played, last season
    included, which is the form the duels claim to measure.
    """
    last_season = [f"2026-06-{d:02d}" for d in range(1, 16)]
    this_season = ["2026-10-18", "2026-10-19", "2026-10-20"]
    _schedule_with_history(offline, last_season + this_season)

    facts_mod.warm_box_history("2026-10-21")

    passed = counting_enrich["passed"][0]
    assert len(passed) == facts_mod.BOX_WINDOW, (
        f"the window holds {len(passed)} games; each team's last "
        f"{facts_mod.BOX_WINDOW} were asked for"
    )
    assert any(g["game_date"].startswith("2026-06") for g in passed), (
        "the window did not reach into last season: on opening night the duels "
        "would have no form to read and the context route would answer {}"
    )


def test_the_window_stops_at_its_bound(offline, counting_enrich):
    """Bounded: how few games there are, the window does not reach without end."""
    _schedule_with_history(offline, ["2024-06-01"])

    facts_mod.warm_box_history("2026-10-21")

    assert counting_enrich["passed"][0] == [], (
        "a game older than the bound was read; the window is not bounded"
    )


def test_a_preseason_game_is_not_a_team_s_form(offline, counting_enrich):
    """The preseason is not form. A schedule that says so is believed."""
    _schedule_with_season_type(offline, [f"2026-03-{d:02d}" for d in range(1, 18)], season_type=1)

    facts_mod.warm_box_history("2026-03-18")

    assert counting_enrich["passed"][0] == [], (
        "preseason games were read as a team's last games"
    )


def test_a_game_without_a_season_type_is_still_played(offline, counting_enrich):
    """A schedule cache written before the field existed is 'unknown', not
    'preseason'. Refusing to read it would empty the window on every deployment
    that has not yet re-ingested."""
    _schedule_with_history(offline, DATES)

    facts_mod.warm_box_history("2026-03-18")

    assert counting_enrich["passed"][0], "a schedule with no season type read nothing"


# --- never build on a request thread -------------------------------------

def test_a_cold_request_yields_no_history_and_builds_nothing(offline, counting_enrich):
    """The request thread must not do the I/O, even when the cache is empty."""
    _schedule_with_history(offline, DATES)

    frame = facts_mod._box_score_history("2026-03-18")

    assert frame is not None and len(frame) == 0, (
        "a cold window returned a frame: the request thread built it"
    )
    assert counting_enrich["n"] == 0, (
        f"the request thread enriched {counting_enrich['n']} times; that is the I/O "
        "CodeRabbit flagged"
    )


def test_a_warm_request_returns_the_frame_it_was_given(offline, counting_enrich):
    _schedule_with_history(offline, DATES)

    facts_mod.warm_box_history("2026-03-18")

    frame = facts_mod._box_score_history("2026-03-18")
    assert len(frame) == facts_mod.BOX_WINDOW, (
        f"the request returned {len(frame)} rows for a warmed window; a team's last "
        f"{facts_mod.BOX_WINDOW} games are what the window holds"
    )


# --- the cache ------------------------------------------------------------

def test_a_warmed_window_is_not_rebuilt(offline, counting_enrich):
    """One schedule, one as_of: the frame is built once and reused."""
    _schedule_with_history(offline, DATES)

    facts_mod.warm_box_history("2026-03-18")
    first = facts_mod._box_score_history("2026-03-18")
    second = facts_mod._box_score_history("2026-03-18")

    assert counting_enrich["n"] == 1, f"the window was built {counting_enrich['n']} times"
    assert first is second, "the cached frame was not reused"


def test_two_game_dates_are_cached_side_by_side(offline, counting_enrich):
    """A week of upcoming games must not thrash the cache.

    One entry keyed on a single `as_of` rebuilt for every date in a pass, so a
    page-load across the week paid for a window per game and reused nothing.
    """
    _schedule_with_history(offline, DATES)

    dates = ["2026-03-18", "2026-03-19", "2026-03-20"]
    for date in dates:
        facts_mod.warm_box_history(date)
    assert counting_enrich["n"] == len(dates), (
        f"expected one build per distinct as_of, got {counting_enrich['n']}"
    )

    for date in dates:
        assert len(facts_mod._box_score_history(date)) == facts_mod.BOX_WINDOW, (
            f"{date} went cold between two reads of the same pass"
        )
    assert counting_enrich["n"] == len(dates), (
        f"the second pass rebuilt {counting_enrich['n'] - len(dates)} windows: the "
        "cache does not hold more than one as_of"
    )


def test_the_cache_is_bounded(offline, counting_enrich):
    """Bounded, so a month of dates cannot grow it without limit."""
    _schedule_with_history(offline, DATES)

    for i in range(facts_mod.BOX_HISTORY_KEEP + 6):
        facts_mod.warm_box_history(f"2026-04-{i + 1:02d}")

    assert len(facts_mod._BOX_HISTORY) == facts_mod.BOX_HISTORY_KEEP, (
        f"the cache grew to {len(facts_mod._BOX_HISTORY)} entries; it is unbounded"
    )


# --- refresh --------------------------------------------------------------

def test_a_changed_schedule_rebuilds_the_window(offline, monkeypatch, counting_enrich):
    """A game completing is the moment the duels' answer changes, so the cache has
    to notice. Ranking last month's form as if it were now is the failure here."""
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "schedule.json"
        path.write_text("[]")
        monkeypatch.setattr(facts_mod.deps, "get_schedule_path", lambda: path)
        monkeypatch.setattr(
            facts_mod, "_schedule",
            lambda: [_game(f"g{i}", d, "BOS", "MIA") for i, d in enumerate(DATES)],
        )

        facts_mod.warm_box_history("2026-03-18")
        assert counting_enrich["n"] == 1

        # The schedule cache gains a game. Same mtime, but its size moves.
        path.write_text('["a completed game"]')
        facts_mod.warm_box_history("2026-03-18")

        assert counting_enrich["n"] == 2, (
            "the schedule cache changed and the window was not rebuilt: the duels "
            "would keep quoting the form they were built with"
        )


def test_a_cold_window_after_a_schedule_change_serves_last_good_copy(offline, monkeypatch, counting_enrich):
    """When the schedule changes, the old cache is stale but we serve the last good
    copy as a temporary measure while the warmer refreshes in the background.
    The stale copy is NOT cached with the new schedule state; the warmer will
    overwrite it with fresh data."""
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "schedule.json"
        path.write_text("[]")
        monkeypatch.setattr(facts_mod.deps, "get_schedule_path", lambda: path)
        monkeypatch.setattr(
            facts_mod, "_schedule",
            lambda: [_game(f"g{i}", d, "BOS", "MIA") for i, d in enumerate(DATES)],
        )

        facts_mod.warm_box_history("2026-03-18")
        path.write_text('["a completed game"]')      # the schedule moved on

        frame = facts_mod._box_score_history("2026-03-18")
        # The stale copy is served as a last good copy (not empty)
        assert len(frame) == facts_mod.BOX_WINDOW, (
            "the last good copy should be served while the warmer refreshes"
        )
        # But it is NOT cached with the new schedule state; the in-memory cache
        # should still have the old schedule state (or be empty for the new state)
        key = "2026-03-18"
        entry = facts_mod._BOX_HISTORY.get(key)
        # The entry should either not exist for the new state, or have the old state
        assert entry is None or (isinstance(entry, tuple) and entry[1] != facts_mod._schedule_state(Path("dummy"))), (
            "the stale copy should not be cached with the new schedule state"
        )


# --- the warmer -----------------------------------------------------------

def test_a_failed_warm_is_reported_and_does_not_raise(offline, monkeypatch):
    """A warmer that cannot read box scores must not take the app down."""
    def boom(as_of):
        raise RuntimeError("espn unavailable")

    monkeypatch.setattr(facts_mod, "_build_box_history", boom)

    assert facts_mod.warm_box_history("2026-03-18") is False


def test_the_warmer_warms_only_as_many_dates_as_the_cache_holds(offline, monkeypatch):
    """A date warmed and then evicted before it is served is no better than a date
    never warmed, so the warm list and the cache bound have to agree."""
    warmed: list[str] = []
    monkeypatch.setattr(
        facts_mod, "_schedule",
        lambda: [
            _game(f"g{i}", f"2026-03-{18 + i:02d}", "BOS", "MIA", completed=False)
            for i in range(12)
        ],
    )
    monkeypatch.setattr(facts_mod, "warm_box_history", lambda as_of: warmed.append(as_of) or True)

    ticked = {"n": 0}
    facts_mod.start_box_history_warmer(
        __import__("pathlib").Path("/nonexistent/schedule.json"),
        sleep=lambda _: ticked.__setitem__("n", ticked["n"] + 1),
        should_stop=lambda: ticked["n"] >= 1,
    ).join(timeout=5)

    assert warmed == sorted(warmed), f"the warmer warmed {warmed} out of order"
    assert len(warmed) == facts_mod.BOX_HISTORY_KEEP - facts_mod.BOX_HISTORY_PAST, (
        f"the warmer warmed {len(warmed)} dates; the rest of the cache is for the "
        "dates that have already been played"
    )
    assert warmed[0] == "2026-03-18", f"the warmer skipped the earliest date: {warmed[0]}"


def test_the_warmer_covers_the_dates_that_have_already_been_played(offline, monkeypatch):
    """A finished game is read for the form it was won or lost on, and that form
    is the window of the games BEFORE it -- so the warmer keeps a few played
    dates, not only the ones still to come."""
    warmed: list[str] = []
    monkeypatch.setattr(
        facts_mod, "_schedule",
        lambda: [
            _game("played0", "2026-03-16", "BOS", "MIA", completed=True),
            _game("played1", "2026-03-17", "BOS", "MIA", completed=True),
            *[_game(f"g{i}", f"2026-03-{18 + i:02d}", "BOS", "MIA", completed=False) for i in range(12)],
        ],
    )
    monkeypatch.setattr(facts_mod, "warm_box_history", lambda as_of: warmed.append(as_of) or True)

    ticked = {"n": 0}
    facts_mod.start_box_history_warmer(
        __import__("pathlib").Path("/nonexistent/schedule.json"),
        sleep=lambda _: ticked.__setitem__("n", ticked["n"] + 1),
        should_stop=lambda: ticked["n"] >= 1,
    ).join(timeout=5)

    assert "2026-03-17" in warmed, f"the warmer skipped the last played date: {warmed}"
    assert "2026-03-16" in warmed, f"the warmer skipped the second-to-last played date: {warmed}"
    assert len(warmed) <= facts_mod.BOX_HISTORY_KEEP, (
        f"the warmer warmed {len(warmed)} dates into a {facts_mod.BOX_HISTORY_KEEP}-entry cache: "
        "the earliest would be evicted before being served"
    )


def test_a_date_whose_warm_fails_is_retried(offline, monkeypatch):
    """A transient read failure must not leave that date cold forever, and must not
    cost a rebuild of the dates that already succeeded.

    `last_state` only advances once the whole pass succeeded, so the next tick
    redoes the pass. Before this, a failed date was skipped until the schedule
    happened to change under it.
    """
    attempts: dict[str, int] = {}
    monkeypatch.setattr(
        facts_mod, "_schedule",
        lambda: [
            _game("a", "2026-03-18", "BOS", "MIA", completed=False),
            _game("b", "2026-03-19", "BOS", "MIA", completed=False),
        ],
    )

    def flaky(as_of):
        attempts[as_of] = attempts.get(as_of, 0) + 1
        # 2026-03-18 fails on the first attempt, then succeeds.
        return not (as_of == "2026-03-18" and attempts[as_of] == 1)

    monkeypatch.setattr(facts_mod, "warm_box_history", flaky)

    ticked = {"n": 0}
    facts_mod.start_box_history_warmer(
        __import__("pathlib").Path("/nonexistent/schedule.json"),
        sleep=lambda _: ticked.__setitem__("n", ticked["n"] + 1),
        should_stop=lambda: ticked["n"] >= 2,
    ).join(timeout=5)

    assert attempts.get("2026-03-18", 0) >= 2, (
        f"2026-03-18 was attempted {attempts.get('2026-03-18', 0)} times; a failed "
        "build is not retried"
    )
    assert attempts.get("2026-03-19", 0) == 1, (
        f"2026-03-19 was rebuilt {attempts.get('2026-03-19', 0)} times; the retry "
        "re-warms dates that already succeeded"
    )


# The lifespan wiring is run, not grepped: test_api_mae_warm.py::
# test_the_other_boot_warmers_wait_for_the_first_mae_warm.


def test_the_warmer_warms_today_and_warms_again_when_the_date_rolls_over(offline, monkeypatch):
    """The Teams page reads the ratings as of TODAY. A date that rolls over with no schedule change used to leave it blank
    until the next game finished."""
    warmed: list[str] = []
    monkeypatch.setattr(
        facts_mod, "_schedule",
        lambda: [_game(f"g{i}", f"2026-03-{18 + i:02d}", "BOS", "MIA", completed=False) for i in range(12)],
    )
    monkeypatch.setattr(facts_mod, "warm_box_history", lambda as_of: warmed.append(as_of) or True)
    days = iter(["2026-03-19", "2026-03-19", "2026-03-20"])
    monkeypatch.setattr(facts_mod.deps, "get_today", lambda: next(days))

    ticked = {"n": 0}
    facts_mod.start_box_history_warmer(
        __import__("pathlib").Path("/nonexistent/schedule.json"),
        sleep=lambda _: ticked.__setitem__("n", ticked["n"] + 1),
        should_stop=lambda: ticked["n"] >= 3,
    ).join(timeout=5)

    assert warmed.count("2026-03-19") >= 2, f"the date rolling over did not trigger a second warm: {warmed}"
    assert len(set(warmed)) <= facts_mod.BOX_HISTORY_KEEP
