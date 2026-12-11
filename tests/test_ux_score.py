import json
from pathlib import Path
import subprocess
import sys
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "skills/ds-ux/scripts/score.py"
JUDGES = ("codex", "claude", "antigravity")
CATEGORIES = ("typography", "hierarchy", "spacing", "contrast", "iconography", "polish", "clarity")


def matrices(value):
    return {judge: {key: [value] * 3 for key in CATEGORIES} for judge in JUDGES}


def pair():
    return {"baseline": matrices(7), "candidate": matrices(8),
            "recommendations": dict.fromkeys(JUDGES, "ACCEPT"), "checks": True, "journey": True}


class ScoreTests(unittest.TestCase):
    def run_score(self, data, *args):
        result = subprocess.run([sys.executable, "-B", str(SCRIPT), *args], input=json.dumps(data),
                                text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_scoring_only_combines_cells_before_weighting_devices(self):
        scores = matrices(9)
        scores["codex"]["spacing"][0] = 2
        scores["claude"]["clarity"][0] = 2
        scores["antigravity"]["contrast"][2] = 2
        result = self.run_score({"baseline": scores})
        self.assertEqual(result["decision"], "SCORED")
        self.assertEqual(result["baseline"]["devices"], {"mobile": 7, "tablet": 9, "desktop": 8})
        self.assertEqual(result["baseline"]["aggregate"], 7.7)
        self.assertEqual(len(result["baseline"]["lowest"]), 3)

    def test_one_judges_regression_hidden_by_council_minimum(self):
        data = pair()
        data["baseline"]["claude"]["clarity"][1] = 9
        result = self.run_score(data)
        self.assertEqual(result["decision"], "REVISE")
        self.assertEqual(result["regressions"], ["claude.clarity.tablet"])

    def test_unrounded_gain_can_win_and_a_tie_cannot(self):
        data = pair()
        data["candidate"] = matrices(7)
        self.assertEqual(self.run_score(data)["decision"], "REVISE")
        for judge in JUDGES:
            data["candidate"][judge]["polish"][2] = 7.5
        result = self.run_score(data)
        self.assertEqual(result["baseline"]["aggregate"], result["candidate"]["aggregate"])
        self.assertGreater(result["delta"], 0)
        self.assertEqual(result["decision"], "ACCEPT")

    def test_missing_or_unobserved_input_stays_pending(self):
        for key in ("checks", "journey", "recommendations"):
            data = pair()
            del data[key]
            self.assertEqual(self.run_score(data)["decision"], "PENDING")
        data = pair()
        del data["candidate"]["codex"]
        self.assertEqual(self.run_score(data)["decision"], "PENDING")
        for cell in (None, 6.3, True, 11, -1, "n/a"):
            data = pair()
            data["baseline"]["claude"]["contrast"][1] = cell
            result = self.run_score(data)
            self.assertEqual(result["decision"], "PENDING")
            self.assertNotIn("baseline", result)

    def test_checks_and_individual_judgments_can_block_improvement(self):
        for change in ({"checks": False}, {"journey": False},
                       {"recommendations": {**pair()["recommendations"], "codex": "REVISE"}}):
            self.assertEqual(self.run_score({**pair(), **change})["decision"], "REVISE")

    def test_smaller_roster_must_be_explicit(self):
        data = {"baseline": {"codex": matrices(9)["codex"]}}
        self.assertEqual(self.run_score(data)["decision"], "PENDING")
        self.assertEqual(self.run_score(data, "--reviewer", "codex")["decision"], "SCORED")
