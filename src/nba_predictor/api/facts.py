"""facts.py — the read-only NBA /facts bundle the match explainer consumes.

Read-only and suggest-only: this router never writes, never trains and
never places anything.

NBA has no public snapshot of predictions: every number comes from the same
SQLite store the site itself reads, and ``tracking/timing.py`` is the single
authority on whether a pick was made before tip-off. That makes the honesty
rules cheap to honour, and they are the same rules the other sports follow:

* a pick for a game that has started comes only from the newest row made
  before tip-off, never from a later backfill row;
* no pre-tip row means the pick is ``rebuilt`` — shown, never judged;
* no prediction at all means ``pick`` is null and ``pick_timing`` is ``none``;
* ``result.pick_won`` appears only for a ``pre_kickoff`` pick.
"""

from __future__ import annotations

import logging
import math
import os
import threading
import time
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pandas as pd
from fastapi import APIRouter, HTTPException

from .. import config
from ..api import deps
from ..services import hub_service
from ..services.schedule_repository import get_game
from ..signals.four_factors_duel import WINDOW
from ..tracking import store
from ..tracking.timing import latest_pre_tip, made_before_tip, pick_cutoff

router = APIRouter()
logger = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _schedule() -> list[dict]:
    return deps.get_schedule(deps.get_schedule_path())


#: How many games per team the window holds. The ranker reads each team's last
#: `WINDOW` games, so that is what the window is: a game count, not a calendar
#: slice. A slice of 120 days on 21 October reaches back only into the
#: offseason, no team has `MIN_GAMES` games, and the context route answers `{}`
#: -- so the AI summary had no matchup facts to read on opening night.
BOX_WINDOW = WINDOW

#: How far back the window may reach, in DAYS. A season runs about 250 days,
#: so 400 reaches last season's games and stops there: the bound is what keeps
#: a window from growing without end when a team has played almost nothing.
BOX_LOOKBACK_MAX_DAYS = 400

_BOX_HISTORY: dict = {}

#: How many of the kept windows are for dates that have ALREADY been played.
#: A finished game is read for the form it was won or lost on, and that form
#: is the window of the games before it -- so the warmer keeps a few past
#: dates, not only the ones still to come.
BOX_HISTORY_PAST = 3

#: How many `as_of` windows to keep. A game page asks for one and the explainer's
#: pre-generation walks the week's games, so a handful covers a full pass; more
#: than that and the oldest entries have gone cold anyway.
BOX_HISTORY_KEEP = 8

#: How often the warmer checks the schedule cache. Same reasoning as the odds
#: refresher's tick: a faster one spends no requests when nothing has changed,
#: because both readers are cached files.
BOX_WARM_POLL_SECONDS = float(os.getenv("BOX_WARM_POLL_SECONDS", "30"))


def _select_window(games: list[dict], window: int = BOX_WINDOW) -> list[dict]:
    """Each team's last `window` games, and only those.

    The ranker needs each team's last `window` games, so the window is a GAME
    COUNT: a count reaches the games a team actually played, last season
    included, which is the form the duels claim to measure. A calendar slice
    cannot -- on opening night it reaches into the offseason only.

    A game two teams played is kept for both, so the union is what a team's
    opponents' form needs too.
    """
    if window <= 0:
        return []
    per_team: dict[str, list[dict]] = {}
    for game in sorted(games, key=lambda g: (str(g.get("game_date", "")), str(g.get("game_id", "")))):
        for side in ("home_team", "away_team"):
            team = game.get(side)
            if team:
                per_team.setdefault(team, []).append(game)
    keep = {
        str(game.get("game_id"))
        for team_games in per_team.values()
        for game in team_games[-window:]
    }
    return [g for g in games if str(g.get("game_id")) in keep]


def _build_box_history(as_of: str) -> pd.DataFrame:
    """Build the lookback window of completed games with their box scores.

    `enrich_with_boxscores` is the pipeline's own step that adds the flat
    ``home_*/away_*`` box-score fields, and `to_training_frame` is its own
    shaping step -- so the duels rank exactly the figures the features are built
    from, rather than a second, separately-fetched copy that could disagree.

    **Bounded.** The ranker needs each team's last `window` games, so the
    window holds those games and nothing else, and it reaches back at most
    `BOX_LOOKBACK_MAX_DAYS`. Reading every completed game in the schedule
    would put a season of ESPN calls on a single request.

    Only ever called from `warm_box_history`, which runs on a daemon thread.
    """
    from ..pipeline.ingest import enrich_with_boxscores, is_preseason, to_training_frame

    start = (pd.Timestamp(as_of) - pd.Timedelta(days=BOX_LOOKBACK_MAX_DAYS)).date().isoformat()
    candidates = [
        g for g in _schedule()
        if start <= str(g.get("game_date", "")) < str(as_of)
        and g.get("completed")
        and not is_preseason(g)
    ]
    return to_training_frame(enrich_with_boxscores(_select_window(candidates)))


def _box_history_disk_dir() -> Path:
    d = config.CACHE_DIR / "box_history"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _box_history_disk_path(as_of: str) -> Path:
    return _box_history_disk_dir() / f"{as_of}.json"


def _read_box_history_disk(as_of: str):
    """Read a persisted history from disk, or None when none / unreadable.
    Returns (frame, schedule_state) or None.
    """
    try:
        path = _box_history_disk_path(as_of)
        if not path.exists():
            return None
        # Read as plain JSON first (the file is a dict with 'frame' and 'schedule_state')
        import json
        data = json.loads(path.read_text())
        if isinstance(data, dict) and 'frame' in data and 'schedule_state' in data:
            frame_data = data['frame']
            frame = pd.DataFrame(frame_data['data'], columns=frame_data['columns'], index=frame_data['index'])
            schedule_state = tuple(data['schedule_state']) if data['schedule_state'] is not None else None
            return frame, schedule_state
        return None
    except (OSError, ValueError):
        return None


def _write_box_history_disk(as_of: str, frame, schedule_state) -> None:
    """Persist a history to disk with its schedule state. Never raises.

    Writes to a temp file first and renames atomically, so a failed/partial
    write cannot clobber the last good copy on disk.
    """
    tmp = None
    try:
        path = _box_history_disk_path(as_of)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        data = {
            'frame': frame.to_dict(orient="split"),
            'schedule_state': list(schedule_state) if schedule_state is not None else None,
        }
        import json
        tmp.write_text(json.dumps(data))
        os.replace(tmp, path)
    except (OSError, ValueError):  # noqa: BLE001
        logger.exception("box history disk write failed for %s", as_of)
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


def _box_score_history(as_of: str) -> pd.DataFrame:
    """The warmed history for `as_of`, or an empty frame when it is not warm.

    **Never builds.** Building reads box scores, which means I/O, and I/O on a
    request thread is what puts a season of ESPN calls on the first visitor.
    `warm_box_history` is what builds, from a daemon thread started at the app's
    lifespan, for every upcoming date -- so a request that arrives before the
    warm finishes shows no matchup duels rather than making its visitor wait.

    An empty frame is read as "no data, no signal", the same rule the signals
    endpoint follows. It is logged, because a warmer that silently never
    succeeds is a cold path nobody would otherwise be told about.

    Cached on ``(schedule state, as_of)``. The schedule cache is what gains rows
    as games complete, so its (mtime, size) is the honest invalidation signal --
    the same shape `routes._db_state` uses for the MAE cache, and an unchanged
    file costs one stat().
    """
    key = str(as_of)
    current_state = _schedule_state(deps.get_schedule_path())
    entry = _BOX_HISTORY.get(key)
    frame = None
    if entry is not None:
        if isinstance(entry, tuple) and len(entry) == 2:
            frame, cached_state = entry
            if cached_state != current_state:
                logger.info(
                    "box-score history for %s stale (schedule changed); not serving", as_of
                )
                frame = None
        else:
            # Legacy entry without schedule state - treat as stale
            frame = None
    if frame is None:
        # Then a persisted copy from the cache volume (container restart).
        disk_entry = _read_box_history_disk(key)
        if disk_entry is not None:
            if isinstance(disk_entry, tuple) and len(disk_entry) == 2:
                frame, cached_state = disk_entry
                if cached_state != current_state:
                    # Stale but usable: serve the last good copy while the warmer refreshes.
                    # Do NOT cache it with current_state; the warmer will overwrite with fresh data.
                    logger.info(
                        "box-score history for %s stale on disk (schedule changed); serving last good copy", as_of
                    )
                else:
                    _BOX_HISTORY[key] = (frame, current_state)
                    while len(_BOX_HISTORY) > BOX_HISTORY_KEEP:
                        del _BOX_HISTORY[next(iter(_BOX_HISTORY))]
            else:
                # Legacy disk format without schedule state - treat as stale
                frame = None
    if frame is None or (isinstance(frame, pd.DataFrame) and not len(frame)):
        logger.info(
            "box-score history for %s is not warm; no matchup duels on this request", as_of
        )
        return pd.DataFrame() if frame is None else frame
    return frame


def _schedule_state(path: Path) -> tuple[int, int]:
    """(mtime_ns, size) of the schedule cache, or (-1, -1) when unreadable."""
    try:
        st = Path(path).stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return (-1, -1)


def warm_box_history(as_of: str) -> bool:
    """Build `as_of`'s window and store it, off the request path. Never raises.

    Same contract as `routes.warm_mae_cache`: a warm that fails must not take the
    API down, and must not overwrite a previous window with a broken one. It logs
    instead, because a warm that silently never succeeds is a cold path nobody is
    told about.
    """
    try:
        frame = _build_box_history(as_of)
    except Exception as exc:  # noqa: BLE001 - reported, not raised: see docstring
        logger.error("box-score history warm failed for %s: %s: %s", as_of, type(exc).__name__, exc)
        return False
    _store_box_history(as_of, frame)
    return True


def _store_box_history(as_of: str, frame: pd.DataFrame) -> None:
    """Put `frame` in the cache for `as_of`, evicting the coldest entry, and persist to disk with schedule state."""
    key = str(as_of)
    schedule_state = _schedule_state(deps.get_schedule_path())
    _BOX_HISTORY[key] = (frame, schedule_state)
    # dicts keep insertion order, so the first key is the coldest one.
    while len(_BOX_HISTORY) > BOX_HISTORY_KEEP:
        del _BOX_HISTORY[next(iter(_BOX_HISTORY))]
    _write_box_history_disk(key, frame, schedule_state)


def start_box_history_warmer(
    schedule_path: Path,
    *,
    clock=time.monotonic,
    sleep=time.sleep,
    should_stop=None,
) -> threading.Thread:
    """Warm the next `BOX_HISTORY_KEEP` upcoming dates -- as many as the cache
    holds -- then re-warm when the schedule cache changes or a build failed.

    Only as many as the cache holds: a date warmed and then evicted before it is
    served is no better than one never warmed, so the bound and the warm list have
    to agree.

    A date whose build failed is retried on the next tick rather than left cold
    until the schedule happens to change under it.

    A daemon thread started from the app's lifespan: serving begins whether or
    not the warm finishes, and a warm that hangs cannot hold shutdown either.
    ``clock``, ``sleep`` and ``should_stop`` are injected so the loop is testable
    without waiting on a real tick.

    The invalidation signal is the schedule cache's (mtime, size) -- the file that
    gains a row each time a game completes, which is the moment the duels' answer
    changes. An unchanged file costs one stat() per tick and nothing else.
    """
    schedule_path = Path(schedule_path)

    def _run() -> None:
        seen_state: tuple | None = None
        pending: set[str] = set()
        while should_stop is None or not should_stop():
            # The date is part of the state: the Teams page asks for the ratings as of TODAY, and a date that rolls over
            # with no schedule change (7pm Central, the busiest hour of the day) was otherwise never warmed.
            today = deps.get_today()
            state = (_schedule_state(schedule_path), today)
            if state != seen_state:
                # A schedule state this pass has not covered yet: warm the next
                # `BOX_HISTORY_KEEP` dates. Only as many as the cache holds -- a
                # date warmed and then evicted before it is served is no better
                # than one never warmed, so the bound and the warm list have to
                # agree -- plus anything still pending from before.
                schedule = _schedule()
                upcoming = sorted({
                    str(g["game_date"]) for g in schedule
                    if not g.get("completed") and g.get("game_date")
                })
                # The last few PLAYED dates as well: a finished game's pre-game
                # window is the one a reader opens it for, and the warmer only
                # had the dates that have not been played yet.
                played = sorted(
                    {
                        str(g["game_date"]) for g in schedule
                        if g.get("completed") and g.get("game_date")
                    },
                    reverse=True,
                )
                if not upcoming and not played:
                    logger.info("no games to warm duel history for")
                ahead = upcoming[:BOX_HISTORY_KEEP - BOX_HISTORY_PAST]
                if today not in ahead:          # today always gets its own window; it takes the last upcoming slot
                    ahead = ahead[:-1] + [today] if len(ahead) == BOX_HISTORY_KEEP - BOX_HISTORY_PAST else ahead + [today]
                dates = set(ahead) | set(played[:BOX_HISTORY_PAST]) | pending
                seen_state = state
            elif pending:
                # Same schedule, but a date failed last time: retry only that.
                # Re-warming the dates that already succeeded would rebuild them
                # for nothing.
                dates = set(pending)
            else:
                dates = set()
            pending = set()
            for date in sorted(dates):
                if not warm_box_history(date):
                    pending.add(date)
            sleep(BOX_WARM_POLL_SECONDS)

    thread = threading.Thread(target=_run, name="box-history-warmer", daemon=True)
    thread.start()
    return thread


def _matchup_rows(home: str, away: str, as_of, pick_side: str | None) -> list[dict]:
    """Four-factors rank duels for this game, in the facts bundle's shape.

    Delegates to `signals.four_factors_duel`, which owns the window, the
    `min_gap` and the ranking. Empty when either team has not played enough
    games to be ranked -- a duel off last month's roster is a number, not a
    measurement.
    """
    from ..signals.four_factors_duel import four_factors_duel, to_context

    history = _box_score_history(as_of)
    if not len(history):
        return []
    from ..signals.team_matchups import team_matchups

    duels = four_factors_duel(home, away, history, as_of)
    return to_context(duels, pick_side) + team_matchups(home, away, history, as_of)


#: The metrics that are shares, not counts: a fraction in the data, a
#: percentage on the page.
_PERCENT_METRICS = frozenset(
    {"efg_pct", "tov_rate", "orb_pct", "ft_rate", "fg3_pct", "fg3_pct_allowed"}
)


def _rating_value(row, key: str) -> dict:
    """One team's figure and league rank for one metric.

    `None` for a figure nobody has -- a 3P% nobody shot -- and never a zero,
    which would read as a team that shot no threes at all. A rate that divides
    by zero arrives as infinity, which is a missing figure too, not a number.
    """
    value = row.get(key)
    rank = row.get(f"{key}_rank")
    if value is None or not math.isfinite(float(value)):
        return {"value": None, "rank": None}
    number = float(value) * 100 if key in _PERCENT_METRICS else float(value)
    return {
        "value": round(number, 1),
        "rank": None if rank is None or pd.isna(rank) else int(rank),
    }


def _window_caption(history: pd.DataFrame, as_of: str, before_game: bool = False) -> str:
    """What the window is, in words, for the reader under the table.

    "Last 15 games each" is the claim the duels make. Early in a season a team
    has not played 15 games yet, so the window reaches into last season -- and
    a reader who does not know that would read a rating off last year's form
    without being told.
    """
    from ..features.four_factors import season_of

    caption = f"{'Before the game. ' if before_game else ''}Last {BOX_WINDOW} games each"
    dates = sorted({str(d) for d in history.get("game_date", []) if d})
    if dates and season_of(dates[0]) != season_of(str(as_of)):
        caption += ". Early season includes last season's games"
    return caption + "."


def ratings_payload(
    as_of: str, teams: list[str], before_game: bool = False, history: pd.DataFrame | None = None,
) -> dict | None:
    """These teams' ratings, their league ranks and the window they came from.

    None when the league is not ranked yet -- no history, or a team that has
    not played enough. A section with no numbers is not a section.

    `history` is injected for the on-demand path (a finished game whose window
    was not warmed): it is built once from box scores in the cache volume and
    never re-read on a request thread.
    """
    from ..signals.team_matchups import RATING_HELP, RATING_METRICS, league_ratings

    if history is None:
        history = _box_score_history(as_of)
    if not len(history):
        return None
    ratings = league_ratings(history, as_of)
    if not len(ratings) or any(team not in ratings.index for team in teams):
        return None
    return {
        "as_of": str(as_of),
        "n_teams": int(len(ratings)),
        "caption": _window_caption(history, as_of, before_game),
        "metrics": [
            {
                "key": key,
                "label": label,
                "unit": unit,
                "help": RATING_HELP.get(key, ""),
                "higher_is_better": higher_is_better,
            }
            for key, label, unit, higher_is_better in RATING_METRICS
        ],
        "teams": {
            team: {key: _rating_value(ratings.loc[team], key) for key, *_ in RATING_METRICS}
            for team in teams
        },
    }


# --- on-demand ratings for a finished game, cached on disk ----------------

#: game_id -> payload. Mirrors the disk cache so a hot entry is served without a file read on every request. Keyed by the
#: game alone: a finished game's PRE-GAME ratings do not change when the schedule file is rewritten (the scores timer does
#: that every few minutes on a game day), and keying on the schedule state would recompute them each time and leave a file
#: behind for every state.
_RATINGS_MEMORY: dict[str, dict] = {}
#: Games whose ratings are being computed right now, so a burst of requests for one game starts one computation.
_RATINGS_INFLIGHT: set[str] = set()
_RATINGS_LOCK = threading.Lock()


def _ratings_disk_dir() -> Path:
    d = config.CACHE_DIR / "ratings"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _ratings_disk_path(game_id: str) -> Path:
    return _ratings_disk_dir() / f"{game_id}.json"


def _read_ratings_disk(game_id: str) -> dict | None:
    try:
        return json.loads(_ratings_disk_path(game_id).read_text())
    except (OSError, ValueError):
        return None


def _write_ratings_disk(game_id: str, payload: dict) -> None:
    try:
        _ratings_disk_path(game_id).write_text(json.dumps(payload))
    except OSError:  # noqa: BLE001 - a cache that cannot be written is just cold
        logger.exception("ratings disk cache write failed for %s", game_id)


def _enrich_from_cache(games: list[dict]) -> list[dict]:
    """Add box-score fields from cached ESPN files only: never the network.

    A game whose box score was never cached contributes nothing to the window,
    so the window stays bounded and no request thread (or warm thread) calls
    ESPN. Each box score is one file read.
    """
    from ..data import espn
    from ..pipeline.ingest import BOX_FIELDS

    enriched = []
    for game in games:
        game = dict(game)
        if game.get("completed"):
            box = espn._load_cache("boxscore", str(game["game_id"]))
            home_box = box.get(game["home_team"]) if box else None
            away_box = box.get(game["away_team"]) if box else None
            if home_box and away_box:
                for field in BOX_FIELDS:
                    if field in home_box and field in away_box:
                        game[f"home_{field}"] = home_box[field]
                        game[f"away_{field}"] = away_box[field]
        enriched.append(game)
    return enriched


def _compute_ratings_for_game(game: dict) -> dict | None:
    """Build this finished game's ratings from the shared box-score history.

    Uses the single cached history for `as_of` (in memory or on disk) so N
    games share one build. Does NOT build on the request path; returns None
    when history is unavailable. The warmer is responsible for building.
    """
    as_of = str(game["game_date"])
    teams = [game["home_team"], game["away_team"]]

    history = _box_score_history(as_of)
    if not len(history):
        return None
    return ratings_payload(as_of, teams, before_game=True, history=history)


def _warm_ratings_for_game(game: dict) -> None:
    """Off the request thread: compute and cache this game's ratings on disk.

    Never raises: a failed warm leaves the game cold (no table) until the next request retries it.
    """
    game_id = str(game.get("game_id"))
    try:
        payload = _compute_ratings_for_game(game)
        if payload is not None:
            _RATINGS_MEMORY[game_id] = payload
            _write_ratings_disk(game_id, payload)
    except Exception:  # noqa: BLE001 - reported, not raised
        logger.exception("ratings on-demand warm failed for %s", game_id)
    finally:
        with _RATINGS_LOCK:
            _RATINGS_INFLIGHT.discard(game_id)


def ratings_for_game(game: dict) -> dict | None:
    """Ratings for one FINISHED game, on demand.

    Fast path: the warmed box-history window is already in memory (recently played games) -- computed synchronously from
    it, as before, with no disk or network. Cold: the disk cache, keyed by the game. A disk miss returns None (no table,
    no blocking) and starts ONE off-thread computation for that game, so the next visitor finds it. A finished game with
    no usable history shows no table, never a made-up one.
    """
    as_of = str(game["game_date"])
    teams = [game["home_team"], game["away_team"]]

    history = _box_score_history(as_of)
    if len(history):
        return ratings_payload(as_of, teams, before_game=True, history=history)

    game_id = str(game.get("game_id"))
    cached = _RATINGS_MEMORY.get(game_id)
    if cached is not None:
        return cached
    disk = _read_ratings_disk(game_id)
    if disk is not None:
        _RATINGS_MEMORY[game_id] = disk
        return disk
    with _RATINGS_LOCK:
        if game_id not in _RATINGS_INFLIGHT:
            _RATINGS_INFLIGHT.add(game_id)
            threading.Thread(target=_warm_ratings_for_game, args=(game,), daemon=True).start()
    return None


def _db_path() -> Path:
    return deps.get_db_path()


# --- store access (indirected so tests never open a real database) -------

def _predictions(game_id: str) -> list:
    return list(store.get_predictions_for_game(_db_path(), game_id))


def _market_rows(game_id: str) -> list:
    return list(store.get_market_predictions_for_game(_db_path(), game_id))


def _player_rows(game_id: str) -> list:
    """The same per-player/stat pick the site's /games/{id}/players uses:
    the newest row before tip-off, else the latest (a rebuilt backtest),
    flagged so a rebuilt projection is never presented as a real one."""
    from ..services.hub_service import player_name_map

    game = get_game(_schedule(), game_id)
    if game is None:
        return []
    name_by_id = player_name_map(_db_path(), config.DATA_DIR / "cache" / "hub" / "players.json")
    by_key: dict[tuple[str, str], list] = {}
    for row in store.get_player_predictions_for_game(_db_path(), game_id):
        by_key.setdefault((row["player_id"], row["stat"]), []).append(row)
    out = []
    for (player_id, stat_name), rows in by_key.items():
        pick = latest_pre_tip(rows, game)
        rebuilt = pick is None
        pick = pick if pick is not None else max(rows, key=lambda r: r["created_at"])
        out.append({
            "player_id": player_id,
            "player_name": name_by_id.get(player_id, player_id),
            "stat": stat_name,
            "predicted_value": pick["predicted_value"],
            "rebuilt": rebuilt,
        })
    return out


def _track_record() -> dict | None:
    """The model's own win/loss call against real completed games.

    Served whole, headline and pre-tip subset both, because two call sites read
    it for two different questions: `_record()` takes the `pre_tip` sub-record
    (its block is labelled "Picks made before tip-off") and nothing else may.
    See services/hub_service.compute_track_record for which picks count.
    """
    # include_picks=False: the warmed summary; facts never reads per-pick rows.
    for row in hub_service.compute_track_record(_db_path(), _schedule(), include_picks=False):
        if getattr(row, "market", None) == "game_outcome":
            return row.model_dump() if hasattr(row, "model_dump") else dict(row)
    return None


# --- helpers ------------------------------------------------------------

def _num(value: Any) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return None if number != number else number


def _iso_utc(value: Any) -> str:
    if not value:
        return ""
    stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _as_utc(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def _tip_off(game: dict) -> datetime | None:
    """The site's own cutoff: tip_off when known, else noon Eastern on the
    game date (timing.pick_cutoff)."""
    try:
        return pick_cutoff(game)
    except (KeyError, TypeError, ValueError):
        return _as_utc(game.get("tip_off"))


def _status(game: dict, now: datetime) -> str:
    if game.get("completed") or (game.get("home_pts") is not None and game.get("away_pts") is not None):
        return "final"
    tip = _tip_off(game)
    return "live" if tip is not None and tip <= now else "upcoming"


def _favourite(home_team: str, away_team: str, home_prob: Any) -> dict | None:
    home = _num(home_prob)
    if home is None:
        return None
    # Home wins a 50/50 tie, matching the site's favourite()/pickWon rule.
    if home >= 0.5:
        return {"label": home_team, "prob": home}
    return {"label": away_team, "prob": 1.0 - home}


def _margin_line(home_team: str, away_team: str, home_prob: float, margin: float) -> str:
    """Port of frontend/src/lib/pick.ts marginLine: the projected margin is
    written so it can never contradict the pick. The win and margin numbers
    come from separate models, so when they point at different teams — or
    the margin rounds to nothing — this says 'Toss-up' rather than printing
    'BOS to win' beside 'MIA by 0.6'."""
    pick_team = home_team if home_prob >= 0.5 else away_team
    team = home_team if margin >= 0 else away_team
    value = abs(margin)
    if team == pick_team and value >= 0.5:
        return f"{team} by {value:.1f}"
    return "Toss-up"


def _line_from_market(row: Any, team: str, market: str | None = None) -> str | None:
    """A pre-tip market row's own line, written the way a bettor reads it.

    A spread is signed and team-attributed ('BOS -3.5'); a total is neither
    ('Over 224.5'). Reusing the spread wording for a totals row would render
    'Over +224.5', which is not a line anyone would say.
    """
    point = _num(row["point"])
    if point is None:
        return None
    number = f"{abs(point):.0f}" if float(point).is_integer() else f"{abs(point):.1f}"
    if (market or row["market"]) == "totals":
        return f"{team} {number}"
    if point == 0:
        return f"{team} PK"
    return f"{team} {'-' if point < 0 else '+'}{number}"


def _market_line(game: dict, market: str, default_team: str | None) -> str | None:
    """The newest pre-tip row's line for this market. Rows made after tip-off
    are ignored: quoting a post-tip line for a started game would be exactly
    the kind of hindsight this bundle exists to avoid."""
    best = None
    for row in _market_rows(game["game_id"]):
        if row["market"] != market or not made_before_tip(row["created_at"], game):
            continue
        if best is None or row["created_at"] > best["created_at"]:
            best = row
    if best is None:
        return None
    team = default_team or best["selection"]
    return _line_from_market(best, team)


def _markets(game: dict, prediction: dict | None) -> list[dict]:
    home_team, away_team = game["home_team"], game["away_team"]
    out: list[dict] = []
    if prediction is None:
        return out

    home_prob = _num(prediction.get("home_win_prob"))
    if home_prob is not None:
        out.append({
            "market": "moneyline",
            "model": {home_team: home_prob, away_team: 1.0 - home_prob},
        })

    margin = _num(prediction.get("predicted_margin"))
    if margin is not None and home_prob is not None:
        pick = _favourite(home_team, away_team, home_prob)
        market: dict[str, Any] = {
            "market": "spread",
            "model_margin": margin,
            "line": _margin_line(home_team, away_team, home_prob, margin),
        }
        quoted = _market_line(game, "spread", pick["label"] if pick else home_team)
        if quoted is not None:
            market["market_line"] = quoted
        out.append(market)

    total = _num(prediction.get("predicted_total"))
    if total is not None:
        market = {"market": "total", "model_total": total}
        quoted = _market_line(game, "totals", None)
        if quoted is not None:
            # `market_line` in every market, so the panel reads one key for the
            # quoted book line. `line` is reserved for the model's own wording
            # (the spread's marginLine), which is a different thing.
            market["market_line"] = quoted
        out.append(market)
    return out


def _players(game_id: str, teams: set[str]) -> list[dict]:
    # The id is passed, never kept in module state: sync endpoints run in a
    # thread pool, and a shared "current game" let one request quote
    # another game's players.
    rows = [r for r in _player_rows(game_id) if not r["rebuilt"]]
    rows.sort(key=lambda r: _num(r.get("predicted_value")) or 0.0, reverse=True)
    out = []
    for row in rows[:3]:
        value = _num(row.get("predicted_value"))
        stat_name = str(row.get("stat") or "").replace("_", " ")
        out.append({
            "name": row.get("player_name"),
            "team": row.get("team") if row.get("team") in teams else None,
            "projection": f"{value:.1f} {stat_name}" if value is not None else stat_name,
        })
    return out




def _context(game: dict, schedule: list[dict], pick: dict | None = None) -> dict:
    """Rest, back-to-back and the four-factors rank duels.

    Rest and back-to-back come from the schedule and only when it already
    carries them. The duels are computed here from box scores, because there is
    nowhere else for them to come from: the schedule repository keeps only
    scores, so `_box_score_history` re-reads the box fields.
    """
    context: dict[str, Any] = {}
    home_rest = game.get("home_rest_days")
    away_rest = game.get("away_rest_days")
    if home_rest is not None and away_rest is not None:
        context["rest"] = f"Rest {home_rest} v {away_rest} days"
    if game.get("home_back_to_back") is not None:
        context["back_to_back"] = bool(game.get("home_back_to_back") or game.get("away_back_to_back"))

    # The duels are the form as it stood BEFORE the game, and the window is
    # built from the games before the game's own date -- so the game itself is
    # not in it, and a finished game's duels are the form it was won or lost
    # on. A finished game used to answer with no duels at all, which left the
    # summary of a played game with nothing to read.
    home, away = game["home_team"], game["away_team"]
    pick_side = None
    if pick:
        # The duel's `toward` is "home"/"away", so the pick has to be read as
        # a side rather than as the team name `_favourite` returns.
        pick_side = "home" if pick.get("label") == home else "away" if pick.get("label") == away else None
    try:
        matchups = _matchup_rows(home, away, game["game_date"], pick_side)
    except Exception:
        # A duel is an enhancement on a game page, and the page has to
        # survive its absence -- the same rule the signals endpoint follows.
        logger.exception("matchup duels unavailable for %s", game.get("game_id"))
        matchups = []
    if matchups:
        context["matchups"] = matchups
    return context


def _record() -> dict | None:
    """The PRE-TIP record, under a label that says so.

    Since 2026-10-01 the track record's headline counts every recorded pick,
    including ones the model made after tip-off (`track-record-counts-every-
    pick`, merged as predictor-hub #66). So this must read the `pre_tip`
    sub-record, not the headline: the number on this block is labelled "Picks
    made before tip-off", and putting an all-picks figure under that label is
    exactly the mislabelling the spec still forbids ("nothing computed after
    the start may be labelled 'made before kickoff'").

    The pre-tip subset is what this block showed before the rule changed, so
    the figures in the explainer are unchanged. A payload with no `pre_tip` at
    all yields None rather than a mislabelled record -- an omission is
    recoverable, a wrong label is not.
    """
    row = _track_record()
    if not row:
        return None
    before_tip = row.get("pre_tip")
    if not isinstance(before_tip, dict):
        return None
    settled = int(before_tip.get("total_predictions") or 0)
    if settled <= 0:
        return None
    return {
        "label": "Picks made before tip-off",
        "hits": int(before_tip.get("correct_predictions") or 0),
        "settled": settled,
    }


def _result(game: dict, status: str, pick_timing: str, home_prob: Any) -> dict | None:
    if status != "final":
        return None
    home_pts = _num(game.get("home_pts"))
    away_pts = _num(game.get("away_pts"))
    if home_pts is None or away_pts is None:
        return None
    result: dict[str, Any] = {"score": f"{game['home_team']} {home_pts:.0f}-{away_pts:.0f}"}
    if pick_timing != "pre_kickoff":
        return result
    probability = _num(home_prob)
    if probability is None:
        return result
    # The site's own rule: home at >= 50% is the pick.
    result["pick_won"] = bool((probability >= 0.5) == (home_pts > away_pts))
    return result


@router.get("/facts/upcoming")
def get_facts_upcoming(hours: int = 72) -> dict:
    """Ids of games tipping off within the window, for pre-generation."""
    if hours < 0:
        raise HTTPException(status_code=422, detail="hours must be >= 0")
    now = _now()
    cutoff = now + timedelta(hours=hours)
    ids = []
    for game in _schedule():
        tip = _tip_off(game)
        if tip is None or tip <= now or tip > cutoff:
            continue
        game_id = game.get("game_id")
        if game_id and str(game_id) not in ids:
            ids.append(str(game_id))
    return {"ids": ids}


@router.get("/facts/{game_id}")
def get_facts(game_id: str) -> dict:
    now = _now()
    schedule = _schedule()
    game = get_game(schedule, game_id)
    if game is None:
        raise HTTPException(status_code=404, detail=f"Unknown game_id: {game_id}")

    home_team, away_team = game["home_team"], game["away_team"]
    status = _status(game, now)
    started = status in ("live", "final")

    rows = _predictions(game_id)
    pre_tip = latest_pre_tip(rows, game) if rows else None
    chosen = pre_tip
    if chosen is None and rows and not started:
        # An upcoming game can still show today's newest read.
        chosen = max(rows, key=lambda r: r["created_at"])

    pick = _favourite(home_team, away_team, chosen["home_win_prob"]) if chosen is not None else None
    if pick is None:
        pick_timing = "none"
    elif pre_tip is not None:
        pick_timing = "pre_kickoff"
    else:
        pick_timing = "rebuilt"

    prediction = dict(chosen) if chosen is not None else None
    home_prob = prediction.get("home_win_prob") if prediction else None

    return {
        "sport": "nba",
        "id": str(game_id),
        "title": f"{away_team} at {home_team}",
        "starts_at": _iso_utc(_tip_off(game)),
        "status": status,
        "pick_timing": pick_timing,
        "pick": pick,
        "markets": [] if (started and chosen is None) else _markets(game, prediction),
        "drivers": [],
        "context": _context(game, schedule, pick=pick),
        "players": _players(str(game_id), {home_team, away_team}),
        "record": _record(),
        "result": _result(game, status, pick_timing, home_prob),
    }
