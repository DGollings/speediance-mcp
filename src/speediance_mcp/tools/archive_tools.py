from __future__ import annotations

from ..archive import MEMORY_COPY, Archive, archive_path, copy_database
from ..speediance.client import SpeedianceError
from ..speediance.parsing import find_uuid
from ..speediance.routes import FREE_ROUTE, MANUAL_TYPE, SUMMARY_ROUTES
from ._common import is_health_import, session_exercises


def sync_archive(app, full: bool = False) -> dict:
    """Copy every session Speediance holds into the user's local archive (a SQLite file, see `path`):
    the raw API responses verbatim plus every set and every rep's cable telemetry, and a daily snapshot
    of the profile and body metrics. Only sessions not yet archived are fetched; full=true refetches all.
    It never deletes from the archive. Run it after reviewing a session so the archive stays current.
    A session that fails to fetch is listed under `failed` and retried on the next sync."""
    archive = Archive(archive_path(app.home))
    try:
        index = app.api.history_index(refresh=True)
        have = set() if full else archive.archived_ids()
        added, failed = [], []
        for tid in sorted(index):
            if tid in have:
                continue
            record = index[tid]
            try:
                _archive_one(app, archive, record)
            except SpeedianceError as exc:
                failed.append({"trainingId": tid, "error": str(exc)})
                continue
            added.append({"trainingId": tid, "date": str(record.get("startTime", ""))[:10],
                          "title": record.get("title")})
        today = app.api.today().isoformat()
        snapshots = []
        for kind, fetch in (("profile", app.api.profile), ("bodyMetrics", app.api.body_metrics)):
            try:
                archive.store_snapshot(kind, today, fetch())
                snapshots.append(kind)
            except SpeedianceError:
                pass
        memory_copy = archive.path.parent / MEMORY_COPY
        app.memory  # opens (and so creates) the database before it is copied
        copied = copy_database(app.home / "speediance-mcp.db", memory_copy)
        return {"path": str(archive.path), "added": added, "failed": failed, "snapshots": snapshots,
                "coachingMemoryCopy": str(memory_copy) if copied else None, "totals": archive.counts()}
    finally:
        archive.close()


def _archive_one(app, archive: Archive, record: dict) -> None:
    unit = app.api.unit
    if is_health_import(record) or record.get("type") == MANUAL_TYPE:
        # Phone-health imports and the app's manual log hold nothing beyond the record itself.
        archive.store_session(record, unit=unit)
        return
    route, payload = app.api.session_payload(record)
    summary = payload if route == FREE_ROUTE else (
        app.api.session_summary(route, record["trainingId"]) if route in SUMMARY_ROUTES else None)
    uuid = find_uuid(route, payload)
    heart_rate = app.api.heart_rate(uuid) if uuid else None
    exercises = session_exercises(app, route, payload, record["trainingId"], reps=True,
                                  rep_detail=True)["exercises"] if payload else []
    archive.store_session(record, route=route, detail=payload, summary=summary, heart_rate=heart_rate,
                          exercises=exercises, unit=unit)
