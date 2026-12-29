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
        # Read-only glance panel: L3 policy is visualised (no form controls), edits go through configure_router.py
        for needle in (
            "const strategy = exec.default_choice || 'auto'",
            "auto: 'auto · 智能分流'",
            "er.redirect_dsh_to_helium === true",
            "拦截 dsh→Helium",
        ):
            self.assertIn(needle, panel_html)
        for removed in ('id="execDefaultChoice"', 'id="execRedirectHelium"', "qr.saveLayers"):
            self.assertNotIn(removed, panel_html)

    def test_exec_default_choice_excludes_free_in_panel_and_cli(self):
        panel_html = (HERE / "orca-plugin" / "panel" / "index.html").read_text(encoding="utf-8")
        # Panel is read-only now: legacy/unknown default_choice is rendered as its raw label, never editable
        self.assertNotIn("<select", panel_html)
        self.assertIn("[strategy] || strategy", panel_html)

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

    def test_optional_special_agents_do_not_change_automatic_recommendations(self):
        import configure_router

        cfg = json.loads((HERE / "config.example.json").read_text(encoding="utf-8"))
        def plan(agents):
            return configure_router.build_onboarding_plan(
                cfg, installed_payload={"result": {"agents": [{"id": a} for a in agents]}},
                models_payload={"result": {"models": []}}, bots_payload={"result": {"bots": []}},
            )
        with mock.patch("shutil.which", return_value=None):
            baseline = plan(["codex"])
            result = plan(["codex", "pi", "opencode", "grok"])
        options = {entry["agent"]: entry for entry in result["optional_special_agents"]}
        self.assertEqual(set(options), {"pi", "opencode", "grok"})
        self.assertTrue(all(entry["manual_only"] for entry in options.values()))
        self.assertTrue(options["pi"]["owner_specified_only"])
        self.assertTrue(options["opencode"]["owner_specified_only"])
        self.assertIn("搜索", options["grok"]["description"])
        self.assertEqual(result["recommended_layer_matrix"], baseline["recommended_layer_matrix"])
        self.assertEqual(result["apply_example_command"], baseline["apply_example_command"])
        self.assertEqual(baseline["optional_special_agents"], [])
        self.assertIn("opencode", configure_router.format_onboarding_plan_text(result))

    def test_detect_env_and_onboarding_plan_three_host_scenarios(self):
        import configure_router

        example_cfg = json.loads((HERE / "config.example.json").read_text(encoding="utf-8"))
        # Verify config.example.json has optional disabled claude preset
        claude_preset = example_cfg["diy"]["layers"]["analysis"]["choices"]["claude"]
        self.assertEqual(claude_preset["agent"], "claude")
        self.assertFalse(claude_preset["enabled"])
        self.assertTrue(claude_preset["owner_approved_only"])

        with mock.patch("shutil.which", return_value=None):
            # 1) dsh_host with AGY + Codex + DSH (no claude) -> v4 recommends AGY Helium for L1, dsh in alternatives
            dsh_plan = configure_router.build_onboarding_plan(
                example_cfg,
                installed_payload={"result": {"agents": [{"id": "dsh"}, {"id": "codex"}, {"id": "antigravity"}]}},
                models_payload={"result": {"models": ["nas/group/deepseek-v4-1-flash", "nas/group/free", "gemini-helium"]}},
                bots_payload={"result": {"bots": [{"name": "Router"}]}},
            )
            self.assertEqual(dsh_plan["environment"]["host_type"], "dsh_host")
            self.assertFalse(dsh_plan["environment"]["has_claude"])
            self.assertEqual(dsh_plan["recommended_layer_matrix"]["l1"]["agent"], "antigravity")
            self.assertEqual(dsh_plan["recommended_layer_matrix"]["l1"]["model"], "gemini-helium")
            self.assertTrue(any(a["agent"] == "dsh" for a in dsh_plan["recommended_layer_matrix"]["l1"]["alternatives"]))
            self.assertEqual(dsh_plan["recommended_layer_matrix"]["l3"]["primary"]["agent"], "dsh")
            self.assertEqual(dsh_plan["recommended_layer_matrix"]["l3"]["terra"]["agent"], "codex")
            self.assertEqual(dsh_plan["recommended_layer_matrix"]["l3"]["free"]["agent"], "dsh")
            self.assertEqual(dsh_plan["recommended_layer_matrix"]["l2"]["gemini"]["display_name"], "💎agy主控")
            self.assertEqual(dsh_plan["recommended_layer_matrix"]["l2"]["gpt"]["display_name"], "🧭gpt主控")
            self.assertEqual(dsh_plan["recommended_layer_matrix"]["plan_tiers"]["recommended_tier"], "standard")
            self.assertIn("confirmation_prompt", dsh_plan)
            self.assertEqual(dsh_plan["needs_you_ask"]["options"][0], "按推荐架构一键落地")
            self.assertEqual(len(dsh_plan["steps"]), 4)

            # 2) codex_only_host (no dsh, no agy, no claude) -> adaptive downgrade to codex
            codex_plan = configure_router.build_onboarding_plan(
                example_cfg,
                installed_payload={"result": {"agents": [{"id": "codex"}]}},
                models_payload={"result": {"models": ["nas-magpie/group/deepseek-v4-1-flash", "nas-magpie/group/free"]}},
                bots_payload={"result": {"bots": [{"name": "WorkBot"}]}},
            )
            self.assertEqual(codex_plan["environment"]["host_type"], "codex_only_host")
            self.assertFalse(codex_plan["environment"]["has_claude"])
            self.assertFalse(codex_plan["recommended_layer_matrix"]["l2"]["gemini"]["installed"])
            self.assertTrue(codex_plan["recommended_layer_matrix"]["l2"]["gpt"]["installed"])
            self.assertFalse(codex_plan["recommended_layer_matrix"]["l3"]["helium"]["installed"])
            self.assertTrue(codex_plan["recommended_layer_matrix"]["l3"]["terra"]["installed"])
            self.assertEqual(codex_plan["recommended_layer_matrix"]["l1"]["agent"], "codex")
            self.assertEqual(codex_plan["recommended_layer_matrix"]["l3"]["primary"]["agent"], "codex")
            self.assertEqual(codex_plan["recommended_layer_matrix"]["l3"]["free"]["agent"], "codex")
            self.assertEqual(codex_plan["recommended_layer_matrix"]["l2"]["gpt"]["agent"], "codex")
            self.assertEqual(codex_plan["recommended_layer_matrix"]["l2"]["recommended_vendors"], ["codex"])
            self.assertNotIn("--l2-neon-agent", codex_plan["apply_example_command"])
            self.assertIn("--l3-terra-agent codex", codex_plan["apply_example_command"])
            rendered_text = configure_router.format_onboarding_plan_text(codex_plan)
            self.assertIn("codex_only_host", rendered_text)
            self.assertIn("codex / nas-magpie/group/deepseek-v4-1-flash", rendered_text)
            self.assertIn("confirmation_prompt", rendered_text)
            self.assertIn("按推荐架构一键落地", rendered_text)

            # 3) full-base host with AGY + Codex + Claude + DSH + Magpie
            claude_plan = configure_router.build_onboarding_plan(
                example_cfg,
                installed_payload={"result": {"agents": [{"id": "dsh"}, {"id": "codex"}, {"id": "antigravity"}, {"id": "claude"}]}},
                models_payload={"result": {"models": ["nas/group/deepseek-v4-1-flash", "nas/group/free", "gemini-helium"]}},
                bots_payload={"result": {"bots": [{"name": "Router"}, {"name": "DevBot"}]}},
            )
            self.assertTrue(claude_plan["environment"]["has_claude"])
            self.assertTrue(claude_plan["environment"]["magpie_detected"])
            self.assertEqual(claude_plan["environment"]["bot_count"], 2)
            self.assertEqual(claude_plan["recommended_layer_matrix"]["l1"]["agent"], "antigravity")
            self.assertEqual(claude_plan["recommended_layer_matrix"]["l2"]["recommended_vendors"], ["agy", "codex"])
            self.assertEqual(claude_plan["recommended_layer_matrix"]["l3"]["recommended_mains"], ["Helium", "Terra", "DeepSeek"])
            l2_claude = claude_plan["recommended_layer_matrix"]["l2"]["claude"]
            self.assertTrue(l2_claude["installed"])
            self.assertEqual(l2_claude["agent"], "claude")
            self.assertFalse(l2_claude["enabled"])
            self.assertIn("💎agy主控", claude_plan["confirmation_prompt"])
            self.assertIn("🧭gpt主控", claude_plan["confirmation_prompt"])
            self.assertIn("Terra", claude_plan["confirmation_prompt"])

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

    def test_apply_onboarding_v4_terra_tiers_exempt_and_add_choice(self):
        example_cfg = json.loads((HERE / "config.example.json").read_text(encoding="utf-8"))
        example_cfg["analysis_chats"] = {"KeepBot": {"session_id": "keep-session-123"}}
        example_cfg["analysis_chats_by_vendor"] = {"KeepBot": {"agy": {"session_id": "agy-1"}, "codex": {"session_id": "codex-1"}}}

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(json.dumps(example_cfg, ensure_ascii=False, indent=2), encoding="utf-8")

            res = self._run(
                cfg_path,
                "apply-onboarding",
                "--l3-terra-agent",
                "codex",
                "--l3-terra-model",
                "nas/group/gpt-6-1-terra",
                "--l3-terra-effort",
                "medium",
                "--neon-tier",
                "standard",
                "--sol-allowed-plans",
                "plus,pro",
                "--exempt-bots",
                "Router,Hub,RelayBot",
                "--add-choice",
                "execution:myfast:dsh:wb2api/cn:deepseek-v4.1-flash:low",
                "--add-choice",
                "analysis:grok:grok:grok-4.7:medium",
            )
            self.assertTrue(res["applied"])

            saved = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["analysis_chats"], {"KeepBot": {"session_id": "keep-session-123"}})
            self.assertEqual(saved["analysis_chats_by_vendor"], example_cfg["analysis_chats_by_vendor"])
            self.assertEqual(saved["diy"]["layers"]["execution"]["choices"]["terra"]["model"], "nas/group/gpt-6-1-terra")
            self.assertEqual(saved["neon"]["roles"]["main"]["tier"], "standard")
            self.assertEqual(saved["routing_policy"]["sol_allowed_plans"], ["plus", "pro"])
            self.assertEqual(saved["sol"]["enabled_plans"], ["plus", "pro"])
            self.assertEqual(saved["three_layer_exempt_bots"], ["Router", "Hub", "RelayBot"])
            # Custom choice preserves colon inside model ID
            myfast = saved["diy"]["layers"]["execution"]["choices"]["myfast"]
            self.assertEqual(myfast["agent"], "dsh")
            self.assertEqual(myfast["model"], "wb2api/cn:deepseek-v4.1-flash")
            self.assertEqual(myfast["effort"], "low")
            grok = saved["diy"]["layers"]["analysis"]["choices"]["grok"]
            self.assertEqual(grok["agent"], "grok")
            self.assertEqual(grok["model"], "grok-4.7")
            self.assertEqual(grok["effort"], "medium")

    def test_panel_dynamically_renders_primary_agent_labels(self):
        panel_html = (HERE / "orca-plugin" / "panel" / "index.html").read_text(encoding="utf-8")
        for needle in (
            "function agentLabel(a)",
            "agentLabel(choices.helium.agent)",
            "agentLabel(choices.dsh.agent)",
            "l1.label = `${agentLabel(l1.agent)} · ${prettyModel(l1.model)}`",
            "free: 'Free'",
            "sub: '简单任务 / 兜底'",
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
