import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
import unittest

SCRIPT = Path(__file__).with_name("audit_memory_hygiene.py")

class MemoryHygieneTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.bot = self.root / "bots" / "alpha"
        self.bot.mkdir(parents=True)
        (self.bot / "MEMORY.md").write_text("# Memory\n- stable fact\n", encoding="utf-8")
        (self.bot / "SOUL.md").write_text("soul", encoding="utf-8")
    def run_cli(self, *args, script=SCRIPT):
        return subprocess.run([sys.executable, str(script), *args, "--bots-dir", str(self.root / "bots")], capture_output=True)
    def test_green_and_read_only(self):
        before = {p: hashlib.sha256(p.read_bytes()).digest() for p in self.bot.iterdir()}
        self.assertEqual(self.run_cli("precheck").returncode, 1)
        self.assertEqual(self.run_cli("audit", "--out", str(self.root / "out.json")).returncode, 0)
        self.assertEqual(before, {p: hashlib.sha256(p.read_bytes()).digest() for p in self.bot.iterdir()})
    def test_limits_and_skill(self):
        memory = self.bot / "MEMORY.md"
        for text in ("x" * 3073, "x\n" * 41, "- 三层路由规则\n"):
            with self.subTest(text=text[:20]):
                memory.write_text(text, encoding="utf-8")
                out = self.root / "out.json"
                self.assertEqual(self.run_cli("precheck", "--out", str(out)).returncode, 0)
                self.assertTrue(json.loads(out.read_text(encoding="utf-8"))["bots"])
        self.assertIn("skill_overlap", json.loads(out.read_text(encoding="utf-8"))["bots"][0]["candidates"][0]["reasons"])
    def test_report_cannot_overwrite_memory(self):
        self.assertEqual(self.run_cli("audit", "--out", str(self.bot / "MEMORY.md")).returncode, 2)

    def test_settings_drift_wakes_with_clean_memory(self):
        clone = self.root / "clone"
        clone.mkdir()
        installer = SCRIPT.with_name("install_orca_integration.py")
        audit = clone / SCRIPT.name
        shutil.copyfile(SCRIPT, audit)
        shutil.copyfile(installer, clone / installer.name)
        shutil.copytree(SCRIPT.parent / "skills", clone / "skills")
        (self.bot / "bot.json").write_text('{"name": "Alpha"}', encoding="utf-8")
        agents = self.bot / "AGENTS.md"
        agents.write_text("Refer to SOUL.md.\n", encoding="utf-8")
        out = self.root / "out.json"
        self.assertEqual(self.run_cli("precheck", "--check-orca-settings", "--out", str(out), script=audit).returncode, 0)
        report = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(report["summary"]["over_limit"], 0)
        self.assertTrue(report["orca_settings"]["managed_changes"])
        self.assertEqual(report["orca_settings"]["agents_attention"], [])
        subprocess.run([sys.executable, "-X", "utf8", str(clone / installer.name),
                        "--bot-root", str(self.root / "bots")],
                       capture_output=True, check=True)
        self.assertEqual(self.run_cli("precheck", "--check-orca-settings", script=audit).returncode, 1)
        agents.write_text("Missing managed reference.\n", encoding="utf-8")
        self.assertEqual(self.run_cli("precheck", "--check-orca-settings", "--out", str(out), script=audit).returncode, 0)
        self.assertEqual(json.loads(out.read_text(encoding="utf-8"))["orca_settings"]["agents_attention"], [str(agents)])
