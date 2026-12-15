"""The pick-history freshness guard.

From 2026-12-02 to 12-15 ESPN refused the VPS, no pre-game picks were made, and the
6-hourly snapshot job printed "appended 0 new pick rows" and stayed green for three
weeks. The guard fails the job when games were scheduled around now but the newest
pick is older than MAX_PICK_AGE_HOURS; out of season (no games near now) it passes.
"""
import gzip
import json
from datetime import datetime, timedelta, timezone

import pytest

from nba_predictor.public_snapshot import StalePicks, assert_picks_fresh

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)


def write(tmp_path, pick_ages_h, tip_offsets_h):
    hist, sched = tmp_path / "h.jsonl.gz", tmp_path / "games.json"
    with gzip.open(hist, "wt") as fh:
        for i, age in enumerate(pick_ages_h):
            fh.write(json.dumps({"game_id": f"g{i}", "created_at": (NOW - timedelta(hours=age)).isoformat()}) + "\n")
    sched.write_text(json.dumps([{"game_id": f"s{i}", "tip_off": (NOW + timedelta(hours=h)).strftime("%Y-%m-%dT%H:%MZ")}
                                 for i, h in enumerate(tip_offsets_h)]))
    return hist, sched


def test_in_season_with_no_pick_for_three_days_fails(tmp_path):
    with pytest.raises(StalePicks, match="72"):
        assert_picks_fresh(*write(tmp_path, [72, 100], [10, 30]), now=NOW)


def test_a_fresh_pick_passes(tmp_path):
    assert assert_picks_fresh(*write(tmp_path, [5, 72], [10]), now=NOW) == pytest.approx(5.0)


def test_no_games_near_now_is_the_off_season_and_passes(tmp_path):
    assert assert_picks_fresh(*write(tmp_path, [400], [24 * 30]), now=NOW) is None


def test_games_scheduled_but_no_history_at_all_fails(tmp_path):
    with pytest.raises(StalePicks):
        assert_picks_fresh(*write(tmp_path, [], [10]), now=NOW)


def test_the_day_after_the_last_game_before_a_break_is_not_an_alarm(tmp_path):
    # Last game tipped 30h ago, its pick was made 60h ago, nothing scheduled ahead (All-Star break).
    assert assert_picks_fresh(*write(tmp_path, [60], [-30]), now=NOW) is None
