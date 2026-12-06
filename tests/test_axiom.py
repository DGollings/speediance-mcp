from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx2

from speediance_mcp import axiom
from speediance_mcp.archive import ARCHIVE_ENV
from speediance_mcp.tools.archive_tools import sync_archive
from tests import fixtures as fx
from tests.helpers import make_app
from tests.test_reps import CTT_REPS

STAMPED = json.loads(json.dumps(CTT_REPS))
STAMPED[0]["finishedReps"][0]["trainingInfoDetail"]["leftTimestamps"] = [1796567375525 + i * 2000 for i in range(10)]


def row(detail=STAMPED, heart=None):
    record = {"trainingId": 5001, "title": "Block A – Push", "type": 5, "startTimestamp": 1796567231,
              "trainingTime": 1200, "totalCapacity": 900.0, "calorie": 80}
    return {"record_json": json.dumps(record), "detail_json": json.dumps(detail), "summary_json": json.dumps({"rpe": 7}),
            "heart_rate_json": json.dumps(heart) if heart else None, "start_time": "2026-12-06 15:27:11", "unit": "kg"}


class TestEvents(unittest.TestCase):
    def test_session_exercise_set_rep_and_hr_events(self):
        heart = {"avgHeartRate": 96, "maxHeartRate": 119, "heartRates": [{"heartRate": 80, "time": 1796567300}]}
        events = axiom.session_events(row(heart=heart), {536: {"bodyPart": "Shoulders", "muscle": "Front Delts",
                                                               "muscles": "Front Delts"}})
        kinds = [e["kind"] for e in events]
        self.assertEqual(kinds.count("set"), 2)
        self.assertEqual(kinds.count("rep"), 20)
        self.assertEqual(kinds.count("hr"), 1)
        session = next(e for e in events if e["kind"] == "session")
        self.assertEqual((session["block"], session["sets"], session["reps"], session["rpe"]), ("A", 2, 20, 7))
        first = next(e for e in events if e["kind"] == "rep")
        # Reps sit at the moment they were done, from the cable timestamps.
        self.assertEqual(first["_time"], "2026-12-06T14:29:35.525+00:00")
        self.assertTrue(first["ghost"])
        set1 = next(e for e in events if e["kind"] == "set")
        # The ghost rep doesn't count towards the estimated 1RM: 22 kg x 9.
        self.assertEqual((set1["real_reps"], set1["est_1rm"], set1["muscle"]), (9, 28.6, "Front Delts"))
        self.assertEqual(len({e["event_id"] for e in events}), len(events))
        self.assertFalse(any(v is None for e in events for v in e.values()))

    def test_body_events(self):
        got = axiom.body_events({"weight": {"value": 95.0, "createTimestamp": 1796412449,
                                            "trendList": [{"createTimestamp": 1796412449, "val": 95.0}]},
                                 "bodyFatPercent": {"type": 3}})
        self.assertEqual(got, [{"_time": "2026-12-04T19:27:29.000+00:00", "kind": "body", "metric": "weight",
                                "value": 95.0, "event_id": "body:weight:2026-12-04:95"}])
        # A live figure re-stamped on every request is still one measurement per day and value.
        restamped = [axiom.body_events({"aiDietaryIntake": {"value": 2533.4, "createTimestamp": t}})[0]["event_id"]
                     for t in (1796575301, 1796575315)]
        self.assertEqual(restamped[0], restamped[1])


class TestSettings(unittest.TestCase):
    def test_file_next_to_the_credentials_and_env_wins(self):
        home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, home, True)
        self.assertIsNone(axiom.settings(home, env={}))
        path = axiom.save_settings(home, "xaat-1", "lifts")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(axiom.settings(home, env={})["dataset"], "lifts")
        self.assertEqual(axiom.settings(home, env={"AXIOM_TOKEN": "xaat-2"})["token"], "xaat-2")


class TestExport(unittest.TestCase):
    def test_sync_sends_each_session_once(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        patcher = mock.patch.dict(os.environ, {ARCHIVE_ENV: str(tmp / "archive.db")})
        patcher.start()
        self.addCleanup(patcher.stop)
        routes = fx.standard_routes()
        routes[("GET", fx.DETAIL + "cttTrainingInfoDetail/5001")] = CTT_REPS
        app, _ = make_app(self, routes)
        axiom.save_settings(app.home, "xaat-test", "speediance", "https://axiom.test")
        received = []

        def handler(request):
            lines = request.content.decode().splitlines()
            received.append((request.url.path, request.headers["authorization"], [json.loads(x) for x in lines]))
            return httpx2.Response(200, json={"ingested": len(lines), "failed": 0})

        app._axiom_transport = httpx2.MockTransport(handler)
        first = sync_archive(app)["axiom"]
        self.assertIn(5001, first["sessions"])
        self.assertEqual(received[0][:2], ("/v1/ingest/speediance", "Bearer xaat-test"))
        sent = len(received)
        again = sync_archive(app)["axiom"]
        self.assertEqual((again["sessions"], again["events"], len(received)), ([], 0, sent))
        conn = sqlite3.connect(tmp / "archive.db")
        self.assertIn("session:5001", {r[0] for r in conn.execute("SELECT key FROM axiom_exports")})
        conn.close()

    def test_an_axiom_failure_leaves_the_archive_intact_and_retries_later(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        patcher = mock.patch.dict(os.environ, {ARCHIVE_ENV: str(tmp / "archive.db")})
        patcher.start()
        self.addCleanup(patcher.stop)
        app, _ = make_app(self)
        axiom.save_settings(app.home, "xaat-test", "speediance", "https://axiom.test")
        app._axiom_transport = httpx2.MockTransport(lambda r: httpx2.Response(403, json={"message": "no"}))
        got = sync_archive(app)
        self.assertIn("403", got["axiom"]["error"])
        self.assertGreater(got["totals"]["sessions"], 0)


if __name__ == "__main__":
    unittest.main()
