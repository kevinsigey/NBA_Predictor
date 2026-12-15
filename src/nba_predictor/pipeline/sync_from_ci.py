"""The VPS refresh, without ESPN. Run by the VPS timer: `python -u -m nba_predictor.pipeline.sync_from_ci`.

ESPN has answered the VPS 403 since 2 Dec 2026, so `refresh_full` died at its first fetch and the site froze:
no results, no retrain, no picks. GitHub Actions can still reach ESPN, so the fetch, retrain and scoring run
there (refresh-data.yml) and this pulls what that run produced:

1. the schedule/hub caches and the models, at the commit that run pushed, into the server's volumes;
2. the scored rows, from the `data-latest` release asset, merged into the live tracking DB once per run;
3. the latest committed injury report (collect-injuries.yml), into the ESPN injury cache;

then runs the server-side market passes (Kalshi, sportsbook) when a new run was imported -- once a day, the\ncadence `refresh_full` had. A pick keeps the
`created_at` it was scored at in CI, so "made before tip-off" means what it always meant.
"""
from __future__ import annotations

import gzip
import io
import json
import os
import re
import tarfile
import shutil
import sqlite3
import tempfile
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from nba_predictor import config

REPO = "kevinsigey/NBA_Predictor"
RAW_ROOT = f"https://raw.githubusercontent.com/{REPO}"
RAW = f"{RAW_ROOT}/main"
CONTENTS = f"https://api.github.com/repos/{REPO}/contents"
EXPORT_URL = f"https://github.com/{REPO}/releases/download/data-latest/ci_tracking.db.gz"
ESPN_CACHE_URL = f"https://github.com/{REPO}/releases/download/data-latest/espn_cache.tgz"
# Only these names are ever unpacked, flat into the ESPN cache dir: a final game's box scores never
# change, so an existing file is kept; the roster file is replaced.
_BOX_NAME = re.compile(r"^(player_)?boxscore_\d+\.json$")
_ROSTER_NAME = "rosters_current.json"


def _get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "nba-predictor-sync"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read()


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def sync_files(sha: str, log=print) -> int:
    """The schedule, hub caches and models AT THE COMMIT the CI run pushed, so the models always match the rows
    scored with them (main's HEAD may already be a later run, and raw.githubusercontent caches). Everything is
    downloaded before anything is written, so a failed download leaves the server's set as it was."""
    targets = {"data/cache/schedule/games.json": config.DATA_DIR / "cache" / "schedule" / "games.json"}
    for repo_dir, local_dir in (("data/cache/hub", config.DATA_DIR / "cache" / "hub"), ("models", config.PROJECT_ROOT / "models")):
        for entry in json.loads(_get(f"{CONTENTS}/{repo_dir}?ref={sha}")):
            if entry["type"] == "file" and not entry["name"].startswith("."):
                targets[entry["path"]] = local_dir / entry["name"]
    fetched = {local: _get(f"{RAW_ROOT}/{sha}/{repo_path}") for repo_path, local in targets.items()}
    for local, data in fetched.items():
        _write_atomic(local, data)
    log(f"  synced {len(fetched)} files from {sha[:7]}")
    return len(fetched)


# Natural keys of the tables whose rows are facts. Checked explicitly rather than left to the unique indexes:
# a legacy live file may lack an index (store._ensure_unique_indexes leaves it out when old rows conflict).
NATURAL_KEYS = {
    "game_player_outcomes": ("game_id", "player_id", "stat"),
    "value_pick_outcomes": ("game_id", "market", "selection", "bookmaker"),
    "value_closing_lines": ("game_id", "market", "selection", "bookmaker"),
    "player_names": ("player_id",),
}


def import_rows(export_db: Path, live_db: Path, run_id: str, log=print) -> dict[str, int] | None:
    """Every row of the CI export into the live DB, by column name, minus the surrogate id, in ONE transaction
    that also records the run id -- so a crash cannot leave the rows in without the record (a re-import would
    duplicate the append-only snapshot tables). Returns None when this run was already imported.

    A fact already recorded is not re-written; one recorded with a DIFFERENT value is counted and logged, not
    written -- the ingest's rule (recorded outcomes are immutable, store.ConflictingOutcome)."""
    from nba_predictor.tracking import store

    store.init_db(live_db)
    counts: dict[str, int] = {}
    with sqlite3.connect(live_db) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS ci_imports (run_id TEXT PRIMARY KEY, imported_at TEXT)")
        if conn.execute("SELECT 1 FROM ci_imports WHERE run_id = ?", (run_id,)).fetchone():
            return None
        conn.execute("ATTACH DATABASE ? AS ext", (str(export_db),))
        tables = [r[0] for r in conn.execute("SELECT name FROM ext.sqlite_master WHERE type='table'")
                  if not r[0].startswith("sqlite_") and r[0] not in ("export_meta", "ci_imports")]
        live = {r[0] for r in conn.execute("SELECT name FROM main.sqlite_master WHERE type='table'")}
        for table in tables:
            if table not in live:
                continue
            ext_cols = [r[1] for r in conn.execute(f'PRAGMA ext.table_info("{table}")')]
            live_cols = {r[1] for r in conn.execute(f'PRAGMA main.table_info("{table}")')}
            names = [c for c in ext_cols if c != "id" and c in live_cols]
            cols = ", ".join(f'"{c}"' for c in names)
            where = ""
            key = NATURAL_KEYS.get(table)
            if key:
                match = " AND ".join(f'm."{k}" = e."{k}"' for k in key)
                where = f" WHERE NOT EXISTS (SELECT 1 FROM main.\"{table}\" m WHERE {match})"
                if table == "game_player_outcomes":
                    conflicts = conn.execute(
                        f'SELECT COUNT(*) FROM ext."{table}" e JOIN main."{table}" m ON {match} '
                        "WHERE CAST(m.actual_value AS REAL) != CAST(e.actual_value AS REAL)").fetchone()[0]
                    if conflicts:
                        log(f"  WARNING: {conflicts} player outcome(s) disagreed with a value already recorded "
                            "and were NOT written (recorded stays recorded)")
            select = ", ".join(f'e."{c}"' for c in names)
            before = conn.total_changes
            conn.execute(f'INSERT INTO main."{table}" ({cols}) SELECT {select} FROM ext."{table}" e{where}')
            counts[table] = conn.total_changes - before
        conn.execute("INSERT INTO ci_imports VALUES (?, datetime('now'))", (run_id,))
        conn.commit()
        conn.execute("DETACH DATABASE ext")
    return counts


def sync(log=print) -> bool:
    """Pull the latest CI run: its files, then its rows once. Returns True when a new run was imported."""
    with tempfile.TemporaryDirectory() as tmp:
        export = Path(tmp) / "ci_tracking.db"
        with gzip.open(io.BytesIO(_get(EXPORT_URL))) as src, open(export, "wb") as dst:
            shutil.copyfileobj(src, dst)
        with sqlite3.connect(export) as conn:
            run_id, sha = conn.execute("SELECT run_id, sha FROM export_meta").fetchone()
        sync_files(sha, log)
        counts = import_rows(export, config.TRACKING_DB_PATH, str(run_id), log)
    if counts is None:
        log(f"  CI run {run_id} already imported")
        return False
    log(f"  imported CI run {run_id}: {counts}")
    return True


def unpack_espn_cache(tgz: bytes, cache_dir: Path) -> int:
    """The CI runner's box scores and rosters into the server's ESPN cache. Returns files written.
    The props route and the box-score history read final games' box scores from here; the server
    cannot fetch them itself (ESPN answers it 403)."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    written = 0
    with tarfile.open(fileobj=io.BytesIO(tgz), mode="r:gz") as tar:
        for member in tar.getmembers():
            name = member.name
            if not member.isfile() or not (_BOX_NAME.match(name) or name == _ROSTER_NAME):
                continue
            dest = cache_dir / name
            if dest.exists() and name != _ROSTER_NAME:
                continue
            _write_atomic(dest, tar.extractfile(member).read())
            os.utime(dest, (member.mtime, member.mtime))
            written += 1
    return written


def sync_espn_cache(log=print) -> None:
    from nba_predictor.data import espn

    try:
        n = unpack_espn_cache(_get(ESPN_CACHE_URL), espn.ESPN_CACHE_DIR)
    except Exception as exc:  # noqa: BLE001 - the rows and files still sync without it
        log(f"  ESPN cache from CI unavailable: {exc}")
        return
    log(f"  unpacked {n} ESPN cache files from CI")


def injury_rows(lines: list[dict]) -> tuple[list[dict], str]:
    """The latest snapshot in a collected log, in get_injuries' shape, and when it was seen."""
    from nba_predictor.data.espn import _NAME_TO_ABBREVIATION

    seen = max(r["seen_at"] for r in lines)
    rows = [
        {"team": _NAME_TO_ABBREVIATION.get(r.get("team_name", ""), ""), "player_id": r.get("player_id", ""),
         "player_name": r.get("player_name", ""), "status": r.get("status", ""), "dated": r.get("reported_at", "")}
        for r in lines if r["seen_at"] == seen
    ]
    return rows, seen


def sync_injuries(log=print) -> None:
    from nba_predictor.data import espn

    today = datetime.now(timezone.utc).date()
    for day in (today, today - timedelta(days=1)):
        try:
            raw = gzip.decompress(_get(f"{RAW}/data/injuries/nba_injuries_{day.isoformat()}.jsonl.gz"))
        except Exception:  # noqa: BLE001 - today's file may not exist yet
            continue
        lines = [json.loads(line) for line in raw.decode().splitlines() if line.strip()]
        if not lines:
            continue
        rows, seen = injury_rows(lines)
        espn._save_cache("injuries", "current", {"injuries": rows})
        ts = datetime.fromisoformat(seen).timestamp()
        os.utime(espn._cache_path("injuries", "current"), (ts, ts))
        log(f"  injury report seen {seen}: {len(rows)} rows")
        return
    log("  no collected injury report for today or yesterday")


def run_sync(log=print) -> dict:
    summary: dict = {}
    sync_injuries(log)
    sync_espn_cache(log)
    summary["imported"] = sync(log)
    if summary["imported"]:
        from nba_predictor.pipeline.refresh_full import run_market_passes

        summary.update(run_market_passes(log))
    return summary


if __name__ == "__main__":
    print(json.dumps(run_sync(), default=str))
