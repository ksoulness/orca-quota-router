#!/usr/bin/env python3
"""Unit tests for scripts/ratchet_check.py."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
RATCHET_SCRIPT = HERE / "scripts" / "ratchet_check.py"

sys.path.insert(0, str(HERE / "scripts"))
import ratchet_check  # noqa: E402


class RatchetCheckTests(unittest.TestCase):
    def test_cli_help_exits_zero(self):
        proc = subprocess.run(
            [sys.executable, str(RATCHET_SCRIPT), "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--repo", proc.stdout)
        self.assertIn("--json", proc.stdout)

    def test_all_checks_pass_on_oss_repo(self):
        tracked = ratchet_check._git_tracked_files(HERE)
        if not tracked:
            self.skipTest("non-git or untracked production workspace; full 4-check gate runs on OSS repo")
        proc = subprocess.run(
            [sys.executable, str(RATCHET_SCRIPT), "--repo", str(HERE), "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual(report["overall"], "PASS")
        by_name = {c["name"]: c for c in report["checks"]}
        self.assertEqual(by_name["privacy_scan"]["status"], "PASS")
        self.assertEqual(by_name["cli_help_smoke"]["status"], "PASS")
        self.assertEqual(by_name["gbk_encoding_safety"]["status"], "PASS")
        self.assertEqual(by_name["config_example_defaults"]["status"], "PASS")

    def test_cli_help_smoke_and_gbk_pass_on_current_repo(self):
        help_res = ratchet_check.check_cli_help_smoke(HERE)
        self.assertEqual(help_res["status"], "PASS", help_res)
        gbk_res = ratchet_check.check_gbk_encoding_safety(HERE)
        self.assertEqual(gbk_res["status"], "PASS", gbk_res)

    def test_privacy_scan_skips_non_git_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            res = ratchet_check.check_privacy_scan(Path(tmp))
            self.assertEqual(res["status"], "skipped")

    def test_privacy_scan_catches_leaked_patterns(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init"], cwd=tmp, check=True, capture_output=True)
            leaked_path = "C:\\Users\\" + "Administrator\\secret.txt"
            leaked_ip = "192.168." + "1.50"
            leaked_port = "http://127.0.0.1:" + "17863/api"
            (repo / "leak.txt").write_text(
                f"{leaked_path}\n{leaked_ip}\n{leaked_port}\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "add", "leak.txt"], cwd=tmp, check=True, capture_output=True)
            res = ratchet_check.check_privacy_scan(repo)
            self.assertEqual(res["status"], "FAIL")
            rules = {f["rule"] for f in res["findings"]}
            self.assertIn("win_admin_profile", rules)
            self.assertIn("private_ip", rules)
            self.assertIn("private_port", rules)

    def test_config_example_defaults_rejects_non_generic_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            bad_cfg = {
                "freecode": {"enabled": True},
                "execution_routing": {
                    "prefer_freecode_first": True,
                    "redirect_dsh_to_helium": True,
                },
                "sol": {"quota_source": "magpie"},
                "diy": {
                    "layers": {
                        "router": {"model": "freecode" + "-ds-fb"},
                        "execution": {},
                    }
                },
            }
            (repo / "config.example.json").write_text(
                json.dumps(bad_cfg),
                encoding="utf-8",
            )
            res = ratchet_check.check_config_example_defaults(repo)
            self.assertEqual(res["status"], "FAIL")
            self.assertGreaterEqual(len(res["errors"]), 5)


if __name__ == "__main__":
    unittest.main()
