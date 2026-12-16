from __future__ import annotations

import datetime as dt
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from speediance_mcp import report
from speediance_mcp.archive import ARCHIVE_ENV, Archive
from speediance_mcp.tools.archive_tools import sync_archive
from tests import fixtures as fx
from tests.helpers import make_app
from tests.test_axiom import STAMPED
from tests.test_reps import CTT_REPS

D = dt.date


class TestPieces(unittest.TestCase):
    def test_level_thresholds_grow_quadratically(self):
        self.assertEqual(report.level(0), (1, 0, 25))
        self.assertEqual(report.level(24.9), (1, 0, 25))
        self.assertEqual(report.level(25), (2, 25, 100))
        self.assertEqual(report.level(1970), (9, 1600, 2025))

    def test_streaks(self):
        days = [D(2026, 12, 1), D(2026, 12, 2), D(2026, 12, 3), D(2026, 12, 5), D(2026, 12, 6)]
        self.assertEqual(report.streaks(days, D(2026, 12, 6)), (2, 3))
        self.assertEqual(report.streaks(days, D(2026, 12, 7)), (2, 3))  # today isn't over yet
        self.assertEqual(report.streaks(days, D(2026, 12, 8)), (0, 3))
        self.assertEqual(report.streaks([], D(2026, 12, 8)), (0, 0))

    def test_max_hr_from_the_birthday(self):
        self.assertEqual(report.max_hr({"birthday": "1983-08-29 18:00:00"}, D(2026, 12, 6)), 177)
        self.assertEqual(report.max_hr({}, D(2026, 12, 6)), 177)

    def test_anchor_and_alternating_moves_are_unreliable_for_balance(self):
        dead_bug = [{"reps": 10, "ghost_reps": 2, "incomplete_side_reps": 4},
                    {"reps": 10, "incomplete_side_reps": 8}]
        # One rough set (40%) doesn't condemn a real lift whose other sets are clean.
        close_grip = [{"reps": 10, "partial_reps": 3, "incomplete_side_reps": 1}, {"reps": 10}, {"reps": 10}]
        self.assertTrue(report.unreliable_cables(dead_bug))
        self.assertFalse(report.unreliable_cables(close_grip))
        self.assertFalse(report.unreliable_cables([]))

    def test_strength_levels_against_bodyweight(self):
        when = dt.datetime(2026, 12, 9, 20, 0)
        sets = [{"group_id": 116, "est_1rm": 66.7, "_local": when},
                {"group_id": 57, "est_1rm": 124.0, "_local": when},
                {"group_id": 536, "est_1rm": 50.0, "_local": when - dt.timedelta(days=60)},  # too old
                {"group_id": 999, "est_1rm": 80.0, "_local": when}]  # not a standard lift
        rows = {r["lift"]: r for r in report.strength_levels(sets, 95.0, 0, D(2026, 12, 10))}
        self.assertEqual(set(rows), {"Bench press", "Squat"})
        self.assertEqual(rows["Bench press"]["level"], "Beginner")
        self.assertEqual(rows["Bench press"]["next"][0], "Novice")
        self.assertAlmostEqual(rows["Bench press"]["next"][1], 0.85 * 95)
        self.assertAlmostEqual(rows["Bench press"]["progress"], (66.7 / 95 - 0.6) / 0.25)
        self.assertAlmostEqual(rows["Bench press"]["to_go"], 0.85 * 95 - 66.7)
        self.assertEqual(rows["Squat"]["level"], "Novice")
        self.assertAlmostEqual(rows["Squat"]["progress"], (124 / 95 - 1.1) / 0.4)
        below = report.strength_levels([{"group_id": 116, "est_1rm": 28.5, "_local": when}], 95.0, 0, D(2026, 12, 10))
        self.assertEqual(below[0]["level"], "Below beginner")
        self.assertAlmostEqual(below[0]["progress"], 0.5)  # counted from zero up to beginner
        self.assertEqual(report.strength_levels(sets, 95.0, 1, D(2026, 12, 10)), [])  # no women's table yet
        self.assertEqual(report.strength_levels(sets, None, 0, D(2026, 12, 10)), [])

    def test_ticks_cover_the_range(self):
        ticks = report._ticks(57, 68)
        self.assertLessEqual(ticks[0], 57)
        self.assertGreaterEqual(ticks[-1], 68)


class TestReport(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(self.dir, True))

    def archive(self):
        archive = Archive(self.dir / "archive.db")
        self.addCleanup(archive.close)
        return archive

    def store(self, archive, tid, start, detail=STAMPED, title="Block A – Push"):
        stamp = int(dt.datetime.fromisoformat(start).replace(tzinfo=dt.timezone.utc).timestamp())
        archive.store_session({"trainingId": tid, "title": title, "type": 5, "startTime": start,
                               "startTimestamp": stamp, "trainingTime": 1200, "totalCapacity": 900.0},
                              detail=detail, unit="kg")

    def test_empty_archive_still_builds(self):
        page = report.build(self.archive().db, today=D(2026, 12, 6), tz=dt.timezone.utc)
        self.assertIn("Level 1", page)
        self.assertIn("No data yet.", page)

    def test_report_covers_every_session_and_escapes_names(self):
        archive = self.archive()
        self.store(archive, 1, "2026-12-05 10:00:00", detail=CTT_REPS, title="Block <A>")
        self.store(archive, 2, "2026-12-06 10:00:00")
        archive.store_snapshot(report.MUSCLES_SNAPSHOT, "2026-12-06",
                               {"536": {"bodyPart": "Shoulders", "muscle": "Front Delts"}})
        data = report.summarize(report.load(archive.db, tz=dt.timezone.utc), D(2026, 12, 6))
        self.assertEqual(len(data["days"]), 2)
        self.assertEqual(data["streak"], 2)
        self.assertEqual([(m["part"], m["now"]) for m in data["muscles"]], [("Shoulders", 4)])
        # One record per exercise per day at most: the first day is the baseline.
        per_day = {(p["when"].date(), p["exercise"]) for p in data["prs"]}
        self.assertEqual(len(per_day), len(data["prs"]))
        page = report.render(data, generated=dt.datetime(2026, 12, 6, 20, 0))
        self.assertIn("Block &lt;A&gt;", page)
        self.assertNotIn("Block <A>", page)
        self.assertIn(data["lifts"][0]["name"], page)

    def test_write_replaces_the_file_atomically(self):
        target = self.dir / "nas" / "training-report.html"
        target.parent.mkdir()
        target.write_text("old")
        report.write(self.archive().db, target, today=D(2026, 12, 6))
        self.assertTrue(target.read_text().startswith("<!doctype html>"))
        self.assertFalse(target.with_suffix(".tmp").exists())


class TestSyncWritesReport(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(self.dir, True))
        patcher = mock.patch.dict(os.environ, {ARCHIVE_ENV: str(self.dir / "nas" / "archive.db")})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_sync_rebuilds_the_report_next_to_the_archive(self):
        routes = fx.standard_routes()
        routes[("GET", fx.DETAIL + "cttTrainingInfoDetail/5001")] = CTT_REPS
        app, _ = make_app(self, routes)
        got = sync_archive(app)
        self.assertEqual(got["report"], str(self.dir / "nas" / "training-report.html"))
        self.assertIn("Training report", Path(got["report"]).read_text())
        conn = sqlite3.connect(self.dir / "nas" / "archive.db")
        try:
            kinds = {r[0] for r in conn.execute("SELECT kind FROM snapshots")}
        finally:
            conn.close()
        self.assertIn(report.MUSCLES_SNAPSHOT, kinds)

    def test_a_report_failure_never_fails_the_sync(self):
        routes = fx.standard_routes()
        app, _ = make_app(self, routes)
        with mock.patch.object(report, "build", side_effect=RuntimeError("boom")):
            got = sync_archive(app)
        self.assertEqual(got["report"], {"error": "RuntimeError: boom"})
        self.assertEqual(got["failed"], [])
