"""The VPS refresh, without ESPN. Run by the VPS timer: `python -u -m nba_predictor.pipeline.sync_from_ci`.

ESPN has answered the VPS 403 since 2 Dec 2026, so `refresh_full` died at its first fetch and the site froze:
no results, no retrain, no picks. GitHub Actions can still reach ESPN, so the fetch, retrain and scoring run
there (refresh-data.yml) and this pulls what that run produced:

1. the schedule/hub caches and the models, from main, into the server's volumes;
2. the scored rows, from the `data-latest` release asset, merged into the live tracking DB once per run;
3. the latest committed injury report (collect-injuries.yml), into the ESPN injury cache;

then runs the server-side market passes (Kalshi, sportsbook) when a new run was imported. A pick keeps the
`created_at` it was scored at in CI, so "made before tip-off" means what it always meant.
"""
from __future__ import annotations

import gzip
import io
import json
import os
import shutil
import sqlite3
import tempfile
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from nba_predictor import config

REPO = "kevinsigey/NBA_Predictor"
RAW = f"https://raw.githubusercontent.com/{REPO}/main"
CONTENTS = f"https://api.github.com/repos/{REPO}/contents"
EXPORT_URL = f"https://github.com/{REPO}/releases/download/data-latest/ci_tracking.db.gz"


def _get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "nba-predictor-sync"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read()


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def sync_files(log=print) -> int:
    """Main's schedule, hub caches and models over the server's copies. Returns files written."""
    targets = {"data/cache/schedule/games.json": config.DATA_DIR / "cache" / "schedule" / "games.json"}
    for repo_dir, local_dir in (("data/cache/hub", config.DATA_DIR / "cache" / "hub"), ("models", config.PROJECT_ROOT / "models")):
        for entry in json.loads(_get(f"{CONTENTS}/{repo_dir}?ref=main")):
            if entry["type"] == "file" and not entry["name"].startswith("."):
                targets[entry["path"]] = local_dir / entry["name"]
    for repo_path, local in targets.items():
        _write_atomic(local, _get(f"{RAW}/{repo_path}"))
    log(f"  synced {len(targets)} files from main")
    return len(targets)


def import_rows(export_db: Path, live_db: Path) -> dict[str, int]:
    """Every row of every table in the CI export into the live DB, by column name, minus the surrogate id.
    INSERT OR IGNORE: the unique indexes (outcomes, names) dedupe; snapshot tables are append-only by design."""
    from nba_predictor.tracking import store

    store.init_db(live_db)
    counts: dict[str, int] = {}
    with sqlite3.connect(live_db) as conn:
        conn.execute("ATTACH DATABASE ? AS ext", (str(export_db),))
        tables = [r[0] for r in conn.execute("SELECT name FROM ext.sqlite_master WHERE type='table'")
                  if not r[0].startswith("sqlite_") and r[0] != "export_meta"]
        live = {r[0] for r in conn.execute("SELECT name FROM main.sqlite_master WHERE type='table'")}
        for table in tables:
            if table not in live:
                continue
            ext_cols = [r[1] for r in conn.execute(f'PRAGMA ext.table_info("{table}")')]
            live_cols = {r[1] for r in conn.execute(f'PRAGMA main.table_info("{table}")')}
            cols = ", ".join(f'"{c}"' for c in ext_cols if c != "id" and c in live_cols)
            before = conn.total_changes
            conn.execute(f'INSERT OR IGNORE INTO main."{table}" ({cols}) SELECT {cols} FROM ext."{table}"')
            counts[table] = conn.total_changes - before
        conn.commit()
        conn.execute("DETACH DATABASE ext")
    return counts


def sync_rows(log=print) -> bool:
    """Import the latest CI export once. Returns True when a new run was imported."""
    marker = config.TRACKING_DB_PATH.parent / "ci_import_run.txt"
    with tempfile.TemporaryDirectory() as tmp:
        export = Path(tmp) / "ci_tracking.db"
        with gzip.open(io.BytesIO(_get(EXPORT_URL))) as src, open(export, "wb") as dst:
            shutil.copyfileobj(src, dst)
        with sqlite3.connect(export) as conn:
            run_id = conn.execute("SELECT run_id FROM export_meta").fetchone()[0]
        if marker.exists() and marker.read_text().strip() == str(run_id):
            log(f"  CI run {run_id} already imported")
            return False
        counts = import_rows(export, config.TRACKING_DB_PATH)
    marker.write_text(str(run_id))
    log(f"  imported CI run {run_id}: {counts}")
    return True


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
    summary["files"] = sync_files(log)
    sync_injuries(log)
    summary["imported"] = sync_rows(log)
    if summary["imported"]:
        from nba_predictor.pipeline.refresh_full import run_market_passes

        summary.update(run_market_passes(log))
    return summary


if __name__ == "__main__":
    print(json.dumps(run_sync(), default=str))
