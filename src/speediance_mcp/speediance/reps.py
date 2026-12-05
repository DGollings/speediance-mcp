"""Per-rep analysis of a set from its cable telemetry (`finishedReps[].trainingInfoDetail`). Pure.

Custom-template, course and AI sessions record each rep per cable (verified live 2026-12-05 on a
kg account, Gym Monster): `leftAmplitudes`/`rightAmplitudes` (range of motion, metres),
`leftRopeSpeeds`/`rightRopeSpeeds` (m/s), `leftWatts`/`rightWatts`, `leftFinishedTimes` (seconds per
rep) and `weights` (the set load per rep: flat on a standard set; a change made mid-set shows from the
rep it took effect). Each array has one entry per counted rep. `*MinRopeLengths` is a longer raw
series and is not used.

What the numbers showed on that session, and what the flags below are built on:
- Rep 1 is often a "ghost": the 2-3 cm the cables move when the bar is taken, counted as a rep.
- A cable reading ~0 cm while the other moved a full rep means that side didn't complete it.
- Range of motion shrinking well below the set's first reps, and bar speed falling, track form
  breaking down as the set nears failure. The range is judged against the START of the set, not
  its median: when most reps end up short, the median shrinks with them. Velocity loss within a
  set is a standard proxy for proximity to failure (under ~20% leaves plenty in reserve, over ~40%
  is close to failure), but shortening the reps keeps the bar fast, so half reps or a cable that
  stopped override it: those sets read as near failure whatever the speed says.
"""

from __future__ import annotations

import statistics

GHOST_CM = 5.0          # a rep under this on every cable is not a rep
DROPOUT_CM = 2.0        # one cable under this while another moved = that side didn't complete
PARTIAL_SHARE = 0.7     # under 70% of the set's starting range of motion = a partial rep
START_REPS = 4          # the set's first real reps define its full range of motion
SIDE_CM = 10.0          # the other cable must have moved at least this for a dropout to count


def _series(detail: dict, key: str) -> list[float]:
    out = []
    for value in detail.get(key) or []:
        try:
            out.append(float(value))
        except (TypeError, ValueError):
            out.append(0.0)
    return out


def _at(values: list[float], i: int) -> float | None:
    return values[i] if i < len(values) else None


def _pct(a: float, b: float) -> float:
    return round(abs(a - b) / max(a, b) * 100, 1) if max(a, b) > 0 else 0.0


def effort_band(velocity_loss: float | None, form_broke: bool = False) -> str | None:
    if form_broke:
        return "near failure — form broke down"
    if velocity_loss is None:
        return None
    if velocity_loss < 20:
        return "well short of failure"
    if velocity_loss <= 40:
        return "moderate — a few reps in reserve"
    return "near failure"


def analyse_set(detail: dict) -> dict | None:
    """One set's reps: range of motion and speed per cable, power, duration, load and flags, plus a
    summary (typical range of motion, velocity loss, left/right balance). None without telemetry."""
    detail = detail or {}
    rom = {side: [v * 100 for v in _series(detail, f"{side}Amplitudes")] for side in ("left", "right")}
    speed = {side: _series(detail, f"{side}RopeSpeeds") for side in ("left", "right")}
    watts = {side: _series(detail, f"{side}Watts") for side in ("left", "right")}
    times = _series(detail, "leftFinishedTimes") or _series(detail, "rightFinishedTimes")
    loads = _series(detail, "weights")
    sides = [s for s in ("left", "right") if rom[s]]
    count = max((len(rom[s]) for s in sides), default=0)
    if not count:
        return None
    both = len(sides) == 2

    reps = []
    for i in range(count):
        cm = {s: _at(rom[s], i) for s in sides}
        moved = [v for v in cm.values() if v is not None]
        rep = {"rep": i + 1,
               "romCm": {s: round(v, 1) for s, v in cm.items() if v is not None},
               "speed": {s: round(v, 2) for s in sides if (v := _at(speed[s], i)) is not None},
               "powerW": round(sum(v for s in sides if (v := _at(watts[s], i)) is not None)),
               "seconds": _at(times, i),
               "weight": _at(loads, i),
               "flags": []}
        if moved and max(moved) < GHOST_CM:
            rep["flags"].append("ghost")
        elif both and None not in cm.values():
            low, high = min(cm.values()), max(cm.values())
            if low < DROPOUT_CM and high >= SIDE_CM:
                weak = min(cm, key=cm.get)
                rep["flags"].append(f"{weak} side didn't complete")
        reps.append(rep)

    def rep_rom(rep):  # the rep's range of motion: the cables' mean, or the one cable that moved
        values = list(rep["romCm"].values())
        return sum(values) / len(values) if values else 0.0

    def rep_speed(rep):
        values = list(rep["speed"].values())
        return sum(values) / len(values) if values else 0.0

    real = [r for r in reps if "ghost" not in r["flags"] and not any("didn't complete" in f for f in r["flags"])]
    start = statistics.median(rep_rom(r) for r in real[:START_REPS]) if real else None
    if start:
        for rep in real:
            if rep_rom(rep) < PARTIAL_SHARE * start:
                rep["flags"].append("partial")

    counted = [r for r in reps if "ghost" not in r["flags"]]
    velocity_loss = None
    if len(counted) >= 3:
        best = max(rep_speed(r) for r in counted[:3])
        last = rep_speed(counted[-1])
        if best > 0:
            velocity_loss = round(max(0.0, (best - last) / best * 100), 1)

    partial = sum("partial" in r["flags"] for r in reps)
    incomplete = sum(any("didn't complete" in f for f in r["flags"]) for r in reps)
    summary = {
        "reps": count,
        "ghostReps": sum("ghost" in r["flags"] for r in reps),
        "partialReps": partial,
        "incompleteSideReps": incomplete,
        "startRomCm": round(start, 1) if start else None,
        "velocityLossPct": velocity_loss,
        "effort": effort_band(velocity_loss, form_broke=partial >= 2 or incomplete >= 1),
    }
    if both and real:
        left_rom = statistics.mean(r["romCm"]["left"] for r in real if "left" in r["romCm"])
        right_rom = statistics.mean(r["romCm"]["right"] for r in real if "right" in r["romCm"])
        left_speed = [r["speed"]["left"] for r in real if "left" in r["speed"]]
        right_speed = [r["speed"]["right"] for r in real if "right" in r["speed"]]
        summary["balance"] = {
            "romDiffPct": _pct(left_rom, right_rom),
            "shorterSide": "left" if left_rom < right_rom else "right",
            "speedDiffPct": _pct(statistics.mean(left_speed), statistics.mean(right_speed))
            if left_speed and right_speed else None,
        }
    return {"summary": summary, "reps": reps}


def compact(analysis: dict) -> dict:
    """A set's analysis without the rep-by-rep rows: the summary plus only the reps that were flagged,
    each with its flags and range of motion. A clean set lists none."""
    flagged = [{"rep": r["rep"], "flags": r["flags"], "romCm": r["romCm"]} for r in analysis["reps"] if r["flags"]]
    return {"summary": analysis["summary"], "flaggedReps": flagged}


SCORE_KEYS = (("score", "total"), ("actionRating", "rating"), ("completionScore", "completion"),
              ("amplitudeStableScore", "romStability"), ("forceControlScore", "forceControl"),
              ("bilateralBalanceScore", "leftRightBalance"))


def speediance_scores(raw: dict) -> dict | None:
    """Speediance's own per-exercise form scores, as stored. The sub-scores ran 2-5 on the one session
    checked, so they look like a 1-5 scale, but Speediance doesn't document them."""
    out = {name: raw[key] for key, name in SCORE_KEYS if raw.get(key) is not None}
    return out or None
