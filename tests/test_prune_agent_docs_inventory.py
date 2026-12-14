import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "skills/ds-prune-agent-docs/scripts/inventory.py"


class InventoryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.git("init", "-q")

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.root)

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def inventory(self, *args):
        output = subprocess.check_output([sys.executable, "-B", str(SCRIPT), *args], cwd=self.root)
        return json.loads(output)

    def test_counts_and_referrers_follow_current_files(self):
        self.write("AGENTS.md", "[rule](docs/my%20rule.md#scope)\n")
        self.write("docs/my rule.md", "é\nlast")
        self.write("docs/guide.mdx", "[rule](./my%20rule.md)")
        self.write("verify.py", "read('AGENTS.md')\nread('AGENTS.md')\n")
        self.write("other/AGENTS.md", "")
        self.git("add", ".")
        before = self.inventory()
        files = before["files"]
        self.assertEqual(before["totals"]["files"], 4)
        self.assertEqual(files["docs/my rule.md"]["bytes"], 7)
        self.assertEqual(files["docs/my rule.md"]["loc"], 2)
        self.assertEqual(files["docs/my rule.md"]["incoming"], ["AGENTS.md", "docs/guide.mdx"])
        self.assertEqual(files["AGENTS.md"]["incoming"], ["verify.py"])
        self.assertEqual(files["other/AGENTS.md"]["incoming"], [])
        self.assertEqual(files["other/AGENTS.md"]["loc"], 0)

        (self.root / "docs/guide.mdx").unlink()
        self.write("AGENTS.md", "")
        self.write(".cursor/rules/new.mdc", "check")
        after = self.inventory()
        self.assertEqual(after["files"]["docs/my rule.md"]["incoming"], [])
        self.assertEqual(after["totals"], {"files": 4, "loc": 3, "bytes": 12})

    def test_custom_rules_images_and_symlinks(self):
        self.write("policy/custom.rule", "test")
        self.write(".cursorrules", "test")
        self.write("skills/deploy/SKILL.md", "test")
        self.write(".gitignore", "ignored.md\n")
        self.write("ignored.md", "ignored")
        (self.root / "linked.md").symlink_to("ignored.md")
        (self.root / "PR 1.png").write_bytes(b"\x89PNG\x00\n")
        self.git("add", ".")
        report = self.inventory("policy/custom.rule", "PR 1.png")
        self.assertEqual(set(report["files"]), {
            "policy/custom.rule", ".cursorrules", "skills/deploy/SKILL.md", "PR 1.png"})
        self.assertIsNone(report["files"]["PR 1.png"]["loc"])
        self.assertEqual(report["totals"], {"files": 4, "loc": 3, "bytes": 18})
        self.assertIn("linked.md", report["skipped"])
