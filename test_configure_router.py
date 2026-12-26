#!/usr/bin/env python3
"""Unit tests for configure_router.py L3 default choice & redirect_dsh_to_helium plugin contract."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent


class ConfigureRouterTests(unittest.TestCase):
    def _run(self, cfg_path: Path, *args: str) -> dict:
        proc = subprocess.run(
            [sys.executable, str(HERE / "configure_router.py"), "--config", str(cfg_path), *args],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
        return json.loads(proc.stdout)

    def _base_config(self) -> dict:
        return {
            "diy": {
                "quota_fields": {
                    "neon_20x_weekly_min_remaining_percent": 10.0,
                    "gpt_pro_weekly_min_remaining_percent": 10.0,
                },
                "layers": {
                    "execution": {
                        "default_choice": "auto",
                        "choices": {
                            "dsh": {"agent": "dsh", "model": "nas/group/deepseek-v4-1-flash", "effort": "low"},
                            "lite": {"agent": "dsh", "model": "nas/group/lite", "effort": "low"},
                            "helium": {"agent": "antigravity", "model": "gemini-helium", "effort": "medium"},
                        },
                    }
                },
            },
            "execution_routing": {"redirect_dsh_to_helium": False},
        }

    def test_set_default_choice_preserves_choice_being_edited(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(json.dumps(self._base_config()), encoding="utf-8")

            self._run(
                cfg_path,
                "set-layer",
                "execution",
                "--choice",
                "lite",
                "--set-default-choice",
                "auto",
                "--effort",
                "low",
            )
            saved = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["diy"]["layers"]["execution"]["default_choice"], "auto")
            self.assertEqual(saved["diy"]["layers"]["execution"]["choices"]["lite"]["effort"], "low")

    def test_redirect_dsh_to_helium_flag_toggles_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(json.dumps(self._base_config()), encoding="utf-8")

            self._run(
                cfg_path,
                "set-layer",
                "execution",
                "--choice",
                "helium",
                "--set-default-choice",
                "helium",
                "--redirect-dsh-to-helium",
                "true",
            )
            saved = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["diy"]["layers"]["execution"]["default_choice"], "helium")
            self.assertTrue(saved["execution_routing"]["redirect_dsh_to_helium"])

            self._run(cfg_path, "set-layer", "execution", "--redirect-dsh-to-helium", "false")
            saved = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertFalse(saved["execution_routing"]["redirect_dsh_to_helium"])

    def test_plugin_worker_and_panel_wire_l3_policy_controls(self):
        worker_js = (HERE / "orca-plugin" / "worker.mjs").read_text(encoding="utf-8")
        self.assertIn("--set-default-choice", worker_js)
        self.assertIn("--redirect-dsh-to-helium", worker_js)

        panel_html = (HERE / "orca-plugin" / "panel" / "index.html").read_text(encoding="utf-8")
        for needle in (
            'id="execDefaultChoice"',
            'id="execRedirectHelium"',
            'id="execEffectiveBadge"',
            "computeEffectiveExecChoice",
            "computeEffectiveExecMeta",
            "syncExecChoiceLabels",
            "重置前自动冲刺",
            "execChoiceTouched",
            "redirectDshToHelium",
            "defaultChoice",
        ):
            self.assertIn(needle, panel_html)

    def test_detect_env_codex_only_host_and_apply_preserves_l1_and_analysis_chats(self):
        import configure_router

        cfg = {
            "diy": {
                "layers": {
                    "router": {
                        "default_choice": "dsh",
                        "choices": {
                            "dsh": {"agent": "codex", "model": "nas-magpie/group/deepseek-v4-1-flash", "effort": "low"}
                        },
                    },
                    "execution": {
                        "default_choice": "auto",
                        "choices": {
                            "dsh": {"agent": "codex", "model": "nas-magpie/group/deepseek-v4-1-flash", "effort": "default"},
                            "lite": {"agent": "codex", "model": "nas-magpie/group/lite", "effort": "low"},
                        },
                    },
                }
            },
            "execution_routing": {},
            "analysis_chats": {"JsBot": {"session_id": "keep-me"}},
        }
        report = configure_router.detect_environment(
            cfg,
            installed_payload={"result": {"agents": [{"id": "codex"}, {"id": "antigravity"}]}},
            models_payload={"result": {"models": ["nas-magpie/group/deepseek-v4-1-flash", "nas-magpie/group/free", "gemini-helium"]}},
            bots_payload={"result": {"bots": [{"name": "JsBot"}, {"name": "Router"}]}},
        )
        self.assertEqual(report["host_type"], "codex_only_host")
        self.assertEqual(report["detected_prefix"], "nas-magpie/group/")
        self.assertTrue(report["has_helium"])
        self.assertTrue(report["has_free_model"])
        self.assertEqual(report["bot_count"], 2)
        self.assertTrue(any("lite" in w for w in report["warnings"]))
        self.assertTrue(any("default" in w for w in report["warnings"]))

        updated, changes = configure_router.apply_detected_env(cfg, report)
        self.assertTrue(changes)
        # Hard guarantee: L1 router and analysis_chats are untouched
        self.assertEqual(updated["diy"]["layers"]["router"], cfg["diy"]["layers"]["router"])
        self.assertEqual(updated["analysis_chats"], cfg["analysis_chats"])
        # L3 effort normalized and missing free/helium added
        self.assertEqual(updated["diy"]["layers"]["execution"]["choices"]["dsh"]["effort"], "low")
        self.assertIn("free", updated["diy"]["layers"]["execution"]["choices"])
        self.assertIn("helium", updated["diy"]["layers"]["execution"]["choices"])
        self.assertEqual(updated["execution_routing"]["prefer_helium_before_reset_hours"], 48.0)


if __name__ == "__main__":
    unittest.main()
