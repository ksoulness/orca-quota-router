"""v3 断链修复回归：第一层 -> 固定第二层 `0.🧭主控` 必须走原生 orchestration handoff。

覆盖两道硬保险：
1. `dispatch_branch.py` 传了 `--bot` 且无需切模型时，优先 `orca orchestration send --to bot:<Bot>
   --chat <sid> --type handoff --subject ... --body-file ... --json`（临时 UTF-8 文件，发完清理）；
2. `orchestration send` 失败（无发送端环境 / same_chat）或无 `--bot` 时平滑回退 `orca agent send`；
3. `analysis_prompt()` 第 5 条写死目标 `bot:<Bot>` 的 `reply` 原路回执 + `orchestration send` 降级推回。
"""

import json
import os
import unittest
import contextlib
from unittest import mock

import dispatch_branch
import quota_router

ORCA_BIN = quota_router.resolve_orca_bin()


class _DispatchBranchTestBase(unittest.TestCase):
    """共享夹具：固定 config/snapshot 与 `dispatch_branch.main()` 的隔离运行器。"""

    def setUp(self):
        self.config = quota_router.load_config(os.path.join(os.path.dirname(__file__), "config.example.json"))
        self.snap = {
            "routing": {
                "decision": {
                    "status": "ok",
                    "provider": "gemini-neon",
                    "account": "agy/neon-main",
                    "remaining_percent": 41.0,
                }
            },
            "entries": [],
        }

    def _cfg(self):
        cfg = json.loads(json.dumps(self.config))
        cfg["analysis_chats"] = {
            "Win": {"session_id": "fixed-win-l2", "title": "0.🧭主控：分析与规划，Neon"}
        }
        cfg["analysis_chats_by_vendor"] = {}
        return cfg

    def _run_main(self, argv, cfg, fake_run, snap=None, patches=(), inspect=None):
        with contextlib.ExitStack() as stack:
            for ctx in (
                mock.patch.object(dispatch_branch, "load_config", return_value=cfg),
                mock.patch.object(dispatch_branch, "run_collector", return_value=snap or self.snap),
                mock.patch.object(
                    dispatch_branch,
                    "check_rollover_health",
                    return_value={"checked": True, "messages": 4, "chars": 900, "rollover_recommended": False},
                ),
                mock.patch.object(
                    dispatch_branch,
                    "resolve_chat_model_cli",
                    return_value={"available": True, "source": "sidecar_pr67731", "command": ["node", "x"]},
                ),
                mock.patch.object(
                    dispatch_branch,
                    "inspect_chat",
                    return_value=inspect or {"agent": "antigravity", "model": "gemini-4-neon", "effort": "high"},
                ),
                mock.patch("subprocess.run", side_effect=fake_run),
                mock.patch("sys.argv", ["dispatch_branch.py", *argv]),
                *patches,
            ):
                stack.enter_context(ctx)
            m_print = stack.enter_context(mock.patch("builtins.print"))
            rc = dispatch_branch.main()
        return rc, json.loads(m_print.call_args[0][0])


class DispatchBranchHandoffTests(_DispatchBranchTestBase):
    def test_dispatch_branch_prefers_orchestration_handoff_for_bot(self):
        cfg = self._cfg()
        calls = []
        seen = {}

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if cmd[:3] == [ORCA_BIN, "orchestration", "send"]:
                body_path = cmd[cmd.index("--body-file") + 1]
                seen["path"] = body_path
                seen["body"] = open(body_path, encoding="utf-8").read() if os.path.exists(body_path) else ""
            return mock.Mock(
                returncode=0,
                stdout=json.dumps({"ok": True, "result": {"messageId": "msg-1"}}),
                stderr="",
            )

        rc, payload = self._run_main(["--bot", "Win", "--task", "排查登录超时"], cfg, fake_run)

        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 1, calls)
        cmd = calls[0]
        self.assertEqual(cmd[:3], [ORCA_BIN, "orchestration", "send"])
        self.assertEqual(cmd[cmd.index("--to") + 1], "bot:Win")
        self.assertEqual(cmd[cmd.index("--chat") + 1], "fixed-win-l2")
        self.assertEqual(cmd[cmd.index("--type") + 1], "handoff")
        self.assertIn("--subject", cmd)
        self.assertTrue(cmd[cmd.index("--subject") + 1].startswith("0.🧭主控任务："))
        self.assertIn("排查登录超时", cmd[cmd.index("--subject") + 1])
        self.assertIn("--json", cmd)
        # 临时 body 文件里是完整 prompt，且发完即清理
        self.assertIn("排查登录超时", seen["body"])
        self.assertIn("bot:Win", seen["body"])
        self.assertIn("orca orchestration reply --id", seen["body"])
        self.assertFalse(os.path.exists(seen["path"]), "临时 prompt 文件发完必须清理")
        # 输出 JSON 标注投递通道
        self.assertEqual(payload["delivery_mode"], "orchestration_handoff")
        self.assertTrue(payload["reused_fixed_analysis_chat"])
        self.assertFalse(payload["switched"])
        self.assertIsNone(payload["handoff_error"])
        self.assertEqual(payload["handoff"], {"ok": True, "result": {"messageId": "msg-1"}})

    def test_dispatch_branch_falls_back_to_agent_send_when_handoff_refused(self):
        cfg = self._cfg()
        calls = []
        responses = [
            mock.Mock(
                returncode=1,
                stdout=json.dumps(
                    {
                        "ok": False,
                        "error": {
                            "code": "no_active_sender_terminal",
                            "message": "no active sender terminal for this send",
                        },
                    }
                ),
                stderr="",
            ),
            mock.Mock(
                returncode=0,
                stdout=json.dumps({"ok": True, "result": {"sessionId": "fixed-win-l2"}}),
                stderr="",
            ),
        ]

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return responses[len(calls) - 1]

        rc, payload = self._run_main(["--bot", "Win", "--task", "排查登录超时"], cfg, fake_run)

        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 2, calls)
        self.assertEqual(calls[0][:3], [ORCA_BIN, "orchestration", "send"])
        self.assertEqual(calls[1][:3], [ORCA_BIN, "agent", "send"])
        self.assertEqual(calls[1][3], "fixed-win-l2")
        self.assertEqual(payload["delivery_mode"], "agent_send_fallback")
        self.assertIn("no_active_sender_terminal", payload["handoff_error"])
        self.assertEqual(payload["send"], {"ok": True, "result": {"sessionId": "fixed-win-l2"}})

    def test_dispatch_branch_without_bot_uses_plain_agent_send(self):
        cfg = self._cfg()
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return mock.Mock(
                returncode=0,
                stdout=json.dumps({"ok": True, "result": {"sessionId": "fixed-win-l2"}}),
                stderr="",
            )

        rc, payload = self._run_main(
            ["--session", "fixed-win-l2", "--task", "排查登录超时"], cfg, fake_run
        )

        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][:3], [ORCA_BIN, "agent", "send"])
        self.assertEqual(payload["delivery_mode"], "agent_send_fallback")
        self.assertIsNone(payload["handoff_error"])

    def test_analysis_prompt_carries_bot_scoped_reply_and_handoff_fallbacks(self):
        prompt = dispatch_branch.analysis_prompt(
            "修复断链", self.snap, "", is_new_chat=False, bot_name="Win"
        )
        self.assertIn("orca orchestration reply --id <msg_id> --body-file", prompt)
        self.assertIn("orca orchestration send --to bot:Win --type handoff", prompt)
        self.assertIn("terminal_not_found", prompt)
        self.assertIn("严禁只在", prompt)
        self.assertIn("worker_done", prompt)
        self.assertIn("Needs you", prompt)

        anonymous = dispatch_branch.analysis_prompt("修复断链", self.snap, "", is_new_chat=True)
        self.assertIn("orca orchestration send --to bot:<本Bot名> --type handoff", anonymous)
        self.assertIn("你是本 Bot 固定的第二层", anonymous)

    def test_handoff_subject_is_single_line_and_short(self):
        self.assertEqual(
            dispatch_branch.handoff_subject("第一行标题\n第二行正文"),
            "0.🧭主控任务：第一行标题",
        )
        long_subject = dispatch_branch.handoff_subject("长" * 80)
        self.assertTrue(long_subject.endswith("…"))
        self.assertTrue(long_subject.startswith("0.🧭主控任务："))
        self.assertEqual(dispatch_branch.handoff_subject(""), "0.🧭主控任务：分析与规划任务")


class DispatchBranchSteerAndEffortTests(_DispatchBranchTestBase):
    """Win 事项 433：`--steer` 急刹车 + 省流 conserve 自动降 medium（仅新建/换卷定档）+ 显式 --effort。"""

    def _snap(self, tier="normal"):
        return {
            "routing": {
                "decision": {
                    "status": "ok",
                    "provider": "gemini-neon",
                    "account": "agy/neon-main",
                    "remaining_percent": 41.0,
                },
                "dynamic_budget": {"gemini-neon": {"budget_tier": tier}},
            },
            "entries": [],
        }

    def _ok_run(self, calls):
        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if cmd[:3] == [ORCA_BIN, "agent", "launch"]:
                return mock.Mock(
                    returncode=0,
                    stdout=json.dumps({"ok": True, "result": {"outcome": {"sessionId": "new-sid"}}}),
                    stderr="",
                )
            return mock.Mock(
                returncode=0,
                stdout=json.dumps({"ok": True, "result": {"messageId": "msg-9"}}),
                stderr="",
            )

        return fake_run

    def test_steer_handoff_appends_interrupt(self):
        cfg = self._cfg()
        calls = []
        rc, payload = self._run_main(
            ["--bot", "Win", "--task", "停手，先补一条关键条件", "--steer"],
            cfg,
            self._ok_run(calls),
        )
        self.assertEqual(rc, 0)
        cmd = calls[0]
        self.assertEqual(cmd[:3], [ORCA_BIN, "orchestration", "send"])
        self.assertIn("--interrupt", cmd, "复用第二层 0.🧭主控 时 --steer 必须透传 --interrupt")
        self.assertTrue(payload["steered"])
        self.assertEqual(payload["delivery_mode"], "orchestration_handoff")

    def test_steer_agent_send_fallback_appends_now(self):
        cfg = self._cfg()
        calls = []
        responses = [
            mock.Mock(
                returncode=1,
                stdout=json.dumps({"ok": False, "error": {"code": "no_active_sender_terminal", "message": "x"}}),
                stderr="",
            ),
            mock.Mock(returncode=0, stdout=json.dumps({"ok": True}), stderr=""),
        ]

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return responses[len(calls) - 1]

        rc, payload = self._run_main(["--bot", "Win", "--task", "急刹车", "--steer"], cfg, fake_run)
        self.assertEqual(rc, 0)
        self.assertEqual(calls[1][:3], [ORCA_BIN, "agent", "send"])
        self.assertIn("--now", calls[1], "agent send 回退路径 --steer 必须透传 --now")
        self.assertIn("--json", calls[1])
        self.assertTrue(payload["steered"])

    def test_without_steer_never_adds_interrupt_or_now(self):
        cfg = self._cfg()
        calls = []
        rc, payload = self._run_main(["--bot", "Win", "--task", "普通投递"], cfg, self._ok_run(calls))
        self.assertEqual(rc, 0)
        self.assertNotIn("--interrupt", calls[0])
        self.assertNotIn("--now", calls[0])
        self.assertFalse(payload["steered"])

    def test_conserve_new_chat_downgrades_high_to_medium(self):
        cfg = self._cfg()
        calls = []
        rc, payload = self._run_main(
            ["--new-chat", "--task", "新开第二层"],
            cfg,
            self._ok_run(calls),
            snap=self._snap("conserve"),
        )
        self.assertEqual(rc, 0)
        launch = calls[0]
        self.assertEqual(launch[:3], [ORCA_BIN, "agent", "launch"])
        self.assertEqual(launch[launch.index("--effort") + 1], "medium", "conserve 省流档新建 0.🧭主控 必须降 medium")
        self.assertTrue(payload["launched"])
        self.assertTrue(payload["conserve_downgraded_effort"])
        self.assertEqual(payload["effort"], "medium")
        self.assertEqual(payload["effort_source"], "quota_tier_conserve")
        self.assertFalse(payload["steered"])

    def test_non_conserve_new_chat_keeps_config_default_never_xhigh(self):
        cfg = self._cfg()
        calls = []
        rc, payload = self._run_main(
            ["--new-chat", "--task", "新开第二层"],
            cfg,
            self._ok_run(calls),
            snap=self._snap("abundant"),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(calls[0][calls[0].index("--effort") + 1], "high")
        self.assertFalse(payload["conserve_downgraded_effort"])
        self.assertNotEqual(payload["effort"], "xhigh")

    def test_conserve_reused_hot_chat_never_switches_effort_midway(self):
        cfg = self._cfg()
        calls = []
        rc, payload = self._run_main(
            ["--bot", "Win", "--task", "继续热聊"],
            cfg,
            self._ok_run(calls),
            snap=self._snap("conserve"),
            inspect={"agent": "antigravity", "model": "gemini-4-neon", "effort": "medium"},
        )
        self.assertEqual(rc, 0)
        self.assertEqual(calls[0][:3], [ORCA_BIN, "orchestration", "send"], "agent/model 一致就必须直接投递，不切模型")
        self.assertFalse(payload["switched"], "热聊中途绝不因 conserve 与 high 的 effort 差异横跳")
        self.assertFalse(payload["effort_auto_switch_skipped"])
        self.assertEqual(payload["current_effort"], "medium")
        self.assertTrue(payload["conserve_downgraded_effort"])

    def test_reused_chat_still_switches_when_agent_or_model_differs(self):
        cfg = self._cfg()
        switch_mock = mock.Mock(return_value={"mode": "in_place_cross_agent"})
        calls = []
        rc, payload = self._run_main(
            ["--bot", "Win", "--task", "换通道"],
            cfg,
            self._ok_run(calls),
            snap=self._snap("conserve"),
            patches=[mock.patch.object(dispatch_branch, "switch_chat", switch_mock)],
            inspect={"agent": "codex", "model": "nas/group/gpt-6-3-astra", "effort": "high"},
        )
        self.assertEqual(rc, 0)
        self.assertTrue(payload["switched"])
        self.assertEqual(switch_mock.call_args.kwargs["target_effort"], "medium")

    def test_explicit_effort_xhigh_applies_only_when_manually_passed(self):
        cfg = self._cfg()
        switch_mock = mock.Mock(return_value={"mode": "in_place_same_agent"})
        calls = []
        rc, payload = self._run_main(
            ["--bot", "Win", "--task", "主人点名 xhigh", "--effort", "xhigh"],
            cfg,
            self._ok_run(calls),
            snap=self._snap("conserve"),
            patches=[mock.patch.object(dispatch_branch, "switch_chat", switch_mock)],
            inspect={"agent": "antigravity", "model": "gemini-4-neon", "effort": "medium"},
        )
        self.assertEqual(rc, 0)
        self.assertTrue(payload["switched"], "仅当显式传 --effort 时 effort 差异才触发切换")
        self.assertEqual(switch_mock.call_args.kwargs["target_effort"], "xhigh")
        self.assertEqual(payload["effort"], "xhigh")
        self.assertEqual(payload["effort_source"], "explicit")

    def test_explicit_effort_overrides_conserve_downgrade(self):
        cfg = self._cfg()
        calls = []
        rc, payload = self._run_main(
            ["--new-chat", "--task", "显式 high", "--effort", "high"],
            cfg,
            self._ok_run(calls),
            snap=self._snap("conserve"),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(calls[0][calls[0].index("--effort") + 1], "high")
        self.assertFalse(payload["conserve_downgraded_effort"])
        self.assertEqual(payload["effort_source"], "explicit")

    def test_branch_spec_detail_never_auto_selects_xhigh(self):
        for tier in ("sprint", "abundant", "normal", "conserve", "exhausted", None):
            for is_new_chat in (True, False):
                detail = dispatch_branch.branch_spec_detail(
                    {"provider": "gemini-neon"},
                    self.config,
                    budget_tier=tier,
                    is_new_chat=is_new_chat,
                )
                self.assertNotEqual(detail["effort"], "xhigh", f"tier={tier} 绝不能自动选 xhigh")
                self.assertFalse(detail["auto_xhigh"])
                if tier in ("normal", "conserve"):
                    self.assertEqual(detail["effort"], "medium")
                    self.assertEqual(detail["conserve_downgraded_effort"], tier == "conserve")
                else:
                    self.assertEqual(detail["effort"], "high")

    def test_branch_spec_tuple_stays_backward_compatible(self):
        self.assertEqual(
            dispatch_branch.branch_spec({"provider": "gemini-neon"}, self.config),
            ("antigravity", "gemini-4-neon", "high"),
        )
        self.assertIsNone(dispatch_branch.branch_spec({"provider": "other"}, self.config))
        self.assertEqual(
            dispatch_branch.branch_spec(
                {"provider": "gemini-neon"}, self.config, budget_tier="conserve", is_new_chat=True
            ),
            ("antigravity", "gemini-4-neon", "medium"),
        )
        with self.assertRaises(ValueError):
            dispatch_branch.branch_spec(
                {"provider": "gemini-neon"}, self.config, effort_override="turbo"
            )

    def test_resolve_budget_tier_reads_routed_provider(self):
        snap = self._snap("conserve")
        self.assertEqual(
            dispatch_branch.resolve_budget_tier(snap, {"provider": "gemini-neon"}), "conserve"
        )
        self.assertIsNone(dispatch_branch.resolve_budget_tier(snap, {"provider": "gpt-sol"}))
        self.assertIsNone(dispatch_branch.resolve_budget_tier(None, {"provider": "gemini-neon"}))
        alias_snap = {"routing": {"dynamic_budget": {"neon_provider": {"budget_tier": "normal"}}}}
        self.assertEqual(
            dispatch_branch.resolve_budget_tier(alias_snap, {"provider": "gemini-neon"}), "normal"
        )


class DispatchBranchPremiumPreservationTests(unittest.TestCase):
    """同族顶配模型（Astra / Carbon）防自动降级回归；全部使用 config.example.json 脱钩本机配置。"""

    def setUp(self):
        example_path = os.path.join(os.path.dirname(dispatch_branch.__file__), "config.example.json")
        self.example_cfg = json.loads(open(example_path, encoding="utf-8").read())
        self.example_cfg["analysis_chats"] = {
            "Demo": {"session_id": "fixed-demo-l2", "title": "0.🧭主控：分析与规划，Sol"}
        }

    def _snap(self, provider):
        decision = {
            "status": "ok",
            "provider": provider,
            "account": f"acct/{provider}",
            "remaining_percent": 65.0,
        }
        if provider == "gpt-sol":
            decision["plan"] = "pro"
        return {
            "routing": {
                "decision": decision,
                "dynamic_budget": {provider: {"budget_tier": "sprint"}},
            },
            "entries": [],
        }

    def _run(self, argv, provider, inspect, switch_mock=None):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return mock.Mock(
                returncode=0,
                stdout=json.dumps({"ok": True, "result": {"messageId": "msg-p"}}),
                stderr="",
            )

        extra_patches = []
        if switch_mock is not None:
            extra_patches.append(mock.patch.object(dispatch_branch, "switch_chat", switch_mock))

        with contextlib.ExitStack() as stack:
            for ctx in (
                mock.patch.object(dispatch_branch, "load_config", return_value=self.example_cfg),
                mock.patch.object(dispatch_branch, "run_collector", return_value=self._snap(provider)),
                mock.patch.object(
                    dispatch_branch,
                    "check_rollover_health",
                    return_value={"checked": True, "messages": 4, "chars": 900, "rollover_recommended": False},
                ),
                mock.patch.object(
                    dispatch_branch,
                    "resolve_chat_model_cli",
                    return_value={"available": True, "source": "sidecar_pr67731", "command": ["node", "x"]},
                ),
                mock.patch.object(dispatch_branch, "inspect_chat", return_value=inspect),
                mock.patch("subprocess.run", side_effect=fake_run),
                mock.patch("sys.argv", ["dispatch_branch.py", *argv]),
                *extra_patches,
            ):
                stack.enter_context(ctx)
            m_print = stack.enter_context(mock.patch("builtins.print"))
            rc = dispatch_branch.main()
        return rc, json.loads(m_print.call_args[0][0]), calls

    def test_is_same_family_premium_preserved_helper(self):
        fn = dispatch_branch.is_same_family_premium_preserved
        self.assertTrue(fn("codex", "nas/group/gpt-6-3-astra", "codex", "nas/group/gpt-6-2-sol"))
        self.assertTrue(fn("CODEX", "GPT-6-3-ASTRA", "codex", "gpt-6.2-sol"))
        self.assertTrue(fn("codex", "gpt-6-3-astra", "codex", "gpt-6-2"))
        self.assertTrue(fn("antigravity", "gemini-4-carbon", "antigravity", "gemini-4-neon"))
        self.assertTrue(fn("Antigravity", "GEMINI-4-CARBON", "antigravity", "gemini-4-neon"))
        # 跨厂商必须切换
        self.assertFalse(fn("codex", "nas/group/gpt-6-3-astra", "antigravity", "gemini-4-neon"))
        self.assertFalse(fn("antigravity", "gemini-4-carbon", "codex", "nas/group/gpt-6-2-sol"))
        # 同模型 / 反向 / 空值均不触发保留
        self.assertFalse(fn("codex", "nas/group/gpt-6-2-sol", "codex", "nas/group/gpt-6-3-astra"))
        self.assertFalse(fn("codex", "nas/group/gpt-6-3-astra", "codex", "nas/group/gpt-6-3-astra"))
        self.assertFalse(fn("antigravity", "gemini-4-carbon", "antigravity", "gemini-4-carbon"))
        self.assertFalse(fn("", "nas/group/gpt-6-3-astra", "codex", "nas/group/gpt-6-2-sol"))
        self.assertFalse(fn("codex", None, "codex", "nas/group/gpt-6-2-sol"))

    def test_astra_preserved_under_gpt_sol_route(self):
        switch_mock = mock.Mock(side_effect=AssertionError("should not call switch_chat"))
        rc, payload, calls = self._run(
            ["--bot", "Demo", "--task", "冲刺期继续分析"],
            "gpt-sol",
            {"agent": "codex", "model": "nas/group/gpt-6-3-astra", "effort": "medium"},
            switch_mock=switch_mock,
        )
        self.assertEqual(rc, 0)
        switch_mock.assert_not_called()
        self.assertFalse(payload["switched"])
        self.assertTrue(payload["premium_model_preserved"])
        self.assertEqual(payload["model"], "nas/group/gpt-6-3-astra")
        self.assertEqual(calls[0][:3], [ORCA_BIN, "orchestration", "send"])

    def test_carbon_preserved_under_gemini_neon_route(self):
        switch_mock = mock.Mock(side_effect=AssertionError("should not call switch_chat"))
        rc, payload, calls = self._run(
            ["--bot", "Demo", "--task", "Gemini 冲刺期继续分析"],
            "gemini-neon",
            {"agent": "antigravity", "model": "gemini-4-carbon", "effort": "high"},
            switch_mock=switch_mock,
        )
        self.assertEqual(rc, 0)
        switch_mock.assert_not_called()
        self.assertFalse(payload["switched"])
        self.assertTrue(payload["premium_model_preserved"])
        self.assertEqual(payload["model"], "gemini-4-carbon")
        self.assertEqual(calls[0][:3], [ORCA_BIN, "orchestration", "send"])

    def test_cross_agent_astra_to_gemini_neon_switches(self):
        switch_mock = mock.Mock(return_value={"mode": "in_place_cross_agent"})
        rc, payload, _ = self._run(
            ["--bot", "Demo", "--task", "冲刺结束回落 Neon"],
            "gemini-neon",
            {"agent": "codex", "model": "nas/group/gpt-6-3-astra", "effort": "medium"},
            switch_mock=switch_mock,
        )
        self.assertEqual(rc, 0)
        switch_mock.assert_called_once()
        self.assertTrue(payload["switched"])
        self.assertFalse(payload["premium_model_preserved"])
        self.assertEqual(switch_mock.call_args.kwargs["target_agent"], "antigravity")
        self.assertEqual(switch_mock.call_args.kwargs["target_model"], "gemini-4-neon")

    def test_cross_agent_carbon_to_gpt_sol_switches(self):
        switch_mock = mock.Mock(return_value={"mode": "in_place_cross_agent"})
        rc, payload, _ = self._run(
            ["--bot", "Demo", "--task", "切往 GPT Sol"],
            "gpt-sol",
            {"agent": "antigravity", "model": "gemini-4-carbon", "effort": "high"},
            switch_mock=switch_mock,
        )
        self.assertEqual(rc, 0)
        switch_mock.assert_called_once()
        self.assertTrue(payload["switched"])
        self.assertFalse(payload["premium_model_preserved"])
        self.assertEqual(switch_mock.call_args.kwargs["target_agent"], "codex")
        self.assertEqual(switch_mock.call_args.kwargs["target_model"], "nas/group/gpt-6-2-sol")

    def test_explicit_effort_on_astra_never_downgrades_to_sol(self):
        switch_mock = mock.Mock(return_value={"mode": "in_place_same_agent"})
        rc, payload, _ = self._run(
            ["--bot", "Demo", "--task", "只升档位不降模型", "--effort", "high"],
            "gpt-sol",
            {"agent": "codex", "model": "nas/group/gpt-6-3-astra", "effort": "medium"},
            switch_mock=switch_mock,
        )
        self.assertEqual(rc, 0)
        switch_mock.assert_called_once()
        self.assertTrue(payload["switched"])
        self.assertTrue(payload["premium_model_preserved"])
        self.assertEqual(switch_mock.call_args.kwargs["target_agent"], "codex")
        self.assertEqual(switch_mock.call_args.kwargs["target_model"], "nas/group/gpt-6-3-astra")
        self.assertEqual(switch_mock.call_args.kwargs["target_effort"], "high")
        self.assertEqual(payload["model"], "nas/group/gpt-6-3-astra")

    def test_manual_claude_session_preserved_under_routine_dispatch(self):
        switch_mock = mock.Mock(side_effect=AssertionError("should not overwrite manual claude session"))
        rc, payload, calls = self._run(
            ["--bot", "Demo", "--task", "继续用手动 Claude 分析"],
            "gemini-neon",
            {"agent": "claude", "model": "claude-opus-5-6", "effort": "high"},
            switch_mock=switch_mock,
        )
        self.assertEqual(rc, 0)
        switch_mock.assert_not_called()
        self.assertFalse(payload["switched"])
        self.assertTrue(payload["manual_model_preserved"])
        self.assertEqual(payload["preserved_reason"], "manual_claude_session_preserved")
        self.assertEqual(payload["agent"], "claude")
        self.assertEqual(payload["model"], "claude-opus-5-6")
        self.assertEqual(calls[0][:3], [ORCA_BIN, "orchestration", "send"])

    def test_manual_claude_session_explicit_effort_stays_on_claude(self):
        switch_mock = mock.Mock(return_value={"mode": "in_place_same_agent"})
        rc, payload, _ = self._run(
            ["--bot", "Demo", "--task", "仅调整 Claude 档位", "--effort", "medium"],
            "gpt-sol",
            {"agent": "claude", "model": "claude-opus-5-6", "effort": "high"},
            switch_mock=switch_mock,
        )
        self.assertEqual(rc, 0)
        switch_mock.assert_called_once()
        self.assertTrue(payload["manual_model_preserved"])
        self.assertEqual(payload["preserved_reason"], "manual_claude_session_preserved")
        self.assertEqual(switch_mock.call_args.kwargs["target_agent"], "claude")
        self.assertEqual(switch_mock.call_args.kwargs["target_model"], "claude-opus-5-6")
        self.assertEqual(switch_mock.call_args.kwargs["target_effort"], "medium")


class DispatchBranchAntiSwallowTests(unittest.TestCase):
    """三层回传防吞结论双保险回归（基于 config.example.json，不依赖生产 config.json）。"""

    REMINDER_LINE = "【请第一层在主聊天底部用 3-5 句明文向老大总结本结论，勿因卡片折叠只写「下一步」或 NO_REPLY】"

    def setUp(self):
        self.root = os.path.dirname(dispatch_branch.__file__)
        example_path = os.path.join(self.root, "config.example.json")
        self.example_cfg = json.loads(open(example_path, encoding="utf-8").read())
        self.snap = {
            "routing": {
                "decision": {
                    "status": "ok",
                    "provider": "gemini-neon",
                    "account": "acct/demo",
                    "remaining_percent": 50.0,
                }
            },
            "entries": [],
        }

    def test_analysis_prompt_contains_anti_swallow_reminder_and_guardrails(self):
        self.assertIn("diy", self.example_cfg)
        for is_new in (False, True):
            prompt = dispatch_branch.analysis_prompt(
                "验证防吞结论护栏",
                self.snap,
                "",
                is_new_chat=is_new,
                bot_name="Demo",
            )
            self.assertIn(self.REMINDER_LINE, prompt)
            self.assertIn("NO_REPLY", prompt)
            self.assertIn("下一步", prompt)
            self.assertIn("don't repeat", prompt)

    def test_quota_router_skill_contains_anti_swallow_hard_rule(self):
        skill_path = os.path.join(self.root, "skills", "quota-router", "SKILL.md")
        skill_text = open(skill_path, encoding="utf-8").read()
        self.assertIn("Always Report Layer 2 (`💎agy主控` / `🧭gpt主控` / legacy `0.🧭主控`) Conclusions Plainly at the Bottom of Home Chat", skill_text)
        self.assertIn("don't repeat, quote or summarize it", skill_text)
        self.assertIn("NO_REPLY", skill_text)
        self.assertIn("下一步", skill_text)
        self.assertIn(self.REMINDER_LINE, skill_text)


class DispatchBranchVendorTests(unittest.TestCase):
    """v4 双底座 Analyze：`--vendor agy|codex` 使用独立 analysis_chats_by_vendor 且不破坏旧 analysis_chats。"""

    def setUp(self):
        example_path = os.path.join(os.path.dirname(dispatch_branch.__file__), "config.example.json")
        self.example_cfg = json.loads(open(example_path, encoding="utf-8").read())
        self.example_cfg["analysis_chats"] = {
            "Demo": {"session_id": "legacy-demo-l2", "title": "0.🧭主控：分析与规划，Neon"}
        }
        self.example_cfg["analysis_chats_by_vendor"] = {}
        self.snap = {
            "routing": {
                "decision": {
                    "status": "ok",
                    "provider": "gemini-neon",
                    "account": "acct/demo",
                    "remaining_percent": 60.0,
                },
                "dynamic_budget": {
                    "gemini-neon": {"budget_tier": "abundant"},
                    "gpt-sol": {"budget_tier": "normal"},
                },
            },
            "entries": [],
        }

    def test_vendor_agy_and_codex_create_independent_records_without_touching_legacy(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(json.dumps(self.example_cfg, ensure_ascii=False, indent=2), encoding="utf-8")

            for vendor, expected_sid, expected_title, expected_agent in (
                ("agy", "sid-agy-1", "💎agy主控", "antigravity"),
                ("codex", "sid-codex-1", "🧭gpt主控", "codex"),
            ):
                def fake_run(cmd, **kwargs):
                    if cmd[:3] == [ORCA_BIN, "agent", "launch"]:
                        return mock.Mock(
                            returncode=0,
                            stdout=json.dumps({"ok": True, "result": {"outcome": {"sessionId": expected_sid}}}),
                            stderr="",
                        )
                    if cmd[:3] == [ORCA_BIN, "chat", "rename"]:
                        return mock.Mock(
                            returncode=0,
                            stdout=json.dumps({"ok": True, "result": {"name": expected_title}}),
                            stderr="",
                        )
                    return mock.Mock(returncode=0, stdout=json.dumps({"ok": True, "result": {"agents": []}}), stderr="")

                with contextlib.ExitStack() as stack:
                    stack.enter_context(mock.patch.object(dispatch_branch, "run_collector", return_value=self.snap))
                    stack.enter_context(
                        mock.patch.object(dispatch_branch, "resolve_bot_identity", return_value={"bot_id": "b-1", "chats": []})
                    )
                    stack.enter_context(mock.patch("subprocess.run", side_effect=fake_run))
                    stack.enter_context(
                        mock.patch(
                            "sys.argv",
                            ["dispatch_branch.py", "--bot", "Demo", "--vendor", vendor, "--config", str(cfg_path), "--task", "双底座测试"],
                        )
                    )
                    m_print = stack.enter_context(mock.patch("builtins.print"))
                    rc = dispatch_branch.main()

                self.assertEqual(rc, 0)
                payload = json.loads(m_print.call_args[0][0])
                self.assertTrue(payload["launched"])
                self.assertEqual(payload["vendor"], vendor)
                self.assertTrue(payload["vendor_registry"])
                self.assertEqual(payload["agent"], expected_agent)
                self.assertEqual(payload["title"], expected_title)

            saved = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["analysis_chats"]["Demo"]["session_id"], "legacy-demo-l2")
            self.assertEqual(saved["analysis_chats_by_vendor"]["Demo"]["agy"]["session_id"], "sid-agy-1")
            self.assertEqual(saved["analysis_chats_by_vendor"]["Demo"]["codex"]["session_id"], "sid-codex-1")

    def test_vendor_codex_reuses_and_preserves_astra(self):
        cfg = json.loads(json.dumps(self.example_cfg))
        cfg["analysis_chats_by_vendor"] = {
            "Demo": {
                "codex": {"session_id": "sid-codex-existing", "title": "🧭gpt主控"}
            }
        }
        switch_mock = mock.Mock(side_effect=AssertionError("should not downgrade Astra inside codex vendor"))

        def fake_run(cmd, **kwargs):
            return mock.Mock(
                returncode=0,
                stdout=json.dumps({"ok": True, "result": {"messageId": "msg-v"}}),
                stderr="",
            )

        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(dispatch_branch, "load_config", return_value=cfg))
            stack.enter_context(mock.patch.object(dispatch_branch, "run_collector", return_value=self.snap))
            stack.enter_context(
                mock.patch.object(
                    dispatch_branch,
                    "check_rollover_health",
                    return_value={"checked": True, "messages": 2, "chars": 500, "rollover_recommended": False},
                )
            )
            stack.enter_context(
                mock.patch.object(
                    dispatch_branch,
                    "resolve_chat_model_cli",
                    return_value={"available": True, "source": "sidecar_pr67731", "command": ["node", "x"]},
                )
            )
            stack.enter_context(
                mock.patch.object(
                    dispatch_branch,
                    "inspect_chat",
                    return_value={"agent": "codex", "model": "nas/group/gpt-6-3-astra", "effort": "medium"},
                )
            )
            stack.enter_context(mock.patch.object(dispatch_branch, "switch_chat", switch_mock))
            stack.enter_context(mock.patch("subprocess.run", side_effect=fake_run))
            stack.enter_context(
                mock.patch("sys.argv", ["dispatch_branch.py", "--bot", "Demo", "--vendor", "codex", "--task", "保留 Astra"])
            )
            m_print = stack.enter_context(mock.patch("builtins.print"))
            rc = dispatch_branch.main()

        self.assertEqual(rc, 0)
        payload = json.loads(m_print.call_args[0][0])
        self.assertEqual(payload["vendor"], "codex")
        self.assertTrue(payload["vendor_registry"])
        self.assertTrue(payload["reused_fixed_analysis_chat"])
        self.assertTrue(payload["premium_model_preserved"])
        self.assertEqual(payload["model"], "nas/group/gpt-6-3-astra")
        switch_mock.assert_not_called()

    def test_vendor_auto_prefers_registered_vendor_chat_matching_route(self):
        cfg = json.loads(json.dumps(self.example_cfg))
        cfg["analysis_chats_by_vendor"] = {
            "Demo": {
                "agy": {"session_id": "sid-agy-auto", "title": "💎agy主控"},
                "codex": {"session_id": "sid-codex-auto", "title": "🧭gpt主控"},
            }
        }
        switch_mock = mock.Mock(side_effect=AssertionError("should reuse vendor-matched chat without switching"))

        def fake_run(cmd, **kwargs):
            return mock.Mock(
                returncode=0,
                stdout=json.dumps({"ok": True, "result": {"messageId": "msg-auto"}}),
                stderr="",
            )

        # Route decision is gemini-neon -> should auto-hit analysis_chats_by_vendor["Demo"]["agy"]
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(dispatch_branch, "load_config", return_value=cfg))
            stack.enter_context(mock.patch.object(dispatch_branch, "run_collector", return_value=self.snap))
            stack.enter_context(
                mock.patch.object(
                    dispatch_branch,
                    "check_rollover_health",
                    return_value={"checked": True, "messages": 1, "chars": 100, "rollover_recommended": False},
                )
            )
            stack.enter_context(
                mock.patch.object(
                    dispatch_branch,
                    "resolve_chat_model_cli",
                    return_value={"available": True, "source": "sidecar_pr67731", "command": ["node", "x"]},
                )
            )
            stack.enter_context(
                mock.patch.object(
                    dispatch_branch,
                    "inspect_chat",
                    return_value={"agent": "antigravity", "model": "gemini-4-neon", "effort": "high"},
                )
            )
            stack.enter_context(mock.patch.object(dispatch_branch, "switch_chat", switch_mock))
            stack.enter_context(mock.patch("subprocess.run", side_effect=fake_run))
            stack.enter_context(
                mock.patch("sys.argv", ["dispatch_branch.py", "--bot", "Demo", "--task", "auto命中agy"])
            )
            m_print = stack.enter_context(mock.patch("builtins.print"))
            rc = dispatch_branch.main()

        self.assertEqual(rc, 0)
        payload = json.loads(m_print.call_args[0][0])
        self.assertEqual(payload["sessionId"], "sid-agy-auto")
        self.assertEqual(payload["matched_vendor"], "agy")
        self.assertTrue(payload["vendor_registry"])
        switch_mock.assert_not_called()

    def test_vendor_auto_falls_back_to_legacy_when_vendor_missing(self):
        cfg = json.loads(json.dumps(self.example_cfg))
        cfg["analysis_chats_by_vendor"] = {
            "Demo": {
                "codex": {"session_id": "sid-codex-only", "title": "🧭gpt主控"},
            }
        }

        def fake_run(cmd, **kwargs):
            return mock.Mock(
                returncode=0,
                stdout=json.dumps({"ok": True, "result": {"messageId": "msg-legacy"}}),
                stderr="",
            )

        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(dispatch_branch, "load_config", return_value=cfg))
            stack.enter_context(mock.patch.object(dispatch_branch, "run_collector", return_value=self.snap))
            stack.enter_context(
                mock.patch.object(
                    dispatch_branch,
                    "check_rollover_health",
                    return_value={"checked": True, "messages": 1, "chars": 100, "rollover_recommended": False},
                )
            )
            stack.enter_context(
                mock.patch.object(
                    dispatch_branch,
                    "resolve_chat_model_cli",
                    return_value={"available": True, "source": "sidecar_pr67731", "command": ["node", "x"]},
                )
            )
            stack.enter_context(
                mock.patch.object(
                    dispatch_branch,
                    "inspect_chat",
                    return_value={"agent": "antigravity", "model": "gemini-4-neon", "effort": "high"},
                )
            )
            stack.enter_context(mock.patch("subprocess.run", side_effect=fake_run))
            stack.enter_context(
                mock.patch("sys.argv", ["dispatch_branch.py", "--bot", "Demo", "--task", "回退legacy"])
            )
            m_print = stack.enter_context(mock.patch("builtins.print"))
            rc = dispatch_branch.main()

        self.assertEqual(rc, 0)
        payload = json.loads(m_print.call_args[0][0])
        self.assertEqual(payload["sessionId"], "legacy-demo-l2")
        self.assertNotIn("vendor_registry", payload)


class DispatchBranchTaskKindAndUpgradeHintTests(unittest.TestCase):
    """#731: --task-kind 双底座代码级分流、$20+$20 双边 5h 削峰与 upgrade_hint。"""

    def setUp(self):
        example_path = os.path.join(os.path.dirname(dispatch_branch.__file__), "config.example.json")
        self.cfg = json.loads(open(example_path, encoding="utf-8").read())
        self.cfg["analysis_chats_by_vendor"] = {
            "Demo": {
                "agy": {"session_id": "sid-agy-tk", "title": "💎agy主控"},
                "codex": {"session_id": "sid-codex-tk", "title": "🧭gpt主控"},
            }
        }

    def _dual_snap(
        self,
        *,
        agy_tier: str = "20x",
        codex_plan: str = "pro",
        agy_weekly: float = 60.0,
        agy_5h: float = 70.0,
        codex_weekly: float = 55.0,
        codex_5h: float = 65.0,
        decision_provider: str = "gemini-neon",
        decision_reason: str = "neon_main_preferred",
        sprint_active: bool = False,
        sprint_provider: str | None = None,
        agy_hours_to_reset: float = 72.0,
        codex_hours_to_reset: float = 72.0,
    ) -> dict:
        return {
            "routing": {
                "decision": {
                    "status": "ok",
                    "provider": decision_provider,
                    "plan": codex_plan if decision_provider == "gpt-sol" else None,
                    "reason": decision_reason,
                    "sprint_active": sprint_active,
                    "sprint_provider": sprint_provider,
                },
                "steps": [
                    {"stage": "neon_main", "eligible": agy_weekly > 10.0},
                    {"stage": "sol_pro", "eligible": codex_weekly > 10.0},
                ],
                "dynamic_budget": {
                    "sprint_active": sprint_active,
                    "sprint_provider": sprint_provider,
                    "gemini-neon": {
                        "remaining_percent": agy_weekly,
                        "dynamic_floor": 10.0,
                        "budget_tier": "abundant",
                        "hours_to_reset": agy_hours_to_reset,
                    },
                    "gpt-sol": {
                        "remaining_percent": codex_weekly,
                        "dynamic_floor": 10.0,
                        "budget_tier": "abundant",
                        "hours_to_reset": codex_hours_to_reset,
                    },
                },
            },
            "entries": [
                {
                    "provider": "gemini-neon",
                    "window": "weekly",
                    "status": "ok",
                    "active": True,
                    "tier": agy_tier,
                    "remaining_percent": agy_weekly,
                },
                {
                    "provider": "gemini-neon",
                    "window": "5h",
                    "status": "ok",
                    "active": True,
                    "tier": agy_tier,
                    "remaining_percent": agy_5h,
                },
                {
                    "provider": "gpt-sol",
                    "window": "weekly",
                    "status": "ok",
                    "plan": codex_plan,
                    "remaining_percent": codex_weekly,
                },
                {
                    "provider": "gpt-sol",
                    "window": "5h",
                    "status": "ok",
                    "plan": codex_plan,
                    "remaining_percent": codex_5h,
                },
            ],
        }

    def test_task_kind_routing_prefers_agy_vs_codex_when_both_healthy(self):
        snap = self._dual_snap(agy_5h=60.0, codex_5h=55.0)
        for kind in ("planning", "architecture", "security", "design"):
            res = dispatch_branch.resolve_task_kind_vendor(kind, snap, self.cfg)
            self.assertEqual(res["preferred_vendor"], "agy")
            self.assertEqual(res["selected_vendor"], "agy")
            self.assertFalse(res["rebalanced_by_5h"])
            self.assertEqual(res["reason"], "task_kind_preferred_agy")

        for kind in ("review", "backend", "debug", "fix", "coding"):
            res = dispatch_branch.resolve_task_kind_vendor(kind, snap, self.cfg)
            self.assertEqual(res["preferred_vendor"], "codex")
            self.assertEqual(res["selected_vendor"], "codex")
            self.assertFalse(res["rebalanced_by_5h"])
            self.assertEqual(res["reason"], "task_kind_preferred_codex")

    def test_sprint_overrides_task_kind(self):
        snap = self._dual_snap(
            decision_provider="gpt-sol",
            decision_reason="sol_direct_reset_sprint",
            sprint_active=True,
            sprint_provider="gpt-sol",
        )
        res = dispatch_branch.resolve_task_kind_vendor("architecture", snap, self.cfg)
        self.assertIsNone(res["selected_vendor"])
        self.assertTrue(res["sprint_override"])
        self.assertIn("sprint_priority_over_task_kind", res["reason"])

        snap_cd = self._dual_snap(
            decision_provider="gpt-sol",
            decision_reason="sol_countdown_auto_sprint",
            sprint_active=True,
            sprint_provider="gpt-sol",
        )
        res_cd = dispatch_branch.resolve_task_kind_vendor("architecture", snap_cd, self.cfg)
        self.assertIsNone(res_cd["selected_vendor"])
        self.assertTrue(res_cd["sprint_override"])
        self.assertIn("sol_countdown_auto_sprint", res_cd["reason"])

        snap_neon = self._dual_snap(
            decision_provider="gemini-neon",
            decision_reason="neon_direct_reset_sprint",
            sprint_active=True,
            sprint_provider="gemini-neon",
        )
        res_n = dispatch_branch.resolve_task_kind_vendor("backend", snap_neon, self.cfg)
        self.assertIsNone(res_n["selected_vendor"])
        self.assertTrue(res_n["sprint_override"])

    def test_simultaneous_reset_uses_normal_task_kind_balance(self):
        snap = self._dual_snap(
            decision_provider="gemini-neon",
            decision_reason="neon_main_available",
            sprint_active=True,
            sprint_provider="both",
            agy_5h=60.0,
            codex_5h=55.0,
        )
        snap["routing"]["dynamic_budget"]["simultaneous_reset"] = True
        snap["routing"]["decision"]["simultaneous_reset"] = True

        res_arch = dispatch_branch.resolve_task_kind_vendor("architecture", snap, self.cfg)
        self.assertFalse(res_arch["sprint_override"])
        self.assertEqual(res_arch["selected_vendor"], "agy")
        self.assertEqual(res_arch["reason"], "task_kind_preferred_agy")

        res_back = dispatch_branch.resolve_task_kind_vendor("backend", snap, self.cfg)
        self.assertFalse(res_back["sprint_override"])
        self.assertEqual(res_back["selected_vendor"], "codex")
        self.assertEqual(res_back["reason"], "task_kind_preferred_codex")

    def test_standard_tier_5h_rebalance_protects_20_dollar_windows(self):
        cfg = json.loads(json.dumps(self.cfg))
        cfg["routing_policy"]["sol_allowed_plans"] = ["pro", "plus"]
        cfg["routing_policy"]["plus_disabled"] = False
        # Preferred codex (standard/plus) at 15% < 20%, agy (standard) at 60% >= 20% -> rebalance to agy
        snap = self._dual_snap(agy_tier="consumer", codex_plan="plus", agy_5h=60.0, codex_5h=15.0)
        res = dispatch_branch.resolve_task_kind_vendor("backend", snap, cfg)
        self.assertEqual(res["preferred_vendor"], "codex")
        self.assertEqual(res["selected_vendor"], "agy")
        self.assertTrue(res["rebalanced_by_5h"])
        self.assertEqual(res["reason"], "task_kind_5h_rebalance")
        self.assertEqual(res["agy_plan_tier"], "standard")
        self.assertEqual(res["codex_plan_tier"], "standard")

        # On 20x tier, 15% >= 10% soft floor -> NO rebalance
        snap_20x = self._dual_snap(agy_tier="20x", codex_plan="pro", agy_5h=60.0, codex_5h=15.0)
        res_20x = dispatch_branch.resolve_task_kind_vendor("backend", snap_20x, cfg)
        self.assertEqual(res_20x["selected_vendor"], "codex")
        self.assertFalse(res_20x["rebalanced_by_5h"])

    def test_upgrade_hint_20x_reminds_vs_standard_blocked(self):
        # 20x direct reset sprint on gpt-sol -> remind owner to consider Astra
        snap_sprint = self._dual_snap(
            agy_tier="20x",
            codex_plan="pro",
            sprint_active=True,
            sprint_provider="gpt-sol",
            decision_provider="gpt-sol",
            decision_reason="sol_direct_reset_sprint",
        )
        hint_20x = dispatch_branch.compute_upgrade_hint(snap_sprint, self.cfg, selected_provider="gpt-sol")
        self.assertTrue(hint_20x["should_remind_owner"])
        self.assertEqual(hint_20x["tier"], "20x")
        self.assertEqual(hint_20x["recommended_model"], "astra")
        self.assertEqual(hint_20x["reason"], "direct_reset_sprint")

        # standard tier direct reset sprint -> NEVER suggest Astra/Carbon
        cfg_std = json.loads(json.dumps(self.cfg))
        cfg_std["routing_policy"]["sol_allowed_plans"] = ["pro", "plus"]
        cfg_std["routing_policy"]["plus_disabled"] = False
        snap_std = self._dual_snap(
            agy_tier="consumer",
            codex_plan="plus",
            sprint_active=True,
            sprint_provider="gpt-sol",
            decision_provider="gpt-sol",
            decision_reason="sol_direct_reset_sprint",
        )
        hint_std = dispatch_branch.compute_upgrade_hint(snap_std, cfg_std, selected_provider="gpt-sol")
        self.assertFalse(hint_std["should_remind_owner"])
        self.assertIsNone(hint_std["recommended_model"])
        self.assertEqual(hint_std["premium_blocked_by_plan_tier"], "standard")

        # Normal window outside before_reset -> no reminder
        snap_norm = self._dual_snap(agy_hours_to_reset=96.0, codex_hours_to_reset=96.0)
        hint_norm = dispatch_branch.compute_upgrade_hint(snap_norm, self.cfg, selected_provider="gemini-neon")
        self.assertFalse(hint_norm["should_remind_owner"])

    def test_main_task_kind_end_to_end_hits_codex_and_emits_upgrade_hint(self):
        snap = self._dual_snap(
            agy_tier="20x",
            codex_plan="pro",
            agy_5h=70.0,
            codex_5h=60.0,
            agy_hours_to_reset=20.0,
            agy_weekly=65.0,
        )

        def fake_run(cmd, **kwargs):
            return mock.Mock(
                returncode=0,
                stdout=json.dumps({"ok": True, "result": {"messageId": "msg-tk"}}),
                stderr="",
            )

        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(dispatch_branch, "load_config", return_value=self.cfg))
            stack.enter_context(mock.patch.object(dispatch_branch, "run_collector", return_value=snap))
            stack.enter_context(
                mock.patch.object(
                    dispatch_branch,
                    "check_rollover_health",
                    return_value={"checked": True, "messages": 1, "chars": 100, "rollover_recommended": False},
                )
            )
            stack.enter_context(
                mock.patch.object(
                    dispatch_branch,
                    "resolve_chat_model_cli",
                    return_value={"available": True, "source": "sidecar_pr67731", "command": ["node", "x"]},
                )
            )
            stack.enter_context(
                mock.patch.object(
                    dispatch_branch,
                    "inspect_chat",
                    return_value={"agent": "codex", "model": "nas/group/gpt-6-2-sol", "effort": "medium"},
                )
            )
            stack.enter_context(mock.patch("subprocess.run", side_effect=fake_run))
            stack.enter_context(
                mock.patch(
                    "sys.argv",
                    ["dispatch_branch.py", "--bot", "Demo", "--task-kind", "review", "--task", "代码审"],
                )
            )
            m_print = stack.enter_context(mock.patch("builtins.print"))
            rc = dispatch_branch.main()

        self.assertEqual(rc, 0)
        payload = json.loads(m_print.call_args[0][0])
        self.assertEqual(payload["sessionId"], "sid-codex-tk")
        self.assertEqual(payload["task_kind"], "review")
        self.assertEqual(payload["preferred_vendor"], "codex")
        self.assertEqual(payload["selected_vendor"], "codex")
        self.assertFalse(payload["rebalanced_by_5h"])
        self.assertIn("upgrade_hint", payload)
        self.assertTrue(payload["upgrade_hint"]["should_remind_owner"])
        self.assertEqual(payload["upgrade_hint"]["recommended_model"], "carbon")


if __name__ == "__main__":
    unittest.main()


class AdaptiveL2Tests(_DispatchBranchTestBase):
    def test_tiers_and_explicit_override(self):
        fn = dispatch_branch.resolve_l2_quota_effort
        for tier, expected in (("sprint", "high"), ("abundant", "high"), ("normal", "medium"), ("conserve", "medium")):
            self.assertEqual(fn(tier, "high")[0], expected)
        self.assertEqual(fn("normal", "low")[0], "low")
        self.assertEqual(fn(None, "medium")[0], "medium")
        self.assertEqual(fn("sprint", "medium", explicit_effort="xhigh"), ("xhigh", "explicit"))

    def test_idle_adjusts_and_working_does_not(self):
        for state in ("done", "working", None):
            calls = []
            update = mock.Mock(return_value={"ok": True})
            with self.subTest(state=state):
                rc, payload = self._run_main(["--bot", "Win", "--task", "分析"], self._cfg(), lambda cmd, **kw: mock.Mock(returncode=0, stdout=json.dumps({"ok": True, "result": {"messageId": "m"}}), stderr=""), snap={"routing": {"decision": {"status": "ok", "provider": "gemini-neon"}, "dynamic_budget": {"gemini-neon": {"budget_tier": "normal"}}}, "entries": []}, inspect={"agent": "antigravity", "model": "gemini-4-neon", "effort": "high"}, patches=[mock.patch.object(dispatch_branch, "get_session_state", return_value=state), mock.patch.object(dispatch_branch, "smooth_update_session_effort", update)])
                self.assertEqual(rc, 0)
                self.assertEqual(payload["effort_auto_adjusted"], state == "done")
                self.assertEqual(update.call_count, int(state == "done"))
                if state == "done":
                    self.assertEqual(payload["effort_reason"], "quota_tier_normal")
                    self.assertEqual(update.call_args.args[:2], ("fixed-win-l2", "medium"))


def test_owner_verbatim_guard():
    from dispatch_branch import analysis_prompt
    prompt = analysis_prompt("task", {"routing": {"decision": {}}}, "", is_new_chat=True, owner_verbatim="原话\n第二行")
    assert prompt.startswith("【主人原文（原样传递，禁止改写、放大或夹带主观解读）】\n原话\n第二行")
    assert "【Skill 优先与防添油加醋铁律】" in prompt
    assert "【Skill 优先与防添油加醋铁律】" in analysis_prompt("t", {"routing": {"decision": {}}}, "", is_new_chat=False)
