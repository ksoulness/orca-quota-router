#!/usr/bin/env python3
"""rollover_analysis 单测：全服动态发现、Router/Hub L1 监控、支线/自动化子聊分级、auto 调度与 rollover-branch。"""

import copy
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import quota_router
import rollover_analysis
import continue_branch


def _context_ok(sid, **kwargs):
    return {
        "checked": True,
        "messages": 3,
        "chars": 120,
        "level": "ok",
        "rollover_recommended": False,
    }


CHATS = {
    "Router": [
        {"id": "home-router", "title": "Home", "home": True, "closed": False},
        {"id": "l2-router", "title": "1.🛡️ 全服额度与模型自动巡查救援（每30m）", "closed": False},
        {"id": "arch-1", "title": "归档·旧聊（12-01）", "closed": False},
        {"id": "worker-1", "title": "[工作者] 任务X", "closed": False},
        {"id": "exempt-1", "title": "被豁免的支线", "closed": False},
    ],
    "Win": [
        {"id": "home-win", "title": "Home", "home": True, "closed": False},
        {"id": "s-win", "title": "0.🧭主控：分析与规划，Neon", "closed": False},
        {"id": "branch-1", "title": "长支线 A", "closed": False},
        {"id": "closed-1", "title": "已关闭支线", "closed": True},
    ],
    "Hub": [
        {"id": "home-hub", "title": "Home", "home": True, "closed": False},
    ],
}


def _fake_orca_json(args, timeout=30.0):
    if args[:2] == ["bot", "list"]:
        return {"result": {"bots": [{"name": "Router"}, {"name": "Win"}, {"name": "Alpha"}]}}
    if args[:2] == ["bot", "chats"]:
        bot = args[args.index("--bot") + 1]
        return {"result": {"chats": CHATS.get(bot, [])}}
    if args[:2] == ["automations", "list"]:
        return {
            "result": {
                "automations": [
                    {"id": "a1", "bot": {"runsIn": "chat", "chat": {"sessionId": "l2-router"}}},
                    {"id": "a2", "bot": {"runsIn": "new"}},
                ]
            }
        }
    return None


def _test_config():
    example = Path(__file__).resolve().parent / "config.example.json"
    return copy.deepcopy(quota_router.load_config(example if example.is_file() else None))


class BotDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.cfg = _test_config()

    def test_dynamic_bot_discovery_unions_orca_bot_list_and_config(self):
        with mock.patch.object(rollover_analysis, "_orca_json", side_effect=_fake_orca_json):
            names = rollover_analysis.list_bot_names(self.cfg)
        self.assertIn("Alpha", names, "新建 Bot（只在 orca bot list 里）也必须被纳入")
        self.assertIn("Router", names)
        self.assertIn("Hub", names, "config 里的三层豁免 Bot 仍要合并")

    def test_bot_list_failure_falls_back_to_config_lists(self):
        with mock.patch.object(rollover_analysis, "_orca_json", return_value=None):
            names = rollover_analysis.list_bot_names(self.cfg)
        expected = set(self.cfg.get("analysis_chats") or {}) | set(self.cfg.get("three_layer_exempt_bots") or [])
        self.assertTrue(expected <= set(names))
        self.assertIn("Router", names)
        self.assertIn("Hub", names)

    def test_automation_bound_session_ids_reads_bound_chat(self):
        with mock.patch.object(rollover_analysis, "_orca_json", side_effect=_fake_orca_json):
            bound = rollover_analysis.automation_bound_session_ids()
        self.assertEqual(bound, {"l2-router"})

    def test_automation_list_failure_degrades_to_empty_set(self):
        with mock.patch.object(rollover_analysis, "_orca_json", return_value=None):
            self.assertEqual(rollover_analysis.automation_bound_session_ids(), set())


class CollectContextLevelsTests(unittest.TestCase):
    def setUp(self):
        self.cfg = _test_config()
        self.cfg["analysis_chats"] = {
            "Win": {"session_id": "s-win", "title": "0.🧭主控：分析与规划，Neon"}
        }
        self.cfg["rollover_exempt_sessions"] = ["exempt-1"]

    def _collect(self, bot_names=None, levels=None):
        levels = levels or {}
        calls = []

        def fake_measure(sid, **kwargs):
            calls.append((sid, kwargs))
            lvl = levels.get(sid, "ok")
            return {
                "checked": True,
                "messages": 10,
                "chars": 100,
                "level": lvl,
                "rollover_recommended": lvl == "rollover",
            }

        with mock.patch.object(rollover_analysis, "_orca_json", side_effect=_fake_orca_json), \
             mock.patch.object(rollover_analysis, "measure_session_context", side_effect=fake_measure), \
             mock.patch.object(rollover_analysis, "measure_recent_dsh_mb", return_value=None):
            result = rollover_analysis.collect_context_levels(
                self.cfg, bot_names=bot_names, use_cache=False
            )
        return result, calls

    def test_collect_includes_router_and_hub_home_and_keeps_l2_exempt(self):
        result, _ = self._collect(bot_names=["Router", "Hub", "Win"])
        rows = {r["bot"]: r for r in result["bots"]}
        self.assertIn("Router", rows)
        self.assertIn("Hub", rows)
        self.assertEqual(rows["Router"]["home"]["session_id"], "home-router")
        self.assertEqual(rows["Router"]["analysis"]["level"], "exempt")
        self.assertEqual(rows["Hub"]["analysis"]["level"], "exempt")

    def test_dynamic_discovery_scans_every_bot_from_orca_bot_list(self):
        result, _ = self._collect()  # 不传 bot_names -> 走动态发现
        bots = {r["bot"] for r in result["bots"]}
        self.assertIn("Alpha", bots, "orca bot list 新 Bot 必须自动纳入")
        self.assertIn("Router", bots)
        self.assertIn("Win", bots)

    def test_extra_chat_roles_and_exclusions(self):
        result, calls = self._collect(bot_names=["Router", "Win"])
        rows = {r["bot"]: r for r in result["bots"]}

        router_branches = {b["session_id"]: b for b in rows["Router"]["branches"]}
        self.assertIn("l2-router", router_branches, "自动化绑定子聊必须纳入")
        self.assertEqual(router_branches["l2-router"]["role"], "automation_bound")
        self.assertEqual(router_branches["l2-router"]["action"], "none")
        self.assertNotIn("home-router", router_branches)
        self.assertNotIn("arch-1", router_branches, "归档· 旧聊排除")
        self.assertNotIn("worker-1", router_branches, "[工作者] 临时子聊排除")
        self.assertNotIn("exempt-1", router_branches, "rollover_exempt_sessions 豁免")

        win_branches = {b["session_id"]: b for b in rows["Win"]["branches"]}
        self.assertEqual(win_branches["branch-1"]["role"], "branch")
        self.assertNotIn("s-win", win_branches, "固定 0.🧭主控 分析聊不重复算支线")
        self.assertNotIn("closed-1", win_branches, "已关闭聊天排除")

        # 阈值：自动化 80/120000/120/180000；普通支线 45/60000/80/110000
        by_sid = {sid: kw for sid, kw in calls}
        self.assertEqual(by_sid["l2-router"]["warn_messages"], 80)
        self.assertEqual(by_sid["l2-router"]["max_messages"], 120)
        self.assertEqual(by_sid["l2-router"]["max_chars"], 180000)
        self.assertEqual(by_sid["branch-1"]["warn_messages"], 45)
        self.assertEqual(by_sid["branch-1"]["max_messages"], 80)
        self.assertEqual(by_sid["branch-1"]["max_chars"], 110000)

    def test_branch_and_automation_rollover_actions(self):
        levels = {"branch-1": "rollover", "l2-router": "rollover"}
        result, _ = self._collect(bot_names=["Router", "Win"], levels=levels)
        rows = {r["bot"]: r for r in result["bots"]}
        win_branch = rows["Win"]["branches"][0]
        self.assertEqual(win_branch["level"], "rollover")
        self.assertEqual(win_branch["action"], "branch_rollover")
        router_auto = next(b for b in rows["Router"]["branches"] if b["session_id"] == "l2-router")
        self.assertEqual(router_auto["action"], "warn_automation_migrate")
        self.assertEqual(result["summary"]["branch_rollover"], 1)
        self.assertEqual(result["summary"]["automation_rollover"], 1)

    def test_router_home_rollover_cooldown_state_is_persisted(self):
        levels = {
            "checked_at": "2026-12-22T16:00:00Z",
            "bots": [
                {
                    "bot": "Router",
                    "home": {"session_id": "home-router", "level": "rollover"},
                    "analysis": {"session_id": None, "level": "exempt"},
                    "branches": [],
                }
            ],
            "summary": {"total": 1, "home_rollover": 1},
        }
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "auto-rollover-state.json"
            with mock.patch.object(rollover_analysis, "collect_context_levels", return_value=levels), \
                 mock.patch.object(rollover_analysis, "is_session_idle", return_value=True), \
                 mock.patch.object(
                     rollover_analysis, "nudge_bot_rollover", return_value={"ok": True, "bot": "Router", "layer": "home"}
                 ) as nudge:
                result = rollover_analysis.run_auto_rollover(self.cfg, state_path=state_path, now_ts=1797900000.0)
            saved = json.loads(state_path.read_text(encoding="utf-8"))

        nudge.assert_called_once()
        self.assertEqual(nudge.call_args[0], ("Router", "home"))
        self.assertEqual(result["triggered"][0]["bot"], "Router")
        self.assertEqual(result["triggered"][0]["layer"], "home")
        self.assertIn("Router:home:home-router", saved["last_triggered"])
        self.assertEqual(saved["automation_bound_rollover"], [])
        self.assertIn("last_run_at", saved)


class AutoRolloverBranchTests(unittest.TestCase):
    def setUp(self):
        self.cfg = _test_config()

    def _levels(self):
        return {
            "checked_at": "2026-12-22T16:00:00Z",
            "bots": [
                {
                    "bot": "Win",
                    "home": {"session_id": "home-win", "level": "ok"},
                    "analysis": {"session_id": "s-win", "level": "ok"},
                    "branches": [
                        {
                            "session_id": "branch-1",
                            "title": "长支线 A",
                            "role": "branch",
                            "level": "rollover",
                            "messages": 120,
                            "chars": 150000,
                            "action": "branch_rollover",
                        }
                    ],
                },
                {
                    "bot": "Router",
                    "home": {"session_id": "home-router", "level": "ok"},
                    "analysis": {"session_id": None, "level": "exempt"},
                    "branches": [
                        {
                            "session_id": "l2-router",
                            "title": "1.🛡️ 自动巡查",
                            "role": "automation_bound",
                            "level": "rollover",
                            "messages": 150,
                            "chars": 200000,
                            "action": "warn_automation_migrate",
                        }
                    ],
                },
            ],
            "summary": {"total": 2, "branch_rollover": 1, "automation_rollover": 1},
        }

    def test_auto_nudges_branch_and_never_auto_creates_automation_bound_chat(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "auto-rollover-state.json"
            with mock.patch.object(rollover_analysis, "collect_context_levels", return_value=self._levels()), \
                 mock.patch.object(rollover_analysis, "is_session_idle", return_value=True), \
                 mock.patch.object(
                     rollover_analysis, "nudge_bot_rollover", return_value={"ok": True}
                 ) as nudge:
                result = rollover_analysis.run_auto_rollover(self.cfg, state_path=state_path, now_ts=1797900000.0)
            saved = json.loads(state_path.read_text(encoding="utf-8"))

        # branch -> Home 发支线 nudge（带 --session 语义）
        nudge.assert_called_once()
        args, kwargs = nudge.call_args
        self.assertEqual(args, ("Win", "branch"))
        self.assertEqual(kwargs.get("session_id"), "branch-1")
        self.assertEqual(kwargs.get("title"), "长支线 A")
        self.assertEqual(result["triggered"][0]["layer"], "branch")
        self.assertEqual(result["triggered"][0]["session_id"], "branch-1")

        # automation_bound -> 只 warn，绝不自动换卷
        self.assertEqual(len(result["warn_automation_migrate"]), 1)
        self.assertEqual(result["warn_automation_migrate"][0]["session_id"], "l2-router")
        self.assertEqual(result["warn_automation_migrate"][0]["action"], "warn_automation_migrate")
        self.assertEqual(saved["automation_bound_rollover"][0]["session_id"], "l2-router")

    def test_branch_nudge_dry_run_marks_triggered_without_sending(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "auto-rollover-state.json"
            with mock.patch.object(rollover_analysis, "collect_context_levels", return_value=self._levels()), \
                 mock.patch.object(rollover_analysis, "is_session_idle", return_value=True), \
                 mock.patch.object(rollover_analysis, "nudge_bot_rollover") as nudge:
                result = rollover_analysis.run_auto_rollover(
                    self.cfg, dry_run=True, state_path=state_path, now_ts=1797900000.0
                )
        nudge.assert_not_called()
        self.assertTrue(any(t.get("dry_run") and t["layer"] == "branch" for t in result["triggered"]))


class LevelsCacheTests(unittest.TestCase):
    def test_unchanged_chats_reuse_cache_and_changed_are_remeasured(self):
        cfg = _test_config()
        cfg["analysis_chats"] = {}
        chats = [
            {"id": "home-a", "title": "Home", "home": True, "lastActivityAt": 1000},
            {"id": "b-1", "title": "支线X", "lastActivityAt": 2000},
        ]

        def fake_orca(args, timeout=30.0):
            if args[:2] == ["bot", "list"]:
                return {"result": {"bots": [{"name": "Alpha"}]}}
            if args[:2] == ["bot", "chats"]:
                return {"result": {"chats": chats}}
            if args[:2] == ["automations", "list"]:
                return {"result": {"automations": []}}
            return None

        calls = []

        def fake_measure(sid, **kw):
            calls.append(sid)
            return {"checked": True, "messages": 5, "chars": 500, "level": "ok", "rollover_recommended": False}

        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "rollover-levels-cache.json"
            with mock.patch.object(rollover_analysis, "_orca_json", side_effect=fake_orca), \
                 mock.patch.object(rollover_analysis, "measure_session_context", side_effect=fake_measure), \
                 mock.patch.object(rollover_analysis, "measure_recent_dsh_mb", return_value=None):
                first = rollover_analysis.collect_context_levels(cfg, bot_names=["Alpha"], cache_path=cache)
                self.assertEqual(sorted(calls), ["b-1", "home-a"])
                calls.clear()
                second = rollover_analysis.collect_context_levels(cfg, bot_names=["Alpha"], cache_path=cache)
                self.assertEqual(calls, [], "lastActivityAt 未变化的聊天应命中缓存，不再 orca agent read")
                self.assertEqual(second["summary"], first["summary"])
                self.assertTrue(cache.is_file())

                chats[0]["lastActivityAt"] = 3000  # 有新活动 -> 必须重新测量
                third = rollover_analysis.collect_context_levels(cfg, bot_names=["Alpha"], cache_path=cache)
                self.assertEqual(calls, ["home-a"])
                self.assertEqual(third["bots"][0]["home"]["level"], "ok")

    def test_cache_can_be_disabled(self):
        cfg = _test_config()
        cfg["analysis_chats"] = {}
        chats = [{"id": "home-a", "title": "Home", "home": True, "lastActivityAt": 1000}]

        def fake_orca(args, timeout=30.0):
            if args[:2] == ["bot", "list"]:
                return {"result": {"bots": [{"name": "Alpha"}]}}
            if args[:2] == ["bot", "chats"]:
                return {"result": {"chats": chats}}
            if args[:2] == ["automations", "list"]:
                return {"result": {"automations": []}}
            return None

        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "rollover-levels-cache.json"
            with mock.patch.object(rollover_analysis, "_orca_json", side_effect=fake_orca), \
                 mock.patch.object(rollover_analysis, "measure_session_context", return_value={"checked": True, "messages": 1, "chars": 10, "level": "ok"}), \
                 mock.patch.object(rollover_analysis, "measure_recent_dsh_mb", return_value=None):
                rollover_analysis.collect_context_levels(
                    cfg, bot_names=["Alpha"], cache_path=cache, use_cache=False
                )
        self.assertFalse(cache.exists(), "use_cache=False 不写缓存文件")


class RolloverBranchTests(unittest.TestCase):
    def test_rollover_branch_writes_memory_renames_and_continues(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "bots"
            bot_dir = root / "win-bot"
            bot_dir.mkdir(parents=True)
            (bot_dir / "bot.json").write_text(json.dumps({"name": "Win"}), encoding="utf-8")
            continue_calls = []

            def fake_continue(bot, session_id, title, summary_path, *, workspace="active", config_path=None):
                continue_calls.append((bot, session_id, title, summary_path, workspace))
                return {"launched": True, "sessionId": "new-branch-1"}

            with mock.patch.object(
                rollover_analysis,
                "rename_branch_chat_archive",
                return_value={"ok": True, "title": "归档·长支线 A（12-22）"},
            ) as rename, mock.patch.object(
                rollover_analysis,
                "close_archived_chat",
                return_value={"ok": True, "source": "sidecar_pr67731", "result": {"ok": True}},
            ) as close_mock:
                res = rollover_analysis.rollover_branch(
                    "Win",
                    "branch-1",
                    "- 已定方案\n- 未完事项",
                    title="长支线 A",
                    bot_root=root,
                    continue_fn=fake_continue,
                )
            memory_file = Path(res["memory_file"])
            self.assertTrue(memory_file.is_file())
            self.assertIn("branch-handover-", memory_file.name)
            self.assertIn("长支线", memory_file.name)
            content = memory_file.read_text(encoding="utf-8")
            self.assertIn("branch-1", content)
            self.assertIn("已定方案", content)
            rename.assert_called_once_with("branch-1", "长支线 A")
            close_mock.assert_called_once_with("branch-1", None)
            self.assertEqual(
                res["old_chat_close"],
                {"ok": True, "source": "sidecar_pr67731", "result": {"ok": True}},
            )
            self.assertEqual(continue_calls[0][0], "Win")
            self.assertEqual(continue_calls[0][1], "branch-1")
            self.assertEqual(continue_calls[0][2], "长支线 A")
            self.assertTrue(res["branch_rollover"])
            self.assertEqual(res["archive_title"], "归档·长支线 A（12-22）")

    def test_rollover_branch_keep_old_open_skips_chat_close(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "bots"
            bot_dir = root / "win-bot"
            bot_dir.mkdir(parents=True)
            (bot_dir / "bot.json").write_text(json.dumps({"name": "Win"}), encoding="utf-8")

            def fake_continue(bot, session_id, title, summary_path, *, workspace="active", config_path=None):
                return {"launched": True, "sessionId": "new-branch-1"}

            with mock.patch.object(
                rollover_analysis,
                "rename_branch_chat_archive",
                return_value={"ok": True, "title": "归档·长支线 A（12-22）"},
            ), mock.patch.object(rollover_analysis, "close_archived_chat") as close_mock:
                res = rollover_analysis.rollover_branch(
                    "Win",
                    "branch-1",
                    "- 已定方案",
                    title="长支线 A",
                    bot_root=root,
                    continue_fn=fake_continue,
                    keep_old_open=True,
                )
            close_mock.assert_not_called()
            self.assertEqual(res["old_chat_close"], {"ok": False, "skipped": "keep_old_open"})

    def test_manual_branch_rollover_passes_preserve_model(self):
        launch = mock.Mock(returncode=0, stdout='{"launched":true}')
        with mock.patch.object(rollover_analysis.subprocess, "run", return_value=launch) as run:
            rollover_analysis.continue_branch_new_chat("Win", "branch-1", "Branch", "summary.txt")
        self.assertIn("--preserve-model", run.call_args.args[0])

    def test_preserve_model_launches_with_original_model_without_collecting_quota(self):
        argv = ["continue_branch.py", "--task", "Branch", "--mode", "new-branch",
                "--old-session", "branch-1", "--preserve-model"]
        original = {"agent": "codex", "model": "nas/group/gpt-6-1-terra", "effort": "high"}
        with (
            mock.patch.object(sys, "argv", argv),
            mock.patch.object(continue_branch, "load_config", return_value={}),
            mock.patch.object(continue_branch, "inspect_chat", return_value=original),
            mock.patch.object(continue_branch, "run_collector") as collect,
            mock.patch.object(continue_branch.subprocess, "run", return_value=mock.Mock(stdout="{}")) as run,
        ):
            self.assertEqual(continue_branch.main(), 0)
        collect.assert_not_called()
        command = run.call_args.args[0]
        for name, value in original.items():
            self.assertEqual(command[command.index(f"--{name}") + 1], value)

    def _run_main(self, extra=()):
        cfg = _test_config()
        cfg["analysis_chats"] = {}
        events = []

        def fake_continue(bot, session_id, title, summary_path, *, workspace="active", config_path=None):
            events.append("continue")
            return {"launched": True, "sessionId": "new-branch-1"}

        def fake_close(session_id, config=None):
            events.append("close")
            return {"ok": True, "source": "sidecar_pr67731", "result": {"ok": True}}

        with mock.patch.object(rollover_analysis, "load_config", return_value=cfg), \
             mock.patch.object(
                 rollover_analysis, "archive_branch_summary_to_bot_memory", return_value="memory/b.md"
             ), \
             mock.patch.object(
                 rollover_analysis,
                 "rename_branch_chat_archive",
                 return_value={"ok": True, "title": "归档·长支线 A（12-22）"},
             ), \
             mock.patch.object(rollover_analysis, "continue_branch_new_chat", side_effect=fake_continue), \
             mock.patch.object(rollover_analysis, "close_archived_chat", side_effect=fake_close) as close_mock, \
             mock.patch(
                 "sys.argv",
                 [
                     "rollover_analysis.py",
                     "rollover-branch",
                     "--bot",
                     "Win",
                     "--session",
                     "branch-1",
                     "--summary",
                     "支线续接摘要",
                     "--title",
                     "长支线 A",
                     *extra,
                 ],
             ), \
             mock.patch("builtins.print") as m_print:
            rc = rollover_analysis.main()
        return rc, json.loads(m_print.call_args[0][0]), close_mock, events

    def test_main_rollover_branch_closes_old_chat_after_continue(self):
        rc, payload, close_mock, events = self._run_main()
        self.assertEqual(rc, 0)
        self.assertEqual(events, ["continue", "close"])
        close_mock.assert_called_once()
        self.assertEqual(close_mock.call_args[0][0], "branch-1")
        self.assertEqual(payload["old_chat_close"]["ok"], True)

    def test_main_rollover_branch_keep_old_open_flag_skips_close(self):
        rc, payload, close_mock, events = self._run_main(("--keep-old-open",))
        self.assertEqual(rc, 0)
        self.assertEqual(events, ["continue"])
        close_mock.assert_not_called()
        self.assertEqual(payload["old_chat_close"], {"ok": False, "skipped": "keep_old_open"})

    def test_rollover_branch_requires_summary(self):
        with self.assertRaises(SystemExit):
            rollover_analysis.rollover_branch("Win", "branch-1", "")


class NudgeCopyTests(unittest.TestCase):
    def _run_nudge(
        self,
        layer,
        *,
        bot_name="Win",
        env=None,
        config=None,
        fail_codes=None,
        **kwargs,
    ):
        captured = {"calls": []}

        def fake_run(cmd, **run_kwargs):
            captured["calls"].append(list(cmd))
            handle = cmd[cmd.index("--from") + 1] if "--from" in cmd else None
            captured["handle"] = handle
            captured["cmd"] = list(cmd)
            captured["body"] = Path(cmd[cmd.index("--body-file") + 1]).read_text(encoding="utf-8")
            captured["subject"] = cmd[cmd.index("--subject") + 1]
            if fail_codes and handle in fail_codes:
                code = fail_codes[handle]
                return mock.Mock(
                    returncode=1,
                    stdout="",
                    stderr=json.dumps({"ok": False, "error": {"code": code, "message": code}}),
                )
            return mock.Mock(
                returncode=0,
                stdout=json.dumps({"ok": True, "result": {"messageId": "m1"}}),
                stderr="",
            )

        env_patch = {
            "ORCA_AGENT_SESSION_ID": "",
            "ORCA_TERMINAL_HANDLE": "",
            "QUOTA_ROUTER_SENDER_BOT": "",
        }
        if env:
            env_patch.update(env)
        with mock.patch.dict(os.environ, env_patch, clear=False), mock.patch(
            "subprocess.run", side_effect=fake_run
        ):
            res = rollover_analysis.nudge_bot_rollover(bot_name, layer, config=config, **kwargs)
        return captured, res

    def test_home_nudge_requires_memory_md_topline_handover(self):
        captured, _res = self._run_nudge("home")
        self.assertIn("第一层主聊天", captured["subject"])
        self.assertIn("置顶写入 `MEMORY.md`", captured["body"])
        self.assertIn("memory/handover-", captured["body"])
        self.assertIn("orca bot new-chat", captured["body"])

    def test_branch_nudge_points_to_rollover_branch_command(self):
        captured, _res = self._run_nudge("branch", session_id="branch-1", title="长支线 A")
        self.assertIn("支线长聊", captured["subject"])
        self.assertIn("rollover-branch", captured["body"])
        self.assertIn("--session branch-1", captured["body"])
        self.assertIn("长支线 A", captured["body"])

    def test_all_three_layers_require_silent_no_reply_finish(self):
        for layer, extra in (("home", {}), ("analysis", {}), ("branch", {"session_id": "s-1", "title": "t"})):
            captured, _res = self._run_nudge(layer, **extra)
            body = captured["body"]
            self.assertIn("headless 发件人", body, layer)
            self.assertIn("请勿调用 `orca orchestration reply`", body, layer)
            self.assertIn("terminal_not_found", body, layer)
            self.assertIn("NO_REPLY", body, layer)
            self.assertIn("不要在主聊天向老大播报换卷详情", body, layer)
            self.assertNotIn("完成后先调用 `orca orchestration reply`", body, layer)

    def test_headless_nudge_uses_bot_sender(self):
        # 2026-12-23 拍板方案 A：保持 --from bot:<sender_bot>（不绑 run_id / 不试 chat session）
        captured, res = self._run_nudge("home")
        self.assertEqual(captured["handle"], "bot:Router")
        cmd = captured["cmd"]
        self.assertLess(cmd.index("--from"), cmd.index("--to"))
        self.assertEqual(res["from"], "bot:Router")

    def test_session_scoped_nudge_omits_from(self):
        # 有 ORCA_AGENT_SESSION_ID 时 --from 会被 Orca 以 consumer_fenced 拒绝 -> 不能传
        captured, res = self._run_nudge("home", env={"ORCA_AGENT_SESSION_ID": "sess-1"})
        self.assertNotIn("--from", captured["cmd"])
        self.assertIsNone(res["from"])

    def test_terminal_handle_also_omits_from(self):
        captured, _res = self._run_nudge("home", env={"ORCA_TERMINAL_HANDLE": "term-1"})
        self.assertNotIn("--from", captured["cmd"])

    def test_sender_bot_env_override(self):
        captured, res = self._run_nudge("home", env={"QUOTA_ROUTER_SENDER_BOT": "Hub"})
        self.assertEqual(captured["handle"], "bot:Hub")
        self.assertEqual(res["from"], "bot:Hub")

    def test_self_send_to_router_uses_bot_router_sender(self):
        captured, res = self._run_nudge(
            "home", bot_name="Router", config={"auto_rollover": {"sender_bot": "Router"}}
        )
        self.assertEqual(captured["handle"], "bot:Router")
        self.assertEqual(captured["cmd"][captured["cmd"].index("--to") + 1], "bot:Router")

    def test_env_identity_failure_falls_back_to_bot_sender(self):
        captured, res = self._run_nudge(
            "home",
            env={"ORCA_AGENT_SESSION_ID": "sess-1"},
            fail_codes={None: "no_active_sender_terminal"},
        )
        self.assertEqual(len(captured["calls"]), 2)
        self.assertNotIn("--from", captured["calls"][0])
        self.assertEqual(res["from"], "bot:Router")

    def test_non_identity_error_raises_immediately(self):
        with self.assertRaises(RuntimeError):
            self._run_nudge("home", fail_codes={"bot:Router": "runtime_error"})


class DshMbAgentGateTests(unittest.TestCase):
    """Home Chat 自身 agent 不是 dsh 时，同目录 dsh 工作者的 6MB jsonl 绝不能再触发 dsh_mb_trigger。"""

    def _collect(self, agent, *, dsh_mb=6.59, chat_agent=None):
        cfg = _test_config()
        cfg["analysis_chats"] = {}
        chats = [{"id": "home-a", "title": "Home", "home": True, "lastActivityAt": 1000}]
        if chat_agent is not None:
            chats[0]["agent"] = chat_agent

        def fake_orca(args, timeout=30.0):
            if args[:2] == ["bot", "list"]:
                return {"result": {"bots": [{"name": "Alpha"}]}}
            if args[:2] == ["bot", "chats"]:
                return {"result": {"chats": chats}}
            if args[:2] == ["automations", "list"]:
                return {"result": {"automations": []}}
            if args[:2] == ["agent", "list"]:
                payload = {"orcaSessionId": "home-a"}
                if agent:
                    payload["agent"] = agent
                return {"result": {"agents": [payload]}}
            return None

        def fake_measure(sid, **kw):
            return {"checked": True, "messages": 27, "chars": 29000, "level": "ok", "rollover_recommended": False}

        with mock.patch.object(rollover_analysis, "_orca_json", side_effect=fake_orca), \
             mock.patch.object(rollover_analysis, "measure_session_context", side_effect=fake_measure), \
             mock.patch.object(rollover_analysis, "measure_recent_dsh_mb", return_value=dsh_mb) as m_mb:
            res = rollover_analysis.collect_context_levels(cfg, bot_names=["Alpha"], use_cache=False)
        return res["bots"][0], m_mb

    def test_antigravity_home_never_triggers_dsh_mb_even_with_huge_worker_jsonl(self):
        row, m_mb = self._collect("antigravity")
        self.assertEqual(row["home"]["agent"], "antigravity")
        self.assertNotIn("dsh_mb_trigger", row["home"])
        self.assertEqual(row["home"]["level"], "ok", "antigravity Home 27 条/29k 字不应被误判 rollover")
        m_mb.assert_not_called()

    def test_dsh_home_still_triggers_dsh_mb(self):
        row, m_mb = self._collect("dsh")
        self.assertEqual(row["home"]["agent"], "dsh")
        self.assertTrue(row["home"]["dsh_mb_trigger"])
        self.assertEqual(row["home"]["level"], "rollover")
        m_mb.assert_called_once()

    def test_chat_agent_field_beats_agent_list(self):
        row, m_mb = self._collect("dsh", chat_agent="antigravity")
        self.assertEqual(row["home"]["agent"], "antigravity")
        self.assertNotIn("dsh_mb_trigger", row["home"])
        m_mb.assert_not_called()

    def test_unknown_agent_is_conservative_and_still_allowed(self):
        row, m_mb = self._collect("")
        self.assertEqual(row["home"]["agent"], "")
        self.assertTrue(row["home"]["dsh_mb_trigger"], "拿不到 agent 时保守放行（jsonl 侧再排除 worker）")

    def test_measure_recent_dsh_mb_excludes_worker_session_jsonl(self):
        import time

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "bots"
            bot_dir = root / "alpha-bot"
            bot_dir.mkdir(parents=True)
            (bot_dir / "bot.json").write_text(json.dumps({"name": "Alpha"}), encoding="utf-8")
            sessions = Path(tmp) / "sessions"
            slug = "--" + str(bot_dir).replace(":", "").replace("\\", "-") + "--"
            dsh = sessions / slug
            worker = dsh / "worker-1" / "session.v4.jsonl"
            worker.parent.mkdir(parents=True)
            worker.write_text(
                '{"type":"session"}\nYou are working inside Orca, a multi-agent IDE. You are a dispatched worker.\n'
                + ("x" * 400000),
                encoding="utf-8",
            )
            chat = dsh / "chat-1" / "session.v4.jsonl"
            chat.parent.mkdir(parents=True)
            # 普通聊天里出现「[工作者]」字样不算 worker 会话（技能/提示词里很常见）
            chat.write_text('{"type":"session","id":"chat-1"}\n提到 [工作者] 的普通聊天\n', encoding="utf-8")
            now = time.time()
            os.utime(chat, (now - 60, now - 60))
            os.utime(worker, (now, now))  # worker 更新更大

            self.assertTrue(rollover_analysis.looks_like_worker_session(worker))
            self.assertFalse(rollover_analysis.looks_like_worker_session(chat))
            mb = rollover_analysis.measure_recent_dsh_mb("Alpha", bot_root=root, dsh_sessions_root=sessions)
            self.assertLess(mb, 0.01, "worker 的 6MB jsonl 必须被排除，只剩 chat 自己的小文件")
            mb_all = rollover_analysis.measure_recent_dsh_mb(
                "Alpha", bot_root=root, dsh_sessions_root=sessions, exclude_worker_sessions=False
            )
            self.assertGreater(mb_all, 0.1, "不过滤时才看得到 worker 文件")


class RebuildConserveEffortTests(unittest.TestCase):
    """Win 事项 433 方案 3：`rebuild` 换卷定档时 conserve 省流档把默认 high 自动降为 medium（绝不自动 xhigh）。"""

    def _run_rebuild(self, tier, extra=()):
        cfg = _test_config()
        cfg["analysis_chats"] = {
            "Win": {
                "session_id": "old-l2",
                "title": "0.🧭主控：分析与规划，Neon",
                "worktree": "current",
            }
        }
        snap = {
            "routing": {
                "decision": {
                    "status": "ok",
                    "provider": "gemini-neon",
                    "account": "agy/neon-main",
                    "remaining_percent": 20.0,
                },
                "dynamic_budget": {"gemini-neon": {"budget_tier": tier}},
            },
            "entries": [],
        }
        calls = []
        events = []
        orca_bin = quota_router.resolve_orca_bin()

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if cmd[:3] == [orca_bin, "agent", "launch"]:
                return mock.Mock(
                    returncode=0,
                    stdout=json.dumps({"ok": True, "result": {"outcome": {"sessionId": "new-l2"}}}),
                    stderr="",
                )
            return mock.Mock(returncode=0, stdout=json.dumps({"ok": True}), stderr="")

        def fake_update_record(*args, **kwargs):
            events.append("config_written")

        def fake_close(session_id, config=None):
            events.append("close")
            return {"ok": True, "source": "sidecar_pr67731", "result": {"ok": True}}

        with mock.patch.object(rollover_analysis, "load_config", return_value=cfg), \
             mock.patch.object(rollover_analysis, "run_collector", return_value=snap), \
             mock.patch.object(rollover_analysis, "rename_old_analysis_chat", return_value={"ok": True}), \
             mock.patch.object(
                 rollover_analysis, "archive_summary_to_bot_memory", return_value="memory/x.md"
             ), \
             mock.patch.object(
                 rollover_analysis, "update_analysis_chat_record", side_effect=fake_update_record
             ), \
             mock.patch.object(
                 rollover_analysis, "close_archived_chat", side_effect=fake_close
             ) as close_mock, \
             mock.patch("subprocess.run", side_effect=fake_run), \
             mock.patch(
                 "sys.argv",
                 ["rollover_analysis.py", "rebuild", "--bot", "Win", "--summary", "换卷摘要", *extra],
             ), \
             mock.patch("builtins.print") as m_print:
            rc = rollover_analysis.main()
        payload = json.loads(m_print.call_args[0][0])
        return rc, payload, calls, close_mock, events

    def test_rebuild_conserve_downgrades_high_to_medium(self):
        rc, payload, calls, _close_mock, _events = self._run_rebuild("conserve")
        self.assertEqual(rc, 0)
        self.assertTrue(payload["rebuilt"])
        launch = next(c for c in calls if c[:3] == [quota_router.resolve_orca_bin(), "agent", "launch"])
        self.assertEqual(launch[launch.index("--effort") + 1], "medium")
        self.assertEqual(payload["effort"], "medium")
        self.assertTrue(payload["conserve_downgraded_effort"])
        self.assertEqual(payload["effort_source"], "quota_tier_conserve")

    def test_rebuild_non_conserve_keeps_default_and_never_xhigh(self):
        for tier in ("abundant", "normal", "sprint"):
            rc, payload, calls, _close_mock, _events = self._run_rebuild(tier)
            self.assertEqual(rc, 0)
            launch = next(c for c in calls if c[:3] == [quota_router.resolve_orca_bin(), "agent", "launch"])
            self.assertEqual(launch[launch.index("--effort") + 1], "medium" if tier == "normal" else "high")
            self.assertFalse(payload["conserve_downgraded_effort"])
            self.assertNotEqual(payload["effort"], "xhigh")

    def test_rebuild_auto_closes_old_chat_after_config_persisted(self):
        rc, payload, _calls, close_mock, events = self._run_rebuild("normal")
        self.assertEqual(rc, 0)
        self.assertEqual(events, ["config_written", "close"], "先 rename/落盘 config.json，再关闭旧聊标签页")
        close_mock.assert_called_once()
        self.assertEqual(close_mock.call_args[0][0], "old-l2")
        self.assertEqual(
            payload["old_chat_close"],
            {"ok": True, "source": "sidecar_pr67731", "result": {"ok": True}},
        )

    def test_rebuild_keep_old_open_flag_skips_chat_close(self):
        rc, payload, _calls, close_mock, events = self._run_rebuild("normal", extra=("--keep-old-open",))
        self.assertEqual(rc, 0)
        self.assertEqual(events, ["config_written"])
        close_mock.assert_not_called()
        self.assertEqual(payload["old_chat_close"], {"ok": False, "skipped": "keep_old_open"})

    def test_rebuild_close_failure_never_blocks_rollover(self):
        cfg = _test_config()
        cfg["analysis_chats"] = {
            "Win": {"session_id": "old-l2", "title": "0.🧭主控：分析与规划，Neon", "worktree": "current"}
        }
        snap = {
            "routing": {
                "decision": {
                    "status": "ok",
                    "provider": "gemini-neon",
                    "account": "agy/neon-main",
                    "remaining_percent": 20.0,
                },
                "dynamic_budget": {"gemini-neon": {"budget_tier": "normal"}},
            },
            "entries": [],
        }
        orca_bin = quota_router.resolve_orca_bin()

        def fake_run(cmd, **kwargs):
            if cmd[:3] == [orca_bin, "agent", "launch"]:
                return mock.Mock(
                    returncode=0,
                    stdout=json.dumps({"ok": True, "result": {"outcome": {"sessionId": "new-l2"}}}),
                    stderr="",
                )
            return mock.Mock(returncode=0, stdout=json.dumps({"ok": True}), stderr="")

        with mock.patch.object(rollover_analysis, "load_config", return_value=cfg), \
             mock.patch.object(rollover_analysis, "run_collector", return_value=snap), \
             mock.patch.object(rollover_analysis, "rename_old_analysis_chat", return_value={"ok": True}), \
             mock.patch.object(
                 rollover_analysis, "archive_summary_to_bot_memory", return_value="memory/x.md"
             ), \
             mock.patch.object(rollover_analysis, "update_analysis_chat_record"), \
             mock.patch.object(
                 rollover_analysis,
                 "close_archived_chat",
                 return_value={"ok": False, "skipped": None, "error": "sidecar crashed"},
             ), \
             mock.patch("subprocess.run", side_effect=fake_run), \
             mock.patch("sys.argv", ["rollover_analysis.py", "rebuild", "--bot", "Win", "--summary", "换卷摘要"]), \
             mock.patch("builtins.print") as m_print:
            rc = rollover_analysis.main()
        payload = json.loads(m_print.call_args[0][0])
        self.assertEqual(rc, 0)
        self.assertTrue(payload["rebuilt"])
        self.assertEqual(payload["new_session"], "new-l2")
        self.assertFalse(payload["old_chat_close"]["ok"])
        self.assertIn("sidecar crashed", payload["old_chat_close"]["error"])


class CloseArchivedChatTests(unittest.TestCase):
    """旧聊改名归档后自动 `chat close`：旁路 CLI / 官方优先 / CLI 不可用平滑降级 / 报错不阻断换卷。"""

    SIDECAR_INFO = {
        "available": True,
        "source": "sidecar_pr67731",
        "command": ["node", "orca-pr67731.cjs"],
        "sidecar_path": "orca-pr67731.cjs",
    }

    def _run(self, completed, *, official=False, cli_info=None):
        ran = []

        def fake_run(cmd, **kwargs):
            ran.append(list(cmd))
            if isinstance(completed, Exception):
                raise completed
            return completed

        with mock.patch.object(
            rollover_analysis, "_official_chat_close_supported", return_value=official
        ), mock.patch.object(
            rollover_analysis,
            "resolve_chat_model_cli",
            return_value=cli_info or self.SIDECAR_INFO,
        ) as cli, mock.patch("subprocess.run", side_effect=fake_run):
            res = rollover_analysis.close_archived_chat("old-l2", {})
        return res, ran, cli

    def test_sidecar_cli_closes_archived_chat(self):
        res, ran, cli = self._run(mock.Mock(returncode=0, stdout=json.dumps({"ok": True}), stderr=""))
        self.assertEqual(res, {"ok": True, "source": "sidecar_pr67731", "result": {"ok": True}})
        self.assertEqual(
            ran[0],
            ["node", "orca-pr67731.cjs", "chat", "close", "--session", "old-l2", "--json"],
        )
        cli.assert_called_once()

    def test_official_chat_close_used_first_when_supported(self):
        res, ran, cli = self._run(
            mock.Mock(returncode=0, stdout=json.dumps({"ok": True}), stderr=""), official=True
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["source"], "official")
        self.assertEqual(
            ran[0],
            [quota_router.resolve_orca_bin(), "chat", "close", "--session", "old-l2", "--json"],
        )
        cli.assert_not_called()

    def test_cli_unavailable_degrades_smoothly(self):
        res, ran, _cli = self._run(
            mock.Mock(returncode=0, stdout="{}", stderr=""),
            cli_info={
                "available": False,
                "source": "unavailable",
                "command": [],
                "reason": "official_cli_lacks_chat_model_and_sidecar_missing",
            },
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["skipped"], "cli_unavailable")
        self.assertIn("sidecar_missing", res["error"])
        self.assertEqual(ran, [])

    def test_nonzero_exit_returns_error_instead_of_raising(self):
        res, _ran, _cli = self._run(mock.Mock(returncode=2, stdout="", stderr="rpc boom"))
        self.assertFalse(res["ok"])
        self.assertIsNone(res["skipped"])
        self.assertIn("rpc boom", res["error"])

    def test_subprocess_exception_is_swallowed(self):
        res, _ran, _cli = self._run(RuntimeError("node missing"))
        self.assertFalse(res["ok"])
        self.assertIn("node missing", res["error"])

    def test_cli_reported_failure_is_not_ok(self):
        res, _ran, _cli = self._run(
            mock.Mock(
                returncode=0,
                stdout=json.dumps({"ok": False, "error": "session_not_found"}),
                stderr="",
            )
        )
        self.assertFalse(res["ok"])
        self.assertIn("session_not_found", res["error"])

    def test_missing_session_id_is_skipped(self):
        res = rollover_analysis.close_archived_chat("")
        self.assertFalse(res["ok"])
        self.assertEqual(res["skipped"], "no_session")

    def test_official_probe_detects_chat_close_support(self):
        supported = mock.Mock(returncode=0, stdout="Usage: orca chat close --session <id>", stderr="")
        with mock.patch("subprocess.run", return_value=supported):
            self.assertTrue(rollover_analysis._official_chat_close_supported())
        unsupported = mock.Mock(returncode=1, stdout="Unknown command: chat close", stderr="")
        with mock.patch("subprocess.run", return_value=unsupported):
            self.assertFalse(rollover_analysis._official_chat_close_supported())


class DualBaseVendorRolloverTests(unittest.TestCase):
    """双底座 💎agy主控 / 🧭gpt主控 必须被识别为 analysis 层且 rebuild 回写 analysis_chats_by_vendor。"""

    def test_select_extra_chats_excludes_dual_base_analysis_chats(self):
        chats = [
            {"id": "home-1", "title": "Home", "home": True},
            {"id": "agy-l2", "title": "💎agy主控"},
            {"id": "codex-l2", "title": "🧭gpt主控"},
            {"id": "agy-l2-legacy-suffix", "title": "💎agy主控，Neon"},
            {"id": "codex-l2-legacy-suffix", "title": "🧭gpt主控，Sol"},
            {"id": "reg-vendor-custom", "title": "自定义名"},
            {"id": "branch-1", "title": "普通支线"},
        ]
        extras = rollover_analysis.select_extra_chats(
            chats,
            analysis_sids={"reg-vendor-custom"},
            bound_sessions=set(),
            exempt_sessions=set(),
        )
        self.assertEqual([e["session_id"] for e in extras], ["branch-1"])

    def test_rebuild_vendor_codex_preserves_prefix_and_updates_vendor_registry(self):
        cfg = _test_config()
        cfg["analysis_chats"] = {"Demo": {"session_id": "legacy-l2", "title": "0.🧭主控：分析与规划，Neon"}}
        cfg["analysis_chats_by_vendor"] = {
            "Demo": {
                "codex": {
                    "bot_id": "b-1",
                    "session_id": "old-codex",
                    "title": "🧭gpt主控，Sol",
                    "worktree": "folder:wt-1",
                }
            }
        }
        snap = {
            "routing": {
                "decision": {"status": "ok", "provider": "gemini-neon", "account": "acct/demo"},
                "dynamic_budget": {"gpt-sol": {"budget_tier": "normal"}},
            },
            "entries": [],
        }
        orca_bin = quota_router.resolve_orca_bin()

        def fake_run(cmd, **kwargs):
            if cmd[:3] == [orca_bin, "agent", "launch"]:
                return mock.Mock(
                    returncode=0,
                    stdout=json.dumps({"ok": True, "result": {"outcome": {"sessionId": "new-codex"}}}),
                    stderr="",
                )
            return mock.Mock(returncode=0, stdout=json.dumps({"ok": True}), stderr="")

        with mock.patch.object(rollover_analysis, "load_config", return_value=cfg), \
             mock.patch.object(rollover_analysis, "run_collector", return_value=snap), \
             mock.patch.object(rollover_analysis, "rename_old_analysis_chat", return_value={"ok": True}), \
             mock.patch.object(rollover_analysis, "archive_summary_to_bot_memory", return_value="memory/x.md"), \
             mock.patch.object(rollover_analysis, "update_vendor_analysis_chat_record") as m_vendor, \
             mock.patch.object(rollover_analysis, "update_analysis_chat_record") as m_legacy, \
             mock.patch.object(rollover_analysis, "close_archived_chat", return_value={"ok": True}), \
             mock.patch("subprocess.run", side_effect=fake_run), \
             mock.patch("sys.argv", ["rollover_analysis.py", "rebuild", "--bot", "Demo", "--vendor", "codex", "--summary", "codex换卷"]), \
             mock.patch("builtins.print") as m_print:
            rc = rollover_analysis.main()

        self.assertEqual(rc, 0)
        payload = json.loads(m_print.call_args[0][0])
        self.assertEqual(payload["title"], "🧭gpt主控")
        self.assertEqual(payload["agent"], "codex")
        m_legacy.assert_not_called()
        m_vendor.assert_called_once()
        self.assertEqual(m_vendor.call_args[0][0], "Demo")
        self.assertEqual(m_vendor.call_args[0][1], "codex")
        self.assertEqual(m_vendor.call_args[0][2]["session_id"], "new-codex")
        self.assertEqual(m_vendor.call_args[0][2]["title"], "🧭gpt主控")

    def test_auto_rollover_handles_vendor_analysis_chats_independently(self):
        import tempfile
        from pathlib import Path

        cfg = {"auto_rollover": {"enabled": True, "cooldown_hours": 6.0, "require_idle": True}}
        fake_levels = {
            "summary": {"bots": 1},
            "bots": [
                {
                    "bot": "Demo",
                    "home": {"session_id": "home-1", "level": "ok"},
                    "analysis": {"session_id": "sid-codex", "level": "ok"},
                    "analysis_by_vendor": {
                        "agy": {"session_id": "sid-agy", "title": "💎agy主控", "vendor": "agy", "level": "rollover"},
                        "codex": {"session_id": "sid-codex", "title": "🧭gpt主控", "vendor": "codex", "level": "ok"},
                    },
                    "branches": [],
                }
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "auto-rollover-state.json"
            with (
                mock.patch.object(rollover_analysis, "collect_context_levels", return_value=fake_levels),
                mock.patch.object(rollover_analysis, "is_session_idle", return_value=True),
                mock.patch.object(rollover_analysis, "nudge_bot_rollover", return_value={"ok": True}) as m_nudge,
            ):
                out = rollover_analysis.run_auto_rollover(cfg, dry_run=False, state_path=state_path)
            self.assertEqual(len(out["triggered"]), 1)
            self.assertEqual(out["triggered"][0]["vendor"], "agy")
            self.assertEqual(out["triggered"][0]["session_id"], "sid-agy")
            m_nudge.assert_called_once()
            self.assertEqual(m_nudge.call_args.kwargs.get("vendor"), "agy")


if __name__ == "__main__":
    unittest.main()
