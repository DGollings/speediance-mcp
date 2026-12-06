"""Generate the Axiom dashboards for the `speediance` dataset (see `speediance-mcp sync` and axiom.py).

    python contrib/axiom/build_dashboards.py [dataset]   # writes contrib/axiom/*.json

Each JSON file is a dashboard document for Axiom's v2 dashboards API (create it in the UI's import, the
API, or the Axiom MCP's createDashboard). Every query reads the flat events the exporter writes:
kind = session | exercise | set | rep | hr | body.
"""

from __future__ import annotations

import json
import re
import sys
import uuid
from pathlib import Path

DS = sys.argv[1] if len(sys.argv) > 1 else "speediance"
D = f"['{DS}']"
OUT = Path(__file__).parent
MAX_HR = 177  # the athlete's max heart rate (Speediance profile); zones are % of it

REAL_REP = 'kind == "rep" and ghost == false'
# Moves where the handles are static anchors: their cable telemetry says nothing about form.
ANCHORS = '"Dual-Handle Dead Bug", "Dual-Handle Straight-Arm Reverse Crunch"'


def zone_case(field: str) -> str:
    cuts = [(0.5, "Z0 rest"), (0.6, "Z1 easy"), (0.7, "Z2 moderate"), (0.8, "Z3 hard"), (0.9, "Z4 very hard")]
    parts = ", ".join(f'{field} < {round(MAX_HR * c)}, "{name} (<{round(MAX_HR * c)})"' for c, name in cuts)
    return f'case({parts}, "Z5 max (≥{round(MAX_HR * 0.9)})")'


class Dash:
    def __init__(self, name: str, description: str, window: str):
        self.doc = {"name": name, "owner": "X-AXIOM-EVERYONE", "description": description, "schemaVersion": 2,
                    "refreshTime": 300, "timeWindowStart": window, "timeWindowEnd": "qr-now",
                    "charts": [], "layout": [], "sections": []}
        self.y = 0
        self.x = 0
        self.row_h = 0
        self.section = None

    def add_section(self, title: str, collapsed: bool = False):
        self.newline()
        sid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{self.doc['name']}/{title}"))
        self.doc["sections"].append({"id": sid, "title": title, "defaultCollapsed": collapsed})
        self.section = sid

    def newline(self):
        self.y += self.row_h
        self.x, self.row_h = 0, 0

    def chart(self, kind: str, w: int, h: int, **fields):
        if self.x + w > 12:
            self.newline()
        cid = f"c{len(self.doc['charts']) + 1}"
        chart = {"id": cid, "type": kind, **fields}
        if self.section:
            chart["sectionId"] = self.section
        self.doc["charts"].append(chart)
        self.doc["layout"].append({"i": cid, "x": self.x, "y": self.y, "w": w, "h": h})
        self.x += w
        self.row_h = max(self.row_h, h)
        return self

    def note(self, text: str, w: int = 12, h: int = 2):
        return self.chart("Note", w, h, text=text)

    def stat(self, name: str, apl: str, w: int = 2, h: int = 3, **extra):
        return self.chart("Statistic", w, h, name=name, query={"apl": apl}, **extra)

    def series(self, name: str, apl: str, w: int = 6, h: int = 6, variant: str = "line", **opts):
        return self.chart("TimeSeries", w, h, name=name,
                          query={"apl": apl, "queryOptions": {"timeSeriesVariant": variant, "displayNull": "span", **opts}})

    def table(self, name: str, apl: str, w: int = 12, h: int = 6, columns: list[str] | None = None):
        """A Table renders as columns only when its query ENDS in `summarize`; anything after it (extend,
        project, order by) makes Axiom show raw events instead. So the trailing order/project is dropped
        and, with `columns`, the rows are re-grouped by them (the last one aggregated, so no count_)."""
        apl = re.sub(r"\s*\|\s*order by [^|]*$", "", apl)
        if columns:
            apl = re.sub(r"\s*\|\s*project [^|]*$", "", apl)
            # A table grouped by _time renders empty (<nil>): Axiom treats it as a time series. Group by
            # a local-time string instead (Amsterdam; summer time approximated as April-October).
            if "_time" in columns:
                apl += (' | extend started = format_datetime(_time + iff(monthofyear(_time) between (4 .. 10), 2h, 1h), '
                        '"yyyy-MM-dd HH:mm")')
                columns = ["started" if c == "_time" else c for c in columns]
            *keys, last = columns
            apl += f" | summarize {last} = max({last}) by {', '.join(keys)}"
        return self.chart("Table", w, h, name=name, query={"apl": apl})

    def pie(self, name: str, apl: str, w: int = 4, h: int = 6):
        return self.chart("Pie", w, h, name=name, query={"apl": apl})

    def write(self, filename: str):
        if not self.doc["sections"]:
            del self.doc["sections"]
        (OUT / filename).write_text(json.dumps(self.doc, indent=2, ensure_ascii=False) + "\n")


LEVEL = (f"{D} | where {REAL_REP} | summarize reps = count(), kg = sum(weight) "
         "| extend xp = toint(kg / 10 + reps) | extend level = toint(floor(sqrt(xp / 25.0))) + 1")


def overview():
    d = Dash("🏋️ Speediance · Overview", "Every block on the Gym Monster: volume, time, muscles and the session log.",
             "qr-now-90d")
    d.note("**Two short blocks a day between coding sessions.** Volume is the machine's own total (load × reps). "
           "*XP* = reps + kg lifted / 10; each level needs 25 × level² XP. Data: `speediance-mcp sync`.")
    d.stat("⭐ Level", f"{LEVEL} | project level", colorScheme="Purple")
    d.stat("✨ XP", f"{LEVEL} | project xp", colorScheme="Purple")
    d.stat("🧱 Blocks", f'{D} | where kind == "session" and health_import == false | summarize count()', colorScheme="Blue")
    d.stat("📅 Days trained", f'{D} | where kind == "session" | summarize dcount(bin(_time, 1d))', colorScheme="Teal")
    d.stat("🏋️ Tonnes moved", f'{D} | where kind == "session" | summarize round(sum(volume) / 1000, 1)',
           colorScheme="Orange", customUnits="t")
    d.stat("⏱️ Hours", f'{D} | where kind == "session" | summarize round(sum(minutes) / 60, 1)',
           colorScheme="Green", customUnits="h")
    d.series("Volume per day, by block", f'{D} | where kind == "session" | summarize volume = sum(volume) '
             "by bin(_time, 1d), block", w=8, variant="bars")
    d.pie("Volume by body part", f'{D} | where kind == "set" | summarize volume = sum(volume) by body_part')
    d.series("Training minutes per day", f'{D} | where kind == "session" | summarize minutes = sum(minutes) '
             "by bin(_time, 1d)", variant="bars")
    d.series("Sets per day, by muscle", f'{D} | where kind == "set" | summarize sets = count() by bin(_time, 1d), muscle',
             variant="bars")
    d.table("Session log", f'{D} | where kind == "session" '
            "| project _time, block, session_title, minutes, sets, reps, volume, calories, rpe, avg_hr, max_hr "
            "| order by _time desc", h=7, columns=["_time", "block", "session_title", "minutes", "sets", "reps", "volume",
                                                 "calories", "rpe", "avg_hr", "max_hr"])
    d.write("overview.json")


def trophies():
    d = Dash("🏆 Speediance · Trophy Room", "Levels, achievements and personal bests, all time.", "qr-now-3650d")
    d.note("**Achievements unlock from the archive** — nothing to claim, just train. "
           "Estimated 1RMs use Epley on the set's load and its real reps (ghost reps excluded).")
    d.stat("⭐ Level", f"{LEVEL} | project level", w=3, colorScheme="Purple")
    d.stat("➡️ XP to next level", f"{LEVEL} | extend to_go = toint(25 * level * level) - xp | project to_go",
           w=3, colorScheme="Purple")
    d.stat("🥇 Speediance PB flags", f'{D} | where kind == "exercise" | summarize countif(pr_weight == true) '
           "+ countif(pr_volume == true) + countif(pr_1rm == true)", w=3, colorScheme="Yellow")
    d.stat("🔁 Clean reps", f"{D} | where {REAL_REP} and partial == false and one_side == false | summarize count()",
           w=3, colorScheme="Teal")

    def goal(label, apl_value, target):
        return f'({apl_value} | extend achievement = "{label}", goal = {float(target)})'

    s = f'{D} | where kind == "session" and health_import == false'
    best = lambda ex: f'{D} | where kind == "set" and exercise == "{ex}" | summarize v = max(est_1rm)'  # noqa: E731
    goals = [
        goal("🏁 First block", f"{s} | summarize v = count()", 1),
        goal("🧱 10 blocks", f"{s} | summarize v = count()", 10),
        goal("🧱 50 blocks", f"{s} | summarize v = count()", 50),
        goal("🧱 250 blocks", f"{s} | summarize v = count()", 250),
        goal("📅 7 training days", f"{s} | summarize v = dcount(bin(_time, 1d))", 7),
        goal("📅 30 training days", f"{s} | summarize v = dcount(bin(_time, 1d))", 30),
        goal("📅 100 training days", f"{s} | summarize v = dcount(bin(_time, 1d))", 100),
        goal("🔁 1,000 reps", f"{D} | where {REAL_REP} | summarize v = count()", 1000),
        goal("🔁 10,000 reps", f"{D} | where {REAL_REP} | summarize v = count()", 10000),
        goal("🔁 50,000 reps", f"{D} | where {REAL_REP} | summarize v = count()", 50000),
        goal("🏋️ 10 tonnes", f"{s} | summarize v = sum(volume) / 1000", 10),
        goal("🏋️ 100 tonnes", f"{s} | summarize v = sum(volume) / 1000", 100),
        goal("🏋️ 1,000 tonnes", f"{s} | summarize v = sum(volume) / 1000", 1000),
        goal("🦵 Squat est. 1RM 130 kg", best("Barbell Squat"), 130),
        # The Gym Monster tops out at 100 kg, so a 1RM past ~130 is only an estimate from high-rep sets,
        # where Epley stops being reliable. Maxing the machine is the honest top goal.
        goal("🦵 Max out the machine: squat 100 kg × 10",
             f'{D} | where kind == "set" and exercise == "Barbell Squat" and weight >= 100 | summarize v = todouble(max(real_reps))', 10),
        goal("💪 Bench est. 1RM 80 kg", best("Barbell Bench Press"), 80),
        goal("💪 Bench est. 1RM 100 kg", best("Barbell Bench Press"), 100),
        goal("🎯 Shoulder press est. 1RM 45 kg", best("Seated Barbell Shoulder Press"), 45),
        goal("🎯 Shoulder press est. 1RM 55 kg", best("Seated Barbell Shoulder Press"), 55),
        goal("🚣 Row est. 1RM 110 kg", best("Barbell Bent Over Row"), 110),
        goal("⏱️ 24 hours under the bar", f"{s} | summarize v = sum(minutes) / 60", 24),
        goal("❤️ 60 min at 70%+ max HR", f'{D} | where kind == "hr" and bpm >= {round(MAX_HR * 0.7)} '
             "| summarize v = count() / 60.0", 60),
    ]
    d.table("Achievements", "union " + ", ".join(goals)
            + ' | extend v = coalesce(v, 0.0) | extend progress = strcat(tostring(round(min_of(v, goal), 1)), " / ", tostring(goal)), '
              'pct = round(100.0 * min_of(v, goal) / goal, 0), status = iff(v >= goal, "🏆 unlocked", "🔒 locked") '
              "| project achievement, status, progress, pct | order by pct desc", w=7, h=12,
            columns=["achievement", "status", "progress", "pct"])
    d.table("Personal records (estimated 1RM)", f'{D} | where kind == "set" and isnotnull(est_1rm) '
            "| summarize best_1rm = max(est_1rm), top_weight = max(weight), sets = count(), "
            "last_trained = max(_time) by exercise | order by best_1rm desc", w=5, h=12)
    d.write("trophies.json")


MAIN_LIFTS = ('"Barbell Squat", "Barbell Bench Press", "Seated Barbell Shoulder Press", "Barbell Bent Over Row", '
              '"Barbell Romanian Deadlift", "Seated Barbell Lat Pulldown", "Barbell Hip Thrust"')


def strength():
    d = Dash("📈 Speediance · Strength", "Estimated 1RM and load per lift over time, weekly volume per muscle.",
             "qr-now-90d")
    d.note("Estimated 1RM = Epley on each set (load × (1 + real reps / 30)); the best set of the day is plotted. "
           "Assessment 1RMs (4 Dec 2026): **squat 124 · row 103 · bench 67 · shoulder press 37 kg**.")
    d.series("Estimated 1RM, main lifts", f'{D} | where kind == "set" and exercise in ({MAIN_LIFTS}) '
             "| summarize est_1rm = max(est_1rm) by bin(_time, 1d), exercise", w=12, h=7)
    d.series("Working weight (top set per day)", f'{D} | where kind == "set" | summarize weight = max(weight) '
             "by bin(_time, 1d), exercise", w=6, h=7)
    d.series("Weekly sets per muscle", f'{D} | where kind == "set" | summarize sets = count() by bin(_time, 7d), muscle',
             w=6, h=7, variant="bars")
    d.table("Lift summary", f'{D} | where kind == "set" | summarize sessions = dcount(training_id), sets = count(), '
            "reps = sum(real_reps), best_1rm = max(est_1rm), top_weight = max(weight), volume = sum(volume), "
            "avg_velocity_loss = round(avg(velocity_loss_pct), 1) by exercise, muscle | order by volume desc", h=7)
    d.table("Speediance's own form scores (average)", f'{D} | where kind == "exercise" '
            "| summarize sessions = count(), total = round(avg(score_total), 1), rom_stability = round(avg(score_romStability), 1), "
            "force_control = round(avg(score_forceControl), 1), balance = round(avg(score_leftRightBalance), 1) "
            "by exercise | order by total desc", h=6)
    d.write("strength.json")


def form_lab():
    d = Dash("🔬 Speediance · Form Lab", "Per-rep cable telemetry: range of motion, bar speed, effort and left/right balance.",
             "qr-now-30d")
    d.note("Every rep is recorded per cable. **Ghost** = the bar being picked up; **partial** = under 70% of the "
           "set's opening range; **one-sided** = one cable didn't move. Velocity loss over ~40% means near failure. "
           "Narrow the time range to one session to see the fatigue curve rep by rep.")
    real_scope = f"{D} | where kind == \"rep\" and exercise !in ({ANCHORS})"
    d.stat("👻 Ghost reps", f"{real_scope} | summarize round(100.0 * countif(ghost == true) / count(), 1)",
           w=3, customUnits="%", colorScheme="Grey")
    d.stat("✂️ Partial reps", f"{real_scope} | summarize round(100.0 * countif(partial == true) / count(), 1)",
           w=3, customUnits="%", colorScheme="Orange")
    d.stat("⚖️ One-sided reps", f"{real_scope} | summarize round(100.0 * countif(one_side == true) / count(), 1)",
           w=3, customUnits="%", colorScheme="Red")
    d.stat("📉 Avg velocity loss", f'{D} | where kind == "set" and exercise !in ({ANCHORS}) '
           "| summarize round(avg(velocity_loss_pct), 1)", w=3, customUnits="%", colorScheme="Blue")
    d.table("Left vs right (both cables, real reps)", f"{D} | where {REAL_REP} and one_side == false and exercise !in ({ANCHORS}) "
            "and isnotnull(left_cm) and isnotnull(right_cm) | summarize left_cm = round(avg(left_cm), 1), "
            "right_cm = round(avg(right_cm), 1), left_speed = round(avg(left_speed), 2), right_speed = round(avg(right_speed), 2), "
            "reps = count() by exercise | extend rom_gap_pct = round(100.0 * (left_cm - right_cm) / max_of(left_cm, right_cm), 1), "
            'shorter = iff(left_cm < right_cm, "left", "right") | order by abs(rom_gap_pct) desc', w=7, h=7,
            columns=["exercise", "shorter", "rom_gap_pct", "left_cm", "right_cm", "left_speed", "right_speed", "reps"])
    d.pie("How hard were the sets?", f'{D} | where kind == "set" and isnotnull(effort) and exercise !in ({ANCHORS}) '
          "| summarize sets = count() by effort", w=5, h=7)
    d.series("Bar speed per rep", f"{D} | where {REAL_REP} and exercise !in ({ANCHORS}) "
             "| summarize speed = avg(speed) by bin_auto(_time), exercise", w=6, h=7, variant="lines")
    d.series("Range of motion per rep (cm)", f"{D} | where {REAL_REP} and exercise !in ({ANCHORS}) "
             "| summarize rom_cm = avg(rom_cm) by bin_auto(_time), exercise", w=6, h=7, variant="lines")
    d.table("Fatigue curve: average bar speed by rep number", f"{D} | where {REAL_REP} and rep <= 15 and exercise !in ({ANCHORS}) "
            "| summarize speed = round(avg(speed), 2) by exercise, rep | order by exercise asc, rep asc", w=6, h=8)
    d.table("Sets that broke down", f'{D} | where kind == "set" and (partial_reps >= 2 or incomplete_side_reps >= 1) '
            f"and exercise !in ({ANCHORS}) "
            "| project _time, exercise, set_index, weight, reps, partial_reps, incomplete_side_reps, velocity_loss_pct, shorter_side "
            "| order by _time desc", w=6, h=8, columns=["_time", "exercise", "set_index", "weight", "reps", "shorter_side",
                                                        "partial_reps", "incomplete_side_reps", "velocity_loss_pct"])
    d.write("form-lab.json")


def heart_and_body():
    d = Dash("❤️ Speediance · Heart & Body", "Heart rate during training (watch) and body measurements.",
             "qr-now-30d")
    d.note(f"Heart-rate zones are % of max HR **{MAX_HR}**. Body measurements come from Speediance "
           "(the scale, once it syncs through the phone's health app).")
    d.stat("⚖️ Weight", f'{D} | where kind == "body" and metric == "weight" | summarize arg_max(_time, value) | project value',
           w=3, customUnits="kg", colorScheme="Teal")
    d.stat("📐 BMI", f'{D} | where kind == "body" and metric == "bmi" | summarize arg_max(_time, value) | project value',
           w=3, colorScheme="Teal")
    d.stat("💓 Avg training HR", f'{D} | where kind == "hr" | summarize round(avg(bpm))', w=3, customUnits="bpm",
           colorScheme="Red")
    d.stat("🔥 Peak HR", f'{D} | where kind == "hr" | summarize max(bpm)', w=3, customUnits="bpm", colorScheme="Red")
    d.series("Heart rate", f'{D} | where kind == "hr" | summarize avg_bpm = avg(bpm), max_bpm = max(bpm) by bin_auto(_time)',
             w=8, h=7)
    d.pie("Minutes per heart-rate zone", f'{D} | where kind == "hr" | extend zone = {zone_case("bpm")} '
          "| summarize minutes = round(count() / 60.0, 1) by zone", w=4, h=7)
    d.table("Heart rate per block", f'{D} | where kind == "session" and hr_samples > 0 '
            "| project _time, block, session_title, avg_hr, max_hr, min_hr, minutes, calories | order by _time desc", w=6, h=7,
            columns=["_time", "block", "session_title", "minutes", "calories", "min_hr", "avg_hr", "max_hr"])
    d.series("Body weight", f'{D} | where kind == "body" and metric == "weight" '
             "| summarize weight = max(value) by bin(_time, 1d)", w=6, h=7)
    # Not aiDietaryIntake: with no food logged anywhere it is Speediance's own estimate, not a measurement.
    d.series("Daily steps", f'{D} | where kind == "body" and metric == "steps" '
             "| summarize steps = max(value) by bin(_time, 1d)", w=12, h=6, variant="bars")
    d.write("heart-body.json")


if __name__ == "__main__":
    for build in (overview, trophies, strength, form_lab, heart_and_body):
        build()
    print("wrote", ", ".join(sorted(p.name for p in OUT.glob("*.json"))))
