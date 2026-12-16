"""A self-contained HTML training report, built from the local archive.

`sync_archive` rewrites `training-report.html` next to the archive after every sync, so the report is
always current and gets backed up with the archive. It covers all time, not a retention window.
The page needs no server, no network and no JavaScript library: the charts are inline SVG, and a
few lines of script add hover tooltips. Everything derived (estimated 1RM, velocity loss, effort,
balance) comes from `axiom.session_events`, so the report and the Axiom export always agree.
Each session is digested once and cached in the archive, so a rebuild only parses what's new.
"""

from __future__ import annotations

import datetime as dt
import html
import json
import math
import os
from collections import Counter, defaultdict
from pathlib import Path
from typing import Callable, Iterable

from .axiom import body_events, session_events

REPORT_FILE = "training-report.html"
MUSCLES_SNAPSHOT = "muscles"
EFFORT_BANDS = [("well short", "well short of failure"), ("a few in reserve", "moderate — a few reps in reserve"),
                ("near failure", "near failure")]


# Rough strength standards for men, as multiples of bodyweight for an estimated 1RM: the thresholds for
# beginner, novice, intermediate, advanced and elite, in the style of crowd-sourced tables such as
# Strength Level's (read at ~90-100 kg bodyweight). Keyed by Speediance group id. They describe free
# barbells; the machine's cables are close but not identical (no bar to balance, no momentum to borrow).
# Women's standards are not in here yet, so the section only shows for men (profile sex 0).
LEVELS = ("Beginner", "Novice", "Intermediate", "Advanced", "Elite")
STANDARDS = {
    57: ("Squat", (0.75, 1.1, 1.5, 2.05, 2.6)),
    116: ("Bench press", (0.6, 0.85, 1.15, 1.5, 1.9)),
    536: ("Shoulder press (seated)", (0.38, 0.53, 0.73, 0.97, 1.25)),
    321: ("Bent-over row", (0.47, 0.68, 0.95, 1.3, 1.7)),
    416: ("Lat pulldown", (0.47, 0.66, 0.92, 1.24, 1.6)),
}
STANDARDS_WINDOW_DAYS = 42


def strength_levels(sets: list[dict], bodyweight: float | None, sex, today: dt.date) -> list[dict]:
    """Each standard lift's best estimated 1RM over the last six weeks, against the bodyweight bands."""
    if not bodyweight or sex != 0:
        return []
    since = today - dt.timedelta(days=STANDARDS_WINDOW_DAYS)
    best: dict[int, float] = {}
    for st in sets:
        gid, est = st.get("group_id"), st.get("est_1rm")
        if gid in STANDARDS and est and st["_local"].date() >= since:
            best[gid] = max(best.get(gid, 0.0), est)
    rows = []
    for gid, (name, bands) in STANDARDS.items():
        if gid not in best:
            continue
        ratio = best[gid] / bodyweight
        reached = sum(1 for b in bands if ratio >= b)
        label = LEVELS[reached - 1] if reached else "Below beginner"
        nxt = bands[reached] * bodyweight if reached < len(bands) else None
        # How far through the current level: from its threshold (0 below beginner) to the next one.
        floor = bands[reached - 1] if reached else 0.0
        progress = (ratio - floor) / (bands[reached] - floor) if nxt else 1.0
        rows.append({"lift": name, "est": best[gid], "ratio": ratio, "level": label, "bands": bands,
                     "next": (LEVELS[reached], nxt) if nxt else None, "progress": progress,
                     "to_go": nxt - best[gid] if nxt else 0.0})
    return rows


# ---------------------------------------------------------------- data

CACHE_VERSION = 1  # bump when what `_digest` keeps, or how events are derived, changes
CACHE_SCHEMA = """
CREATE TABLE IF NOT EXISTS report_cache (
  training_id INTEGER PRIMARY KEY,
  version INTEGER NOT NULL,
  archived_at TEXT NOT NULL,
  json TEXT NOT NULL
);
"""


def _digest(row: dict) -> dict:
    """What the report needs from one session: its session and set events, and rep and heart-rate
    samples boiled down to totals (rep events are by far the bulk, and only their sums are shown)."""
    events = session_events(row, {})
    reps = [e for e in events if e["kind"] == "rep" and not e.get("ghost")]
    bpm = Counter(str(int(e["bpm"])) for e in events if e["kind"] == "hr" and e.get("bpm"))
    return {"events": [e for e in events if e["kind"] in ("session", "set")], "reps": len(reps),
            "repKg": sum(e.get("weight") or 0 for e in reps), "bpm": bpm}


def load(db, *, tz: dt.tzinfo | None = None) -> dict:
    """Everything the report shows, from the archive's connection. A finished session doesn't change,
    so each one is digested once and cached in the archive (`report_cache`); only new or re-archived
    sessions are parsed again."""
    db.row_factory = None
    db.executescript(CACHE_SCHEMA)
    cols = [c[1] for c in db.execute("PRAGMA table_info(sessions)")]
    muscles = _latest_snapshot(db, MUSCLES_SNAPSHOT) or {}
    muscles = {int(k): v for k, v in muscles.items()}
    cached = {tid: (version, archived_at, raw) for tid, version, archived_at, raw
              in db.execute("SELECT training_id, version, archived_at, json FROM report_cache")}
    events: list[dict] = []
    reps: dict[int, tuple[int, float]] = {}
    bpm: Counter = Counter()
    fresh = []
    for (tid, archived_at) in db.execute("SELECT training_id, archived_at FROM sessions").fetchall():
        hit = cached.get(tid)
        if hit and hit[0] == CACHE_VERSION and hit[1] == archived_at:
            digest = json.loads(hit[2])
        else:
            values = db.execute("SELECT * FROM sessions WHERE training_id = ?", (tid,)).fetchone()
            digest = _digest(dict(zip(cols, values)))
            fresh.append((tid, CACHE_VERSION, archived_at, json.dumps(digest, separators=(",", ":"))))
        events.extend(digest["events"])
        reps[tid] = (digest["reps"], digest["repKg"])
        bpm.update({int(k): v for k, v in digest["bpm"].items()})
    if fresh:
        with db:
            db.executemany("INSERT OR REPLACE INTO report_cache VALUES (?,?,?,?)", fresh)
    for ev in events:
        ev["_local"] = _local(ev["_time"], tz)
        info = muscles.get(int(ev["group_id"])) if ev.get("group_id") else None
        if info:
            ev["body_part"], ev["muscle"] = info.get("bodyPart"), info.get("muscle")
    body: dict[tuple[str, str], tuple[dt.datetime, float]] = {}
    for (raw,) in db.execute("SELECT json FROM snapshots WHERE kind = 'bodyMetrics' ORDER BY day").fetchall():
        for ev in body_events(json.loads(raw)):
            when = _local(ev["_time"], tz)
            body[(ev["metric"], when.date().isoformat())] = (when, ev["value"])
    profile = _latest_snapshot(db, "profile") or {}
    return {"events": events, "reps": reps, "bpm": bpm, "body": body, "profile": profile}


def _latest_snapshot(db, kind):
    row = db.execute("SELECT json FROM snapshots WHERE kind = ? ORDER BY day DESC LIMIT 1", (kind,)).fetchone()
    return json.loads(row[0]) if row else None


def _local(iso: str, tz) -> dt.datetime:
    value = dt.datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    if value.tzinfo is None:  # the archive's start_time is already local
        return value
    return value.astimezone(tz).replace(tzinfo=None)


def max_hr(profile: dict, today: dt.date) -> int:
    try:
        born = dt.date.fromisoformat(str(profile.get("birthday"))[:10])
    except ValueError:
        return 177
    age = today.year - born.year - ((today.month, today.day) < (born.month, born.day))
    return 220 - age


def level(xp: float) -> tuple[int, int, int]:
    """(level, XP where it started, XP where the next one starts): level n needs 25·(n-1)² XP."""
    n = int(math.floor(math.sqrt(max(xp, 0) / 25))) + 1
    return n, 25 * (n - 1) ** 2, 25 * n ** 2


def streaks(days: Iterable[dt.date], today: dt.date) -> tuple[int, int]:
    """(current, longest) run of consecutive training days; the current one survives a rest-free today."""
    days = sorted(set(days))
    longest = run = 0
    prev = None
    for d in days:
        run = run + 1 if prev and (d - prev).days == 1 else 1
        longest = max(longest, run)
        prev = d
    current = run if prev and (today - prev).days <= 1 else 0
    return current, longest


def monday(d: dt.date) -> dt.date:
    return d - dt.timedelta(days=d.weekday())


def summarize(data: dict, today: dt.date) -> dict:
    events = data["events"]
    sessions = [e for e in events if e["kind"] == "session" and not e.get("health_import")]
    session_ids = {e["training_id"] for e in sessions}
    sets = [e for e in events if e["kind"] == "set" and e["training_id"] in session_ids]
    rep_count = sum(data["reps"].get(t, (0, 0))[0] for t in session_ids)
    rep_kg = sum(data["reps"].get(t, (0, 0))[1] for t in session_ids)
    hr_max = max_hr(data["profile"], today)

    days = Counter()
    day_titles: dict[dt.date, list[str]] = defaultdict(list)
    for s in sessions:
        d = s["_local"].date()
        days[d] += s.get("volume") or 0
        day_titles[d].append(s.get("session_title") or "")
    xp = rep_count + rep_kg / 10
    lvl, lvl_from, lvl_to = level(xp)
    current, longest = streaks(days, today)

    # Lifts: best estimated 1RM per day, per exercise, in the order they were most trained.
    by_ex: dict[str, list[dict]] = defaultdict(list)
    for s in sets:
        by_ex[s["exercise"]].append(s)
    lifts = []
    for name, ex_sets in by_ex.items():
        per_day: dict[dt.date, dict] = {}
        for s in ex_sets:
            d = s["_local"].date()
            slot = per_day.setdefault(d, {"est": 0.0, "top": 0.0, "sets": 0})
            slot["est"] = max(slot["est"], s.get("est_1rm") or 0)
            slot["top"] = max(slot["top"], s.get("weight") or 0)
            slot["sets"] += 1
        points = [(d, v["est"], v) for d, v in sorted(per_day.items()) if v["est"]]
        if not points:
            continue
        lifts.append({"name": name, "sets": len(ex_sets), "points": points,
                      "best": max(p[1] for p in points), "first": points[0][1], "last": points[-1][1],
                      "top": max(v["top"] for v in per_day.values()),
                      "bodyPart": next((s.get("body_part") for s in ex_sets if s.get("body_part")), None)})
    # Most-trained first, heaviest first among equals, so the big lifts lead.
    lifts.sort(key=lambda x: (-len(x["points"]), -x["best"]))

    # Personal records: each training day an exercise's best estimated 1RM beat every earlier day's best.
    prs, best_so_far = [], {}
    day_best: dict[tuple[dt.date, str], dict] = {}
    for st in sets:
        if st.get("est_1rm"):
            key = (st["_local"].date(), st["exercise"])
            if key not in day_best or st["est_1rm"] > day_best[key]["est_1rm"]:
                day_best[key] = st
    for (d, name), st in sorted(day_best.items()):
        before = best_so_far.get(name)
        if before is None or st["est_1rm"] > before + 0.05:
            prs.append({"when": st["_local"], "exercise": name, "est": st["est_1rm"], "before": before,
                        "weight": st.get("weight"), "reps": st.get("real_reps")})
            best_so_far[name] = st["est_1rm"]

    # Weeks, from the first training week to this one.
    first_week = monday(min(days)) if days else monday(today)
    weeks = []
    w = first_week
    while w <= monday(today):
        weeks.append(w)
        w += dt.timedelta(days=7)
    tonnes = Counter()
    for s in sessions:
        tonnes[monday(s["_local"].date())] += (s.get("volume") or 0) / 1000
    effort = defaultdict(Counter)
    for s in sets:
        band = s.get("effort") or ""
        key = "near failure" if band.startswith("near failure") else band
        effort[monday(s["_local"].date())][key] += 1

    # Weekly sets per muscle: every working set counts once, for the muscle it mainly trains.
    this_week = monday(today)
    last_week = this_week - dt.timedelta(days=7)
    parts: dict[str, dict] = defaultdict(lambda: {"now": 0, "last": 0, "nowEx": Counter(), "lastEx": Counter()})
    for st in sets:
        if (st.get("real_reps") or 0) < 1:
            continue
        w = monday(st["_local"].date())
        slot = "now" if w == this_week else "last" if w == last_week else None
        if slot:
            row = parts[st.get("body_part") or "unmapped"]
            row[slot] += 1
            row[slot + "Ex"][st["exercise"]] += 1
    muscle_rows = sorted(({"part": k, **v} for k, v in parts.items()), key=lambda r: (-r["now"], -r["last"], r["part"]))

    # Left/right: how often each side travels shorter, and by how much on average. Left out: moves
    # whose cable data can't be compared side to side (handles held still, or pulled one at a time).
    balance, unreliable = [], []
    for name, ex_sets in by_ex.items():
        diffs = [s for s in ex_sets if s.get("rom_diff_pct") is not None and s.get("shorter_side")]
        if not diffs:
            continue
        if unreliable_cables(ex_sets):
            unreliable.append(name)
            continue
        sides = Counter(s["shorter_side"] for s in diffs)
        balance.append({"exercise": name, "sets": len(diffs), "left": sides.get("left", 0),
                        "right": sides.get("right", 0),
                        "avg": sum(s["rom_diff_pct"] for s in diffs) / len(diffs)})
    balance.sort(key=lambda b: -b["avg"])

    weights = sorted(v for (metric, _), v in data["body"].items() if metric == "weight")
    bodyweight = weights[-1][1] if weights else data["profile"].get("weight")
    standards = strength_levels(sets, bodyweight, data["profile"].get("sex"), today)

    hr_sessions = [s for s in sessions if s.get("avg_hr")]
    zone = round(hr_max * 0.7)
    goals = _goals(sessions, days, rep_count, by_ex, data["bpm"], zone)
    return {"today": today, "sessions": sessions, "days": days, "day_titles": day_titles, "xp": xp,
            "level": lvl, "level_from": lvl_from, "level_to": lvl_to, "streak": current, "longest": longest,
            "reps": rep_count, "tonnes": sum(s.get("volume") or 0 for s in sessions) / 1000,
            "hours": sum(s.get("minutes") or 0 for s in sessions) / 60, "lifts": lifts, "prs": prs,
            "weeks": weeks, "tonnes_by_week": tonnes, "effort": effort, "muscles": muscle_rows, "balance": balance, "balance_skipped": sorted(unreliable), "hr_sessions": hr_sessions, "hr_max": hr_max,
            "goals": goals, "body": data["body"], "standards": standards, "bodyweight": bodyweight, "unit": next((s.get("unit") for s in sessions if s.get("unit")), "kg")}


UNRELIABLE_SHARE = 0.35


def unreliable_cables(sets: list[dict]) -> bool:
    """True when an exercise's rep data says the cables don't move together: across all its sets, at least
    35% of reps are ghost, partial or one-sided. That is the signature of anchor moves (handles held still
    while the body moves) and alternating single-cable pulls; real lifts stay well under it (worst seen:
    ~20% on a fatigued shoulder press), even though one bad set can pass 35% on its own."""
    reps = sum(s.get("reps") or 0 for s in sets)
    flagged = sum((s.get("ghost_reps") or 0) + (s.get("partial_reps") or 0) + (s.get("incomplete_side_reps") or 0)
                  for s in sets)
    return bool(reps) and flagged / reps >= UNRELIABLE_SHARE


def _goals(sessions, days, reps, by_ex, bpm, zone) -> list[dict]:
    def best(name):
        return max((s.get("est_1rm") or 0 for s in by_ex.get(name, [])), default=0)
    squat_100 = max((s.get("real_reps") or 0 for s in by_ex.get("Barbell Squat", []) if (s.get("weight") or 0) >= 100),
                    default=0)
    blocks, n_days = len(sessions), len(days)
    tonnes = sum(s.get("volume") or 0 for s in sessions) / 1000
    hours = sum(s.get("minutes") or 0 for s in sessions) / 60
    zone_min = sum(n for b, n in bpm.items() if b >= zone) / 60
    spec = [("🏁", "First block", blocks, 1), ("🧱", "10 blocks", blocks, 10), ("🧱", "50 blocks", blocks, 50),
            ("🧱", "250 blocks", blocks, 250), ("📅", "7 training days", n_days, 7),
            ("📅", "30 training days", n_days, 30), ("📅", "100 training days", n_days, 100),
            ("📅", "365 training days", n_days, 365),
            ("🔁", "1,000 reps", reps, 1000), ("🔁", "10,000 reps", reps, 10000),
            ("🔁", "50,000 reps", reps, 50000), ("🏋️", "10 tonnes", tonnes, 10),
            ("🏋️", "100 tonnes", tonnes, 100), ("🏋️", "1,000 tonnes", tonnes, 1000),
            ("🦵", "Squat est. 1RM 130 kg", best("Barbell Squat"), 130),
            ("🦵", "Max out the machine: squat 100 kg × 10", squat_100, 10),
            ("💪", "Bench est. 1RM 80 kg", best("Barbell Bench Press"), 80),
            ("💪", "Bench est. 1RM 100 kg", best("Barbell Bench Press"), 100),
            ("🎯", "Shoulder press est. 1RM 45 kg", best("Seated Barbell Shoulder Press"), 45),
            ("🎯", "Shoulder press est. 1RM 55 kg", best("Seated Barbell Shoulder Press"), 55),
            ("🚣", "Row est. 1RM 110 kg", best("Barbell Bent Over Row"), 110),
            ("⏱️", "24 hours under the bar", hours, 24), ("❤️", f"60 min at ≥{zone} bpm (70% max HR)", zone_min, 60)]
    out = [{"icon": i, "label": label, "value": v, "goal": g, "done": v >= g} for i, label, v, g in spec]
    return sorted(out, key=lambda x: (not x["done"], -min(x["value"] / x["goal"], 1)))


# ---------------------------------------------------------------- charts

def _e(value) -> str:
    return html.escape(str(value), quote=True)


def _fmt(v: float, digits: int = 1) -> str:
    if v is None:
        return "–"
    return f"{v:,.0f}" if abs(v) >= 100 or float(v).is_integer() else f"{v:,.{digits}f}"


def _ticks(lo: float, hi: float, n: int = 4) -> list[float]:
    if hi <= lo:
        hi = lo + 1
    raw = (hi - lo) / n
    mag = 10 ** math.floor(math.log10(raw))
    step = next(m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw)
    t = math.floor(lo / step) * step
    ticks = []
    while t < hi + step * 0.999:
        ticks.append(round(t, 6))
        t += step
    return ticks


def _day(d: dt.date) -> str:
    return f"{d.day} {d.strftime('%b')}"


def _x(when) -> float:
    """A date or datetime as a day number, with the time of day as the fraction."""
    if isinstance(when, dt.datetime):
        return when.toordinal() + (when.hour * 3600 + when.minute * 60 + when.second) / 86400
    return float(when.toordinal())


def line_chart(series: list[tuple[str, str, list[tuple[dt.date, float, str]]]], *, width=340, height=150,
               zero=False) -> str:
    """Lines over dates: series = [(name, css class, [(date, value, tooltip)])]."""
    pts = [p for _, _, ps in series for p in ps]
    if not pts:
        return '<p class="empty">No data yet.</p>'
    lft, r, t, b = 34, 10, 8, 20
    xs = [_x(p[0]) for p in pts]
    x0, x1 = min(xs), max(xs)
    if x0 == x1:
        x0, x1 = x0 - 3, x1 + 3
    vals = [p[1] for p in pts]
    lo, hi = min(vals), max(vals)
    pad = (hi - lo) * 0.15 or max(abs(hi) * 0.08, 1)
    ticks = _ticks(0 if zero else lo - pad, hi + pad)
    y0, y1 = ticks[0], ticks[-1]

    def X(o):
        return lft + (o - x0) / (x1 - x0) * (width - lft - r)

    def Y(v):
        return height - b - (v - y0) / (y1 - y0) * (height - t - b)
    out = [f'<svg class="chart" viewBox="0 0 {width} {height}" role="img">']
    for tick in ticks:
        y = Y(tick)
        out.append(f'<line class="grid" x1="{lft}" x2="{width - r}" y1="{y:.1f}" y2="{y:.1f}"/>'
                   f'<text class="tick" x="{lft - 5}" y="{y + 3:.1f}" text-anchor="end">{_fmt(tick)}</text>')
    first, last = min((p[0] for p in pts), key=_x), max((p[0] for p in pts), key=_x)
    out.append(f'<text class="tick" x="{X(_x(first)):.1f}" y="{height - 5}" text-anchor="start">{_day(first)}</text>')
    if _day(last) != _day(first):
        out.append(f'<text class="tick" x="{X(_x(last)):.1f}" y="{height - 5}" text-anchor="end">{_day(last)}</text>')
    for _, cls, ps in series:
        coords = [(X(_x(d)), Y(v), tip) for d, v, tip in sorted(ps, key=lambda p: _x(p[0]))]
        if len(coords) > 1:
            path = " ".join(f"{'M' if i == 0 else 'L'}{x:.1f},{y:.1f}" for i, (x, y, _) in enumerate(coords))
            out.append(f'<path class="line {cls}" d="{path}"/>')
        for x, y, tip in coords:
            out.append(f'<g class="pt" data-tip="{_e(tip)}"><circle class="hit" cx="{x:.1f}" cy="{y:.1f}" r="11"/>'
                       f'<circle class="dot {cls}" cx="{x:.1f}" cy="{y:.1f}" r="4"/></g>')
    out.append("</svg>")
    if len(series) > 1:
        out.insert(0, '<div class="legend">' + "".join(
            f'<span><i class="sw {cls}"></i>{_e(name)}</span>' for name, cls, _ in series) + "</div>")
    return "".join(out)


def _bar_path(x, y, w, h, radius=3) -> str:
    """A bar whose data end (the top) is rounded and whose baseline end is square."""
    rr = min(radius, w / 2, h)
    return (f"M{x:.1f},{y + h:.1f} L{x:.1f},{y + rr:.1f} Q{x:.1f},{y:.1f} {x + rr:.1f},{y:.1f} "
            f"L{x + w - rr:.1f},{y:.1f} Q{x + w:.1f},{y:.1f} {x + w:.1f},{y + rr:.1f} L{x + w:.1f},{y + h:.1f} Z")


def bar_chart(bars: list[tuple[dt.date, float, str]], *, width=700, height=170, unit="") -> str:
    if not bars or not any(v for _, v, _ in bars):
        return '<p class="empty">No data yet.</p>'
    lft, r, t, b = 34, 6, 8, 20
    ticks = _ticks(0, max(v for _, v, _ in bars))
    top = ticks[-1]
    slot = (width - lft - r) / len(bars)
    bw = max(2.0, min(28.0, slot - 2))
    out = [f'<svg class="chart" viewBox="0 0 {width} {height}" role="img">']
    for tick in ticks:
        y = height - b - tick / top * (height - t - b)
        out.append(f'<line class="{"axis" if tick == 0 else "grid"}" x1="{lft}" x2="{width - r}" y1="{y:.1f}" y2="{y:.1f}"/>'
                   f'<text class="tick" x="{lft - 5}" y="{y + 3:.1f}" text-anchor="end">{_fmt(tick)}</text>')
    every = max(1, math.ceil(len(bars) / 8))
    for i, (d, v, tip) in enumerate(bars):
        x = lft + i * slot + (slot - bw) / 2
        h = v / top * (height - t - b)
        if v:
            out.append(f'<g class="pt" data-tip="{_e(tip)}"><rect class="hit" x="{lft + i * slot:.1f}" y="{t}" '
                       f'width="{slot:.1f}" height="{height - t - b}"/>'
                       f'<path class="bar s1" d="{_bar_path(x, height - b - h, bw, h)}"/></g>')
        if i % every == 0 or i == len(bars) - 1:
            out.append(f'<text class="tick" x="{x + bw / 2:.1f}" y="{height - 5}" text-anchor="middle">{_day(d)}</text>')
    out.append("</svg>")
    return "".join(out)


def stacked_share(weeks: list[dt.date], counts: dict, bands: list[tuple[str, str]], classes: list[str], *,
                  width=700, height=170) -> str:
    """One 100% bar per week, split by band (bottom = first band)."""
    rows = [(w, counts.get(w, Counter())) for w in weeks]
    if not any(sum(c[k] for _, k in bands) for _, c in rows):
        return '<p class="empty">No data yet.</p>'
    lft, r, t, b = 34, 6, 8, 20
    slot = (width - lft - r) / len(rows)
    bw = max(2.0, min(28.0, slot - 2))
    plot = height - t - b
    out = ['<div class="legend">' + "".join(f'<span><i class="sw {c}"></i>{_e(lbl)}</span>'
                                            for (lbl, _), c in zip(bands, classes)) + "</div>",
           f'<svg class="chart" viewBox="0 0 {width} {height}" role="img">']
    for pct in (0, 50, 100):
        y = height - b - pct / 100 * plot
        out.append(f'<line class="{"axis" if pct == 0 else "grid"}" x1="{lft}" x2="{width - r}" y1="{y:.1f}" y2="{y:.1f}"/>'
                   f'<text class="tick" x="{lft - 5}" y="{y + 3:.1f}" text-anchor="end">{pct}%</text>')
    every = max(1, math.ceil(len(rows) / 8))
    for i, (w, c) in enumerate(rows):
        total = sum(c[k] for _, k in bands)
        x = lft + i * slot + (slot - bw) / 2
        if total:
            tip = f"Week of {_day(w)}: " + ", ".join(f"{lbl} {c[k]}" for lbl, k in bands) + f" ({total} sets)"
            out.append(f'<g class="pt" data-tip="{_e(tip)}"><rect class="hit" x="{lft + i * slot:.1f}" y="{t}" '
                       f'width="{slot:.1f}" height="{plot}"/>')
            y = height - b
            present = [(k, cls) for (_, k), cls in zip(bands, classes) if c[k]]
            for j, (k, cls) in enumerate(present):
                h = c[k] / total * plot
                gap = 2 if j < len(present) - 1 else 0
                seg_h = max(h - gap, 0.5)
                if j == len(present) - 1:
                    out.append(f'<path class="bar {cls}" d="{_bar_path(x, y - h, bw, seg_h)}"/>')
                else:
                    out.append(f'<rect class="bar {cls}" x="{x:.1f}" y="{y - seg_h:.1f}" width="{bw:.1f}" height="{seg_h:.1f}"/>')
                y -= h
            out.append("</g>")
        if i % every == 0 or i == len(rows) - 1:
            out.append(f'<text class="tick" x="{x + bw / 2:.1f}" y="{height - 5}" text-anchor="middle">{_day(w)}</text>')
    out.append("</svg>")
    return "".join(out)


def heatmap(days: Counter, titles: dict, today: dt.date) -> str:
    """The last 53 weeks, one cell per day, shaded by volume (GitHub style)."""
    start = monday(today) - dt.timedelta(weeks=52)
    cell, gap, lft, t = 11, 2, 26, 16
    vols = sorted(v for d, v in days.items() if d >= start and v)
    def step(v):
        if not v:
            return "h0"
        if len(vols) < 4:
            return "h3"
        rank = sum(1 for x in vols if x <= v) / len(vols)
        return "h1" if rank <= 0.25 else "h2" if rank <= 0.5 else "h3" if rank <= 0.75 else "h4"
    width = lft + 53 * (cell + gap)
    height = t + 7 * (cell + gap)
    out = [f'<svg class="chart heat" viewBox="0 0 {width} {height}" role="img">']
    for row, name in ((0, "Mon"), (2, "Wed"), (4, "Fri"), (6, "Sun")):
        out.append(f'<text class="tick" x="0" y="{t + row * (cell + gap) + 9}">{name}</text>')
    last_month = None
    for week in range(53):
        for dow in range(7):
            d = start + dt.timedelta(days=week * 7 + dow)
            if d > today:
                continue
            x, y = lft + week * (cell + gap), t + dow * (cell + gap)
            if dow == 0 and d.month != last_month:
                out.append(f'<text class="tick" x="{x}" y="10">{d.strftime("%b")}</text>')
                last_month = d.month
            v = days.get(d, 0)
            tip = f"{d.strftime('%a')} {_day(d)} {d.year}: " + (
                f"{', '.join(titles.get(d, []))} · {_fmt(v)} kg" if v or titles.get(d) else "rest")
            today_cls = " today" if d == today else ""
            out.append(f'<rect class="cell {step(v)}{today_cls}" data-tip="{_e(tip)}" x="{x}" y="{y}" '
                       f'width="{cell}" height="{cell}" rx="2"/>')
    out.append("</svg>")
    return "".join(out)


RANGE_MAX = 25


def range_meter(sets: int, low: int = 10, high: int = 20) -> str:
    """A bar on a 0–25 scale with the 10–20 growth zone shaded behind it."""
    pct = max(0.0, min(100.0, 100 * sets / RANGE_MAX))
    return (f'<span class="meter range"><span class="zone" style="left:{100 * low / RANGE_MAX:.0f}%;'
            f'width:{100 * (high - low) / RANGE_MAX:.0f}%"></span><span class="fill s1" style="width:{pct:.1f}%">'
            '</span></span>')


def band_meter(ratio: float, bands: tuple) -> str:
    """A bar out to a bit past elite, with a tick at each level's threshold."""
    top = bands[-1] * 1.1
    ticks = "".join(f'<span class="tick" style="left:{100 * b / top:.1f}%"></span>' for b in bands)
    return (f'<span class="meter bands"><span class="fill s1" style="width:{min(100.0, 100 * ratio / top):.1f}%">'
            f'</span>{ticks}</span>')


def meter(value: float, goal: float, cls="s1") -> str:
    pct = 0 if not goal else max(0.0, min(100.0, 100 * value / goal))
    return f'<span class="meter"><span class="fill {cls}" style="width:{pct:.1f}%"></span></span>'


# ---------------------------------------------------------------- page

def render(s: dict, *, generated: dt.datetime) -> str:
    unit = s["unit"]
    xp_into = s["xp"] - s["level_from"]
    xp_span = s["level_to"] - s["level_from"]
    unlocked = sum(1 for g in s["goals"] if g["done"])
    parts = []

    parts.append(f"""
<header>
  <div>
    <h1>Training report</h1>
    <p class="sub">All time, from the local archive · built {generated:%a %d %b %Y, %H:%M}</p>
  </div>
  <div class="level">
    <div class="lv">Level {s['level']}</div>
    {meter(xp_into, xp_span, 's7')}
    <div class="sub">{_fmt(s['xp'])} XP · {_fmt(s['level_to'] - s['xp'])} to level {s['level'] + 1}</div>
  </div>
</header>
<section class="tiles">
  {_tile('Training days', _fmt(len(s['days'])))}
  {_tile('Blocks', _fmt(len(s['sessions'])))}
  {_tile('Streak', f"{s['streak']} d", f"longest {s['longest']} d")}
  {_tile('Reps', _fmt(s['reps']))}
  {_tile('Lifted', f"{_fmt(s['tonnes'])} t")}
  {_tile('Under the bar', f"{_fmt(s['hours'])} h")}
  {_tile('Trophies', f"{unlocked} / {len(s['goals'])}")}
</section>""")

    parts.append(f'<section class="card wide"><h2>Every training day</h2>'
                 f'<p class="sub">Darker = more volume that day, relative to your other days.</p>'
                 f'{heatmap(s["days"], s["day_titles"], s["today"])}</section>')

    lifts = []
    for lift in s["lifts"]:
        change = lift["last"] - lift["first"]
        pts = [(d, v, f"{_day(d)}: est. 1RM {_fmt(v)} {unit} (top set {_fmt(x['top'])} {unit}, {x['sets']} sets)")
               for d, v, x in lift["points"]]
        delta = (f'<span class="delta up">+{_fmt(change)}</span>' if change > 0.05 else
                 f'<span class="delta down">{_fmt(change)}</span>' if change < -0.05 else "")
        lifts.append(f'<div class="lift"><h3>{_e(lift["name"])}</h3>'
                     f'<div class="big">{_fmt(lift["last"])} <small>{unit} est. 1RM</small> {delta}</div>'
                     f'<p class="sub">best {_fmt(lift["best"])} · heaviest set {_fmt(lift["top"])} {unit} · '
                     f'{lift["sets"]} sets</p>{line_chart([("est. 1RM", "s1", pts)])}</div>')
    parts.append('<section class="card wide"><h2>Strength</h2><p class="sub">Estimated 1RM (Epley, real reps only) '
                 'per training day. Dual-handle moves log both cables together; the machine tops out at 100 kg, so '
                 f'1RMs above that are estimates only.</p><div class="grid">{"".join(lifts) or "<p class=empty>No data yet.</p>"}</div></section>')

    if s["standards"]:
        rows = []
        for r in s["standards"]:
            bands = ", ".join(f"{n} {b:g}× ({_fmt(b * s['bodyweight'])} {unit})" for n, b in zip(LEVELS, r["bands"]))
            nxt = (f'{r["next"][0]} at {_fmt(r["next"][1])} {unit} · {_fmt(r["to_go"])} {unit} to go'
                   if r["next"] else "top of the table")
            rows.append(f'<tr data-tip="{_e(bands)}"><td>{_e(r["lift"])}</td><td class="num">{_fmt(r["est"])}</td>'
                        f'<td class="num">{r["ratio"]:.2f}×</td><td>{band_meter(r["ratio"], r["bands"])}</td>'
                        f'<td>{_e(r["level"])}</td><td>{meter(r["progress"], 1, "s6")}'
                        f'<span class="sub">{r["progress"]:.0%} · {_e(nxt)}</span></td></tr>')
        parts.append('<section class="card wide"><h2>Strength level</h2><p class="sub">Your best estimated 1RM of '
                     f'the last six weeks as a multiple of bodyweight ({_fmt(s["bodyweight"])} {unit}), against rough '
                     'standards for men (crowd-sourced tables like Strength Level\'s). Ticks mark beginner, novice, '
                     'intermediate, advanced and elite. Ballpark only: the tables are for free barbells, and 1RMs '
                     'estimated from sets of 10+ reps are loose (±10%). Hover a row for the thresholds.</p>'
                     '<table><thead><tr><th>Lift</th><th class="num">Est. 1RM</th><th class="num">× bodyweight</th>'
                     '<th></th><th>Level</th><th>To the next level</th></tr></thead><tbody>' + "".join(rows) + "</tbody></table></section>")

    weekly = [(w, s["tonnes_by_week"].get(w, 0.0), f"Week of {_day(w)}: {_fmt(s['tonnes_by_week'].get(w, 0.0))} t")
              for w in s["weeks"][-52:]]
    parts.append(f'<section class="card"><h2>Weekly volume</h2><p class="sub">Tonnes lifted per week.</p>'
                 f'{bar_chart(weekly)}</section>')
    parts.append('<section class="card"><h2>How hard were the sets?</h2><p class="sub">Share of sets per week by '
                 'effort, from velocity loss (or form breaking down). Aim to grow the darker part.</p>'
                 + stacked_share(s["weeks"][-52:], s["effort"],
                                 [("well short", "well short of failure"),
                                  ("a few in reserve", "moderate — a few reps in reserve"),
                                  ("near failure", "near failure")], ["e1", "e2", "e3"]) + "</section>")

    rows = []
    for m in s["muscles"]:
        tip = "; ".join(f"{label}: " + ", ".join(f"{ex} ×{n}" for ex, n in m[key].most_common())
                        for label, key in (("This week", "nowEx"), ("Last week", "lastEx")) if m[key])
        rows.append(f'<tr data-tip="{_e(tip)}"><td>{_e(m["part"])}</td><td class="num">{m["now"]}</td>'
                    f'<td>{range_meter(m["now"])}</td><td class="num">{m["last"]}</td></tr>')
    total_now = sum(m["now"] for m in s["muscles"])
    total_last = sum(m["last"] for m in s["muscles"])
    weekday = s["today"].strftime("%A")
    parts.append('<section class="card"><h2>Weekly sets per muscle</h2><p class="sub">Every working set (at least one '
                 'real rep) counts once, for the muscle that exercise mainly trains, from any exercise: bench counts '
                 'for chest, not triceps. Muscle grows best at <b>10–20 sets per muscle per week</b> (the shaded '
                 f'zone). The week runs Monday to Sunday, so “this week” fills up as it goes (today is {weekday}). '
                 'Hover a row to see which exercises counted.</p>'
                 '<table><thead><tr><th>Muscle</th><th class="num">This week</th><th class="rangehead">'
                 '<span>0</span><span>10</span><span>20</span></th><th class="num">Last week</th></tr></thead><tbody>'
                 + ("".join(rows) or '<tr><td colspan="4" class="empty">No data yet.</td></tr>')
                 + f'</tbody><tfoot><tr><td>All sets</td><td class="num">{total_now}</td><td></td>'
                   f'<td class="num">{total_last}</td></tr></tfoot></table></section>')

    rows = []
    for b in s["balance"]:
        side = "left" if b["left"] > b["right"] else "right" if b["right"] > b["left"] else "either"
        rows.append(f'<tr><td>{_e(b["exercise"])}</td><td class="num">{b["avg"]:.0f}%</td>'
                    f'<td>{meter(b["avg"], 30, "s2")}</td><td>{side} ({max(b["left"], b["right"])}/{b["sets"]} sets)</td></tr>')
    parts.append('<section class="card"><h2>Left vs right</h2><p class="sub">Average range-of-motion difference '
                 'between the cables (bar out of 30%), and which side travels shorter most often.</p>'
                 '<table><thead><tr><th>Exercise</th><th class="num">Diff</th><th></th><th>Shorter side</th></tr>'
                 '</thead><tbody>' + ("".join(rows) or '<tr><td colspan="4" class="empty">No data yet.</td></tr>')
                 + "</tbody></table>"
                 + (f'<details class="sub note"><summary>{len(s["balance_skipped"])} exercise'
                    f'{"s" if len(s["balance_skipped"]) != 1 else ""} left out</summary>'
                    'The cables don\'t move together on these (held still, or pulled one at a time), so there is no '
                    'left/right to compare: ' + _e(", ".join(s["balance_skipped"])) + '.</details>'
                    if s["balance_skipped"] else "")
                 + "</section>")

    avg = [(x["_local"], x["avg_hr"], f"{x['_local']:%d %b %H:%M} {x.get('session_title') or ''}: avg {x['avg_hr']} bpm")
           for x in s["hr_sessions"]]
    mx = [(x["_local"], x["max_hr"], f"{x['_local']:%d %b %H:%M} {x.get('session_title') or ''}: max {x['max_hr']} bpm")
          for x in s["hr_sessions"] if x.get("max_hr")]
    parts.append(f'<section class="card"><h2>Heart rate</h2><p class="sub">Per block, from the watch. '
                 f'Estimated max HR {s["hr_max"]} bpm.</p>{line_chart([("max", "s2", mx), ("average", "s1", avg)], width=700, height=170)}</section>')

    weights = sorted(v for (metric, _), v in s["body"].items() if metric == "weight")
    pts = [(when.date(), value, f"{when:%d %b %Y}: {_fmt(value)} kg") for when, value in weights]
    parts.append(f'<section class="card"><h2>Bodyweight</h2><p class="sub">As Speediance holds it '
                 f'(a smart scale or the app).</p>{line_chart([("weight", "s1", pts)], width=700, height=170)}</section>')

    rows = []
    for g in s["goals"]:
        status = "🏆" if g["done"] else "🔒"
        rows.append(f'<tr class="{"done" if g["done"] else ""}"><td>{status}</td><td>{g["icon"]} {_e(g["label"])}</td>'
                    f'<td>{meter(g["value"], g["goal"], "s6" if g["done"] else "s1")}</td>'
                    f'<td class="num">{_fmt(min(g["value"], g["goal"]))} / {_fmt(g["goal"])}</td></tr>')
    parts.append('<section class="card"><h2>Trophy room</h2><table><tbody>' + "".join(rows) + "</tbody></table></section>")

    rows = []
    for pr in reversed(s["prs"][-25:]):
        gain = (f'<span class="delta up">+{_fmt(pr["est"] - pr["before"])}</span>' if pr["before"]
                else '<span class="new">first</span>')
        rows.append(f'<tr><td class="num">{pr["when"]:%d %b %Y}</td><td>{_e(pr["exercise"])}</td>'
                    f'<td class="num">{_fmt(pr["est"])} {unit}</td><td>{gain}</td>'
                    f'<td class="num sub">{_fmt(pr["weight"])} × {pr["reps"]}</td></tr>')
    parts.append('<section class="card"><h2>Personal records</h2><p class="sub">Each time an exercise\'s estimated '
                 '1RM beat its best from earlier days (latest 25). The first time counts as a baseline.</p><table><thead><tr><th>Date</th><th>Exercise</th>'
                 '<th class="num">Est. 1RM</th><th></th><th>Set</th></tr></thead><tbody>'
                 + ("".join(rows) or '<tr><td colspan="5" class="empty">No data yet.</td></tr>') + "</tbody></table></section>")

    rows = []
    for x in sorted(s["sessions"], key=lambda e: e["_local"], reverse=True)[:30]:
        rpe = x.get("rpe")
        rows.append(f'<tr><td>{x["_local"]:%a %d %b %H:%M}</td><td>{_e(x.get("session_title") or "")}</td>'
                    f'<td class="num">{_fmt(x.get("minutes"))}</td><td class="num">{_fmt(x.get("volume"))}</td>'
                    f'<td class="num">{x.get("sets") or "–"}</td><td class="num">{x.get("reps") or "–"}</td>'
                    f'<td class="num">{x.get("avg_hr") or "–"} / {x.get("max_hr") or "–"}</td>'
                    f'<td class="num">{rpe if rpe is not None else "–"}</td></tr>')
    parts.append('<section class="card wide"><h2>Recent blocks</h2><table><thead><tr><th>Started</th><th>Block</th>'
                 '<th class="num">Min</th><th class="num">Volume</th><th class="num">Sets</th><th class="num">Reps</th>'
                 '<th class="num">HR avg/max</th><th class="num">RPE</th></tr></thead><tbody>'
                 + ("".join(rows) or '<tr><td colspan="8" class="empty">No data yet.</td></tr>') + "</tbody></table></section>")

    return PAGE.replace("{{BODY}}", "\n".join(parts))


def _tile(label, value, note="") -> str:
    return (f'<div class="tile"><div class="label">{_e(label)}</div><div class="value">{value}</div>'
            + (f'<div class="sub">{_e(note)}</div>' if note else "") + "</div>")


def build(db, *, today: dt.date | None = None, now: Callable[[], dt.datetime] | None = None,
          tz: dt.tzinfo | None = None) -> str:
    generated = (now or dt.datetime.now)()
    today = today or generated.date()
    return render(summarize(load(db, tz=tz), today), generated=generated)


def write(db, target: Path, **kwargs) -> Path:
    """Build the report and swap it in atomically, so a browser never sees half a page."""
    target = Path(target)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(build(db, **kwargs), encoding="utf-8")
    os.replace(tmp, target)
    return target


PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Training report</title>
<style>
:root {
  color-scheme: light dark;
  --page: #f9f9f9; --surface: #ffffff; --ink: #191919; --ink-2: #666666; --grid: #e7e7e7; --axis: #c2c2c2;
  --border: rgba(11,11,11,0.10); --s1: #257de0; --s2: #f47230; --s6: #008a17; --s7: #6a4ce2;
  --up: #006c10; --down: #c23030;
  --e1: #9dc8f7; --e2: #338ced; --e3: #1757ac;
  --h0: #efefef; --h1: #b6d5f8; --h2: #6aabf1; --h3: #2370cd; --h4: #0f4a96;
}
@media (prefers-color-scheme: dark) {
  :root {
    --page: #0b0b0b; --surface: #191919; --ink: #efefef; --ink-2: #9c9c9c; --grid: #303030; --axis: #474747;
    --border: rgba(255,255,255,0.10); --s1: #338ced; --s2: #e76624; --s6: #0aac23; --s7: #9887ef;
    --up: #53c556; --down: #eb6263;
    --e1: #1b64be; --e2: #338ced; --e3: #9dc8f7;
    --h0: #262626; --h1: #1757ac; --h2: #2370cd; --h3: #519ced; --h4: #9dc8f7;
  }
}
* { box-sizing: border-box; }
body { margin: 0; background: var(--page); color: var(--ink);
  font: 14px/1.45 system-ui, -apple-system, "Segoe UI", sans-serif; }
main { max-width: 1180px; margin: 0 auto; padding: 28px 20px 60px; display: grid;
  grid-template-columns: repeat(auto-fit, minmax(460px, 1fr)); gap: 16px; }
header, .tiles, .wide { grid-column: 1 / -1; }
header { display: flex; justify-content: space-between; align-items: end; gap: 24px; flex-wrap: wrap; }
h1 { font-size: 26px; margin: 0; letter-spacing: -0.01em; }
h2 { font-size: 15px; margin: 0 0 2px; }
h3 { font-size: 13px; margin: 0; font-weight: 600; }
.sub { color: var(--ink-2); font-size: 12px; margin: 0 0 10px; }
.level { min-width: 260px; }
.lv { font-size: 22px; font-weight: 700; }
.tiles { display: grid; grid-template-columns: repeat(auto-fit, minmax(130px, 1fr)); gap: 10px; }
.tile, .card { background: var(--surface); border: 1px solid var(--border); border-radius: 10px; padding: 14px 16px; }
.tile .label { color: var(--ink-2); font-size: 12px; }
.tile .value { font-size: 24px; font-weight: 650; }
.tile .sub { margin: 0; }
td > .meter + .sub { display: block; margin: 4px 0 0; }
.grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(260px, 1fr)); gap: 18px; }
.big { font-size: 22px; font-weight: 650; margin: 2px 0; }
.big small { font-size: 12px; font-weight: 400; color: var(--ink-2); }
.delta { font-size: 12px; font-weight: 600; }
.delta.up { color: var(--up); } .delta.down { color: var(--down); }
.new { font-size: 11px; color: var(--ink-2); border: 1px solid var(--border); border-radius: 6px; padding: 0 5px; }
svg.chart { width: 100%; height: auto; display: block; overflow: visible; }
.grid line, line.grid { stroke: var(--grid); stroke-width: 1; }
line.axis { stroke: var(--axis); stroke-width: 1; }
text.tick { fill: var(--ink-2); font-size: 10px; font-variant-numeric: tabular-nums; }
path.line { fill: none; stroke-width: 2; stroke-linejoin: round; stroke-linecap: round; }
path.line.s1 { stroke: var(--s1); } path.line.s2 { stroke: var(--s2); }
circle.dot { stroke: var(--surface); stroke-width: 2; }
.dot.s1, .bar.s1 { fill: var(--s1); } .dot.s2 { fill: var(--s2); }
.bar.e1 { fill: var(--e1); } .bar.e2 { fill: var(--e2); } .bar.e3 { fill: var(--e3); }
.hit { fill: transparent; }
.pt:hover .bar, .pt:hover .dot { opacity: 0.8; }
.pt:hover .hit { fill: var(--grid); fill-opacity: 0.35; }
rect.cell { stroke: none; } rect.cell:hover { stroke: var(--ink); stroke-width: 1; }
.h0 { fill: var(--h0); } .h1 { fill: var(--h1); } .h2 { fill: var(--h2); } .h3 { fill: var(--h3); } .h4 { fill: var(--h4); }
rect.today { stroke: var(--ink-2); stroke-width: 1; }
.legend { display: flex; gap: 14px; font-size: 12px; color: var(--ink-2); margin-bottom: 6px; }
.sw { display: inline-block; width: 10px; height: 10px; border-radius: 3px; margin-right: 5px; vertical-align: -1px; }
.sw.s1 { background: var(--s1); } .sw.s2 { background: var(--s2); }
.sw.e1 { background: var(--e1); } .sw.e2 { background: var(--e2); } .sw.e3 { background: var(--e3); }
table { width: 100%; border-collapse: collapse; font-size: 13px; }
th { text-align: left; color: var(--ink-2); font-weight: 500; font-size: 12px; padding: 4px 6px; border-bottom: 1px solid var(--grid); }
td { padding: 5px 6px; border-bottom: 1px solid var(--grid); vertical-align: middle; }
.num { text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }
tr.done td { font-weight: 600; }
.meter { display: inline-block; width: 100%; min-width: 80px; height: 8px; border-radius: 4px; background: var(--grid); overflow: hidden; vertical-align: middle; }
.meter .fill { display: block; height: 100%; border-radius: 4px; }
.fill.s1 { background: var(--s1); } .fill.s2 { background: var(--s2); } .fill.s6 { background: var(--s6); } .fill.s7 { background: var(--s7); }
.empty { color: var(--ink-2); font-size: 13px; }
.meter.range { position: relative; overflow: visible; }
.meter.bands { position: relative; overflow: visible; }
.meter.bands .tick { position: absolute; top: -3px; bottom: -3px; width: 2px; margin-left: -1px; background: var(--ink-2); opacity: .55; border-radius: 1px; }
.meter.range .fill { position: relative; }
.meter.range .zone { position: absolute; top: -3px; bottom: -3px; background: var(--s6); opacity: .18; border-radius: 3px; }
th.rangehead { position: relative; min-width: 80px; }
th.rangehead span { position: absolute; bottom: 4px; transform: translateX(-50%); font-variant-numeric: tabular-nums; }
th.rangehead span:nth-child(1) { left: 6px; transform: none; } th.rangehead span:nth-child(2) { left: calc(6px + (100% - 12px) * .4); }
th.rangehead span:nth-child(3) { left: calc(6px + (100% - 12px) * .8); }
tfoot td { font-weight: 600; border-bottom: none; }
tr[data-tip] { cursor: default; }
.note { margin: 10px 0 0; }
.note summary { cursor: pointer; width: fit-content; }
#tip { position: fixed; pointer-events: none; background: var(--ink); color: var(--surface); font-size: 12px;
  padding: 5px 8px; border-radius: 6px; max-width: 320px; opacity: 0; transition: opacity .08s; z-index: 9; }
@media (max-width: 520px) { main { grid-template-columns: 1fr; } }
</style>
</head>
<body>
<main>
{{BODY}}
</main>
<div id="tip" role="tooltip"></div>
<script>
const tip = document.getElementById("tip");
document.addEventListener("mousemove", (ev) => {
  const el = ev.target.closest("[data-tip]");
  if (!el) { tip.style.opacity = 0; return; }
  tip.textContent = el.dataset.tip;
  const x = Math.min(ev.clientX + 14, window.innerWidth - tip.offsetWidth - 8);
  tip.style.left = x + "px"; tip.style.top = (ev.clientY + 14) + "px"; tip.style.opacity = 1;
});
</script>
</body>
</html>
"""
