from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from speediance_mcp.archive import ARCHIVE_ENV, archive_path
from speediance_mcp.tools.archive_tools import sync_archive
from tests import fixtures as fx
from tests.helpers import make_app
from tests.test_reps import CTT_REPS


class TestSyncArchive(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.dir, True))
        patcher = mock.patch.dict(os.environ, {ARCHIVE_ENV: str(self.dir / "nas" / "archive.db")})
        patcher.start()
        self.addCleanup(patcher.stop)

    def app(self):
        routes = fx.standard_routes()
        routes[("GET", fx.DETAIL + "cttTrainingInfoDetail/5001")] = CTT_REPS
        return make_app(self, routes)

    def rows(self, sql, *args):
        conn = sqlite3.connect(self.dir / "nas" / "archive.db")
        try:
            return conn.execute(sql, args).fetchall()
        finally:
            conn.close()

    def test_archives_every_session_once_with_raw_payloads_sets_and_reps(self):
        app, fake = self.app()
        got = sync_archive(app)
        self.assertEqual(got["failed"], [])
        self.assertEqual(got["path"], str(self.dir / "nas" / "archive.db"))
        ids = [a["trainingId"] for a in got["added"]]
        self.assertIn(5001, ids)
        self.assertEqual(got["totals"]["sessions"], len(ids))
        # The detail is kept verbatim, so nothing is lost if the parsing improves later.
        raw = self.rows("SELECT detail_json FROM sessions WHERE training_id = 5001")[0][0]
        self.assertEqual(json.loads(raw), CTT_REPS)
        # Every rep of the two worked sets, with per-cable telemetry.
        reps = self.rows("SELECT set_index, rep, left_cm, right_cm, flags FROM reps WHERE training_id = 5001 "
                         "ORDER BY set_index, rep")
        self.assertEqual(len(reps), 20)
        self.assertEqual(reps[0], (1, 1, 2.0, 3.0, "ghost"))
        self.assertEqual(reps[17][4], "right side didn't complete")
        self.assertEqual(self.rows("SELECT COUNT(*) FROM sets WHERE training_id = 5001")[0][0], 2)
        self.assertIn("profile", got["snapshots"])  # the fixtures serve no body-metrics route
        self.assertTrue((self.dir / "nas" / "coaching-memory.db").exists())

        # A second sync fetches nothing it already has.
        before = len(fake.requests)
        again = sync_archive(app)
        self.assertEqual(again["added"], [])
        self.assertFalse([r for r in fake.requests[before:] if "trainingInfo" in r.url.path])
        self.assertEqual(len(sync_archive(app, full=True)["added"]), len(ids))

    def test_memory_copy_holds_the_coaching_facts(self):
        app, _ = self.app()
        app.memory.remember_fact("Sloped shoulders", kind="observation", category="body")
        sync_archive(app)
        conn = sqlite3.connect(self.dir / "nas" / "coaching-memory.db")
        try:
            texts = [r[0] for r in conn.execute("SELECT text FROM curated_facts")]
        finally:
            conn.close()
        self.assertIn("Sloped shoulders", texts)

    def test_a_full_sync_never_overwrites_archived_detail_with_nothing(self):
        app, fake = self.app()
        sync_archive(app)
        fake.routes[("GET", fx.DETAIL + "cttTrainingInfoDetail/5001")] = []
        got = sync_archive(app, full=True)
        self.assertIn(5001, got["keptOlderCopy"])
        raw = self.rows("SELECT detail_json FROM sessions WHERE training_id = 5001")[0][0]
        self.assertEqual(json.loads(raw), CTT_REPS)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM reps WHERE training_id = 5001")[0][0], 20)

    def test_default_path_is_the_data_dir(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(archive_path(Path("/data")), Path("/data/archive.db"))


if __name__ == "__main__":
    unittest.main()
