"""The VPS refresh without ESPN: CI's scored rows merged into the live DB, and the collected injury report."""
import sqlite3
from unittest.mock import MagicMock, patch

import pytest
import requests


def _prediction(game_id: str) -> dict:
    return dict(game_id=game_id, created_at="2026-12-14T03:00:00+00:00", model_version="v1",
                home_win_prob=0.6, predicted_margin=3.0, predicted_total=220.0)


def test_ci_rows_land_in_the_live_db_with_their_own_created_at(tmp_path):
    from nba_predictor.pipeline.sync_from_ci import import_rows
    from nba_predictor.tracking import store

    export, live = tmp_path / "ci.db", tmp_path / "live.db"
    store.init_db(export)
    store.insert_predictions(export, [_prediction("g1"), _prediction("g2")])
    store.init_db(live)
    store.insert_predictions(live, [_prediction("g0")])  # the live DB's own history survives, ids do not clash

    counts = import_rows(export, live, "run-1")

    assert counts["predictions"] == 2
    assert import_rows(export, live, "run-1") is None  # the same run never lands twice
    with sqlite3.connect(live) as conn:
        rows = conn.execute("SELECT game_id, created_at FROM predictions ORDER BY game_id").fetchall()
    assert rows == [("g0", "2026-12-14T03:00:00+00:00"), ("g1", "2026-12-14T03:00:00+00:00"),
                    ("g2", "2026-12-14T03:00:00+00:00")]


def test_a_recorded_outcome_is_never_rewritten_by_ci(tmp_path):
    from nba_predictor.pipeline.sync_from_ci import import_rows
    from nba_predictor.tracking import store

    export, live = tmp_path / "ci.db", tmp_path / "live.db"
    for db in (export, live):
        store.init_db(db)
    store.insert_player_outcome(live, game_id="g1", player_id="p1", stat="points", actual_value=20.0, recorded_at="t0")
    store.insert_player_outcome(export, game_id="g1", player_id="p1", stat="points", actual_value=22.0, recorded_at="t1")
    store.insert_player_outcome(export, game_id="g1", player_id="p2", stat="points", actual_value=9.0, recorded_at="t1")
    warnings = []

    counts = import_rows(export, live, "run-1", log=warnings.append)

    assert counts["game_player_outcomes"] == 1
    with sqlite3.connect(live) as conn:
        assert conn.execute("SELECT player_id, actual_value FROM game_player_outcomes ORDER BY player_id").fetchall() == [
            ("p1", 20.0), ("p2", 9.0)]
    assert any("1 player outcome" in w for w in warnings)


def test_the_collected_injury_log_is_served_in_get_injuries_shape_from_its_latest_snapshot():
    from nba_predictor.pipeline.sync_from_ci import injury_rows

    old = {"seen_at": "2026-12-14T12:30:00+00:00", "team_name": "Boston Celtics", "player_id": "1",
           "player_name": "Old", "status": "Out", "reported_at": "x"}
    new = {"seen_at": "2026-12-14T17:30:00+00:00", "team_name": "Boston Celtics", "player_id": "2",
           "player_name": "Jayson Tatum", "status": "Day-To-Day", "reported_at": "2026-12-14T16:00Z"}

    rows, seen = injury_rows([old, new])

    assert seen == new["seen_at"]
    assert rows == [{"team": "BOS", "player_id": "2", "player_name": "Jayson Tatum",
                     "status": "Day-To-Day", "dated": "2026-12-14T16:00Z"}]


def _forbidden() -> requests.HTTPError:
    return requests.HTTPError("403", response=MagicMock(status_code=403))


def test_a_rate_limit_is_still_retried():
    from nba_predictor.data.espn import _is_transient

    assert _is_transient(requests.HTTPError("429", response=MagicMock(status_code=429)))
    assert _is_transient(requests.ConnectionError("reset"))
    assert not _is_transient(_forbidden())


def test_a_403_is_not_retried(monkeypatch):
    """Five retries of ESPN's 403 made every game detail wait ~15s and then fail."""
    from nba_predictor.data import espn

    monkeypatch.setattr(espn, "_throttle", lambda: None)
    get = MagicMock(return_value=MagicMock(raise_for_status=MagicMock(side_effect=_forbidden())))
    with patch.object(espn.requests, "get", get), pytest.raises(requests.HTTPError):
        espn._fetch_json("https://example.invalid")
    assert get.call_count == 1


@patch("nba_predictor.data.espn._fetch_json")
def test_an_unreachable_feed_serves_a_recent_report_and_refuses_an_old_one(mock_fetch, tmp_path, monkeypatch):
    import os
    import time

    from nba_predictor.data import espn

    monkeypatch.setattr(espn, "ESPN_CACHE_DIR", tmp_path / "espn")
    mock_fetch.side_effect = _forbidden()
    report = [{"team": "BOS", "player_id": "2", "player_name": "Jayson Tatum", "status": "Out", "dated": ""}]
    espn._save_cache("injuries", "current", {"injuries": report})
    path = espn._cache_path("injuries", "current")

    two_hours_ago = time.time() - 2 * 3600  # past the 15-minute TTL, inside the 6h fallback window
    os.utime(path, (two_hours_ago, two_hours_ago))
    assert espn.get_injuries() == report

    two_days_ago = time.time() - 48 * 3600
    os.utime(path, (two_days_ago, two_days_ago))
    with pytest.raises(requests.HTTPError):
        espn.get_injuries()


def test_only_box_scores_and_rosters_are_unpacked_and_a_final_box_score_is_kept(tmp_path):
    import io
    import tarfile

    from nba_predictor.pipeline.sync_from_ci import unpack_espn_cache

    def tgz(files):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for name, body in files.items():
                info = tarfile.TarInfo(name)
                info.size = len(body)
                tar.addfile(info, io.BytesIO(body))
        return buf.getvalue()

    cache = tmp_path / "espn"
    cache.mkdir()
    (cache / "boxscore_1.json").write_bytes(b"server")
    (cache / "rosters_current.json").write_bytes(b"old")

    n = unpack_espn_cache(tgz({
        "boxscore_1.json": b"ci", "player_boxscore_2.json": b"rows", "rosters_current.json": b"new",
        "../escape.json": b"x", "injuries_current.json": b"x",
    }), cache)

    assert n == 2
    assert (cache / "boxscore_1.json").read_bytes() == b"server"
    assert (cache / "player_boxscore_2.json").read_bytes() == b"rows"
    assert (cache / "rosters_current.json").read_bytes() == b"new"
    assert not (tmp_path / "escape.json").exists() and not (cache / "injuries_current.json").exists()
