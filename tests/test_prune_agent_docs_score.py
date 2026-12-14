from pathlib import Path
import subprocess
import sys
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "skills/ds-prune-agent-docs/scripts/score.py"


class ContextScoreTests(unittest.TestCase):
    def score(self, *tasks):
        args = [arg for task in tasks for arg in ["--task", *task.split()]]
        return subprocess.run([sys.executable, "-B", str(SCRIPT), *args], text=True, capture_output=True)

    def test_full_beats_root_after_domain_falls_short(self):
        result = self.score("9 8 8  7 7 9  4 6 6")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Retain A", result.stdout)

    def test_full_must_beat_retained_domain(self):
        result = self.score("9 9 10  8 8 8  6 6 6")
        self.assertIn("Retain B", result.stdout)

    def test_average_task_medians_before_deciding(self):
        result = self.score("10 10 0  9 9 9  6 6 6", "5 5 10  6 6 6  6 6 6")
        self.assertIn("Retain C", result.stdout)

    def test_incomplete_or_invalid_grades_have_no_verdict(self):
        for grade in ("", "nan", "-1", "11"):
            result = self.score("9 9 9  8 8 8  6 6 " + grade)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(result.stdout)
