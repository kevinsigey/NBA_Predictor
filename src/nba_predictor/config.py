import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

_env_project_root = os.environ.get("PROJECT_ROOT")
PROJECT_ROOT = Path(_env_project_root) if _env_project_root else Path(__file__).resolve().parents[2]
DATA_DIR = PROJECT_ROOT / "data"
CACHE_DIR = DATA_DIR / "cache"
CACHE_SUBDIRS = ["odds", "sportsbook", "injuries", "espn"]

TRACKING_DB_PATH = Path(os.environ.get("TRACKING_DB_PATH", str(DATA_DIR / "tracking.db")))
_backup = os.environ.get("TRACKING_DB_BACKUP_PATH")
TRACKING_DB_BACKUP_PATH = Path(_backup) if _backup else None

PUBLIC_MODE = os.environ.get("PUBLIC_MODE", "false").lower() == "true"
PUBLIC_SNAPSHOT_POLL_SECONDS = int(os.environ.get("PUBLIC_SNAPSHOT_POLL_SECONDS", "300"))

BALLDONTLIE_API_KEY = os.environ.get("BALLDONTLIE_API_KEY")
SPORTSBOOK_API_KEY = os.environ.get("SPORTSBOOK_API_KEY")
ODDS_API_KEY = os.environ.get("ODDS_API_KEY")

# Issue #186: calibrate the served win probability. "off" (default) | "beta" | "venn_abers".
# Stays off unless the preregistered ship rule passes; see docs/nba-beta-venn-abers-2026-12.md.
WIN_CALIBRATION = os.environ.get("NBA_WIN_CALIBRATION", "off").strip().lower()


def ensure_cache_dirs() -> None:
    for name in CACHE_SUBDIRS:
        (CACHE_DIR / name).mkdir(parents=True, exist_ok=True)
