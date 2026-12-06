"""A local archive of everything Speediance holds about the user's training.

Speediance is the only copy of the training record, and nothing promises it keeps it. The archive
copies every session into a SQLite file the user chooses (`SPEEDIANCE_MCP_ARCHIVE`, e.g. a folder that
is backed up), and never deletes from it:

- `sessions`: one row per history record, with the API responses VERBATIM (history record, detail,
  summary, heart rate). These are the source of truth: anything derived below can be rebuilt from
  them if the parsing improves.
- `sets` and `reps`: the parsed set log and per-rep cable telemetry (range of motion and speed per
  cable, power, duration, load), for querying progress without re-parsing JSON.
- `snapshots`: the profile and body metrics, once per day synced, for bodyweight and lifetime trends.

A finished session doesn't change, so a sync only fetches sessions it hasn't archived (full=True
refetches all). The file uses SQLite's default rollback journal, not WAL, so a backup of the folder
always sees one self-contained file. Each sync also refreshes `coaching-memory.db` next to it: a copy of
the MCP's own database (facts, preferences, saved 1RMs, off-machine log).
"""

from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
from pathlib import Path
from typing import Any, Callable

ARCHIVE_ENV = "SPEEDIANCE_MCP_ARCHIVE"
MEMORY_COPY = "coaching-memory.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
  training_id INTEGER PRIMARY KEY,
  day TEXT NOT NULL,
  start_time TEXT,
  type INTEGER,
  title TEXT,
  minutes REAL,
  volume REAL,
  calories REAL,
  route TEXT,
  record_json TEXT NOT NULL,
  detail_json TEXT,
  summary_json TEXT,
  heart_rate_json TEXT,
  unit TEXT,
  archived_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS sessions_day ON sessions (day);
CREATE TABLE IF NOT EXISTS sets (
  training_id INTEGER NOT NULL,
  exercise_index INTEGER NOT NULL,
  exercise TEXT NOT NULL,
  group_id INTEGER,
  set_index INTEGER NOT NULL,
  reps INTEGER,
  target_reps INTEGER,
  seconds REAL,
  weight REAL,
  side INTEGER,
  max_heart_rate REAL,
  PRIMARY KEY (training_id, exercise_index, set_index)
);
CREATE TABLE IF NOT EXISTS reps (
  training_id INTEGER NOT NULL,
  exercise_index INTEGER NOT NULL,
  set_index INTEGER NOT NULL,
  rep INTEGER NOT NULL,
  weight REAL,
  left_cm REAL,
  right_cm REAL,
  left_speed REAL,
  right_speed REAL,
  power_w REAL,
  seconds REAL,
  flags TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (training_id, exercise_index, set_index, rep)
);
CREATE TABLE IF NOT EXISTS snapshots (
  kind TEXT NOT NULL,
  day TEXT NOT NULL,
  json TEXT NOT NULL,
  PRIMARY KEY (kind, day)
);
"""


def archive_path(home: Path) -> Path:
    """Where the archive lives: $SPEEDIANCE_MCP_ARCHIVE (a file path), else archive.db in the data dir."""
    override = os.environ.get(ARCHIVE_ENV)
    return Path(override).expanduser() if override else Path(home) / "archive.db"


def _dumps(value) -> str | None:
    return None if value is None else json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class Archive:
    def __init__(self, path: Path, *, now: Callable[[], dt.datetime] | None = None):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._now = now or (lambda: dt.datetime.now(dt.timezone.utc))
        self._db = sqlite3.connect(str(self.path), check_same_thread=False, timeout=10)
        self._db.executescript(SCHEMA)
        self._db.commit()

    @property
    def db(self) -> sqlite3.Connection:
        return self._db

    def close(self) -> None:
        self._db.close()

    def archived_ids(self) -> set[int]:
        return {row[0] for row in self._db.execute("SELECT training_id FROM sessions")}

    def has_detail(self, training_id) -> bool:
        row = self._db.execute("SELECT detail_json IS NOT NULL FROM sessions WHERE training_id = ?",
                               (int(training_id),)).fetchone()
        return bool(row and row[0])

    def counts(self) -> dict:
        one = lambda sql: self._db.execute(sql).fetchone()[0]  # noqa: E731
        return {"sessions": one("SELECT COUNT(*) FROM sessions"), "sets": one("SELECT COUNT(*) FROM sets"),
                "reps": one("SELECT COUNT(*) FROM reps"),
                "firstDay": one("SELECT MIN(day) FROM sessions"), "lastDay": one("SELECT MAX(day) FROM sessions")}

    def store_session(self, record: dict, *, route: str | None = None, detail: Any = None, summary: Any = None,
                      heart_rate: Any = None, exercises: list[dict] | None = None, unit: str | None = None) -> None:
        """Write one session and its parsed sets and reps, replacing any earlier copy, in one transaction."""
        tid = int(record["trainingId"])
        start = str(record.get("startTime") or "")
        with self._db:
            self._db.execute(
                "INSERT OR REPLACE INTO sessions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (tid, start[:10], start or None, record.get("type"), record.get("title"),
                 round((record.get("trainingTime") or 0) / 60, 1), record.get("totalCapacity"),
                 record.get("calorie"), route, _dumps(record), _dumps(detail), _dumps(summary),
                 _dumps(heart_rate), unit, self._now().isoformat(timespec="seconds")))
            self._db.execute("DELETE FROM sets WHERE training_id = ?", (tid,))
            self._db.execute("DELETE FROM reps WHERE training_id = ?", (tid,))
            for e, ex in enumerate(exercises or []):
                for entry in ex.get("setLog") or []:
                    self._db.execute("INSERT OR REPLACE INTO sets VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                                     (tid, e, ex.get("name") or "", ex.get("groupId"), entry.get("setIndex"),
                                      entry.get("reps"), entry.get("targetReps"), entry.get("seconds"),
                                      entry.get("weight"), entry.get("side"), entry.get("maxHeartRate")))
                for analysed in ex.get("repAnalysis") or []:
                    for rep in analysed.get("reps") or []:
                        rom, speed = rep.get("romCm") or {}, rep.get("speed") or {}
                        self._db.execute(
                            "INSERT OR REPLACE INTO reps VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                            (tid, e, analysed.get("setIndex"), rep.get("rep"), rep.get("weight"),
                             rom.get("left"), rom.get("right"), speed.get("left"), speed.get("right"),
                             rep.get("powerW"), rep.get("seconds"), ",".join(rep.get("flags") or [])))

    def store_snapshot(self, kind: str, day: str, value) -> None:
        with self._db:
            self._db.execute("INSERT OR REPLACE INTO snapshots VALUES (?,?,?)", (kind, day, _dumps(value)))


def copy_database(source: Path, target: Path) -> bool:
    """A consistent copy of a live SQLite database (VACUUM INTO), swapped in atomically."""
    if not Path(source).exists():
        return False
    tmp = Path(target).with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    conn = sqlite3.connect(str(source))
    try:
        conn.execute("VACUUM INTO ?", (str(tmp),))
    finally:
        conn.close()
    os.replace(tmp, target)
    return True
