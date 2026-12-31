import json
from pathlib import Path
import unittest
from unittest import mock

import continue_branch
import dispatch_branch
import dispatch_execution
import quota_router
import rollover_analysis
import switch_chat

ORCA_BIN = quota_router.resolve_orca_bin()


class SwitchChatAndV3Tests(unittest.TestCase):
    def setUp(self):
        from pathlib import Path
        example = Path(__file__).resolve().parent / "config.example.json"
        self.config = quota_router.load_config(example if example.is_file() else None)

    def test_owner_only_presets_require_explicit_approval(self):
        for preset in ("carbon", "astra", "opus", "pjdsh", "pjpi"):
            with self.assertRaises(ValueError):
                switch_chat.resolve_preset(preset, self.config)
            ok = switch_chat.resolve_preset(preset, self.config, owner_approved=True)
            self.assertTrue(ok["ok"])
            self.assertTrue(ok["agent"])
            self.assertTrue(ok["model"])
            self.assertTrue(ok["effort"])

    def test_auto_preset_selects_sol_when_neon_unavailable(self):
        snap = {
            "routing": {
                "decision": {
                    "status": "ok",
                    "provider": "gpt-sol",
                    "plan": "pro",
                    "account": "codex/abc",
                    "remaining_percent": 34.0,
                }
            }
        }
        res = switch_chat.resolve_preset("auto", self.config, snapshot=snap)
        self.assertTrue(res["ok"])
        self.assertEqual(res["preset"], "sol")
        self.assertEqual(res["agent"], "codex")
        self.assertEqual(res["model"], "nas/group/gpt-6-2-sol")
        self.assertEqual(res["effort"], "medium")

    def test_auto_preset_blocks_when_owner_decision_required(self):
        snap = {
            "routing": {
                "decision": {"status": "owner_decision_required"},
                "owner_decision_report": {"summary": "all blocked"},
            }
        }
        res = switch_chat.resolve_preset("auto", self.config, snapshot=snap)
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "owner_decision_required")

    def test_helium_preset_checks_neon_eligibility(self):
        blocked_snap = {"routing": {"decision": {"status": "ok", "provider": "gpt-sol"}}}
        res = switch_chat.resolve_preset("helium", self.config, snapshot=blocked_snap)
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "helium_requires_neon_eligible_agy_quota")

        ok_snap = {"routing": {"decision": {"status": "ok", "provider": "gemini-neon"}}}
        ok = switch_chat.resolve_preset("helium", self.config, snapshot=ok_snap)
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["agent"], "antigravity")
        self.assertEqual(ok["model"], "gemini-helium")

    def test_switch_chat_cross_agent_passes_agent_and_text(self):
        cli_info = {"available": True, "source": "sidecar_pr67731", "command": ["node", "cli.cjs"]}
        calls = []

        def fake_run(cmd, timeout=90):
            calls.append(cmd)
            if "--model" not in cmd:
                return {"result": {"sessionId": "s1", "agent": "antigravity", "model": "gemini-4-neon", "effort": "high"}}
            return {"result": {"sessionId": "s1", "fromAgent": "antigravity", "delivery": "submitted"}}

        with mock.patch.object(switch_chat, "_run_cli_json", side_effect=fake_run):
            out = switch_chat.switch_chat(
                "s1",
                target_agent="codex",
                target_model="nas/group/gpt-6-2-sol",
                target_effort="medium",
                text="接管继续",
                config=self.config,
                cli_info=cli_info,
            )

        self.assertTrue(out["switched"])
        self.assertEqual(out["mode"], "in_place_cross_agent")
        switch_cmd = calls[1]
        self.assertIn("--agent", switch_cmd)
        self.assertIn("codex", switch_cmd)
        self.assertIn("--text", switch_cmd)

    def test_switch_chat_same_agent_omits_agent_and_text(self):
        cli_info = {"available": True, "source": "official", "command": ["orca"]}
        calls = []

        def fake_run(cmd, timeout=90):
            calls.append(cmd)
            if "--model" not in cmd:
                return {"result": {"sessionId": "s2", "agent": "antigravity", "model": "gemini-4-neon", "effort": "high"}}
            return {"result": {"sessionId": "s2", "appliesOn": "next-turn"}}

        with mock.patch.object(switch_chat, "_run_cli_json", side_effect=fake_run):
            out = switch_chat.switch_chat(
                "s2",
                target_agent="antigravity",
                target_model="gemini-helium",
                target_effort="medium",
                config=self.config,
                cli_info=cli_info,
            )

        self.assertTrue(out["switched"])
        self.assertEqual(out["mode"], "in_place_same_agent")
        switch_cmd = calls[1]
        self.assertNotIn("--agent", switch_cmd)
        self.assertNotIn("--text", switch_cmd)

    def test_same_agent_only_skips_changed_provider_or_already_applied_settings(self):
        cli_info = {"available": True, "source": "official", "command": ["orca"]}
        for agent, expected in (("antigravity", "current_agent_changed"), ("codex", "already_on_target")):
            with self.subTest(agent=agent), mock.patch.object(
                switch_chat, "_run_cli_json",
                return_value={"result": {"agent": agent, "model": "nas/group/gpt-6-3-astra", "effort": "medium"}},
            ) as run:
                result = switch_chat.switch_chat(
                    "s2", target_agent="codex", target_model="nas/group/gpt-6-3-astra", target_effort="medium",
                    cli_info=cli_info, same_agent_only=True,
                )
                self.assertFalse(result["switched"])
                self.assertEqual(result["mode"], expected)
                run.assert_called_once()

    def test_v3_dispatch_branch_reuses_and_switches_fixed_analysis_chat(self):
        cfg = json.loads(json.dumps(self.config))
        cfg["analysis_chats"] = {"Win": {"session_id": "fixed-win-l2", "title": "2.🧭 分析与规划"}}
        snap = {
            "routing": {
                "decision": {
                    "status": "ok",
                    "provider": "gpt-sol",
                    "plan": "pro",
                    "account": "codex/abc",
                    "remaining_percent": 34.0,
                }
            },
            "entries": [],
        }
        fake_switch = {"switched": True, "mode": "in_place_cross_agent", "sessionId": "fixed-win-l2"}
        with mock.patch.object(dispatch_branch, "load_config", return_value=cfg), \
             mock.patch.object(dispatch_branch, "run_collector", return_value=snap), \
             mock.patch.object(dispatch_branch, "check_rollover_health", return_value={"checked": True, "messages": 8, "chars": 2400, "rollover_recommended": False}), \
             mock.patch.object(dispatch_branch, "resolve_chat_model_cli", return_value={"available": True, "source": "sidecar_pr67731", "command": ["node", "x"]}), \
             mock.patch.object(dispatch_branch, "inspect_chat", return_value={"agent": "antigravity", "model": "gemini-4-neon", "effort": "high"}), \
             mock.patch.object(dispatch_branch, "switch_chat", return_value=fake_switch) as m_switch, \
             mock.patch("sys.argv", ["dispatch_branch.py", "--bot", "Win", "--task", "规划迁移"]), \
             mock.patch("builtins.print") as m_print:
            rc = dispatch_branch.main()
        self.assertEqual(rc, 0)
        m_switch.assert_called_once()
        payload = json.loads(m_print.call_args[0][0])
        self.assertTrue(payload["reused_fixed_analysis_chat"])
        self.assertTrue(payload["switched"])
        self.assertEqual(payload["sessionId"], "fixed-win-l2")

    def test_v3_dispatch_execution_launches_supervised_worker_and_guards_self_choices(self):
        allowed, reason = dispatch_execution.execution_choice_allowed("self-neon", None, owner_approved=False)
        self.assertFalse(allowed)
        self.assertEqual(reason, "self-neon_requires_explicit_owner_approval")

        allowed_ok, _ = dispatch_execution.execution_choice_allowed("self-sol", None, owner_approved=True)
        self.assertTrue(allowed_ok)

        fake_proc = mock.Mock(returncode=0, stdout=json.dumps({"ok": True, "result": {"dispatchId": "d-1"}}))
        example_cfg = Path(__file__).resolve().parent / "config.example.json"
        argv = [
            "dispatch_execution.py",
            "--config", str(example_cfg if example_cfg.is_file() else quota_router.CONFIG_PATH),
            "--choice", "dsh",
            "--strict-choice",
            "--task", "写脚本",
            "--handoff", "按步骤实现",
        ]
        with mock.patch("subprocess.run", return_value=fake_proc) as m_run, \
             mock.patch("sys.argv", argv), \
             mock.patch("builtins.print") as m_print:
            rc = dispatch_execution.main()
        self.assertEqual(rc, 0)
        cmd = m_run.call_args[0][0]
        self.assertEqual(cmd[:3], [ORCA_BIN, "orchestration", "worker-start"])
        self.assertIn("--agent", cmd)
        self.assertIn("dsh", cmd)
        payload = json.loads(m_print.call_args[0][0])
        self.assertEqual(payload["surface"], "supervised_worker")
        self.assertTrue(payload["auto_close_after_done"])
        self.assertEqual(payload["choice"], "dsh")

    def test_continue_branch_prefers_in_place_when_old_session_given(self):
        snap = {
            "routing": {
                "decision": {
                    "status": "ok",
                    "provider": "gpt-sol",
                    "plan": "pro",
                    "account": "codex/abc",
                    "remaining_percent": 34.0,
                }
            }
        }
        fake_switch = {"switched": True, "mode": "in_place_cross_agent", "sessionId": "sess-9"}
        with mock.patch.object(continue_branch, "run_collector", return_value=snap), \
             mock.patch.object(continue_branch, "resolve_chat_model_cli", return_value={"available": True, "source": "sidecar_pr67731", "command": ["node", "x"]}), \
             mock.patch.object(continue_branch, "switch_chat", return_value=fake_switch) as m_switch, \
             mock.patch("sys.argv", ["continue_branch.py", "--task", "修复测试", "--old-session", "sess-9"]), \
             mock.patch("builtins.print") as m_print:
            rc = continue_branch.main()
        self.assertEqual(rc, 0)
        m_switch.assert_called_once()
        payload = json.loads(m_print.call_args[0][0])
        self.assertTrue(payload["switched"])
        self.assertFalse(payload["launched"])

    def test_rollover_check_reports_unregistered_bot(self):
        cfg = json.loads(json.dumps(self.config))
        cfg["analysis_chats"] = {}
        with mock.patch.object(rollover_analysis, "load_config", return_value=cfg), \
             mock.patch("sys.argv", ["rollover_analysis.py", "check", "--bot", "Win"]), \
             mock.patch("builtins.print") as m_print:
            rc = rollover_analysis.main()
        self.assertEqual(rc, 0)
        payload = json.loads(m_print.call_args[0][0])
        self.assertFalse(payload["registered"])
        self.assertFalse(payload["rollover_recommended"])

    def test_format_analysis_title_tracks_neon_and_sol_without_stacking(self):
        self.assertEqual(
            switch_chat.format_analysis_title("0.🧭主控：分析与规划", "antigravity", "gemini-4-neon"),
            "0.🧭主控：分析与规划，Neon",
        )
        self.assertEqual(
            switch_chat.format_analysis_title("0.🧭主控：分析与规划，Neon", "codex", "nas/group/gpt-6-2-sol"),
            "0.🧭主控：分析与规划，Sol",
        )
        self.assertEqual(
            switch_chat.format_analysis_title("0.🧭主控：分析与规划，Sol", "antigravity", "gemini-4-neon"),
            "0.🧭主控：分析与规划，Neon",
        )

    def test_switch_chat_auto_renames_registered_analysis_chat(self):
        cfg = json.loads(json.dumps(self.config))
        cfg["analysis_chats"] = {"Win": {"session_id": "s-fixed", "title": "0.🧭主控：分析与规划，Neon"}}
        cli_info = {"available": True, "source": "sidecar_pr67731", "command": ["node", "cli.cjs"]}
        calls = []

        def fake_run(cmd, timeout=90):
            calls.append(cmd)
            if cmd[:3] == [ORCA_BIN, "chat", "rename"]:
                return {"result": {"name": cmd[cmd.index("--name") + 1], "applied": True}}
            if "--model" not in cmd:
                return {"result": {"sessionId": "s-fixed", "agent": "antigravity", "model": "gemini-4-neon", "effort": "high"}}
            return {"result": {"sessionId": "s-fixed", "fromAgent": "antigravity", "delivery": "submitted"}}

        with mock.patch.object(switch_chat, "_run_cli_json", side_effect=fake_run):
            out = switch_chat.switch_chat(
                "s-fixed",
                target_agent="codex",
                target_model="nas/group/gpt-6-2-sol",
                target_effort="medium",
                text="切换 Sol",
                config=cfg,
                config_path=str(Path(__file__).resolve().parent / "nonexistent-test.json"),
                cli_info=cli_info,
            )

        self.assertEqual(out["title_sync"]["bot"], "Win")
        self.assertEqual(out["title_sync"]["title"], "0.🧭主控：分析与规划，Sol")
        rename_cmd = calls[2]
        self.assertEqual(rename_cmd[:3], [ORCA_BIN, "chat", "rename"])
        self.assertIn("0.🧭主控：分析与规划，Sol", rename_cmd)

    def test_classify_level_warn_and_rollover_thresholds(self):
        self.assertEqual(
            rollover_analysis.classify_level(10, 5000, warn_messages=30, warn_chars=45000, max_messages=40, max_chars=60000),
            "ok",
        )
        self.assertEqual(
            rollover_analysis.classify_level(32, 10000, warn_messages=30, warn_chars=45000, max_messages=40, max_chars=60000),
            "warn",
        )
        self.assertEqual(
            rollover_analysis.classify_level(12, 65000, warn_messages=30, warn_chars=45000, max_messages=40, max_chars=60000),
            "rollover",
        )

    def test_rollover_archive_summary_and_old_rename(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bot_dir = root / "win-bot"
            bot_dir.mkdir()
            (bot_dir / "bot.json").write_text(json.dumps({"name": "Win"}), encoding="utf-8")
            saved = rollover_analysis.archive_summary_to_bot_memory(
                "Win",
                "- 核心决策 A\n- 未完成事项 B",
                old_session="old-1",
                new_session="new-2",
                bot_root=root,
            )
            self.assertIsNotNone(saved)
            content = Path(saved).read_text(encoding="utf-8")
            self.assertIn("old-1", content)
            self.assertIn("new-2", content)
            self.assertIn("核心决策 A", content)

        fake_proc = mock.Mock(returncode=0, stdout=json.dumps({"result": {"name": "归档·分析与规划（12-22）", "applied": True}}))
        with mock.patch("subprocess.run", return_value=fake_proc) as m_run:
            res = rollover_analysis.rename_old_analysis_chat("old-1")
        self.assertTrue(res["ok"])
        self.assertTrue(res["title"].startswith("归档·分析与规划（"))
        self.assertEqual(m_run.call_args[0][0][:5], [ORCA_BIN, "chat", "rename", "--session", "old-1"])

    def test_auto_rollover_respects_idle_and_cooldown(self):
        import tempfile
        from pathlib import Path

        fake_levels = {
            "summary": {"total": 2, "home_warn": 0, "home_rollover": 1, "analysis_warn": 0, "analysis_rollover": 1},
            "bots": [
                {
                    "bot": "Win",
                    "home": {"session_id": "h-busy", "level": "rollover", "checked": True},
                    "analysis": {"session_id": "a-idle", "level": "rollover", "checked": True},
                },
                {
                    "bot": "Hub",
                    "home": {"session_id": "h-ok", "level": "ok", "checked": True},
                    "analysis": {"session_id": "a-ok", "level": "warn", "checked": True},
                },
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            with mock.patch.object(rollover_analysis, "collect_context_levels", return_value=fake_levels), \
                 mock.patch.object(rollover_analysis, "is_session_idle", side_effect=lambda sid: sid == "a-idle"), \
                 mock.patch.object(rollover_analysis, "nudge_bot_rollover", return_value={"ok": True}) as m_nudge:
                first = rollover_analysis.run_auto_rollover(self.config, state_path=state_file)
                self.assertEqual(len(first["triggered"]), 1)
                self.assertEqual(first["triggered"][0]["session_id"], "a-idle")
                self.assertEqual(len(first["skipped_busy"]), 1)
                self.assertEqual(first["skipped_busy"][0]["session_id"], "h-busy")
                m_nudge.assert_called_once()
                self.assertEqual(m_nudge.call_args[0], ("Win", "analysis"))

                # Second immediate run skips a-idle via cooldown
                second = rollover_analysis.run_auto_rollover(self.config, state_path=state_file)
                self.assertEqual(len(second["triggered"]), 0)
                self.assertEqual(len(second["skipped_cooldown"]), 1)
                m_nudge.assert_called_once()

    def test_dispatch_branch_survives_bot_rename_and_migrates_key(self):
        cfg = json.loads(json.dumps(self.config))
        cfg["analysis_chats"] = {
            "Poly-9996": {
                "bot_id": "bot-uuid-9996",
                "session_id": "sess-9996-l2",
                "title": "0.🧭主控：分析与规划，Neon",
                "worktree": "folder:wt-9996",
            }
        }
        with (
            mock.patch.object(
                dispatch_branch,
                "resolve_bot_identity",
                return_value={"bot_id": "bot-uuid-9996", "chats": [{"id": "sess-9996-l2", "title": "0.🧭主控：分析与规划，Neon"}]},
            ),
            mock.patch.object(dispatch_branch, "update_analysis_chat_record") as m_upd,
        ):
            sid, bid = dispatch_branch.resolve_existing_analysis_chat("双平台-9996", cfg)

        self.assertEqual(sid, "sess-9996-l2")
        self.assertEqual(bid, "bot-uuid-9996")
        m_upd.assert_called_once()
        self.assertEqual(m_upd.call_args.args[0], "双平台-9996")
        self.assertEqual(m_upd.call_args.kwargs["remove_old_key"], "Poly-9996")

    def test_normalize_model_for_agent_handles_dsh_and_codex_hosts(self):
        self.assertEqual(
            switch_chat.normalize_model_for_agent("dsh", "nas/group/deepseek-v4-1-flash"),
            '["magpie","nas/group/deepseek-v4-1-flash"]',
        )
        self.assertEqual(
            switch_chat.normalize_model_for_agent("dsh", "nas-magpie/group/free"),
            '["magpie","nas-magpie/group/free"]',
        )
        self.assertEqual(
            switch_chat.normalize_model_for_agent("codex", "nas-magpie/group/deepseek-v4-1-flash"),
            "nas-magpie/group/deepseek-v4-1-flash",
        )
        self.assertEqual(
            switch_chat.normalize_model_for_agent("codex", "gpt-6.2-sol"),
            "gpt-6.2-sol",
        )

    def test_resolve_preset_lite_alias_and_codex_only_config(self):
        js_cfg = {
            "diy": {
                "layers": {
                    "analysis": {
                        "choices": {
                            "sol": {"agent": "codex", "model": "gpt-6.2-sol", "effort": "medium"},
                            "neon": {"agent": "antigravity", "model": "gemini-4-neon", "effort": "high"},
                        }
                    },
                    "execution": {
                        "choices": {
                            "dsh": {"agent": "codex", "model": "nas-magpie/group/deepseek-v4-1-flash", "effort": "default"},
                            "free": {"agent": "codex", "model": "nas-magpie/group/free", "effort": "default"},
                            "helium": {"agent": "antigravity", "model": "gemini-helium", "effort": "medium"},
                        }
                    },
                }
            }
        }
        lite = switch_chat.resolve_preset("lite", js_cfg)
        self.assertTrue(lite["ok"])
        self.assertEqual(lite["preset"], "free")
        self.assertEqual(lite["deprecated_alias"], "lite->free")
        self.assertEqual(lite["agent"], "codex")
        self.assertEqual(lite["model"], "nas-magpie/group/free")
        self.assertEqual(lite["effort"], "low")

        dsh_res = switch_chat.resolve_preset("dsh", js_cfg)
        self.assertEqual(dsh_res["agent"], "codex")
        self.assertEqual(dsh_res["model"], "nas-magpie/group/deepseek-v4-1-flash")
        self.assertEqual(dsh_res["effort"], "low")

        sol_res = switch_chat.resolve_preset("sol", js_cfg)
        self.assertEqual(sol_res["model"], "gpt-6.2-sol")

    def test_resolve_preset_claude_manual_only_and_title_suffixes(self):
        cfg_enabled = {
            "diy": {
                "layers": {
                    "analysis": {
                        "choices": {
                            "claude": {
                                "agent": "claude",
                                "model": "claude-opus-5-6",
                                "effort": "high",
                                "enabled": True,
                                "manual_only": True,
                                "owner_approved_only": True,
                            }
                        }
                    }
                }
            }
        }
        with self.assertRaises(ValueError):
            switch_chat.resolve_preset("claude", cfg_enabled, owner_approved=False)

        resolved = switch_chat.resolve_preset("claude", cfg_enabled, owner_approved=True)
        self.assertTrue(resolved["ok"])
        self.assertEqual(resolved["agent"], "claude")
        self.assertEqual(resolved["model"], "claude-opus-5-6")
        self.assertEqual(resolved["effort"], "high")
        self.assertTrue(resolved["manual_only"])

        cfg_disabled = {
            "diy": {
                "layers": {
                    "analysis": {
                        "choices": {
                            "claude": {
                                "agent": "claude",
                                "model": "claude-opus-5-6",
                                "effort": "high",
                                "enabled": False,
                            }
                        }
                    }
                }
            }
        }
        with self.assertRaisesRegex(ValueError, "enabled: false"):
            switch_chat.resolve_preset("claude", cfg_disabled, owner_approved=True)

        self.assertEqual(
            switch_chat.format_analysis_title("0.🧭主控：分析与规划，Neon", "claude", "claude-opus-5-6"),
            "0.🧭主控：分析与规划，Opus",
        )
        self.assertEqual(
            switch_chat.format_analysis_title("0.🧭主控：分析与规划，Opus", "claude", "claude-sonnet-5-6"),
            "0.🧭主控：分析与规划，Sonnet",
        )
        self.assertEqual(
            switch_chat.format_analysis_title("0.🧭主控：分析与规划，Sonnet", "claude", "claude-fable-5-2"),
            "0.🧭主控：分析与规划，Fable",
        )
        self.assertEqual(
            switch_chat.format_analysis_title("0.🧭主控：分析与规划，Fable", "claude", "claude-haiku-5-5"),
            "0.🧭主控：分析与规划，Haiku",
        )
        self.assertEqual(
            switch_chat.format_analysis_title("0.🧭主控：分析与规划，Haiku", "claude", "custom-model"),
            "0.🧭主控：分析与规划，Claude",
        )

    def test_resolve_preset_fable_requires_owner_approved(self):
        with self.assertRaises(ValueError):
            switch_chat.resolve_preset("fable", self.config, owner_approved=False)

        resolved = switch_chat.resolve_preset("fable", self.config, owner_approved=True)
        self.assertTrue(resolved["ok"])
        self.assertEqual(resolved["preset"], "fable")
        self.assertEqual(resolved["agent"], "claude")
        self.assertEqual(resolved["model"], "claude-fable-5-2")
        self.assertEqual(resolved["effort"], "high")
        self.assertTrue(resolved["manual_only"])
        self.assertEqual(
            switch_chat.format_analysis_title("0.🧭主控：分析与规划，Neon", "claude", "claude-fable-5-2"),
            "0.🧭主控：分析与规划，Fable",
        )


class SyncRegisteredAnalysisTitleTests(unittest.TestCase):
    def test_vendor_chats_keep_pure_title_and_skip_redundant_rename(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg = {
                "analysis_chats_by_vendor": {
                    "Demo": {
                        "agy": {"session_id": "sid-agy", "title": "💎agy主控"},
                        "codex": {"session_id": "sid-codex", "title": "🧭gpt主控，Sol"},
                    }
                },
                "analysis_chats": {
                    "Demo": {"session_id": "sid-codex", "title": "🧭gpt主控，Sol"},
                    "Legacy": {"session_id": "sid-legacy", "title": "0.🧭主控：分析与规划，Neon"},
                },
            }
            cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")

            calls: list[list[str]] = []

            def fake_cli(cmd, timeout=30):
                calls.append(cmd)
                return {"ok": True, "result": {"name": cmd[cmd.index("--name") + 1]}}

            with mock.patch.object(switch_chat, "_run_cli_json", side_effect=fake_cli):
                # 1. agy already pure title -> Neon <-> Carbon skips rename
                res_agy = switch_chat.sync_registered_analysis_title(
                    "sid-agy", "antigravity", "gemini-4-carbon", config_path=cfg_path
                )
                self.assertEqual(res_agy["title"], "💎agy主控")
                self.assertTrue(res_agy["rename"].get("skipped"))
                self.assertEqual(len(calls), 0)

                # 2. codex had old suffix -> Sol -> Astra renames once to pure title and updates compat pointer
                res_codex = switch_chat.sync_registered_analysis_title(
                    "sid-codex", "codex", "nas/group/gpt-6-3-astra", config_path=cfg_path
                )
                self.assertEqual(res_codex["title"], "🧭gpt主控")
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0][calls[0].index("--name") + 1], "🧭gpt主控")

                saved = json.loads(cfg_path.read_text(encoding="utf-8"))
                self.assertEqual(saved["analysis_chats_by_vendor"]["Demo"]["codex"]["title"], "🧭gpt主控")
                self.assertEqual(saved["analysis_chats"]["Demo"]["title"], "🧭gpt主控")

                # 3. legacy single analysis chat keeps suffix logic
                res_legacy = switch_chat.sync_registered_analysis_title(
                    "sid-legacy", "codex", "nas/group/gpt-6-2-sol", config_path=cfg_path
                )
                self.assertEqual(res_legacy["title"], "0.🧭主控：分析与规划，Sol")
                self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()


def test_pi_ultra_manual_presets_require_approval():
    import pytest
    import switch_chat
    choices = {"pi-ultra-neon": {"agent": "pi", "model": "google-ai-ultra/gemini-4-neon", "effort": "high"},
               "pi-ultra-carbon": {"agent": "pi", "model": "google-ai-ultra/gemini-4-carbon", "effort": "high"}}
    config = {"diy": {"layers": {"execution": {"choices": choices}}}}
    for name, expected in choices.items():
        with pytest.raises(ValueError):
            switch_chat.resolve_preset(name, config)
        result = switch_chat.resolve_preset(name, config, owner_approved=True)
        assert (result["agent"], result["model"], result["effort"]) == tuple(expected.values())
