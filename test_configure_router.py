#!/usr/bin/env python3
"""Unit tests for configure_router.py L3 default choice & redirect_dsh_to_helium plugin contract."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent


class ConfigureRouterTests(unittest.TestCase):
    def _run(self, cfg_path: Path, *args: str) -> dict:
        env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
        proc = subprocess.run(
            [sys.executable, str(HERE / "configure_router.py"), "--config", str(cfg_path), *args],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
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

    def test_detect_env_magpie_suggestion_logic(self):
        import configure_router

        with mock.patch("shutil.which", return_value=None):
            # Pure Orca host -> no magpie detected
            pure_cfg = {
                "diy": {"layers": {"execution": {"choices": {"dsh": {"agent": "codex", "model": "gpt-6.2-sol", "effort": "low"}}}}},
                "sol": {"quota_source": "orca", "ssh_host": ""},
            }
            rep_pure = configure_router.detect_environment(
                pure_cfg,
                installed_payload={"result": {"agents": [{"id": "codex"}]}},
                models_payload={"result": {"models": ["gpt-6.2-sol", "gemini-helium"]}},
                bots_payload={"result": {"bots": []}},
            )
            self.assertEqual(rep_pure["sol_quota_source"], "orca")
            self.assertFalse(rep_pure["magpie_detected"])
            self.assertIn("无需配置 Magpie/SSH", rep_pure["magpie_suggestion"])

            # Magpie prefix detected while quota_source is still orca -> suggest switching (do NOT force!)
            mag_orca_cfg = {
                "diy": {"layers": {"execution": {"choices": {"dsh": {"agent": "dsh", "model": "nas/group/deepseek-v4-1-flash", "effort": "low"}}}}},
                "sol": {"quota_source": "orca", "ssh_host": ""},
            }
            rep_suggest = configure_router.detect_environment(
                mag_orca_cfg,
                installed_payload={"result": {"agents": [{"id": "dsh"}]}},
                models_payload={"result": {"models": ["nas/group/deepseek-v4-1-flash", "gemini-helium"]}},
                bots_payload={"result": {"bots": []}},
            )
            self.assertTrue(rep_suggest["magpie_detected"])
            self.assertIn('sol.quota_source 改为 "magpie"', rep_suggest["magpie_suggestion"])
            applied, _ = configure_router.apply_detected_env(mag_orca_cfg, rep_suggest)
            self.assertEqual(applied["sol"]["quota_source"], "orca", "--apply 绝不强改 sol.quota_source")

            # Already on magpie -> no redundant suggestion
            mag_cfg = {
                "diy": {"layers": {"execution": {"choices": {"dsh": {"agent": "dsh", "model": "nas/group/deepseek-v4-1-flash", "effort": "low"}}}}},
                "sol": {"quota_source": "magpie", "ssh_host": "gateway"},
            }
            rep_mag = configure_router.detect_environment(
                mag_cfg,
                installed_payload={"result": {"agents": [{"id": "dsh"}]}},
                models_payload={"result": {"models": ["nas/group/deepseek-v4-1-flash", "gemini-helium"]}},
                bots_payload={"result": {"bots": []}},
            )
            self.assertTrue(rep_mag["magpie_detected"])
            self.assertIsNone(rep_mag["magpie_suggestion"])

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

    def test_exec_default_choice_excludes_free_in_panel_and_cli(self):
        import re

        panel_html = (HERE / "orca-plugin" / "panel" / "index.html").read_text(encoding="utf-8")
        m = re.search(r'<select[^>]*id="execDefaultChoice"[^>]*>(.*?)</select>', panel_html, re.S)
        self.assertIsNotNone(m, "missing #execDefaultChoice select in panel/index.html")
        values = re.findall(r'<option[^>]*value="([^"]+)"', m.group(1))
        self.assertNotIn("free", values)
        self.assertEqual(values, ["auto", "helium", "dsh"])
        # Legacy default_choice="free" must safely fall back to 'auto' in renderer
        self.assertIn("execDefSel.querySelector(`option[value=\"${dc}\"]`) ? dc : 'auto'", panel_html)

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg_data = self._base_config()
            cfg_data["diy"]["layers"]["execution"]["choices"]["free"] = {
                "agent": "dsh",
                "model": "nas/group/free",
                "effort": "default",
                "display": "dsh-free（仅简单任务）",
            }
            cfg_path.write_text(json.dumps(cfg_data), encoding="utf-8")

            rejected = subprocess.run(
                [
                    sys.executable,
                    str(HERE / "configure_router.py"),
                    "--config",
                    str(cfg_path),
                    "set-layer",
                    "execution",
                    "--set-default-choice",
                    "free",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertNotEqual(rejected.returncode, 0)

            for allowed in ("auto", "helium", "dsh"):
                self._run(cfg_path, "set-layer", "execution", "--set-default-choice", allowed)
                saved = json.loads(cfg_path.read_text(encoding="utf-8"))
                self.assertEqual(saved["diy"]["layers"]["execution"]["default_choice"], allowed)

            # Editing choices.free mapping via --choice free with explicit valid --set-default-choice still works
            self._run(
                cfg_path,
                "set-layer",
                "execution",
                "--choice",
                "free",
                "--set-default-choice",
                "auto",
                "--effort",
                "low",
            )
            saved = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["diy"]["layers"]["execution"]["default_choice"], "auto")
            self.assertEqual(saved["diy"]["layers"]["execution"]["choices"]["free"]["effort"], "low")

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

    def test_detect_env_and_onboarding_plan_three_host_scenarios(self):
        import configure_router

        example_cfg = json.loads((HERE / "config.example.json").read_text(encoding="utf-8"))
        # Verify config.example.json has optional disabled claude preset
        claude_preset = example_cfg["diy"]["layers"]["analysis"]["choices"]["claude"]
        self.assertEqual(claude_preset["agent"], "claude")
        self.assertFalse(claude_preset["enabled"])
        self.assertTrue(claude_preset["owner_approved_only"])

        with mock.patch("shutil.which", return_value=None):
            # 1) dsh_host (no claude)
            dsh_plan = configure_router.build_onboarding_plan(
                example_cfg,
                installed_payload={"result": {"agents": [{"id": "dsh"}, {"id": "codex"}, {"id": "antigravity"}]}},
                models_payload={"result": {"models": ["nas/group/deepseek-v4-1-flash", "nas/group/free", "gemini-helium"]}},
                bots_payload={"result": {"bots": [{"name": "Router"}]}},
            )
            self.assertEqual(dsh_plan["environment"]["host_type"], "dsh_host")
            self.assertFalse(dsh_plan["environment"]["has_claude"])
            self.assertEqual(dsh_plan["recommended_layer_matrix"]["l1"]["agent"], "dsh")
            self.assertEqual(dsh_plan["recommended_layer_matrix"]["l3"]["primary"]["agent"], "dsh")
            self.assertEqual(dsh_plan["recommended_layer_matrix"]["l3"]["free"]["agent"], "dsh")
            self.assertEqual(dsh_plan["recommended_layer_matrix"]["l2"]["gemini"]["agent"], "antigravity")
            self.assertEqual(dsh_plan["recommended_layer_matrix"]["l2"]["gpt"]["agent"], "codex")
            self.assertEqual(len(dsh_plan["steps"]), 4)

            # 2) codex_only_host (no dsh, no claude)
            codex_plan = configure_router.build_onboarding_plan(
                example_cfg,
                installed_payload={"result": {"agents": [{"id": "codex"}, {"id": "antigravity"}]}},
                models_payload={"result": {"models": ["nas-magpie/group/deepseek-v4-1-flash", "nas-magpie/group/free", "gemini-helium"]}},
                bots_payload={"result": {"bots": [{"name": "WorkBot"}]}},
            )
            self.assertEqual(codex_plan["environment"]["host_type"], "codex_only_host")
            self.assertFalse(codex_plan["environment"]["has_claude"])
            self.assertEqual(codex_plan["recommended_layer_matrix"]["l1"]["agent"], "codex")
            self.assertEqual(codex_plan["recommended_layer_matrix"]["l3"]["primary"]["agent"], "codex")
            self.assertEqual(codex_plan["recommended_layer_matrix"]["l3"]["free"]["agent"], "codex")
            self.assertEqual(codex_plan["recommended_layer_matrix"]["l2"]["gpt"]["agent"], "codex")
            rendered_text = configure_router.format_onboarding_plan_text(codex_plan)
            self.assertIn("codex_only_host", rendered_text)
            self.assertIn("codex / nas-magpie/group/deepseek-v4-1-flash", rendered_text)

            # 3) host with claude installed
            claude_plan = configure_router.build_onboarding_plan(
                example_cfg,
                installed_payload={"result": {"agents": [{"id": "dsh"}, {"id": "codex"}, {"id": "antigravity"}, {"id": "claude"}]}},
                models_payload={"result": {"models": ["nas/group/deepseek-v4-1-flash", "nas/group/free", "gemini-helium"]}},
                bots_payload={"result": {"bots": []}},
            )
            self.assertTrue(claude_plan["environment"]["has_claude"])
            l2_claude = claude_plan["recommended_layer_matrix"]["l2"]["claude"]
            self.assertTrue(l2_claude["installed"])
            self.assertEqual(l2_claude["agent"], "claude")
            self.assertFalse(l2_claude["enabled"])

    def test_apply_onboarding_codex_only_claude_and_native_pairing_warnings(self):
        example_cfg = json.loads((HERE / "config.example.json").read_text(encoding="utf-8"))
        example_cfg["analysis_chats"] = {"KeepBot": {"session_id": "keep-session-123"}}

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(json.dumps(example_cfg, ensure_ascii=False, indent=2), encoding="utf-8")

            res = self._run(
                cfg_path,
                "apply-onboarding",
                "--l1-agent",
                "codex",
                "--l1-model",
                "nas-magpie/group/deepseek-v4-1-flash",
                "--l1-effort",
                "low",
                "--l2-sol-agent",
                "antigravity",
                "--l2-sol-model",
                "nas-magpie/group/gpt-6-2-sol",
                "--l2-sol-effort",
                "medium",
                "--l2-claude-agent",
                "claude",
                "--l2-claude-model",
                "claude-opus",
                "--l2-claude-effort",
                "high",
                "--enable-claude",
                "--l3-primary-agent",
                "codex",
                "--l3-primary-model",
                "nas-magpie/group/deepseek-v4-1-flash",
                "--l3-primary-effort",
                "low",
                "--l3-free-agent",
                "codex",
                "--l3-free-model",
                "nas-magpie/group/free",
                "--l3-free-effort",
                "low",
                "--l3-default-choice",
                "auto",
                "--sol-quota-source",
                "orca",
            )
            self.assertTrue(res["applied"])
            self.assertEqual(res["sol_quota_source"], "orca")
            self.assertTrue(
                any("codex" in w and "sol" in w.lower() for w in res["native_pairing_warnings"]),
                f"expected non-native pairing warning for sol on antigravity, got: {res['native_pairing_warnings']}",
            )

            saved = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["analysis_chats"], {"KeepBot": {"session_id": "keep-session-123"}})
            self.assertEqual(saved["diy"]["layers"]["router"]["choices"]["dsh"]["agent"], "codex")
            self.assertEqual(saved["diy"]["layers"]["execution"]["choices"]["dsh"]["agent"], "codex")
            self.assertEqual(saved["diy"]["layers"]["execution"]["choices"]["free"]["agent"], "codex")
            self.assertTrue(saved["diy"]["layers"]["analysis"]["choices"]["claude"]["enabled"])
            self.assertEqual(saved["diy"]["layers"]["analysis"]["choices"]["claude"]["model"], "claude-opus")
            # Intentionally non-native setting was warned, NOT overwritten
            self.assertEqual(saved["diy"]["layers"]["analysis"]["choices"]["sol"]["agent"], "antigravity")
            self.assertEqual(saved["sol"]["quota_source"], "orca")
            # Display labels refreshed
            self.assertIn("codex", saved["diy"]["layers"]["execution"]["choices"]["dsh"]["display"])
            self.assertIn("已启用", saved["diy"]["layers"]["analysis"]["choices"]["claude"]["display"])

    def test_panel_dynamically_renders_primary_agent_labels(self):
        panel_html = (HERE / "orca-plugin" / "panel" / "index.html").read_text(encoding="utf-8")
        for needle in (
            "const primaryAgent = String(choices.dsh?.agent || 'dsh').trim() || 'dsh'",
            "${primaryAgent} · 固定 DeepSeek (wb2api)",
            'id="execRedirectHeliumLabel"',
            "拦截常规通道（${primaryAgent}）→ AGY Helium",
            'id="execPolicyHint"',
            "双主力：${primaryAgent} Flash + AGY Helium；free 仅用于简单任务（low）与兜底，不可设为全局默认",
        ):
            self.assertIn(needle, panel_html)

    def test_set_layer_analysis_claude_keeps_manual_only_and_default_choice(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            base = json.loads((HERE / "config.example.json").read_text(encoding="utf-8"))
            cfg_path.write_text(json.dumps(base, ensure_ascii=False, indent=2), encoding="utf-8")

            proc = subprocess.run(
                [
                    sys.executable,
                    str(HERE / "configure_router.py"),
                    "--config",
                    str(cfg_path),
                    "set-layer",
                    "analysis",
                    "--choice",
                    "claude",
                    "--enabled",
                    "true",
                    "--effort",
                    "high",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=True,
            )
            self.assertEqual(proc.returncode, 0)
            saved = json.loads(cfg_path.read_text(encoding="utf-8"))
            analysis = saved["diy"]["layers"]["analysis"]
            self.assertEqual(analysis["default_choice"], "auto")
            claude = analysis["choices"]["claude"]
            self.assertEqual(claude["agent"], "claude")
            self.assertEqual(claude["model"], "claude-opus-5-6")
            self.assertEqual(claude["effort"], "high")
            self.assertTrue(claude["enabled"])
            self.assertTrue(claude["manual_only"])
            self.assertTrue(claude["owner_approved_only"])


if __name__ == "__main__":
    unittest.main()
