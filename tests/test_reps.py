from __future__ import annotations

import unittest

from speediance_mcp.speediance.reps import analyse_set, effort_band, speediance_scores
from speediance_mcp.tools import sessions
from tests import fixtures as fx
from tests.helpers import make_app

# Seated Barbell Shoulder Press from a live session (2026-12-05, kg account), trimmed to the series
# the analysis reads. Set 1 at 22 kg: rep 1 is the bar being taken (2-3 cm), then 9 full reps
# slowing to 0.33 m/s. Set 2 at 23 kg: speed halves by rep 7, and on reps 8 and 10 the right cable
# didn't move at all.
PRESS_SET_1 = {
    "weights": [22.0] * 10,
    "leftAmplitudes": [0.02, 0.43, 0.41, 0.47, 0.49, 0.52, 0.53, 0.5, 0.52, 0.5],
    "rightAmplitudes": [0.03, 0.44, 0.44, 0.44, 0.48, 0.52, 0.48, 0.46, 0.45, 0.46],
    "leftRopeSpeeds": [0.3, 0.72, 0.7, 0.66, 0.68, 0.67, 0.63, 0.51, 0.57, 0.34],
    "rightRopeSpeeds": [0.31, 0.67, 0.75, 0.68, 0.61, 0.66, 0.56, 0.51, 0.49, 0.32],
    "leftFinishedTimes": [0.86, 3.38, 2.46, 1.79, 2.06, 1.98, 2.24, 2.12, 2.15, 2.73],
    "leftWatts": [32.5, 77.8, 77.6, 67.0, 68.5, 67.9, 64.8, 53.4, 59.6, 36.0],
    "rightWatts": [33.8, 72.2, 77.6, 71.3, 64.9, 69.7, 60.4, 55.0, 52.6, 36.0],
}
PRESS_SET_2 = {
    "weights": [23.0] * 10,
    "leftAmplitudes": [0.4, 0.39, 0.39, 0.44, 0.45, 0.45, 0.45, 0.36, 0.48, 0.36],
    "rightAmplitudes": [0.41, 0.39, 0.36, 0.42, 0.43, 0.44, 0.43, 0.0, 0.45, 0.0],
    "leftRopeSpeeds": [0.61, 0.67, 0.6, 0.61, 0.54, 0.46, 0.29, 0.46, 0.29, 0.17],
    "rightRopeSpeeds": [0.63, 0.66, 0.55, 0.59, 0.5, 0.44, 0.28, 0.0, 0.26, 0.0],
    "leftFinishedTimes": [2.01, 1.81, 1.9, 1.7, 1.9, 2.18, 2.67, 2.65, 3.73, 3.67],
    "leftWatts": [70.9, 80.4, 70.7, 66.7, 58.1, 53.9, 33.7, 48.0, 31.8, 19.3],
    "rightWatts": [76.3, 82.2, 69.4, 65.3, 55.1, 51.4, 32.0, 0.0, 30.6, 0.0],
}
# Set 3 at 21 kg, range of motion only: the last four reps were cut to about half.
PRESS_SET_3 = {
    "weights": [21.0] * 10,
    "leftAmplitudes": [0.47, 0.4, 0.37, 0.44, 0.48, 0.45, 0.25, 0.26, 0.33, 0.25],
    "rightAmplitudes": [0.45, 0.4, 0.37, 0.41, 0.48, 0.43, 0.25, 0.22, 0.29, 0.19],
    "leftRopeSpeeds": [0.6, 0.68, 0.51, 0.56, 0.28, 0.53, 0.26, 0.4, 0.55, 0.48],
    "rightRopeSpeeds": [0.57, 0.62, 0.47, 0.52, 0.28, 0.5, 0.2, 0.38, 0.55, 0.41],
}

CTT_REPS = [{
    "actionLibraryName": "Seated Barbell Shoulder Press", "actionLibraryGroupId": 536, "completionMethod": 1,
    "score": 14, "actionRating": 3, "completionScore": 5, "amplitudeStableScore": 3,
    "forceControlScore": 3, "bilateralBalanceScore": 3,
    "finishedReps": [
        {"finishedCount": 10, "targetCount": 10, "time": 10, "trainingInfoDetail": PRESS_SET_1},
        {"finishedCount": 0, "targetCount": 10, "time": 0, "trainingInfoDetail": {}},  # skipped
        {"finishedCount": 10, "targetCount": 10, "time": 10, "trainingInfoDetail": PRESS_SET_2},
    ],
}]


class TestAnalyseSet(unittest.TestCase):
    def test_ghost_rep_and_velocity_loss(self):
        got = analyse_set(PRESS_SET_1)
        self.assertEqual(got["reps"][0]["flags"], ["ghost"])
        self.assertEqual(got["reps"][1]["romCm"], {"left": 43.0, "right": 44.0})
        self.assertEqual(got["reps"][1]["speed"], {"left": 0.72, "right": 0.67})
        self.assertEqual(got["reps"][1]["weight"], 22.0)
        summary = got["summary"]
        self.assertEqual((summary["reps"], summary["ghostReps"], summary["partialReps"]), (10, 1, 0))
        # Fastest of the first three real reps (0.725) down to the last (0.33).
        self.assertEqual(summary["velocityLossPct"], 54.5)
        self.assertEqual(summary["effort"], "near failure")

    def test_a_cable_that_did_not_move_is_flagged_per_side(self):
        got = analyse_set(PRESS_SET_2)
        self.assertEqual(got["reps"][7]["flags"], ["right side didn't complete"])
        self.assertEqual(got["reps"][9]["flags"], ["right side didn't complete"])
        self.assertEqual(got["summary"]["incompleteSideReps"], 2)
        self.assertEqual(got["summary"]["ghostReps"], 0)
        self.assertEqual(got["summary"]["effort"], "near failure — form broke down")

    def test_shrinking_range_of_motion_is_flagged_partial(self):
        got = analyse_set(PRESS_SET_3)
        partial = [r["rep"] for r in got["reps"] if "partial" in r["flags"]]
        self.assertEqual(partial, [7, 8, 10])
        self.assertEqual(got["summary"]["startRomCm"], 41.2)
        self.assertEqual(got["summary"]["balance"]["shorterSide"], "right")
        # Speed recovered as the reps got shorter, so velocity alone would read "moderate".
        self.assertLess(got["summary"]["velocityLossPct"], 40)
        self.assertEqual(got["summary"]["effort"], "near failure — form broke down")

    def test_single_cable_set(self):
        got = analyse_set({"leftAmplitudes": [0.3, 0.31, 0.3], "leftRopeSpeeds": [0.6, 0.6, 0.55]})
        self.assertEqual(got["reps"][0]["romCm"], {"left": 30.0})
        self.assertNotIn("balance", got["summary"])
        self.assertEqual(got["summary"]["velocityLossPct"], 8.3)

    def test_no_telemetry(self):
        self.assertIsNone(analyse_set({}))
        self.assertIsNone(analyse_set({"weights": [20.0] * 5}))

    def test_effort_band(self):
        self.assertEqual(effort_band(10), "well short of failure")
        self.assertEqual(effort_band(30), "moderate — a few reps in reserve")
        self.assertEqual(effort_band(10, form_broke=True), "near failure — form broke down")
        self.assertIsNone(effort_band(None))

    def test_scores(self):
        self.assertEqual(speediance_scores(CTT_REPS[0]), {"total": 14, "rating": 3, "completion": 5,
                                                          "romStability": 3, "forceControl": 3,
                                                          "leftRightBalance": 3})
        self.assertIsNone(speediance_scores({}))


class TestSessionDetailReps(unittest.TestCase):
    def app(self):
        routes = fx.standard_routes()
        routes[("GET", fx.DETAIL + "cttTrainingInfoDetail/5001")] = CTT_REPS
        app, _ = make_app(self, routes)
        return app

    def test_reps_are_opt_in(self):
        got = sessions.get_session_detail(self.app(), 5001)
        self.assertNotIn("repAnalysis", got["exercises"][0])
        self.assertNotIn("speedianceScores", got["exercises"][0])

    def test_only_flagged_reps_unless_rep_detail(self):
        exercise = sessions.get_session_detail(self.app(), 5001, reps=True)["exercises"][0]
        first = exercise["repAnalysis"][0]
        self.assertNotIn("reps", first)
        self.assertEqual(first["flaggedReps"], [{"rep": 1, "flags": ["ghost"], "romCm": {"left": 2.0, "right": 3.0}}])
        full = sessions.get_session_detail(self.app(), 5001, reps=True, rep_detail=True)["exercises"][0]
        self.assertEqual(len(full["repAnalysis"][0]["reps"]), 10)

    def test_rep_analysis_follows_the_worked_sets(self):
        exercise = sessions.get_session_detail(self.app(), 5001, reps=True)["exercises"][0]
        # The skipped set is dropped, so analysis set numbers match setLog's.
        self.assertEqual([s["setIndex"] for s in exercise["setLog"]], [1, 2])
        self.assertEqual([a["setIndex"] for a in exercise["repAnalysis"]], [1, 2])
        self.assertEqual(exercise["repAnalysis"][1]["summary"]["incompleteSideReps"], 2)
        self.assertEqual(exercise["speedianceScores"]["romStability"], 3)


if __name__ == "__main__":
    unittest.main()
