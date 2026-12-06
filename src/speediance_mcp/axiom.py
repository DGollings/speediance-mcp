"""Mirror the local archive into an Axiom dataset, for dashboards over weeks and months.

Opt-in: put {"token": ..., "dataset": ..., "url": ...} in axiom.json in the data dir (next to the
Speediance credentials, owner-only), or set AXIOM_TOKEN, AXIOM_DATASET and AXIOM_URL, which win. The token
needs ingest rights on the dataset; dataset defaults to "speediance", url to the US edge. Each sync exports what
the archive holds and Axiom doesn't yet, as flat events with a `kind`:

- session: one per session (minutes, volume, calories, heart rate, Speediance's RPE and stimulation)
- exercise: one per exercise in a session (volume, top weight, Speediance's form scores and PB flags)
- set: one per worked set (load, reps, estimated 1RM, velocity loss, effort, range of motion, balance)
- rep: one per rep, at the moment it was done (range of motion, speed and power per cable)
- hr: one per heart-rate sample
- body: one per body measurement (weight, BMI, steps, ...) as Speediance holds them

Axiom only appends, so what was exported is recorded in the archive (`axiom_exports`) and never sent
twice. Every event also carries a deterministic `event_id`, so a duplicate could still be removed in
a query (`summarize arg_max(_time, *) by event_id`).
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
from pathlib import Path
from typing import Any, Callable, Iterable

from .speediance.reps import analyse_set, speediance_scores

TOKEN_ENV, DATASET_ENV, URL_ENV = "AXIOM_TOKEN", "AXIOM_DATASET", "AXIOM_URL"
DEFAULT_DATASET = "speediance"
DEFAULT_URL = "https://us-east-1.aws.edge.axiom.co"
BATCH = 2000

EXPORTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS axiom_exports (
  key TEXT PRIMARY KEY,
  events INTEGER NOT NULL,
  exported_at TEXT NOT NULL
);
"""


CONFIG_FILE = "axiom.json"


def settings(home: Path, env=os.environ) -> dict | None:
    """The Axiom export settings, or None when no token is configured."""
    stored: dict = {}
    path = Path(home) / CONFIG_FILE
    if path.exists():
        try:
            stored = json.loads(path.read_text())
        except (OSError, ValueError):
            stored = {}
    token = env.get(TOKEN_ENV) or stored.get("token")
    if not token:
        return None
    return {"token": token, "dataset": env.get(DATASET_ENV) or stored.get("dataset") or DEFAULT_DATASET,
            "url": (env.get(URL_ENV) or stored.get("url") or DEFAULT_URL).rstrip("/")}


def save_settings(home: Path, token: str, dataset: str = DEFAULT_DATASET, url: str = DEFAULT_URL) -> Path:
    path = Path(home) / CONFIG_FILE
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump({"token": token, "dataset": dataset, "url": url}, fh, indent=2)
    os.chmod(path, 0o600)
    return path


def _iso(epoch_seconds: float) -> str:
    return dt.datetime.fromtimestamp(epoch_seconds, dt.timezone.utc).isoformat(timespec="milliseconds")


def _num(value) -> float | None:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def _at(values, i):
    return values[i] if isinstance(values, list) and i < len(values) else None


def _mean(*values):
    present = [v for v in values if v is not None]
    return round(sum(present) / len(present), 3) if present else None


def block_of(title: str | None) -> str | None:
    match = re.match(r"\s*Block\s+(\w)\b", title or "")
    return match.group(1) if match else None


def epley(weight, reps) -> float | None:
    if not weight or not reps or reps < 1:
        return None
    return round(weight * (1 + reps / 30), 1) if reps > 1 else float(weight)


def session_events(row: dict, muscles: dict[int, dict]) -> list[dict]:
    """Every event for one archived session row (columns of the archive's `sessions` table)."""
    record = json.loads(row["record_json"])
    detail = json.loads(row["detail_json"]) if row.get("detail_json") else None
    summary = json.loads(row["summary_json"]) if row.get("summary_json") else {}
    heart = json.loads(row["heart_rate_json"]) if row.get("heart_rate_json") else None
    tid = int(record["trainingId"])
    start = record.get("startTimestamp") or (summary or {}).get("startTimestamp")
    start_iso = _iso(start) if start else row["start_time"]
    base = {"training_id": tid, "session_title": record.get("title"), "block": block_of(record.get("title")),
            "session_type": record.get("type"), "unit": row.get("unit")}
    events: list[dict] = []

    exercise_count = set_count = rep_count = 0
    for e, raw in enumerate(detail if isinstance(detail, list) else []):
        if not isinstance(raw, dict):
            continue
        group = raw.get("actionLibraryGroupId")
        info = muscles.get(int(group)) if group else None
        ex_base = {**base, "exercise": (raw.get("actionLibraryName") or "").strip(), "exercise_index": e,
                   "group_id": group, "body_part": (info or {}).get("bodyPart"),
                   "muscle": (info or {}).get("muscle"), "muscles": (info or {}).get("muscles")}
        worked = [st for st in raw.get("finishedReps") or []
                  if isinstance(st, dict) and (st.get("finishedCount") or 0) > 0]
        best_1rm = None
        reps_total = 0
        for s, st in enumerate(worked, start=1):
            info_detail = st.get("trainingInfoDetail") or {}
            analysis = analyse_set(info_detail)
            stamps = info_detail.get("leftTimestamps") or info_detail.get("rightTimestamps") or []
            set_time = _iso(stamps[0] / 1000) if stamps else start_iso
            weights = info_detail.get("weights") or []
            weight = _num(max(weights)) if weights else None
            reps = int(st.get("finishedCount") or 0)
            summary_s = (analysis or {}).get("summary") or {}
            real_reps = reps - (summary_s.get("ghostReps") or 0)
            est = epley(weight, real_reps)
            best_1rm = max(filter(None, [best_1rm, est]), default=None)
            reps_total += reps
            balance = summary_s.get("balance") or {}
            events.append({**ex_base, "_time": set_time, "kind": "set", "event_id": f"set:{tid}:{e}:{s}",
                           "set_index": s, "reps": reps, "target_reps": st.get("targetCount"),
                           "real_reps": real_reps, "weight": weight, "volume": _num(st.get("capacity")),
                           "est_1rm": est, "side": st.get("leftRight") or None, "rest_s": st.get("breakTime"),
                           "max_hr": _num(st.get("maxHeartRate")) or None,
                           "velocity_loss_pct": summary_s.get("velocityLossPct"), "effort": summary_s.get("effort"),
                           "start_rom_cm": summary_s.get("startRomCm"), "ghost_reps": summary_s.get("ghostReps"),
                           "partial_reps": summary_s.get("partialReps"),
                           "incomplete_side_reps": summary_s.get("incompleteSideReps"),
                           "rom_diff_pct": balance.get("romDiffPct"), "shorter_side": balance.get("shorterSide"),
                           "speed_diff_pct": balance.get("speedDiffPct")})
            for i, rep in enumerate((analysis or {}).get("reps") or []):
                stamp = _at(stamps, i)
                rom, speed = rep.get("romCm") or {}, rep.get("speed") or {}
                flags = rep.get("flags") or []
                events.append({**ex_base, "_time": _iso(stamp / 1000) if stamp else set_time, "kind": "rep",
                               "event_id": f"rep:{tid}:{e}:{s}:{i + 1}", "set_index": s, "rep": i + 1,
                               "weight": rep.get("weight"),
                               "left_weight": _num(_at(info_detail.get("leftWeights"), i)),
                               "right_weight": _num(_at(info_detail.get("rightWeights"), i)),
                               "left_cm": rom.get("left"), "right_cm": rom.get("right"),
                               "rom_cm": _mean(rom.get("left"), rom.get("right")),
                               "left_speed": speed.get("left"), "right_speed": speed.get("right"),
                               "speed": _mean(speed.get("left"), speed.get("right")),
                               "power_w": rep.get("powerW"), "seconds": rep.get("seconds"),
                               "break_s": _num(_at(info_detail.get("leftBreakTimes"), i)),
                               "flags": ",".join(flags), "ghost": "ghost" in flags, "partial": "partial" in flags,
                               "one_side": any("didn't complete" in f for f in flags)})
        if not worked:
            continue
        exercise_count += 1
        set_count += len(worked)
        rep_count += reps_total
        scores = speediance_scores(raw) or {}
        first = _first_stamp(worked) or start
        events.append({**ex_base, "_time": _iso(first) if first else start_iso,
                       "kind": "exercise", "event_id": f"exercise:{tid}:{e}", "sets": len(worked),
                       "reps": reps_total, "volume": _num(raw.get("totalCapacity")),
                       "top_weight": _num(raw.get("maxWeight")), "best_est_1rm": best_1rm,
                       "pr_weight": raw.get("maxWeightPr") == 1, "pr_volume": raw.get("totalCapacityPr") == 1,
                       "pr_1rm": raw.get("oneRepMaxPr") == 1,
                       **{f"score_{k}": v for k, v in scores.items()}})

    samples = [h for h in (heart or {}).get("heartRates") or [] if isinstance(h, dict) and h.get("time")]
    for h in samples:
        events.append({**base, "_time": _iso(h["time"]), "kind": "hr", "event_id": f"hr:{tid}:{h['time']}",
                       "bpm": h.get("heartRate")})
    events.append({**base, "_time": start_iso, "kind": "session", "event_id": f"session:{tid}",
                   "minutes": round((record.get("trainingTime") or 0) / 60, 1),
                   "volume": _num(record.get("totalCapacity")), "calories": _num(record.get("calorie")),
                   "energy_kj": round((_num(record.get("totalEnergy")) or 0) / 1000, 1) or None,
                   "rpe": summary.get("rpe"), "stimulation": summary.get("stimulation"),
                   "completion_rate": summary.get("completionRate"), "template_code": summary.get("code"),
                   "exercises": exercise_count, "sets": set_count, "reps": rep_count,
                   "avg_hr": (heart or {}).get("avgHeartRate"), "max_hr": (heart or {}).get("maxHeartRate"),
                   "min_hr": (heart or {}).get("minHeartRate"), "hr_samples": len(samples),
                   "health_import": bool(record.get("belongUserHealth"))})
    return [{k: v for k, v in ev.items() if v is not None} for ev in events]


def _first_stamp(worked) -> float | None:
    for st in worked:
        stamps = (st.get("trainingInfoDetail") or {}).get("leftTimestamps") or []
        if stamps:
            return stamps[0] / 1000
    return None


def body_events(metrics: dict) -> list[dict]:
    """One event per measurement in a body-metrics snapshot: every trend point, else the latest value.
    The same value on the same day is one measurement."""
    events = []
    for name, entry in (metrics or {}).items():
        if not isinstance(entry, dict):
            continue
        points = [(p.get("createTimestamp"), p.get("val")) for p in entry.get("trendList") or []
                  if isinstance(p, dict)]
        if not points and entry.get("value") is not None:
            points = [(entry.get("createTimestamp"), entry.get("value"))]
        for stamp, value in points:
            value = _num(value)
            if stamp and value is not None:
                # Keyed on the day and value, not the timestamp: Speediance re-stamps some live
                # figures (aiDietaryIntake) with the time of each request.
                day = _iso(stamp)[:10]
                events.append({"_time": _iso(stamp), "kind": "body", "metric": name, "value": value,
                               "event_id": f"body:{name}:{day}:{value:g}"})
    return events


class AxiomSink:
    def __init__(self, config: dict, http: Any):
        self.config = config
        self.http = http

    def send(self, events: list[dict]) -> int:
        url = f"{self.config['url']}/v1/ingest/{self.config['dataset']}"
        sent = 0
        for i in range(0, len(events), BATCH):
            chunk = events[i:i + BATCH]
            body = "\n".join(json.dumps(ev, ensure_ascii=False) for ev in chunk)
            resp = self.http.post(url, content=body.encode(), headers={
                "Authorization": f"Bearer {self.config['token']}", "Content-Type": "application/x-ndjson"})
            if resp.status_code >= 300:
                raise AxiomError(f"Axiom ingest answered {resp.status_code}: {resp.text[:300]}")
            status = resp.json()
            if status.get("failed"):
                raise AxiomError(f"Axiom rejected {status['failed']} event(s): {status.get('failures', [])[:3]}")
            sent += status.get("ingested", len(chunk))
        return sent


class AxiomError(Exception):
    pass


def export(db, sink: AxiomSink, muscles: dict[int, dict], *, now: Callable[[], dt.datetime] | None = None) -> dict:
    """Send everything in the archive that Axiom doesn't have yet. `db` is the archive's connection."""
    now = now or (lambda: dt.datetime.now(dt.timezone.utc))
    db.executescript(EXPORTS_SCHEMA)
    done = {row[0] for row in db.execute("SELECT key FROM axiom_exports")}
    db.row_factory = None
    cols = [c[1] for c in db.execute("PRAGMA table_info(sessions)")]
    sent_sessions, events_total = [], 0
    for values in db.execute("SELECT * FROM sessions ORDER BY training_id").fetchall():
        row = dict(zip(cols, values))
        key = f"session:{row['training_id']}"
        if key in done:
            continue
        events = session_events(row, muscles)
        events_total += sink.send(events)
        _mark(db, key, len(events), now)
        sent_sessions.append(row["training_id"])
    body_sent = 0
    for (day, raw) in db.execute("SELECT day, json FROM snapshots WHERE kind = 'bodyMetrics' ORDER BY day").fetchall():
        fresh = [ev for ev in body_events(json.loads(raw)) if ev["event_id"] not in done]
        if fresh:
            body_sent += sink.send(fresh)
            for ev in fresh:
                _mark(db, ev["event_id"], 1, now)
                done.add(ev["event_id"])
    return {"dataset": sink.config["dataset"], "sessions": sent_sessions, "events": events_total + body_sent,
            "bodyMeasurements": body_sent}


def _mark(db, key: str, count: int, now) -> None:
    with db:
        db.execute("INSERT OR REPLACE INTO axiom_exports VALUES (?,?,?)",
                   (key, count, now().isoformat(timespec="seconds")))


def muscle_map(items: Iterable[dict]) -> dict[int, dict]:
    """groupId -> its first body part and muscle, from library_items()."""
    out = {}
    for item in items:
        muscles_ = item.get("muscles") or []
        parts = item.get("bodyParts") or []
        out[int(item["groupId"])] = {"bodyPart": parts[0] if parts else None,
                                     "muscle": muscles_[0] if muscles_ else None,
                                     "muscles": ",".join(muscles_) or None}
    return out


