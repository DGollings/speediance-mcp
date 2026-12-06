from __future__ import annotations

import httpx2

from .. import axiom, report
from ..archive import MEMORY_COPY, Archive, archive_path, copy_database
from ..speediance.client import SpeedianceError
from ..speediance.parsing import find_uuid
from ..speediance.routes import FREE_ROUTE, MANUAL_TYPE, SUMMARY_ROUTES
from ._common import is_health_import, library_items, session_exercises


def sync_archive(app, full: bool = False) -> dict:
    """Copy every session Speediance holds into the user's local archive (a SQLite file, see `path`):
    the raw API responses verbatim plus every set and every rep's cable telemetry, and a daily snapshot
    of the profile and body metrics. Only sessions not yet archived are fetched; full=true refetches all.
    It never deletes from the archive. Run it after reviewing a session so the archive stays current.
    When Axiom is configured (axiom.json in the data dir), new sessions and body measurements are also
    sent to the Axiom dataset as session / exercise / set / rep / hr / body events (`axiom` in the reply).
    Each sync also rebuilds `training-report.html` next to the archive (`report` in the reply): an
    all-time HTML report (level, streaks, calendar, estimated 1RM per lift, weekly volume and effort,
    sets per body part, left/right balance, heart rate, bodyweight, trophies, records) that opens in any
    browser without a server. A session that fails to fetch is listed under `failed` and retried on the next sync. Keyed on
    trainingId, so re-running is idempotent; a full sync never replaces an archived session's detail with
    an empty answer (listed under keptOlderCopy)."""
    archive = Archive(archive_path(app.home))
    try:
        index = app.api.history_index(refresh=True)
        have = set() if full else archive.archived_ids()
        added, failed, kept = [], [], []
        for tid in sorted(index):
            if tid in have:
                continue
            record = index[tid]
            try:
                if not _archive_one(app, archive, record):
                    kept.append(tid)
                    continue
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
        try:
            muscles = axiom.muscle_map(library_items(app))
            archive.store_snapshot(report.MUSCLES_SNAPSHOT, today, muscles)
        except SpeedianceError:
            muscles = {}
        result = {"path": str(archive.path), "added": added, "failed": failed, "keptOlderCopy": kept,
                  "snapshots": snapshots,
                  "coachingMemoryCopy": str(memory_copy) if copied else None, "totals": archive.counts()}
        result["report"] = _write_report(archive)
        config = axiom.settings(app.home)
        if config:
            result["axiom"] = _export_to_axiom(app, archive, config, muscles)
        return result
    finally:
        archive.close()


def _write_report(archive: Archive) -> str | dict:
    """Rebuild training-report.html next to the archive; a report bug must never fail the sync."""
    try:
        return str(report.write(archive.db, archive.path.parent / report.REPORT_FILE))
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"}


def _export_to_axiom(app, archive: Archive, config: dict, muscles: dict) -> dict:
    http = httpx2.Client(timeout=60, transport=getattr(app, "_axiom_transport", None))
    try:
        return axiom.export(archive.db, axiom.AxiomSink(config, http), muscles)
    except (axiom.AxiomError, httpx2.HTTPError) as exc:
        return {"error": str(exc), "note": "The archive is complete; what didn't reach Axiom is sent next sync."}
    finally:
        http.close()


def _archive_one(app, archive: Archive, record: dict) -> bool:
    """Archive one session; False when Speediance now returns no detail for a session the archive
    already holds in full, so a later full sync can never overwrite good data with an empty answer."""
    unit = app.api.unit
    if is_health_import(record) or record.get("type") == MANUAL_TYPE:
        # Phone-health imports and the app's manual log hold nothing beyond the record itself.
        archive.store_session(record, unit=unit)
        return True
    route, payload = app.api.session_payload(record)
    if not payload and archive.has_detail(record["trainingId"]):
        return False
    summary = payload if route == FREE_ROUTE else (
        app.api.session_summary(route, record["trainingId"]) if route in SUMMARY_ROUTES else None)
    uuid = find_uuid(route, payload)
    heart_rate = app.api.heart_rate(uuid) if uuid else None
    exercises = session_exercises(app, route, payload, record["trainingId"], reps=True,
                                  rep_detail=True)["exercises"] if payload else []
    archive.store_session(record, route=route, detail=payload, summary=summary, heart_rate=heart_rate,
                          exercises=exercises, unit=unit)
    return True
