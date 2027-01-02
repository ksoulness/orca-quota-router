import copy
import io
import contextlib
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import auto_patrol_rescue
import quota_router
import reset_signals as rs


class AutoPatrolRescueTests(unittest.TestCase):
    def setUp(self):
        self.cfg = quota_router.load_config()

    def test_all_clean_returns_no_action(self):
        quota = {
            "routing": {"decision": {"status": "ok", "provider": "gemini-neon"}},
            "entries": [
                {"provider": "gemini-neon", "window": "weekly", "remaining_percent": 90.0},
                {"provider": "gpt-sol", "window": "weekly", "plan": "pro", "remaining_percent": 8.0},
            ],
        }
        res = auto_patrol_rescue.classify_patrol(
            quota=quota,
            supervise={"issues": []},
            model_chats={"chats": [{"bot": "Win", "session_id": "s1", "title": "0.🧭主控", "family": "gemini", "agent": "antigravity", "model": "gemini-4-neon", "model_short": "gemini-4-neon (high)", "busy": False}]},
            failed_queues={"chats": []},
            state={"rescued": {}},
            config=self.cfg,
        )
        self.assertFalse(res["has_action"])

    def test_stranded_gemini_switches_to_sol_when_neon_low_and_sol_ok(self):
        quota = {
            "routing": {"decision": {"status": "ok", "provider": "gpt-sol"}},
            "entries": [
                {"provider": "gemini-neon", "window": "weekly", "remaining_percent": 8.0},
                {"provider": "gpt-sol", "window": "weekly", "plan": "pro", "remaining_percent": 45.0},
            ],
        }
        res = auto_patrol_rescue.classify_patrol(
            quota=quota,
            supervise={"issues": []},
            model_chats={"chats": [{"bot": "Poly-GCN", "session_id": "s-l2", "title": "0.🧭主控", "family": "gemini", "agent": "antigravity", "model": "gemini-4-neon", "model_short": "gemini-4-neon (high)", "busy": False}]},
            failed_queues={"chats": []},
            state={"rescued": {}},
            config={**self.cfg, "analysis_chats": {"Poly-GCN": {"session_id": "s-l2"}}},
        )
        self.assertTrue(res["has_action"])
        self.assertEqual(len(res["auto_switchable"]), 1)
        self.assertEqual(res["auto_switchable"][0]["to_preset"], "sol")

    def test_unknown_enoent_and_double_exhausted_escalate_to_owner_items(self):
        quota = {
            "routing": {"decision": {"status": "owner_decision_required"}},
            "entries": [
                {"provider": "gemini-neon", "window": "weekly", "remaining_percent": 5.0},
                {"provider": "gpt-sol", "window": "weekly", "plan": "pro", "remaining_percent": 4.0},
            ],
        }
        res = auto_patrol_rescue.classify_patrol(
            quota=quota,
            supervise={"issues": [{"kind": "model_or_quota_failure", "bot": "Pre-GCJ", "chat_id": "s-bad", "title": "Home", "snippet": "ENOENT: no such file"}]},
            model_chats={"chats": [
                {"bot": "Pre-GCJ", "session_id": "s-bad", "title": "Home", "family": "other", "agent": "dsh", "model": "deepseek-v4-1-flash", "model_short": "deepseek", "busy": False},
                {"bot": "Win", "session_id": "s-win", "title": "0.🧭主控", "family": "gemini", "agent": "antigravity", "model": "gemini-4-neon", "model_short": "gemini-4-neon (high)", "busy": False},
            ]},
            failed_queues={"chats": [{"bot": "Poly-GCT", "session_id": "s-q", "title": "3.📦", "failed_count": 1, "cards": [{"reason": "unexpected internal 500", "kind": "unknown"}]}]},
            state={"rescued": {}},
            config={**self.cfg, "analysis_chats": {"Win": {"session_id": "s-win"}}},
        )
        cats = {x["category"] for x in res["needs_owner_items"]}
        self.assertIn("session_corrupted", cats)
        self.assertIn("both_quotas_below_threshold", cats)
        self.assertIn("manual_chat_failed_queue", cats)

    def test_5h_window_exhaustion_triggers_proactive_switch_to_sol(self):
        quota = {
            "routing": {"decision": {"status": "ok", "provider": "gpt-sol"}},
            "entries": [
                {"provider": "gemini-neon", "window": "weekly", "remaining_percent": 82.0, "status": "ok"},
                {"provider": "gemini-neon", "window": "5h", "remaining_percent": 0.0, "status": "ok"},
                {"provider": "gpt-sol", "window": "weekly", "plan": "pro", "remaining_percent": 50.0, "status": "ok"},
            ],
        }
        res = auto_patrol_rescue.classify_patrol(
            quota=quota,
            supervise={"issues": []},
            model_chats={"chats": [{"bot": "Alpha", "session_id": "s-a", "title": "0.🧭主控", "family": "gemini", "agent": "antigravity", "model": "gemini-4-neon", "model_short": "gemini-4-neon (high)", "busy": False}]},
            failed_queues={"chats": []},
            state={"rescued": {}},
            config={**self.cfg, "analysis_chats": {"Alpha": {"session_id": "s-a"}}},
        )
        self.assertTrue(res["has_action"])
        self.assertEqual(len(res["auto_switchable"]), 1)
        self.assertEqual(res["auto_switchable"][0]["to_preset"], "sol")
        self.assertIn("5h", res["auto_switchable"][0]["reason"])


class ManualChatPatrolTests(unittest.TestCase):
    def _classify(self, *, sprint=False, failure=None, automations=(), previous_sprint=False):
        decision = {"status": "ok", "provider": "gpt-sol"}
        if sprint:
            decision.update(sprint_active=True, sprint_provider="gpt-sol")
        chats = [
            {"bot": "Test", "session_id": sid, "title": title, "is_home": is_home,
             "agent": "antigravity", "model": "gemini-4-neon", "family": "gemini", "busy": False}
            for sid, title, is_home in [
                ("home", "Renamed Home", True), ("analysis", "Fixed analysis", False),
                ("fixed", "Fixed automation", False), ("manual", "Home", False),
                ("temporary", "0.🧭主控", False),
            ]
        ]
        issues = [{"kind": "model_or_quota_failure", "chat_id": "manual", "snippet": failure}] if failure else []
        return auto_patrol_rescue.classify_patrol(
            quota={"routing": {"decision": decision}, "entries": [
                {"provider": "gemini-neon", "window": "weekly", "remaining_percent": 1.0},
                {"provider": "gpt-sol", "window": "weekly", "plan": "pro", "remaining_percent": 70.0},
            ]},
            supervise={"issues": issues}, model_chats={"chats": chats}, failed_queues={},
            state={"sprint_switched": {"manual": {"bot": "Test"}}} if previous_sprint else {},
            config={"analysis_chats": {"Test": {"session_id": "analysis"}}}, automations=list(automations),
        )

    def test_hard_failure_only_alerts_for_manual_chat_and_preserves_fixed_automation(self):
        res = self._classify(failure="429 quota exhausted", automations=[
            {"enabled": True, "bot": {"runsIn": "fixed", "chat": {"sessionId": "fixed"}}},
            {"enabled": True, "bot": {"runsIn": "new", "chat": {"sessionId": "temporary"}}},
        ])
        self.assertEqual({x["session_id"] for x in res["auto_switchable"]}, {"analysis", "fixed"})
        self.assertEqual([x["category"] for x in res["needs_owner_items"]], ["manual_chat_model_failure"])
        self.assertEqual(res["auto_retryable"], [])

    def test_manual_or_temporary_chat_never_enters_sprint_or_restore(self):
        for options in ({"sprint": True}, {"previous_sprint": True}):
            with self.subTest(options=options):
                res = self._classify(**options)
                self.assertEqual({x["session_id"] for x in res["auto_switchable"]}, {"analysis"})
                self.assertEqual(res["needs_owner_items"], [])


class TrailingErrorPatrolTests(unittest.TestCase):
    """尾部 `kind == "error"` 实读项（supervise_bots error_source=trailing_error_entry）在 30m 巡查里的归类。"""

    # Alpha Home 16:00 撞 wb2api 429 的 `orca agent read` 原文（截断后足够触发所有特征）。
    ALPHA_429 = (
        '429: {"code":null,"message":"Remote magpie: wb2api: {\\"code\\":6004,\\"msg\\":\\"您的使用量已超出频率限制，'
        '将在 2026-12-23 20:00:49 UTC+8 重置，您也可以切换其他模型继续使用。\\",\\"requestId\\":\\"01a2a1ebf2b470b3\\",'
        '\\"resetAt\\":1798027249}} (out of its allowance: not asked again before 08:03 UTC+0) '
        '(HTTP 429, rate_limit_error)","param":null,"type":"rate_limit_error"}'
    )

    def setUp(self):
        self.cfg = copy.deepcopy(quota_router.load_config())

    def test_dsh_wb2api_trailing_429_escalates_to_needs_owner(self):
        res = auto_patrol_rescue.classify_patrol(
            quota={
                "routing": {"decision": {"status": "ok", "provider": "gemini-neon"}, "dynamic_budget": {}},
                "entries": _healthy_entries(),
                "quota_surges": [],
            },
            supervise={
                "issues": [
                    {
                        "kind": "model_or_quota_failure",
                        "bot": "Alpha",
                        "chat_id": "s-alpha-home",
                        "title": "Home",
                        "snippet": self.ALPHA_429[:260],
                        "error_source": "trailing_error_entry",
                        "tail_state": "done",
                    }
                ]
            },
            model_chats={
                "chats": [
                    {
                        "bot": "Alpha",
                        "session_id": "s-alpha-home",
                        "title": "Home",
                        "family": "dsh",
                        "agent": "dsh",
                        "model": "deepseek-v4-1-flash",
                        "model_short": "deepseek",
                        "busy": False,
                    }
                ]
            },
            failed_queues={"chats": []},
            state={"rescued": {}},
            config=self.cfg,
        )
        self.assertTrue(res["has_action"], "dsh / wb2api 429 绝不能再静默漏报")
        self.assertEqual(res["auto_switchable"], [], "未约定模型不做自动互切")
        items = [x for x in res["needs_owner_items"] if x["category"] == "trailing_error_needs_owner"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["session_id"], "s-alpha-home")
        self.assertEqual(items[0]["error_source"], "trailing_error_entry")
        self.assertIn("6004", items[0]["reason"] + items[0].get("snippet", ""))

    def test_gemini_trailing_error_still_switches_in_place_when_other_channel_ok(self):
        res = auto_patrol_rescue.classify_patrol(
            quota={
                "routing": {"decision": {"status": "ok", "provider": "gpt-sol"}, "dynamic_budget": {}},
                "entries": [
                    {"provider": "gemini-neon", "window": "weekly", "remaining_percent": 5.0, "status": "ok"},
                    {"provider": "gpt-sol", "window": "weekly", "plan": "pro", "remaining_percent": 55.0, "status": "ok"},
                ],
                "quota_surges": [],
            },
            supervise={
                "issues": [
                    {
                        "kind": "model_or_quota_failure",
                        "bot": "Poly-GCN",
                        "chat_id": "s-l2",
                        "title": "0.🧭主控",
                        "snippet": "429: quota exhausted",
                        "error_source": "trailing_error_entry",
                    }
                ]
            },
            model_chats={
                "chats": [
                    {
                        "bot": "Poly-GCN",
                        "session_id": "s-l2",
                        "title": "0.🧭主控",
                        "family": "gemini",
                        "agent": "antigravity",
                        "model": "gemini-4-neon",
                        "model_short": "gemini-4-neon (high)",
                        "busy": False,
                    }
                ]
            },
            failed_queues={"chats": []},
            state={"rescued": {}},
            config={**self.cfg, "analysis_chats": {"Poly-GCN": {"session_id": "s-l2"}}},
        )
        self.assertTrue(res["has_action"])
        self.assertEqual(len(res["auto_switchable"]), 1)
        self.assertEqual(res["auto_switchable"][0]["to_preset"], "sol")
        self.assertEqual(res["auto_switchable"][0]["error_source"], "trailing_error_entry")
        self.assertEqual(res["needs_owner_items"], [])

    def test_precheck_wakes_with_exit_0_for_dsh_wb2api_trailing_error(self):
        supervise = {
            "issues": [
                {
                    "kind": "model_or_quota_failure",
                    "bot": "Alpha",
                    "chat_id": "s-alpha-home",
                    "title": "Home",
                    "snippet": self.ALPHA_429[:260],
                    "error_source": "trailing_error_entry",
                }
            ]
        }
        models = {
            "chats": [
                {
                    "bot": "Alpha",
                    "session_id": "s-alpha-home",
                    "title": "Home",
                    "family": "dsh",
                    "agent": "dsh",
                    "model": "deepseek-v4-1-flash",
                    "model_short": "deepseek",
                    "busy": False,
                }
            ]
        }
        sync_result = {
            "checked_at": "2026-12-23T08:00:00Z",
            "inbox_checked": True,
            "inbox_matched": 0,
            "newly_ingested": [],
            "ignored_admin_posts": 0,
            "messages_seen": 0,
            "thread": "codex-gemini-reset-forward",
            "errors": [],
        }
        healthy = {
            "stalled": False,
            "stalled_hours": None,
            "reason": None,
            "last_run_at": None,
            "automation_bound_overflow": [],
            "needs_owner_items": [],
        }
        with tempfile.TemporaryDirectory() as tmp:
            tmpdir = Path(tmp)
            with mock.patch.object(
                auto_patrol_rescue.reset_signal_engine, "sync_from_orca_inbox", return_value=sync_result
            ), mock.patch.object(
                auto_patrol_rescue.collect_quota,
                "collect",
                return_value={
                    "routing": {"decision": {"status": "ok", "provider": "gemini-neon"}, "dynamic_budget": {}},
                    "entries": _healthy_entries(),
                    "quota_surges": [],
                },
            ), mock.patch.object(
                auto_patrol_rescue.supervise_bots, "scan", return_value=supervise
            ), mock.patch.object(
                auto_patrol_rescue.scan_model_chats, "scan_all_bot_chats", return_value=models
            ), mock.patch.object(
                auto_patrol_rescue.manage_queues, "scan_failed_queues", return_value={"chats": []}
            ), mock.patch.object(
                auto_patrol_rescue, "_scan_runs_in_new_automations", return_value=[]
            ), mock.patch.object(
                auto_patrol_rescue, "check_rollover_health", return_value=healthy
            ), mock.patch.object(
                auto_patrol_rescue, "load_state", return_value={"rescued": {}}
            ), mock.patch.object(
                auto_patrol_rescue, "OUT_DIR", tmpdir
            ), mock.patch.object(
                auto_patrol_rescue, "FINDINGS_PATH", tmpdir / "patrol-findings-live.json"
            ), mock.patch.object(
                auto_patrol_rescue, "RESET_SIGNALS_PATH", tmpdir / "reset-signals.json"
            ), mock.patch.object(
                auto_patrol_rescue, "scan_stalled_workers", return_value=_clean_worker_monitor()
            ), mock.patch.object(
                auto_patrol_rescue, "scan_new_bot_provisions", return_value=[]
            ):
                findings = auto_patrol_rescue.run_patrol_scan()
            out = io.StringIO()
            with mock.patch.object(
                auto_patrol_rescue, "run_patrol_scan", return_value=findings
            ), mock.patch.object(
                auto_patrol_rescue, "PRECHECK_ERROR_PATH", tmpdir / "patrol-precheck-error.json"
            ), mock.patch.object(
                auto_patrol_rescue, "OUT_DIR", tmpdir
            ), mock.patch("sys.argv", ["auto_patrol_rescue.py", "precheck"]), contextlib.redirect_stdout(out):
                rc = auto_patrol_rescue.main()
        self.assertTrue(findings["has_action"])
        self.assertTrue(findings["should_wake"])
        self.assertEqual(findings["summary"]["needs_owner_items"], 1)
        self.assertEqual(findings["needs_owner_items"][0]["category"], "trailing_error_needs_owner")
        self.assertEqual(rc, 0, "尾部错误必须唤醒 30m 巡查（exit 0），绝不能再 ALL_CLEAN exit 1")
        self.assertNotIn("ALL_CLEAN", out.getvalue())


def _healthy_entries():
    return [
        {"provider": "gemini-neon", "window": "weekly", "remaining_percent": 80.0, "status": "ok", "account_role": "main"},
        {"provider": "gemini-neon", "window": "5h", "remaining_percent": 60.0, "status": "ok", "account_role": "main"},
        {"provider": "gpt-sol", "window": "weekly", "plan": "pro", "remaining_percent": 60.0, "status": "active"},
    ]


def _clean_worker_monitor():
    """0-Token 工作者看门狗的「全绿」默认返回（测试里钉死，避免依赖本机真实 orca 状态）。"""
    return {
        "enabled": True,
        "checked_at": "2026-12-24T00:00:00Z",
        "stalled_minutes": 25.0,
        "checked": 0,
        "waiting_human_count": 0,
        "stalled_count": 0,
        "needs_owner_items": [],
        "errors": [],
    }


class ResetSignalPatrolTests(unittest.TestCase):
    def setUp(self):
        self.cfg = copy.deepcopy(quota_router.load_config())
        self.cfg["analysis_chats"] = {
            "Win": {"session_id": "s-win", "title": "0.🧭主控：分析与规划，Neon"}
        }
        self.chats = {
            "chats": [
                {
                    "bot": "Win",
                    "session_id": "s-win",
                    "title": "0.🧭主控",
                    "family": "gemini",
                    "agent": "antigravity",
                    "model": "gemini-4-neon",
                    "model_short": "gemini-4-neon",
                    "busy": False,
                }
            ]
        }

    def quota(self, decision, dynamic_budget=None, surges=None):
        return {
            "routing": {"decision": decision, "dynamic_budget": dynamic_budget or {}},
            "entries": _healthy_entries(),
            "quota_surges": surges or [],
        }

    def test_reset_card_and_possible_signals_stay_silent_zero_token(self):
        store = rs.empty_store()
        rs.record_signal(
            store,
            {
                "event_id": "reset-watch-163",
                "provider": "gpt-sol",
                "kind": "reset_card",
                "certainty": "confirmed_scheduled",
                "time_precision": "exact",
                "reset_at": "2099-01-01T00:00:00Z",
            },
            now="2026-12-22T16:00:00Z",
        )
        rs.record_signal(
            store,
            {
                "event_id": "reset-watch-164",
                "provider": "gpt-sol",
                "kind": "direct_reset",
                "certainty": "possible",
                "time_precision": "none",
            },
            now="2026-12-22T16:00:00Z",
        )
        res = auto_patrol_rescue.classify_patrol(
            quota=self.quota({"status": "ok", "provider": "gemini-neon"}, {"sprint_active": False}),
            supervise={"issues": []},
            model_chats=self.chats,
            failed_queues={"chats": []},
            state={"rescued": {}},
            config=self.cfg,
            reset_signals=store,
        )
        self.assertFalse(res["has_action"], "重置卡/可能重置绝不能触发 precheck exit 0")
        self.assertEqual([x for x in res["needs_owner_items"] if x["category"] == "reset_notify_owner"], [])
        self.assertEqual(res["auto_switchable"], [])

    def test_notify_owner_signal_enters_needs_owner_with_options(self):
        store = rs.empty_store()
        rs.record_signal(
            store,
            {
                "event_id": "reset-watch-165",
                "provider": "gpt-sol",
                "kind": "direct_reset",
                "certainty": "confirmed_scheduled",
                "time_precision": "estimated",
                "reset_at": "2026-12-24T02:00:00Z",
                "summary": "已确认直接重置，约 12-24 10:00",
            },
            now="2026-12-22T16:00:00Z",
        )
        res = auto_patrol_rescue.classify_patrol(
            quota=self.quota({"status": "ok", "provider": "gemini-neon"}, {"sprint_active": False}),
            supervise={"issues": []},
            model_chats=self.chats,
            failed_queues={"chats": []},
            state={"rescued": {}},
            config=self.cfg,
            reset_signals=store,
        )
        self.assertTrue(res["has_action"])
        items = [x for x in res["needs_owner_items"] if x["category"] == "reset_notify_owner"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["event_id"], "reset-watch-165")
        self.assertIn("立刻切 Sol 冲刺", items[0]["options"])
        self.assertIn("按原计划等待", items[0]["options"])
        self.assertEqual(res["auto_switchable"], [], "未给精确时间时绝不自动冲刺/切模型")

    def test_sprint_switches_idle_analysis_chat_to_sprint_provider(self):
        quota = self.quota(
            {
                "status": "ok",
                "provider": "gpt-sol",
                "reason": "sol_direct_reset_sprint",
                "sprint_active": True,
                "sprint_provider": "gpt-sol",
            },
            {
                "sprint_active": True,
                "sprint_provider": "gpt-sol",
                "sprint_reset_at": "2026-12-22T20:00:00Z",
                "sprint_event_id": "reset-watch-161",
            },
        )
        res = auto_patrol_rescue.classify_patrol(
            quota=quota,
            supervise={"issues": []},
            model_chats=self.chats,
            failed_queues={"chats": []},
            state={"rescued": {}},
            config=self.cfg,
            reset_signals=rs.empty_store(),
        )
        self.assertTrue(res["has_action"])
        self.assertTrue(res["sprint_active"])
        sprint_items = [x for x in res["auto_switchable"] if x.get("sprint")]
        self.assertEqual(len(sprint_items), 1)
        self.assertEqual(sprint_items[0]["to_preset"], "sol")
        self.assertEqual(sprint_items[0]["session_id"], "s-win")
        self.assertEqual(sprint_items[0]["from_family"], "gemini")
        self.assertEqual(sprint_items[0]["sprint_event_id"], "reset-watch-161")

    def test_busy_analysis_chat_is_not_sprint_switched(self):
        chats = {"chats": [dict(self.chats["chats"][0], busy=True)]}
        quota = self.quota(
            {"status": "ok", "provider": "gpt-sol", "sprint_active": True, "sprint_provider": "gpt-sol"},
            {"sprint_active": True, "sprint_provider": "gpt-sol", "sprint_event_id": "reset-watch-161"},
        )
        res = auto_patrol_rescue.classify_patrol(
            quota=quota,
            supervise={"issues": []},
            model_chats=chats,
            failed_queues={"chats": []},
            state={"rescued": {}},
            config=self.cfg,
            reset_signals=rs.empty_store(),
        )
        self.assertEqual([x for x in res["auto_switchable"] if x.get("sprint")], [])

    def test_sprint_ended_restores_chat_when_main_channel_is_the_other_provider(self):
        quota = self.quota(
            {"status": "ok", "provider": "gemini-neon", "reason": "neon_main_available", "sprint_active": False},
            {"sprint_active": False},
        )
        sprint_chats = {
            "chats": [
                {
                    "bot": "Win",
                    "session_id": "s-win",
                    "title": "0.🧭主控",
                    "family": "gpt",
                    "agent": "codex",
                    "model": "gpt-5-sol",
                    "model_short": "gpt-sol",
                    "busy": False,
                }
            ]
        }
        res = auto_patrol_rescue.classify_patrol(
            quota=quota,
            supervise={"issues": []},
            model_chats=sprint_chats,
            failed_queues={"chats": []},
            state={"rescued": {}, "sprint_switched": {"s-win": {"bot": "Win", "to_preset": "sol"}}},
            config=self.cfg,
            reset_signals=rs.empty_store(),
        )
        restore_items = [x for x in res["auto_switchable"] if x.get("restore_sprint")]
        self.assertEqual(len(restore_items), 1)
        self.assertEqual(restore_items[0]["to_preset"], "neon")
        self.assertEqual(restore_items[0]["session_id"], "s-win")

    def test_chat_already_on_normal_main_channel_just_clears_sprint_switched(self):
        quota = self.quota(
            {"status": "ok", "provider": "gemini-neon", "reason": "neon_main_available", "sprint_active": False},
            {"sprint_active": False},
        )
        state = {"rescued": {}, "sprint_switched": {"s-win": {"bot": "Win", "to_preset": "sol"}}}
        res = auto_patrol_rescue.classify_patrol(
            quota=quota,
            supervise={"issues": []},
            model_chats=self.chats,  # 仍在 gemini 家族 == 常规主力
            failed_queues={"chats": []},
            state=state,
            config=self.cfg,
            reset_signals=rs.empty_store(),
        )
        self.assertEqual([x for x in res["auto_switchable"] if x.get("restore_sprint")], [])
        self.assertNotIn("s-win", state["sprint_switched"])

    def test_quota_surge_clears_rescue_cooldown_for_that_provider(self):
        chats = {
            "chats": [
                {
                    "bot": "Alpha",
                    "session_id": "s-gpt",
                    "title": "Home",
                    "family": "gpt",
                    "agent": "codex",
                    "model": "gpt-5-sol",
                    "model_short": "gpt-sol",
                    "busy": False,
                }
            ]
        }
        state = {"rescued": {"s-gpt": {"at": "2026-12-22T15:30:00Z", "action": "switch:neon"}}}
        surge = {
            "provider": "gpt-sol",
            "previous_percent": 10.0,
            "current_percent": 40.0,
            "delta_percent": 30.0,
            "detected_at": "2026-12-22T16:00:00Z",
        }
        res = auto_patrol_rescue.classify_patrol(
            quota=self.quota({"status": "ok", "provider": "gpt-sol"}, {"sprint_active": False}, surges=[surge]),
            supervise={"issues": []},
            model_chats=chats,
            failed_queues={"chats": []},
            state=state,
            config=dict(self.cfg, analysis_chats={}),
            reset_signals=rs.empty_store(),
            now=datetime(2026, 12, 22, 16, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(res["cleared_cooldown_sessions"], ["s-gpt"])
        self.assertNotIn("s-gpt", state["rescued"])
        self.assertEqual([s["provider"] for s in res["quota_surges"]], ["gpt-sol"])


class RolloverHealthTests(unittest.TestCase):
    def test_missing_state_file_counts_as_stalled(self):
        with tempfile.TemporaryDirectory() as tmp:
            res = auto_patrol_rescue.check_rollover_health(
                state_path=Path(tmp) / "auto-rollover-state.json",
                now=datetime(2026, 12, 22, 16, 0, tzinfo=timezone.utc),
            )
        self.assertTrue(res["stalled"])
        self.assertEqual(res["reason"], "state_file_missing_or_unreadable")
        cats = [x["category"] for x in res["needs_owner_items"]]
        self.assertIn("auto_rollover_stalled", cats)

    def test_state_older_than_six_hours_is_stalled(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "auto-rollover-state.json"
            path.write_text(
                json.dumps({"last_triggered": {}, "last_checked_at": "2026-12-22T09:00:00Z"}, ensure_ascii=False),
                encoding="utf-8",
            )
            res = auto_patrol_rescue.check_rollover_health(
                state_path=path,
                now=datetime(2026, 12, 22, 16, 0, tzinfo=timezone.utc),
            )
        self.assertTrue(res["stalled"])
        self.assertAlmostEqual(res["stalled_hours"], 7.0, places=1)
        self.assertEqual(res["needs_owner_items"][0]["category"], "auto_rollover_stalled")

    def test_fresh_state_with_automation_overflow_raises_migration_item(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "auto-rollover-state.json"
            path.write_text(
                json.dumps(
                    {
                        "last_run_at": "2026-12-22T15:30:00Z",
                        "automation_bound_rollover": [
                            {
                                "bot": "Router",
                                "session_id": "l2-router",
                                "title": "1.🛡️ 自动巡查",
                                "messages": 150,
                                "chars": 200000,
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            res = auto_patrol_rescue.check_rollover_health(
                state_path=path,
                now=datetime(2026, 12, 22, 16, 0, tzinfo=timezone.utc),
            )
        self.assertFalse(res["stalled"])
        self.assertEqual(len(res["automation_bound_overflow"]), 1)
        self.assertEqual(res["needs_owner_items"][0]["category"], "automation_chat_needs_migration")
        self.assertEqual(res["needs_owner_items"][0]["session_id"], "l2-router")


class PrecheckHardeningTests(unittest.TestCase):
    def _run_main(self, tmp, scan_mock):
        err_path = Path(tmp) / "patrol-precheck-error.json"
        out = io.StringIO()
        with mock.patch.object(auto_patrol_rescue, "run_patrol_scan", scan_mock), \
             mock.patch.object(auto_patrol_rescue, "PRECHECK_ERROR_PATH", err_path), \
             mock.patch.object(auto_patrol_rescue, "OUT_DIR", Path(tmp)), \
             mock.patch("sys.argv", ["auto_patrol_rescue.py", "precheck"]), \
             contextlib.redirect_stdout(out):
            rc = auto_patrol_rescue.main()
        return rc, err_path, out.getvalue()

    def test_scan_exception_returns_exit_0_and_writes_error_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            rc, err_path, out = self._run_main(tmp, mock.Mock(side_effect=FileNotFoundError("orca")))
            self.assertEqual(rc, 0, "precheck 自身报错绝不能返回 exit 1 伪装成全绿")
            self.assertTrue(err_path.is_file())
            payload = json.loads(err_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["status"], "error")
            self.assertIn("FileNotFoundError", payload["error"])
            self.assertIn("precheck_error", out)

    def test_scan_clean_returns_exit_1_and_clears_stale_error_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            err_path = Path(tmp) / "patrol-precheck-error.json"
            err_path.write_text("{}", encoding="utf-8")
            rc, err_path, out = self._run_main(
                tmp, mock.Mock(return_value={"has_action": False, "should_wake": False, "summary": {}})
            )
            self.assertEqual(rc, 1)
            self.assertIn("ALL_CLEAN", out)
            self.assertFalse(err_path.exists())

    def test_scan_with_action_returns_exit_0(self):
        with tempfile.TemporaryDirectory() as tmp:
            rc, _, out = self._run_main(
                tmp,
                mock.Mock(
                    return_value={
                        "has_action": True,
                        "should_wake": True,
                        "summary": {"auto_switchable": 1, "needs_owner_items": 0},
                    }
                ),
            )
            self.assertEqual(rc, 0)
            self.assertIn("auto_switchable", out)


class MuseResetStatusPatrolTests(unittest.TestCase):
    def setUp(self):
        self.cfg = copy.deepcopy(quota_router.load_config())

    def test_precheck_stays_clean_for_reset_card_and_possible_signals(self):
        store = rs.empty_store()
        rs.record_signal(
            store,
            {
                "event_id": "reset-watch-163",
                "provider": "gpt-sol",
                "kind": "reset_card",
                "certainty": "confirmed_scheduled",
                "time_precision": "exact",
                "reset_at": "2026-12-30T00:00:00Z",
            },
            now="2026-12-22T16:00:00Z",
        )
        rs.record_signal(
            store,
            {
                "event_id": "reset-watch-164",
                "provider": "gemini-neon",
                "kind": "direct_reset",
                "certainty": "possible",
                "time_precision": "estimated",
            },
            now="2026-12-22T16:00:00Z",
        )
        status = rs.muse_reset_status(store, {"inbox_checked": True, "inbox_matched": 2}, now="2026-12-22T16:00:00Z")
        self.assertTrue(status["has_reset_feedback"])
        self.assertEqual(status["active_sprints"], [])
        self.assertEqual(status["pending_owner_notifications"], [])

        res = auto_patrol_rescue.classify_patrol(
            quota={
                "routing": {"decision": {"status": "ok", "provider": "gemini-neon"}, "dynamic_budget": {}},
                "entries": [
                    {"provider": "gemini-neon", "window": "weekly", "remaining_percent": 80.0, "status": "ok", "account_role": "main"},
                    {"provider": "gemini-neon", "window": "5h", "remaining_percent": 60.0, "status": "ok", "account_role": "main"},
                    {"provider": "gpt-sol", "window": "weekly", "plan": "pro", "remaining_percent": 60.0, "status": "ok"},
                ],
                "quota_surges": [],
            },
            supervise={"issues": []},
            model_chats={"chats": []},
            failed_queues={"chats": []},
            state={"rescued": {}},
            config=self.cfg,
            reset_signals=store,
        )
        self.assertFalse(res["has_action"], "重置卡/可能重置绝不能唤醒 precheck（保持 0 Token 跳过）")
        self.assertEqual([x for x in res["needs_owner_items"] if x["category"] == "reset_notify_owner"], [])

    def test_patrol_scan_syncs_inbox_before_quota_and_attaches_muse_reset_status(self):
        order = []
        sync_result = {
            "checked_at": "2026-12-22T16:00:00Z",
            "inbox_checked": True,
            "inbox_matched": 1,
            "newly_ingested": [
                {"event_id": "reset-watch-167", "action": "sprint", "provider": "gpt-sol"}
            ],
            "ignored_admin_posts": 3,
            "messages_seen": 10,
            "thread": "codex-gemini-reset-forward",
            "errors": [],
        }

        def fake_sync(config=None, *args, **kwargs):
            order.append("sync")
            return sync_result

        def fake_collect(config, **kwargs):
            order.append("collect")
            return {
                "routing": {"decision": {"status": "ok", "provider": "gpt-sol"}, "dynamic_budget": {}},
                "entries": [],
                "quota_surges": [],
            }

        healthy = {
            "stalled": False,
            "stalled_hours": None,
            "reason": None,
            "last_run_at": None,
            "automation_bound_overflow": [],
            "needs_owner_items": [],
        }
        with tempfile.TemporaryDirectory() as tmp:
            tmpdir = Path(tmp)
            with mock.patch.object(
                auto_patrol_rescue.reset_signal_engine, "sync_from_orca_inbox", side_effect=fake_sync
            ), mock.patch.object(
                auto_patrol_rescue.collect_quota, "collect", side_effect=fake_collect
            ), mock.patch.object(
                auto_patrol_rescue.supervise_bots, "scan", return_value={"issues": []}
            ), mock.patch.object(
                auto_patrol_rescue.scan_model_chats, "scan_all_bot_chats", return_value={"chats": []}
            ), mock.patch.object(
                auto_patrol_rescue.manage_queues, "scan_failed_queues", return_value={"chats": []}
            ), mock.patch.object(
                auto_patrol_rescue, "_scan_runs_in_new_automations", return_value=[]
            ), mock.patch.object(
                auto_patrol_rescue, "check_rollover_health", return_value=healthy
            ), mock.patch.object(
                auto_patrol_rescue, "load_state", return_value={"rescued": {}}
            ), mock.patch.object(
                auto_patrol_rescue, "OUT_DIR", tmpdir
            ), mock.patch.object(
                auto_patrol_rescue, "FINDINGS_PATH", tmpdir / "patrol-findings-live.json"
            ), mock.patch.object(
                auto_patrol_rescue, "RESET_SIGNALS_PATH", tmpdir / "reset-signals.json"
            ), mock.patch.object(
                auto_patrol_rescue, "scan_stalled_workers", return_value=_clean_worker_monitor()
            ), mock.patch.object(
                auto_patrol_rescue, "scan_new_bot_provisions", return_value=[]
            ):
                findings = auto_patrol_rescue.run_patrol_scan()
            saved = json.loads((tmpdir / "patrol-findings-live.json").read_text(encoding="utf-8"))

        self.assertEqual(order[0], "sync", "inbox 同步必须在 collect_quota 之前，冲刺信号才能立刻进路由")
        self.assertIn("muse_reset_status", findings)
        status = findings["muse_reset_status"]
        for key in (
            "checked_at",
            "inbox_checked",
            "inbox_matched",
            "newly_ingested",
            "active_sprints",
            "pending_owner_notifications",
            "recent_signals_24h",
            "has_reset_feedback",
            "summary",
        ):
            self.assertIn(key, status)
        self.assertTrue(status["inbox_checked"])
        self.assertEqual(status["inbox_matched"], 1)
        self.assertEqual([x["event_id"] for x in status["newly_ingested"]], ["reset-watch-167"])
        self.assertFalse(findings["has_action"], "空信号库 + 无异常 -> 0 Token 跳过")
        self.assertIn("muse_reset_status", saved)


class AgyTransient503PatrolTests(unittest.TestCase):
    """Antigravity Cloud Code 瞬时 503（unknown model key）通用两级轻兜底。"""

    AGY_503 = "⚠ failed to construct executor: unknown model key MODEL_PLACEHOLDER_M532: model not found"

    def setUp(self):
        self.cfg = copy.deepcopy(quota_router.load_config())
        self.now = datetime(2026, 12, 23, 9, 30, tzinfo=timezone.utc)

    # ---- helpers -----------------------------------------------------------------------
    def _quota(self, *, agy_ok=True, gpt_weekly=60.0, gpt_5h=60.0, floor=10.0):
        return {
            "routing": {
                "decision": {"status": "ok", "provider": "gemini-neon"},
                "dynamic_budget": {"gpt-sol": {"dynamic_floor": floor}},
            },
            "entries": [
                {"provider": "gemini-neon", "window": "weekly", "remaining_percent": 80.0, "status": "ok"},
                {"provider": "gemini-neon", "window": "5h", "remaining_percent": 60.0, "status": "ok"},
                {"provider": "gpt-sol", "window": "weekly", "plan": "pro", "remaining_percent": gpt_weekly, "status": "ok"},
                {"provider": "gpt-sol", "window": "5h", "plan": "pro", "remaining_percent": gpt_5h, "status": "ok"},
            ],
            "sources": [
                {"name": "orca.account.list", "ok": True},
                {"name": "agy.usage", "ok": agy_ok},
            ],
            "quota_surges": [],
        }

    def _issue(self, *, age_seconds=300, **extra):
        issue = {
            "kind": "model_or_quota_failure",
            "bot": "Alpha",
            "chat_id": "s-alpha-home",
            "title": "Home",
            "snippet": self.AGY_503,
            "error_source": "trailing_hard_error_message",
            "failure_subtype": "agy_transient_model_key",
        }
        if age_seconds is not None:
            issue["last_activity_at"] = int((self.now - timedelta(seconds=age_seconds)).timestamp() * 1000)
        issue.update(extra)
        return issue

    def _chats(self, *, busy=False):
        return {
            "chats": [
                {
                    "bot": "Alpha",
                    "session_id": "s-alpha-home",
                    "title": "Automation",
                    "is_home": False,
                    "automations": [{"id": "auto"}],
                    "family": "gemini",
                    "agent": "antigravity",
                    "model": "gemini-4-neon",
                    "model_short": "gemini-4-neon (high)",
                    "busy": busy,
                }
            ]
        }

    def _retried_state(self, minutes_ago=30):
        at = (self.now - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
        return {
            "rescued": {},
            "agy_503_retries": {
                "s-alpha-home": {"at": at, "action": "in_place_retry", "history_24h": [at]}
            },
        }

    def _classify(self, *, quota=None, issue=None, state=None, automations=(), busy=False):
        return auto_patrol_rescue.classify_patrol(
            quota=quota or self._quota(),
            supervise={"issues": [issue or self._issue()]},
            model_chats=self._chats(busy=busy),
            failed_queues={"chats": []},
            state=state if state is not None else {"rescued": {}},
            config=self.cfg,
            now=self.now,
            automations=list(automations),
        )

    # ---- tests -------------------------------------------------------------------------
    def test_level1_in_place_retry_when_agy_usage_recovered_and_idle(self):
        res = self._classify()
        self.assertTrue(res["has_action"], "第 1 级必须计入 has_action / should_wake")
        self.assertEqual(res["auto_switchable"], [], "第 1 级绝不切模型")
        self.assertEqual(len(res["auto_retryable"]), 1)
        item = res["auto_retryable"][0]
        self.assertEqual(item["session_id"], "s-alpha-home")
        self.assertEqual(item["mode"], "in_place_retry")
        self.assertEqual(item["failure_subtype"], "agy_transient_model_key")
        self.assertEqual(res["summary"]["auto_retryable"], 1)
        self.assertEqual(res["needs_owner_items"], [])

    def test_recent_activity_within_120s_waits_instead_of_hammering(self):
        res = self._classify(issue=self._issue(age_seconds=45))
        self.assertFalse(res["has_action"], "503 瞬时抖动期内（<120s）绝不秒撞")
        self.assertEqual(res["auto_retryable"], [])
        self.assertEqual(res["needs_owner_items"], [])
        # 缺时间戳则放行第 1 级
        res2 = self._classify(issue=self._issue(age_seconds=None))
        self.assertEqual(len(res2["auto_retryable"]), 1)

    def test_bound_automation_within_30m_skips_in_place_retry(self):
        soon = int((self.now + timedelta(minutes=12)).timestamp() * 1000)
        far = int((self.now + timedelta(minutes=95)).timestamp() * 1000)
        automations = [
            {
                "id": "auto-alpha-brain",
                "enabled": True,
                "nextRunAt": soon,
                "bot": {"runsIn": "chat", "chat": {"sessionId": "s-alpha-home", "title": "1.🧠 主控"}},
            },
            {
                "id": "auto-other-chat",
                "enabled": True,
                "nextRunAt": soon,
                "bot": {"runsIn": "chat", "chat": {"sessionId": "s-someone-else", "title": "别的聊"}},
            },
        ]
        res = self._classify(automations=automations)
        self.assertFalse(res["has_action"], "距正点定时 <=30m -> 跳过补推，本轮 0 动作")
        self.assertEqual(res["auto_retryable"], [])
        self.assertEqual(len(res["skipped_soon_automation_retry"]), 1)
        skipped = res["skipped_soon_automation_retry"][0]
        self.assertEqual(skipped["session_id"], "s-alpha-home")
        self.assertEqual(skipped["failure_subtype"], "agy_transient_model_key")
        self.assertEqual(res["summary"]["skipped_soon_automation_retry"], 1)

        far_automations = [
            {
                "id": "auto-alpha-brain",
                "enabled": True,
                "nextRunAt": far,
                "bot": {"runsIn": "chat", "chat": {"sessionId": "s-alpha-home"}},
            },
            {
                "id": "auto-disabled",
                "enabled": False,
                "nextRunAt": soon,
                "bot": {"runsIn": "chat", "chat": {"sessionId": "s-alpha-home"}},
            },
        ]
        res2 = self._classify(automations=far_automations)
        self.assertEqual(res2["skipped_soon_automation_retry"], [], ">30m 或已禁用的定时任务不触发门控")
        self.assertEqual(len(res2["auto_retryable"]), 1)

    def test_level2_switches_to_sol_after_failed_retry_when_gpt_pro_available(self):
        res = self._classify(state=self._retried_state(minutes_ago=30))
        self.assertEqual(res["auto_retryable"], [], "2h 内已轻试过，不再重复原地轻推")
        self.assertEqual(len(res["auto_switchable"]), 1)
        item = res["auto_switchable"][0]
        self.assertEqual(item["to_preset"], "sol")
        self.assertEqual(item["agy_503_level"], 2)
        self.assertEqual(item["failure_subtype"], "agy_transient_model_key")
        self.assertEqual(res["needs_owner_items"], [])
        self.assertTrue(res["has_action"])

    def test_level2_escalates_to_owner_when_gpt_pro_unavailable(self):
        for quota in (self._quota(gpt_weekly=4.0), self._quota(gpt_5h=1.0)):
            res = self._classify(quota=quota, state=self._retried_state())
            self.assertEqual(res["auto_switchable"], [], "GPT Pro 不可用时严禁擅自强切")
            items = [x for x in res["needs_owner_items"] if x["category"] == "agy_503_no_fallback"]
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["session_id"], "s-alpha-home")
            self.assertEqual(items[0]["failure_subtype"], "agy_transient_model_key")
            self.assertTrue(res["has_action"])

    def test_agy_usage_still_failing_goes_level2_not_in_place_retry(self):
        res = self._classify(quota=self._quota(agy_ok=False))
        self.assertEqual(res["auto_retryable"], [], "agy.usage 仍失败时绝不原地轻试")
        self.assertEqual(len(res["auto_switchable"]), 1)
        self.assertEqual(res["auto_switchable"][0]["to_preset"], "sol")

        res2 = self._classify(quota=self._quota(agy_ok=False, gpt_weekly=3.0))
        self.assertEqual(res2["auto_switchable"], [])
        self.assertEqual(
            [x["category"] for x in res2["needs_owner_items"]], ["agy_503_no_fallback"]
        )

    def test_busy_chat_is_left_alone(self):
        res = self._classify(busy=True)
        self.assertFalse(res["has_action"])
        self.assertEqual(res["auto_retryable"], [])
        self.assertEqual(res["needs_owner_items"], [])

    def test_execute_patrol_sends_in_place_retry_and_records_state(self):
        findings = {
            "quota_decision": {"status": "ok", "provider": "gemini-neon"},
            "auto_switchable": [],
            "auto_retryable": [
                {
                    "bot": "Alpha",
                    "session_id": "s-alpha-home",
                    "title": "Home",
                    "mode": "in_place_retry",
                    "failure_subtype": "agy_transient_model_key",
                }
            ],
            "auto_clearable_queues": [],
            "needs_owner_items": [],
        }
        sent: list[tuple[str, str]] = []
        state: dict = {"rescued": {}}
        saved: dict = {}
        with tempfile.TemporaryDirectory() as tmp:
            findings_path = Path(tmp) / "patrol-findings-live.json"
            findings_path.write_text(json.dumps(findings, ensure_ascii=False), encoding="utf-8")
            with mock.patch.object(auto_patrol_rescue, "FINDINGS_PATH", findings_path), \
                 mock.patch.object(auto_patrol_rescue, "load_state", side_effect=lambda *a, **k: state), \
                 mock.patch.object(
                     auto_patrol_rescue, "save_state", side_effect=lambda st, *a, **k: saved.update(st)
                 ), \
                 mock.patch.object(
                     auto_patrol_rescue,
                     "_orca_agent_send",
                     side_effect=lambda sid, text: sent.append((sid, text)) or {"ok": True},
                 ), \
                 mock.patch.object(
                     auto_patrol_rescue.switch_chat,
                     "resolve_chat_model_cli",
                     return_value={"available": False},
                 ):
                result = auto_patrol_rescue.execute_patrol()
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][0], "s-alpha-home")
        self.assertIn("Antigravity Cloud Code", sent[0][1])
        self.assertIn("unknown model key", sent[0][1])
        self.assertEqual(sent[0][1], auto_patrol_rescue.AGY_503_RETRY_PROMPT)
        self.assertEqual(result["switched"], [], "第 1 级绝不切模型")
        self.assertEqual(len(result["retried"]), 1)
        self.assertEqual(result["retried"][0]["session_id"], "s-alpha-home")
        self.assertEqual(result["retried"][0]["mode"], "in_place_retry")
        retries = saved.get("agy_503_retries") or state.get("agy_503_retries") or {}
        self.assertIn("s-alpha-home", retries)
        self.assertTrue(auto_patrol_rescue.agy_503_retry_recent(state, "s-alpha-home"))
        self.assertEqual(result["needs_owner_items"], [])

    def test_execute_patrol_send_failure_escalates_to_owner_item(self):
        findings = {
            "quota_decision": {"status": "ok", "provider": "gemini-neon"},
            "auto_switchable": [],
            "auto_retryable": [
                {
                    "bot": "Alpha",
                    "session_id": "s-alpha-home",
                    "title": "Home",
                    "mode": "in_place_retry",
                    "failure_subtype": "agy_transient_model_key",
                }
            ],
            "auto_clearable_queues": [],
            "needs_owner_items": [],
        }
        state: dict = {"rescued": {}}
        with tempfile.TemporaryDirectory() as tmp:
            findings_path = Path(tmp) / "patrol-findings-live.json"
            findings_path.write_text(json.dumps(findings, ensure_ascii=False), encoding="utf-8")
            with mock.patch.object(auto_patrol_rescue, "FINDINGS_PATH", findings_path), \
                 mock.patch.object(auto_patrol_rescue, "load_state", side_effect=lambda *a, **k: state), \
                 mock.patch.object(auto_patrol_rescue, "save_state"), \
                 mock.patch.object(
                     auto_patrol_rescue,
                     "_orca_agent_send",
                     side_effect=RuntimeError("orca agent send failed (1): terminal_not_found"),
                 ), \
                 mock.patch.object(
                     auto_patrol_rescue.switch_chat,
                     "resolve_chat_model_cli",
                     return_value={"available": False},
                 ):
                result = auto_patrol_rescue.execute_patrol()
        self.assertEqual(result["retried"], [])
        self.assertNotIn("s-alpha-home", state.get("agy_503_retries") or {})
        cats = [x["category"] for x in result["needs_owner_items"]]
        self.assertEqual(cats, ["agy_503_retry_failed"])


class WorkerMonitorTests(unittest.TestCase):
    """Win 事项 433 方案 1：0-Token 工作者停滞/弹窗看门狗（scan_stalled_workers）。"""

    NOW_MS = 1_769_000_000_000  # 固定 now，全部用 now_ms 注入，绝不依赖真实时钟/真实 orca

    def setUp(self):
        self.cfg = copy.deepcopy(quota_router.load_config())
        self.cfg["worker_monitor"] = {"enabled": True, "stalled_minutes": 25}

    def _agents(self, *rows):
        return {"ok": True, "result": {"agents": list(rows)}}

    def _workers(self, *rows):
        return {"ok": True, "result": {"workers": list(rows)}}

    def _scan(self, agents, workers=None, **kwargs):
        return auto_patrol_rescue.scan_stalled_workers(
            self.cfg,
            agents_payload=agents,
            workers_payload=workers if workers is not None else self._workers(),
            now_ms=self.NOW_MS,
            worker_show=kwargs.pop("worker_show", lambda _d: None),
            **kwargs,
        )

    def test_recent_failed_worker_detected_and_deduplicated(self):
        workers = self._workers({"dispatchId": "ctx_failed", "state": "failed", "workspace": "Win"})
        detail = {"result": {"dispatch": {"completedAt": self.NOW_MS - 47 * 60_000,
                   "lastFailure": '{"subject":"任务失败","body":"临时错误"}'}}}
        result = self._scan(self._agents(), workers, patrol_state={}, failed_show=lambda _: detail)
        item = result["auto_failed_worker_handoffs"][0]
        self.assertEqual(item["category"], "worker_failed_auto_handoff")
        self.assertEqual(result["needs_owner_items"], [])
        self.assertEqual(item["failed_minutes"], 47.0)
        self.assertIn("Win", item["reason"])
        self.assertIn("临时错误", item["reason"])
        again = self._scan(self._agents(), workers, patrol_state={"reported_failed_workers": {"ctx_failed": "done"}},
                           failed_show=lambda _: self.fail("reported worker must not be probed"))
        self.assertEqual(again["needs_owner_items"], [])
        self.assertEqual(again["auto_failed_worker_handoffs"], [])

    def test_handoff_once_to_verified_home_and_linked_retry_escalates(self):
        worker = {"dispatchId": "ctx_first", "state": "failed", "workspace": "shared-worktree"}
        finished = self.NOW_MS - 1_000
        detail = {"result": {"dispatch": {"completedAt": finished}}}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            auto_patrol_rescue, "FAILED_WORKER_HANDOFF_DIR", Path(tmp)
        ), mock.patch.object(
            auto_patrol_rescue, "_failed_worker_owners", return_value={"shared-worktree": {"id": "bot-1", "name": "Alpha"}}
        ), mock.patch.object(auto_patrol_rescue, "_worker_orca_json", return_value=({"ok": True}, None)) as cli:
            scan = self._scan(self._agents(), self._workers(worker), failed_show=lambda _: detail)
            candidates = scan["auto_failed_worker_handoffs"]
            cli.assert_not_called()
            handed_off, escalated = auto_patrol_rescue._execute_failed_worker_handoffs(candidates, {}, self.cfg)
            self.assertEqual(escalated, [])
            self.assertEqual(handed_off[0]["bot"], "Alpha")
            args = cli.call_args.args[0]
            self.assertEqual(args[:6], ["orchestration", "send", "--to", "bot:bot-1", "--type", "handoff"])
            self.assertNotIn("--chat", args)
            self.assertEqual(auto_patrol_rescue._execute_failed_worker_handoffs(candidates, {}, self.cfg), ([], []))
            cli.assert_called_once()
            repeated = self._scan(self._agents(), self._workers(worker), failed_show=lambda _: detail)
            self.assertEqual(repeated["auto_failed_worker_handoffs"], [])
            self.assertEqual(repeated["needs_owner_items"], [])
            retry = {**worker, "dispatchId": "ctx_retry"}
            retry_detail = {"result": {"dispatch": {"completedAt": finished, "retryOfDispatchId": "ctx_first"}}}
            retried = self._scan(self._agents(), self._workers(retry), failed_show=lambda _: retry_detail)
            self.assertEqual(retried["needs_owner_items"][0]["category"], "worker_failed_recovery_failed")
            self.assertEqual(retried["auto_failed_worker_handoffs"], [])

    def test_handoff_send_error_routes_to_router_once_without_owner_item(self):
        worker = {"dispatchId": "ctx_failed", "state": "failed", "workspace": "folder:alpha"}
        detail = {"result": {"dispatch": {"completedAt": self.NOW_MS - 1_000}}}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            auto_patrol_rescue, "FAILED_WORKER_HANDOFF_DIR", Path(tmp)
        ), mock.patch.object(
            auto_patrol_rescue, "_failed_worker_owners", return_value={"folder:alpha": {"id": "bot-1", "name": "Alpha"}}
        ), mock.patch.object(auto_patrol_rescue, "_worker_orca_json", return_value=({"ok": False}, None)) as cli:
            scan = self._scan(self._agents(), self._workers(worker), failed_show=lambda _: detail)
            sent, escalated = auto_patrol_rescue._execute_failed_worker_handoffs(scan["auto_failed_worker_handoffs"], {}, self.cfg)
            self.assertEqual(sent, [])
            self.assertEqual(escalated[0]["category"], "worker_failed_handoff_failed")
            again = self._scan(self._agents(), self._workers(worker), failed_show=lambda _: detail)
            self.assertEqual(again["auto_failed_worker_handoffs"], [])
            self.assertEqual(again["needs_owner_items"][0]["category"], "worker_failed_handoff_failed")
            cli.assert_called_once()

            mixed = {"needs_owner_items": [
                *again["needs_owner_items"],
                {"category": "worker_monitor_error", "reason": "巡查失败"},
                {"category": "worker_waiting_human", "reason": "等权限弹窗"},
                {"category": "worker_stalled", "session_id": "worker-session"},
            ]}
            auto_patrol_rescue._separate_patrol_alerts(mixed)
            self.assertEqual([i["category"] for i in mixed["needs_owner_items"]], ["worker_waiting_human"])
            self.assertEqual(len(mixed["stalled_workers"]), 1)
            self.assertEqual(len(mixed["internal_faults"]), 2)
            cli.reset_mock()
            cli.return_value = ({"ok": True}, None)
            state = {}
            self.assertTrue(auto_patrol_rescue._handoff_internal_faults(mixed["internal_faults"], state)["sent"])
            self.assertEqual(cli.call_args.args[0][:6], ["orchestration", "send", "--to", "bot:Router", "--type", "handoff"])
            self.assertEqual(auto_patrol_rescue._handoff_internal_faults(mixed["internal_faults"], state)["count"], 0)
            cli.assert_called_once()

    def test_owner_resolution_uses_exact_win_folder_and_refuses_ambiguous_attribution(self):
        win_folder = "folder:22c45710-76cd-470d-8c70-5b6a0d6bec9a"
        cfg = {
            "analysis_chats": {
                "Win": {"worktree": win_folder, "bot_id": "win"},
                "量化大管家": {"worktree": "folder:quant", "bot_id": "quant"},
            },
            "analysis_chats_by_vendor": {
                "Win": {"codex": {"worktree": win_folder}, "agy": {"worktree": "folder:shared"}},
                "量化大管家": {"agy": {"worktree": "folder:shared"}},
            },
        }

        def fake_orca(args):
            if args[:2] == ["bot", "list"]:
                return {"ok": True, "result": {"bots": [
                    {"id": "quant", "name": "量化大管家"}, {"id": "win", "name": "Win"},
                    {"id": "router", "name": "Router", "folderId": "router"},
                ]}}, None
            self.assertEqual(args[:2], ["worktree", "ps"])
            return {"ok": True, "result": {"worktrees": []}}, None

        with mock.patch.object(auto_patrol_rescue, "_worker_orca_json", side_effect=fake_orca):
            owners = auto_patrol_rescue._failed_worker_owners(
                {"folder:shared", "folder:unmapped", "folder:router", win_folder, "folder:quant"}, cfg
            )
        self.assertEqual(owners, {
            win_folder: {"id": "win", "name": "Win"},
            "folder:quant": {"id": "quant", "name": "量化大管家"},
            "folder:router": {"id": "router", "name": "Router"},
        })

    def test_execute_after_precheck_crash_handoffs_to_router_without_needs_you(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fault = root / "patrol-precheck-error.json"
            fault.write_text(json.dumps({"checked_at": auto_patrol_rescue.utc_now_iso(), "error": "precheck broke"}))
            stdout = io.StringIO()
            with (
                mock.patch("sys.argv", ["auto_patrol_rescue.py", "execute"]),
                mock.patch.object(auto_patrol_rescue, "PRECHECK_ERROR_PATH", fault),
                mock.patch.object(auto_patrol_rescue, "FINDINGS_PATH", root / "missing.json"),
                mock.patch.object(auto_patrol_rescue, "load_state", return_value={}),
                mock.patch.object(auto_patrol_rescue, "save_state"),
                mock.patch.object(auto_patrol_rescue, "execute_patrol") as plan,
                mock.patch.object(auto_patrol_rescue, "_worker_orca_json", return_value=({"ok": True}, None)) as cli,
                contextlib.redirect_stdout(stdout),
            ):
                self.assertEqual(auto_patrol_rescue.main(), 0)
            result = json.loads(stdout.getvalue())
            self.assertEqual(result["needs_owner_items"], [])
            self.assertEqual(result["internal_faults"][0]["category"], "patrol_precheck_error")
            self.assertTrue(result["internal_handoff"]["sent"])
            self.assertIn("bot:Router", cli.call_args.args[0])
            plan.assert_not_called()

    def test_waiting_human_alerts_immediately_without_waiting_25_minutes(self):
        agents = self._agents({
            "orcaSessionId": "s-wait",
            "kind": "chat",
            "agent": "dsh",
            "state": "working",
            "workspace": "Win",
            "title": "[工作者] 修复登录超时",
            "waitingOnHuman": True,
            "updatedAt": self.NOW_MS - 30_000,  # 才 0.5 分钟，也必须立刻告警
        })
        res = self._scan(agents)
        self.assertEqual(res["waiting_human_count"], 1)
        self.assertEqual(res["stalled_count"], 0)
        item = res["needs_owner_items"][0]
        self.assertEqual(item["category"], "worker_waiting_human")
        self.assertEqual(item["session_id"], "s-wait")
        self.assertEqual(item["bot"], "Win")
        self.assertIn("立刻", item["reason"])
        self.assertIn("等待人工弹窗", item["title"])

    def test_waiting_human_string_yes_and_permission_states_alert_immediately(self):
        agents = self._agents(
            {"orcaSessionId": "s-yes", "state": "working", "workspace": "Alpha", "title": "A", "waitingOnHuman": "yes", "updatedAt": self.NOW_MS},
            {"orcaSessionId": "s-blocked", "state": "blocked", "workspace": "Alpha", "title": "B", "updatedAt": self.NOW_MS},
            {"orcaSessionId": "s-perm", "state": "waiting_permission", "workspace": "Alpha", "title": "C", "updatedAt": self.NOW_MS},
        )
        res = self._scan(agents)
        self.assertEqual(res["waiting_human_count"], 3)
        self.assertEqual(
            sorted(i["session_id"] for i in res["needs_owner_items"]),
            ["s-blocked", "s-perm", "s-yes"],
        )
        self.assertTrue(all(i["category"] == "worker_waiting_human" for i in res["needs_owner_items"]))

    def test_working_worker_stalled_25m_or_more_alerts(self):
        agents = self._agents(
            {"orcaSessionId": "s-25", "kind": "chat", "agent": "dsh", "state": "working", "workspace": "Win", "title": "[工作者] 25m", "updatedAt": self.NOW_MS - 25 * 60_000},
            {"orcaSessionId": "s-40", "kind": "chat", "agent": "dsh", "state": "working", "workspace": "Poly-GCT", "title": "[工作者] 40m", "updatedAt": self.NOW_MS - 40 * 60_000},
        )
        res = self._scan(agents)
        self.assertEqual(res["stalled_count"], 2)
        self.assertEqual(res["waiting_human_count"], 0)
        by_sid = {i["session_id"]: i for i in res["needs_owner_items"]}
        self.assertEqual(by_sid["s-25"]["category"], "worker_stalled")
        self.assertEqual(by_sid["s-25"]["stalled_minutes"], 25.0)
        self.assertIn("Win", by_sid["s-25"]["reason"])
        self.assertIn("40.0 分钟", by_sid["s-40"]["reason"])

    def test_working_worker_below_25m_is_not_reported(self):
        agents = self._agents({
            "orcaSessionId": "s-24",
            "agent": "dsh",
            "state": "working",
            "workspace": "Win",
            "title": "[工作者] 24m",
            "updatedAt": self.NOW_MS - 24 * 60_000,
        })
        res = self._scan(agents)
        self.assertEqual(res["needs_owner_items"], [])
        self.assertEqual(res["stalled_count"], 0)
        self.assertEqual(res["checked"], 1)

    def test_active_and_done_workers_never_false_positive(self):
        agents = self._agents(
            {"orcaSessionId": "s-active", "agent": "dsh", "state": "working", "workspace": "Win", "title": "活跃", "updatedAt": self.NOW_MS - 20_000},
            {"orcaSessionId": "s-done", "agent": "dsh", "state": "done", "workspace": "Win", "title": "已完成", "updatedAt": self.NOW_MS - 300 * 60_000},
            {"orcaSessionId": "s-idle", "agent": "dsh", "state": "idle", "workspace": "Win", "title": "空闲", "updatedAt": self.NOW_MS - 300 * 60_000},
        )
        workers = self._workers(
            {"dispatchId": "ctx_done", "taskId": "t1", "state": "succeeded", "liveness": "exited", "agent": "dsh/x", "workspace": "Win"},
            {"dispatchId": "ctx_live", "taskId": "t2", "state": "ready", "outcome": "in_progress", "liveness": "live", "agent": "dsh/x", "workspace": "Win", "waitingOnHuman": "no"},
        )
        res = self._scan(agents, workers, worker_show=lambda _d: {"result": {"waitingOnHuman": "no"}})
        self.assertEqual(res["needs_owner_items"], [])
        self.assertEqual(res["waiting_human_count"], 0)
        self.assertEqual(res["stalled_count"], 0)
        self.assertEqual(res["errors"], [])

    def test_live_worker_waiting_on_human_probe_alerts(self):
        workers = self._workers({
            "dispatchId": "ctx_live",
            "taskId": "task_1",
            "state": "ready",
            "outcome": "in_progress",
            "liveness": "live",
            "agent": "dsh/nas/group/deepseek-v4-1-flash",
            "workspace": "folder:abc",
            "waitingOnHuman": "unknown",
        })
        probed = []

        def fake_probe(dispatch_id):
            probed.append(dispatch_id)
            return {"ok": True, "result": {"waitingOnHuman": "yes"}}

        res = self._scan(self._agents(), workers, worker_show=fake_probe)
        self.assertEqual(probed, ["ctx_live"], "非终态 dispatch 按需 worker-show 查 waitingOnHuman")
        self.assertEqual(res["waiting_human_count"], 1)
        item = res["needs_owner_items"][0]
        self.assertEqual(item["category"], "worker_waiting_human")
        self.assertEqual(item["session_id"], "ctx_live")
        self.assertEqual(item["dispatch_id"], "ctx_live")
        self.assertEqual(item["task_id"], "task_1")

    def test_terminal_dispatch_is_never_probed(self):
        workers = self._workers(
            {"dispatchId": "ctx_done", "state": "succeeded", "liveness": "exited"},
            {"dispatchId": "ctx_stop", "state": "stopped", "liveness": "exited"},
        )
        probed = []
        res = self._scan(self._agents(), workers, worker_show=lambda d: probed.append(d))
        self.assertEqual(probed, [], "终态 dispatch 绝不白花 worker-show 调用")
        self.assertEqual(res["needs_owner_items"], [])

    def test_waiting_human_flag_in_worker_list_alerts_without_probe(self):
        workers = self._workers({
            "dispatchId": "ctx_w",
            "taskId": "task_w",
            "state": "ready",
            "liveness": "live",
            "agent": "dsh/x",
            "workspace": "Win",
            "waitingOnHuman": "yes",
        })
        probed = []
        res = self._scan(self._agents(), workers, worker_show=lambda d: probed.append(d))
        self.assertEqual(probed, [])
        self.assertEqual(res["waiting_human_count"], 1)

    def test_disabled_monitor_returns_empty_summary(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["worker_monitor"] = {"enabled": False, "stalled_minutes": 25}
        res = auto_patrol_rescue.scan_stalled_workers(
            cfg,
            agents_payload=self._agents({"orcaSessionId": "s", "state": "working", "updatedAt": 0}),
            workers_payload=self._workers(),
            now_ms=self.NOW_MS,
        )
        self.assertFalse(res["enabled"])
        self.assertEqual(res["checked"], 0)
        self.assertEqual(res["needs_owner_items"], [])

    def test_stalled_minutes_default_25_and_clamped_to_20_30(self):
        self.assertEqual(
            auto_patrol_rescue.worker_monitor_settings({})["stalled_minutes"], 25.0
        )
        self.assertEqual(
            auto_patrol_rescue.worker_monitor_settings({"worker_monitor": {"stalled_minutes": 1}})["stalled_minutes"],
            20.0,
        )
        self.assertEqual(
            auto_patrol_rescue.worker_monitor_settings({"worker_monitor": {"stalled_minutes": 999}})["stalled_minutes"],
            30.0,
        )
        self.assertTrue(auto_patrol_rescue.worker_monitor_settings({})["enabled"], "缺省即开启")

    def test_orca_command_failure_degrades_gracefully(self):
        with mock.patch.object(
            auto_patrol_rescue,
            "subprocess",
            mock.Mock(run=mock.Mock(side_effect=OSError("orca not found"))),
        ):
            res = auto_patrol_rescue.scan_stalled_workers(self.cfg, now_ms=self.NOW_MS)
        self.assertEqual(res["needs_owner_items"], [])
        self.assertEqual(len(res["errors"]), 2, res["errors"])
        self.assertIn("orca not found", res["errors"][0])

    def test_patrol_scan_attaches_worker_monitor_summary_and_owner_items(self):
        monitor = {
            "enabled": True,
            "stalled_minutes": 25.0,
            "checked": 7,
            "waiting_human_count": 1,
            "stalled_count": 1,
            "needs_owner_items": [
                {"category": "worker_waiting_human", "bot": "Win", "session_id": "s-wait", "title": "x", "reason": "等人工弹窗"},
                {"category": "worker_stalled", "bot": "Win", "session_id": "s-stall", "title": "y", "reason": "停滞 26 分钟"},
            ],
            "errors": [],
        }
        sync_result = {
            "checked_at": "2026-12-24T00:00:00Z", "inbox_checked": True, "inbox_matched": 0,
            "newly_ingested": [], "ignored_admin_posts": 0, "messages_seen": 0,
            "thread": "t", "errors": [],
        }
        healthy = {
            "stalled": False, "stalled_hours": None, "reason": None, "last_run_at": None,
            "automation_bound_overflow": [], "needs_owner_items": [],
        }
        with tempfile.TemporaryDirectory() as tmp:
            tmpdir = Path(tmp)
            with mock.patch.object(
                auto_patrol_rescue.reset_signal_engine, "sync_from_orca_inbox", return_value=sync_result
            ), mock.patch.object(
                auto_patrol_rescue.collect_quota, "collect",
                return_value={
                    "routing": {"decision": {"status": "ok", "provider": "gemini-neon"}, "dynamic_budget": {}},
                    "entries": _healthy_entries(),
                    "quota_surges": [],
                },
            ), mock.patch.object(
                auto_patrol_rescue.supervise_bots, "scan", return_value={"issues": []}
            ), mock.patch.object(
                auto_patrol_rescue.scan_model_chats, "scan_all_bot_chats", return_value={"chats": []}
            ), mock.patch.object(
                auto_patrol_rescue.manage_queues, "scan_failed_queues", return_value={"chats": []}
            ), mock.patch.object(
                auto_patrol_rescue, "_scan_runs_in_new_automations", return_value=[]
            ), mock.patch.object(
                auto_patrol_rescue, "check_rollover_health", return_value=healthy
            ), mock.patch.object(
                auto_patrol_rescue, "load_state", return_value={"rescued": {}}
            ), mock.patch.object(
                auto_patrol_rescue, "scan_stalled_workers", return_value=monitor
            ), mock.patch.object(
                auto_patrol_rescue, "scan_new_bot_provisions", return_value=[]
            ), mock.patch.object(
                auto_patrol_rescue, "OUT_DIR", tmpdir
            ), mock.patch.object(
                auto_patrol_rescue, "FINDINGS_PATH", tmpdir / "patrol-findings-live.json"
            ), mock.patch.object(
                auto_patrol_rescue, "RESET_SIGNALS_PATH", tmpdir / "reset-signals.json"
            ):
                findings = auto_patrol_rescue.run_patrol_scan()
        self.assertEqual(
            findings["worker_monitor_summary"]["checked"], 7
        )
        self.assertEqual(findings["worker_monitor_summary"]["waiting_human_count"], 1)
        self.assertEqual(findings["worker_monitor_summary"]["stalled_count"], 1)
        self.assertEqual(findings["summary"]["worker_waiting_human"], 1)
        self.assertEqual(findings["summary"]["worker_stalled"], 1)
        cats = [i["category"] for i in findings["needs_owner_items"]]
        self.assertEqual(cats, ["worker_waiting_human"])
        self.assertEqual([i["category"] for i in findings["stalled_workers"]], ["worker_stalled"])
        self.assertTrue(findings["has_action"])
        self.assertTrue(findings["should_wake"])


class GroupSessionPatrolTests(unittest.TestCase):
    """群会话（bot-group-*）巡查口径（主人 2026-12-25 拍板）：
    同 agent -> sidecar 改模型；跨 agent -> 不重试，直接挂 Needs you。"""

    def setUp(self):
        self.cfg = quota_router.load_config()

    def _quota(self, provider, neon_weekly, gpt_weekly):
        return {
            "routing": {"decision": {"status": "ok", "provider": provider}},
            "entries": [
                {"provider": "gemini-neon", "window": "weekly", "remaining_percent": neon_weekly, "status": "ok"},
                {"provider": "gpt-sol", "window": "weekly", "plan": "pro", "remaining_percent": gpt_weekly, "status": "ok"},
            ],
        }

    def test_group_cross_agent_goes_to_needs_owner_not_auto_switch(self):
        sid = "bot-group-member-aaaa"
        chat = {"bot": "维护bot", "session_id": sid, "title": "相亲相爱一家人", "family": "dsh",
                "agent": "codex", "model": "nas-magpie/group/deepseek-v4-1-flash",
                "model_short": "deepseek-v4-1-flash (low)", "busy": False}
        issue = {"kind": "model_or_quota_failure", "bot": "维护bot", "chat_id": sid,
                 "title": "相亲相爱一家人", "snippet": "429 rate limit exceeded"}
        res = auto_patrol_rescue.classify_patrol(
            quota=self._quota("gemini-neon", 90.0, 50.0),
            supervise={"issues": [issue]},
            model_chats={"chats": [chat]},
            failed_queues={"chats": []},
            state={"rescued": {}},
            config=self.cfg,
        )
        self.assertEqual(res["auto_switchable"], [], "群会话跨 agent 绝不自动切换（不重试）")
        cats = [x["category"] for x in res["needs_owner_items"]]
        self.assertIn("group_session_cross_agent_needs_owner", cats)

    def test_group_same_agent_switch_stays_auto_switchable(self):
        sid = "bot-group-member-bbbb"
        chat = {"bot": "维护bot", "session_id": sid, "title": "相亲相爱一家人", "family": "gemini",
                "agent": "codex", "model": "gemini-4-neon",
                "model_short": "gemini-4-neon (high)", "busy": False}
        res = auto_patrol_rescue.classify_patrol(
            quota=self._quota("gpt-sol", 5.0, 50.0),
            supervise={"issues": []},
            model_chats={"chats": [chat]},
            failed_queues={"chats": []},
            state={"rescued": {}},
            config=self.cfg,
        )
        self.assertEqual(len(res["auto_switchable"]), 1)
        self.assertTrue(res["auto_switchable"][0].get("group_same_agent_sidecar"))
        self.assertEqual([x for x in res["needs_owner_items"]
                          if x["category"] == "group_session_cross_agent_needs_owner"], [])

    def test_group_cross_agent_alert_dedupes_24h_and_resets_on_change_expiry_or_surge(self):
        from datetime import datetime, timedelta, timezone
        from pathlib import Path
        import tempfile
        from unittest import mock

        sid = "bot-group-member-cccc"
        chat = {"bot": "量化大管家", "session_id": sid, "title": "止损日巡", "family": "dsh",
                "agent": "codex", "model": "nas-magpie/group/deepseek-v4-1-flash",
                "model_short": "deepseek-v4-1-flash (low)", "busy": False}
        issue = {"kind": "model_or_quota_failure", "bot": "量化大管家", "chat_id": sid,
                 "title": "止损日巡", "snippet": "429 rate limit exceeded"}
        now = datetime(2026, 12, 31, 12, 0, 0, tzinfo=timezone.utc)
        state = {"rescued": {}}

        # 1. 首次命中正常进 needs_owner_items 并唤醒
        first = auto_patrol_rescue.classify_patrol(
            quota=self._quota("gemini-neon", 90.0, 50.0),
            supervise={"issues": [issue]},
            model_chats={"chats": [chat]},
            failed_queues={"chats": []},
            state=state,
            config=self.cfg,
            now=now,
        )
        owner_items = [x for x in first["needs_owner_items"]
                       if x["category"] == "group_session_cross_agent_needs_owner"]
        self.assertEqual(len(owner_items), 1)
        self.assertTrue(first["has_action"])
        to_preset = owner_items[0]["to_preset"]
        cur_model = owner_items[0]["model"]

        # 2. execute 阶段落盘 group_cross_agent_alerts
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            findings_p = tmp / "findings.json"
            state_p = tmp / "state.json"
            findings_p.write_text(json.dumps({
                "checked_at": auto_patrol_rescue.utc_now_iso(),
                "auto_switchable": [], "auto_retryable": [],
                "auto_clearable_queues": [], "auto_resend_queue": [],
                "needs_owner_items": owner_items,
            }, ensure_ascii=False), encoding="utf-8")
            with mock.patch.object(auto_patrol_rescue, "FINDINGS_PATH", findings_p), \
                 mock.patch.object(auto_patrol_rescue, "load_state", return_value={"rescued": {}}), \
                 mock.patch.object(auto_patrol_rescue, "utc_now", return_value=now), \
                 mock.patch.object(auto_patrol_rescue, "save_state", side_effect=lambda value: state_p.write_text(json.dumps(value), encoding="utf-8")), \
                 mock.patch.object(auto_patrol_rescue, "_handoff_internal_faults", return_value=[]):
                auto_patrol_rescue.execute_patrol(fresh=False)
            saved_state = json.loads(state_p.read_text(encoding="utf-8"))
        key = f"{sid}:{to_preset}"
        self.assertIn(key, saved_state.get("group_cross_agent_alerts") or {})
        self.assertEqual(saved_state["group_cross_agent_alerts"][key]["current_model"], cur_model)
        self.assertEqual(saved_state["group_cross_agent_alerts"][key]["to_preset"], to_preset)

        # 3. 24h 内相同 (session_id, to_preset, current_model) 不再唤醒
        within = auto_patrol_rescue.classify_patrol(
            quota=self._quota("gemini-neon", 90.0, 50.0),
            supervise={"issues": [issue]},
            model_chats={"chats": [chat]},
            failed_queues={"chats": []},
            state=json.loads(json.dumps(saved_state)),
            config=self.cfg,
            now=now + timedelta(hours=2),
        )
        self.assertEqual([x for x in within["needs_owner_items"]
                          if x["category"] == "group_session_cross_agent_needs_owner"], [])
        self.assertFalse(within["has_action"])

        # 4. 超过 24h 后重新告警
        after = auto_patrol_rescue.classify_patrol(
            quota=self._quota("gemini-neon", 90.0, 50.0),
            supervise={"issues": [issue]},
            model_chats={"chats": [chat]},
            failed_queues={"chats": []},
            state=json.loads(json.dumps(saved_state)),
            config=self.cfg,
            now=now + timedelta(hours=24, minutes=1),
        )
        self.assertEqual(len([x for x in after["needs_owner_items"]
                              if x["category"] == "group_session_cross_agent_needs_owner"]), 1)

        # 5. current_model 变化后重新告警
        changed_model_chat = dict(chat, model_short="deepseek-v4-1-flash (high)")
        changed_model = auto_patrol_rescue.classify_patrol(
            quota=self._quota("gemini-neon", 90.0, 50.0),
            supervise={"issues": [issue]},
            model_chats={"chats": [changed_model_chat]},
            failed_queues={"chats": []},
            state=json.loads(json.dumps(saved_state)),
            config=self.cfg,
            now=now + timedelta(hours=1),
        )
        self.assertEqual(len([x for x in changed_model["needs_owner_items"]
                              if x["category"] == "group_session_cross_agent_needs_owner"]), 1)

        # 6. to_preset 变化后重新告警
        changed_preset_state = json.loads(json.dumps(saved_state))
        changed_preset_state["group_cross_agent_alerts"] = {
            f"{sid}:other": {
                "session_id": sid,
                "to_preset": "other",
                "current_model": cur_model,
                "alerted_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "expires_at": (now + timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
        }
        changed_preset = auto_patrol_rescue.classify_patrol(
            quota=self._quota("gemini-neon", 90.0, 50.0),
            supervise={"issues": [issue]},
            model_chats={"chats": [chat]},
            failed_queues={"chats": []},
            state=changed_preset_state,
            config=self.cfg,
            now=now + timedelta(hours=1),
        )
        self.assertEqual(len([x for x in changed_preset["needs_owner_items"]
                              if x["category"] == "group_session_cross_agent_needs_owner"]), 1)

        # 7. 周余量突增清冷却后重新告警
        surge_state = json.loads(json.dumps(saved_state))
        surge_quota = self._quota("gemini-neon", 90.0, 50.0)
        surge_quota["quota_surges"] = [{"provider": "gemini-neon", "delta_percent": 30.0}]
        after_surge = auto_patrol_rescue.classify_patrol(
            quota=surge_quota,
            supervise={"issues": [issue]},
            model_chats={"chats": [dict(chat, family="gemini")]},
            failed_queues={"chats": []},
            state=surge_state,
            config=self.cfg,
            now=now + timedelta(hours=1),
        )
        self.assertEqual(len([x for x in after_surge["needs_owner_items"]
                              if x["category"] == "group_session_cross_agent_needs_owner"]), 1)
        self.assertNotIn(key, surge_state.get("group_cross_agent_alerts") or {})

    def test_runs_in_new_stranded_alert_dedup_24h(self):
        auto_id = "7e4a841d-3df2-4882-920c-42d7c992abd5"
        auto_row = {
            "id": auto_id,
            "name": "DSH 会话池定期清理（每4天）",
            "enabled": True,
            "agentId": "antigravity",
            "bot": {"runsIn": "new", "agentSetup": {"agent": "antigravity", "launch": {}}},
        }
        now = datetime(2027, 1, 1, 14, 0, 0, tzinfo=timezone.utc)
        quota_exhausted_gemini = {
            "entries": [
                {"provider": "gemini-neon", "window": "weekly", "remaining_percent": 5.0, "status": "ok"},
                {"provider": "gpt-sol", "window": "weekly", "remaining_percent": 63.0, "status": "ok", "plan": "pro"},
            ],
            "quota_surges": [],
        }
        state = {"rescued": {}}

        with mock.patch.object(auto_patrol_rescue, "_load_automations", return_value=[auto_row]):
            # 1. 首次命中正常输出
            first = auto_patrol_rescue._scan_runs_in_new_automations(
                quota_exhausted_gemini, self.cfg, state=state, now=now
            )
            self.assertEqual(len(first), 1)
            self.assertEqual(first[0]["category"], "runs_in_new_automation_stranded")
            self.assertEqual(first[0]["automation_id"], auto_id)
            self.assertEqual(first[0]["to_preset"], "sol")
            self.assertEqual(first[0]["current_agent"], "antigravity")

            # 2. execute 阶段落盘 runs_in_new_stranded_alerts
            with tempfile.TemporaryDirectory() as td:
                tmp = Path(td)
                findings_p = tmp / "findings.json"
                state_p = tmp / "state.json"
                findings_p.write_text(json.dumps({
                    "checked_at": auto_patrol_rescue.utc_now_iso(),
                    "auto_switchable": [], "auto_retryable": [],
                    "auto_clearable_queues": [], "auto_resend_queue": [],
                    "needs_owner_items": first,
                }, ensure_ascii=False), encoding="utf-8")
                with mock.patch.object(auto_patrol_rescue, "FINDINGS_PATH", findings_p), \
                     mock.patch.object(auto_patrol_rescue, "load_state", return_value={"rescued": {}}), \
                     mock.patch.object(auto_patrol_rescue, "utc_now", return_value=now), \
                     mock.patch.object(auto_patrol_rescue, "save_state", side_effect=lambda value: state_p.write_text(json.dumps(value), encoding="utf-8")), \
                     mock.patch.object(auto_patrol_rescue, "_handoff_internal_faults", return_value=[]):
                    auto_patrol_rescue.execute_patrol(fresh=False)
                saved_state = json.loads(state_p.read_text(encoding="utf-8"))
            key = f"{auto_id}:sol"
            self.assertIn(key, saved_state.get("runs_in_new_stranded_alerts") or {})
            self.assertEqual(saved_state["runs_in_new_stranded_alerts"][key]["current_agent"], "antigravity")
            self.assertEqual(saved_state["runs_in_new_stranded_alerts"][key]["to_preset"], "sol")

            # 3. 24h 内相同 (automation_id, to_preset, current_agent) 去重不再唤醒
            within = auto_patrol_rescue._scan_runs_in_new_automations(
                quota_exhausted_gemini, self.cfg,
                state=json.loads(json.dumps(saved_state)), now=now + timedelta(hours=2),
            )
            self.assertEqual(within, [])

            # 4. 超过 24h 后重新放行
            after = auto_patrol_rescue._scan_runs_in_new_automations(
                quota_exhausted_gemini, self.cfg,
                state=json.loads(json.dumps(saved_state)), now=now + timedelta(hours=24, minutes=1),
            )
            self.assertEqual(len(after), 1)

            # 5. current_agent 变化后重新放行
            changed_agent_state = json.loads(json.dumps(saved_state))
            changed_agent_state["runs_in_new_stranded_alerts"][key]["current_agent"] = "other-agent"
            changed_agent = auto_patrol_rescue._scan_runs_in_new_automations(
                quota_exhausted_gemini, self.cfg,
                state=changed_agent_state, now=now + timedelta(hours=1),
            )
            self.assertEqual(len(changed_agent), 1)

            # 6. to_preset 变化后重新放行
            changed_preset_state = json.loads(json.dumps(saved_state))
            changed_preset_state["runs_in_new_stranded_alerts"] = {
                f"{auto_id}:other": {
                    "automation_id": auto_id,
                    "to_preset": "other",
                    "current_agent": "antigravity",
                    "alerted_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "expires_at": (now + timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                }
            }
            changed_preset = auto_patrol_rescue._scan_runs_in_new_automations(
                quota_exhausted_gemini, self.cfg,
                state=changed_preset_state, now=now + timedelta(hours=1),
            )
            self.assertEqual(len(changed_preset), 1)

            # 7. 周余量突增清冷却后重新放行
            surge_state = json.loads(json.dumps(saved_state))
            surge_quota = dict(quota_exhausted_gemini, quota_surges=[{"provider": "gemini-neon", "delta_percent": 30.0}])
            auto_patrol_rescue.classify_patrol(
                quota=surge_quota,
                supervise={"issues": []},
                model_chats={"chats": []},
                failed_queues={"chats": []},
                state=surge_state,
                config=self.cfg,
                now=now + timedelta(hours=1),
            )
            self.assertNotIn(key, surge_state.get("runs_in_new_stranded_alerts") or {})
            after_surge = auto_patrol_rescue._scan_runs_in_new_automations(
                quota_exhausted_gemini, self.cfg, state=surge_state, now=now + timedelta(hours=1)
            )
            self.assertEqual(len(after_surge), 1)


class MultiHostPatrolPolicyTests(unittest.TestCase):
    def test_sol_plan_allowed_respects_plus_disabled_and_opt_in(self):
        win_cfg = {"routing_policy": {"sol_allowed_plans": ["pro"], "plus_disabled": True}}
        self.assertTrue(quota_router.sol_plan_allowed("pro", win_cfg))
        self.assertFalse(quota_router.sol_plan_allowed("plus", win_cfg))

        # plus_disabled=True overrides even if plus is listed
        guarded_cfg = {"routing_policy": {"sol_allowed_plans": ["pro", "plus"], "plus_disabled": True}}
        self.assertFalse(quota_router.sol_plan_allowed("plus", guarded_cfg))

        # js host opt-in: plus_disabled=False and sol_allowed_plans=["pro", "plus"]
        js_cfg = {"routing_policy": {"sol_allowed_plans": ["pro", "plus"], "plus_disabled": False}}
        self.assertTrue(quota_router.sol_plan_allowed("pro", js_cfg))
        self.assertTrue(quota_router.sol_plan_allowed("plus", js_cfg))
        self.assertFalse(quota_router.sol_plan_allowed("free", js_cfg))

    def test_chat_switch_exempt_sessions_skips_issue_and_model_chat(self):
        cfg = quota_router.load_config()
        cfg = json.loads(json.dumps(cfg))
        cfg.setdefault("chat_switch", {})["exempt_sessions"] = ["exempt-sid-1"]
        chat = {
            "bot": "JsBot", "session_id": "exempt-sid-1", "title": "Pinned", "family": "gemini",
            "agent": "antigravity", "model": "gemini-4-neon", "model_short": "gemini-4-neon (high)", "busy": False,
        }
        issue = {
            "kind": "model_or_quota_failure", "bot": "JsBot", "chat_id": "exempt-sid-1",
            "title": "Pinned", "snippet": "429 rate limit exceeded",
        }
        quota = {
            "routing": {"decision": {"status": "ok", "provider": "gpt-sol"}},
            "entries": [
                {"provider": "gemini-neon", "window": "weekly", "remaining_percent": 2.0, "status": "ok"},
                {"provider": "gpt-sol", "window": "weekly", "plan": "pro", "remaining_percent": 80.0, "status": "ok"},
            ],
        }
        res = auto_patrol_rescue.classify_patrol(
            quota=quota,
            supervise={"issues": [issue]},
            model_chats={"chats": [chat]},
            failed_queues={"chats": []},
            state={"rescued": {}},
            config=cfg,
        )
        self.assertEqual(res["auto_switchable"], [])
        self.assertEqual(res["needs_owner_items"], [])


class PremiumUpgradePolicyTests(unittest.TestCase):
    """第二层「临近重置高余量 / 直接重置冲刺」升顶配策略（Astra 6.3 / Carbon）+ 套餐自适应门控 + 重置回落。"""

    def _base_cfg(self, mode="suggest", allowed_plans=None):
        example = Path(__file__).resolve().parent / "config.example.json"
        cfg = json.loads((example if example.is_file() else Path(__file__).resolve().parent / "config.json").read_text(encoding="utf-8"))
        cfg["analysis_chats"] = {
            "Win": {"session_id": "l2-win", "title": "0.🧭主控：分析与规划，Neon"},
            "Alpha": {"session_id": "l2-alpha", "title": "0.🧭主控：分析与规划，Sol"},
        }
        cfg["premium_upgrade_policy"] = {
            "mode": mode,
            "gpt_upgrade_allowed_plans": ["pro"] if allowed_plans is None else allowed_plans,
            "gpt_direct_reset_upgrade_model": "astra",
            "gpt_before_reset_hours": 36.0,
            "gpt_before_reset_min_weekly_percent": 40.0,
            "gemini_before_reset_hours": 36.0,
            "gemini_before_reset_min_weekly_percent": 40.0,
            "gemini_before_reset_min_5h_percent": 20.0,
            "gemini_upgrade_model": "carbon",
            "auto_restore_after_reset": True,
        }
        return cfg

    def _model_chats(self, win_model="gemini-4-neon", win_fam="gemini", alpha_model="nas/group/gpt-6-2-sol", alpha_fam="gpt"):
        return {
            "chats": [
                {"bot": "Win", "session_id": "l2-win", "title": "0.🧭主控：分析与规划，Neon", "agent": "antigravity" if win_fam == "gemini" else "codex", "model": win_model, "model_short": win_model, "family": win_fam, "busy": False},
                {"bot": "Alpha", "session_id": "l2-alpha", "title": "0.🧭主控：分析与规划，Sol", "agent": "codex" if alpha_fam == "gpt" else "antigravity", "model": alpha_model, "model_short": alpha_model, "family": alpha_fam, "busy": False},
            ]
        }

    def test_suggest_mode_gpt_pro_sprint_notifies_once_per_reset_cycle(self):
        cfg = self._base_cfg(mode="suggest")
        state = {"rescued": {}}
        quota = {
            "routing": {
                "decision": {"status": "ok", "provider": "gpt-sol", "sprint_active": True, "sprint_provider": "gpt-sol"},
                "dynamic_budget": {
                    "sprint_active": True,
                    "sprint_provider": "gpt-sol",
                    "sprint_reset_at": "2026-12-27T12:00:00Z",
                    "gpt-sol": {"hours_to_reset": 20.0, "remaining_percent": 65.0, "effective_reset_at": "2026-12-27T12:00:00Z"},
                },
            },
            "entries": [
                {"provider": "gpt-sol", "window": "weekly", "plan": "pro", "remaining_percent": 65.0, "reset_at": "2026-12-27T12:00:00Z", "status": "ok"},
                {"provider": "gpt-sol", "window": "5h", "plan": "pro", "remaining_percent": 80.0, "status": "ok"},
                {"provider": "gemini-neon", "window": "weekly", "remaining_percent": 70.0, "status": "ok"},
            ],
        }
        first = auto_patrol_rescue.evaluate_premium_upgrade(quota, cfg, self._model_chats(), state)
        self.assertEqual(len(first["needs_owner_items"]), 1)
        item = first["needs_owner_items"][0]
        self.assertEqual(item["category"], "premium_upgrade_suggestion")
        self.assertEqual(item["upgrade_model"], "astra")
        self.assertEqual(item["affected_count"], 2)
        self.assertEqual(first["auto_switchable"], [])

        # Same reset cycle -> deduplicated (no duplicate Needs you)
        second = auto_patrol_rescue.evaluate_premium_upgrade(quota, cfg, self._model_chats(), state)
        self.assertEqual(second["needs_owner_items"], [])

    def test_plus_plan_never_upgrades_to_astra_during_gpt_sprint(self):
        cfg = self._base_cfg(mode="auto", allowed_plans=["pro"])
        cfg["routing_policy"]["sol_allowed_plans"] = ["pro", "plus"]
        cfg["routing_policy"]["plus_disabled"] = False
        quota = {
            "routing": {
                "decision": {"status": "ok", "provider": "gpt-sol", "sprint_active": True, "sprint_provider": "gpt-sol"},
                "dynamic_budget": {
                    "sprint_active": True,
                    "sprint_provider": "gpt-sol",
                    "sprint_reset_at": "2026-12-27T12:00:00Z",
                    "gpt-sol": {"hours_to_reset": 12.0, "remaining_percent": 75.0, "effective_reset_at": "2026-12-27T12:00:00Z"},
                    "gemini-neon": {"hours_to_reset": 20.0, "remaining_percent": 60.0, "effective_reset_at": "2026-12-27T10:00:00Z"},
                },
            },
            "entries": [
                {"provider": "gpt-sol", "window": "weekly", "plan": "plus", "remaining_percent": 75.0, "reset_at": "2026-12-27T12:00:00Z", "status": "ok"},
                {"provider": "gpt-sol", "window": "5h", "plan": "plus", "remaining_percent": 90.0, "status": "ok"},
                {"provider": "gemini-neon", "window": "weekly", "remaining_percent": 60.0, "status": "ok"},
                {"provider": "gemini-neon", "window": "5h", "remaining_percent": 50.0, "status": "ok"},
            ],
        }
        res_plus = auto_patrol_rescue.evaluate_premium_upgrade(quota, cfg, self._model_chats(), {"rescued": {}})
        self.assertEqual(res_plus["auto_switchable"], [], "Plus 套餐在 GPT 冲刺期绝不升 Astra")
        self.assertEqual(res_plus["needs_owner_items"], [])

        # Same scenario with plan=pro -> upgrades to astra
        quota["entries"][0]["plan"] = "pro"
        quota["entries"][1]["plan"] = "pro"
        res_pro = auto_patrol_rescue.evaluate_premium_upgrade(quota, cfg, self._model_chats(), {"rescued": {}})
        self.assertTrue(len(res_pro["auto_switchable"]) >= 1)
        self.assertTrue(all(x["to_preset"] == "astra" and x["owner_approved"] is True for x in res_pro["auto_switchable"]))

    def test_gemini_near_reset_abundant_suggests_carbon_even_when_gpt_is_plus(self):
        cfg = self._base_cfg(mode="suggest", allowed_plans=["pro"])
        cfg["routing_policy"]["sol_allowed_plans"] = ["pro", "plus"]
        cfg["routing_policy"]["plus_disabled"] = False
        quota = {
            "routing": {
                "decision": {"status": "ok", "provider": "gemini-neon"},
                "dynamic_budget": {
                    "sprint_active": False,
                    "gemini-neon": {"hours_to_reset": 24.0, "remaining_percent": 55.0, "effective_reset_at": "2026-12-27T14:00:00Z"},
                    "gpt-sol": {"hours_to_reset": 100.0, "remaining_percent": 50.0, "effective_reset_at": "2026-12-30T14:00:00Z"},
                },
            },
            "entries": [
                {"provider": "gpt-sol", "window": "weekly", "plan": "plus", "remaining_percent": 50.0, "status": "ok"},
                {"provider": "gemini-neon", "window": "weekly", "tier": "20x", "remaining_percent": 55.0, "reset_at": "2026-12-27T14:00:00Z", "status": "ok"},
                {"provider": "gemini-neon", "window": "5h", "tier": "20x", "remaining_percent": 40.0, "status": "ok"},
            ],
        }
        res = auto_patrol_rescue.evaluate_premium_upgrade(quota, cfg, self._model_chats(), {"rescued": {}})
        self.assertEqual(len(res["needs_owner_items"]), 1)
        self.assertEqual(res["needs_owner_items"][0]["provider"], "gemini-neon")
        self.assertEqual(res["needs_owner_items"][0]["upgrade_model"], "carbon")
        self.assertEqual(res["needs_owner_items"][0]["affected_bots"], ["Win"])

    def test_auto_mode_gpt_sprint_chooses_astra_not_sol_and_restores_after_reset(self):
        cfg = self._base_cfg(mode="auto")
        sprint_quota = {
            "routing": {
                "decision": {"status": "ok", "provider": "gpt-sol", "sprint_active": True, "sprint_provider": "gpt-sol"},
                "dynamic_budget": {
                    "sprint_active": True,
                    "sprint_provider": "gpt-sol",
                    "sprint_reset_at": "2026-12-27T12:00:00Z",
                    "gpt-sol": {"hours_to_reset": 10.0, "remaining_percent": 70.0, "effective_reset_at": "2026-12-27T12:00:00Z"},
                },
            },
            "entries": [
                {"provider": "gpt-sol", "window": "weekly", "plan": "pro", "remaining_percent": 70.0, "status": "ok"},
                {"provider": "gpt-sol", "window": "5h", "plan": "pro", "remaining_percent": 90.0, "status": "ok"},
                {"provider": "gemini-neon", "window": "weekly", "remaining_percent": 50.0, "status": "ok"},
            ],
        }
        res_sprint = auto_patrol_rescue.classify_patrol(
            quota=sprint_quota,
            supervise={"issues": []},
            model_chats=self._model_chats(),
            failed_queues={"chats": []},
            state={"rescued": {}},
            config=cfg,
        )
        by_sid = {x["session_id"]: x for x in res_sprint["auto_switchable"]}
        self.assertEqual(by_sid["l2-win"]["to_preset"], "astra")
        self.assertTrue(by_sid["l2-win"]["owner_approved"])
        self.assertEqual(by_sid["l2-alpha"]["to_preset"], "astra")

        # After reset: l2-win on astra, l2-alpha on carbon -> both restore back to neon
        normal_quota = {
            "routing": {
                "decision": {"status": "ok", "provider": "gemini-neon"},
                "dynamic_budget": {
                    "sprint_active": False,
                    "gemini-neon": {"hours_to_reset": 150.0, "remaining_percent": 95.0, "effective_reset_at": "2027-01-02T00:00:00Z"},
                    "gpt-sol": {"hours_to_reset": 150.0, "remaining_percent": 95.0, "effective_reset_at": "2027-01-02T00:00:00Z"},
                },
            },
            "entries": [
                {"provider": "gemini-neon", "window": "weekly", "remaining_percent": 95.0, "status": "ok"},
                {"provider": "gemini-neon", "window": "5h", "remaining_percent": 95.0, "status": "ok"},
                {"provider": "gpt-sol", "window": "weekly", "plan": "pro", "remaining_percent": 95.0, "status": "ok"},
            ],
        }
        state = {
            "rescued": {},
            "sprint_switched": {
                "l2-win": {"bot": "Win", "to_preset": "astra"},
                "l2-alpha": {"bot": "Alpha", "to_preset": "carbon"},
            },
        }
        res_restore = auto_patrol_rescue.classify_patrol(
            quota=normal_quota,
            supervise={"issues": []},
            model_chats=self._model_chats(
                win_model="nas/group/gpt-6-3-astra", win_fam="gpt",
                alpha_model="gemini-4-carbon", alpha_fam="gemini",
            ),
            failed_queues={"chats": []},
            state=state,
            config=cfg,
        )
        restored = {x["session_id"]: x for x in res_restore["auto_switchable"]}
        self.assertEqual(restored["l2-win"]["to_preset"], "neon")
        self.assertTrue(restored["l2-win"]["restore_sprint"])
        self.assertEqual(restored["l2-alpha"]["to_preset"], "neon")
        self.assertTrue(restored["l2-alpha"]["restore_sprint"])

    def test_infer_plan_tier_matrix_and_overrides(self):
        cfg = self._base_cfg(mode="suggest")
        # Gemini tiers
        self.assertEqual(auto_patrol_rescue.infer_plan_tier("gemini-neon", {"tier": "20x"}, cfg), "20x")
        self.assertEqual(auto_patrol_rescue.infer_plan_tier("gemini-neon", {"tier": "ultra-20x"}, cfg), "20x")
        self.assertEqual(auto_patrol_rescue.infer_plan_tier("gemini-neon", {"tier": "5x"}, cfg), "5x")
        self.assertEqual(auto_patrol_rescue.infer_plan_tier("gemini-neon", {"tier": "ultra"}, cfg), "5x")
        self.assertEqual(auto_patrol_rescue.infer_plan_tier("gemini-neon", {"tier": "consumer"}, cfg), "standard")
        self.assertEqual(auto_patrol_rescue.infer_plan_tier("gemini-neon", {"tier": "2x"}, cfg), "standard")
        self.assertEqual(auto_patrol_rescue.infer_plan_tier("gemini-neon", {}, cfg), "standard")
        # GPT tiers
        self.assertEqual(auto_patrol_rescue.infer_plan_tier("gpt-sol", {"plan": "pro"}, cfg), "20x")
        self.assertEqual(auto_patrol_rescue.infer_plan_tier("gpt-sol", {"plan": "5x-pro"}, cfg), "5x")
        self.assertEqual(auto_patrol_rescue.infer_plan_tier("gpt-sol", {"plan": "plus"}, cfg), "standard")
        self.assertEqual(auto_patrol_rescue.infer_plan_tier("gpt-sol", {"plan": "free"}, cfg), "standard")
        self.assertEqual(auto_patrol_rescue.infer_plan_tier("gpt-sol", {}, cfg), "standard")
        # Explicit override wins
        cfg["premium_upgrade_policy"]["account_tier_overrides"] = {"gemini-neon": "5x", "gpt-sol": "standard"}
        self.assertEqual(auto_patrol_rescue.infer_plan_tier("gemini-neon", {"tier": "20x"}, cfg), "5x")
        self.assertEqual(auto_patrol_rescue.infer_plan_tier("gpt-sol", {"plan": "pro"}, cfg), "standard")

    def test_5x_tier_stricter_gate_and_selective_scope(self):
        cfg = self._base_cfg(mode="suggest")
        # 30h / 45% -> blocked for 5x (needs <=24h and >=50% and 5h >=25%)
        blocked_quota = {
            "routing": {
                "decision": {"status": "ok", "provider": "gemini-neon"},
                "dynamic_budget": {
                    "sprint_active": False,
                    "gemini-neon": {"hours_to_reset": 30.0, "remaining_percent": 45.0, "effective_reset_at": "2026-12-27T20:00:00Z"},
                },
            },
            "entries": [
                {"provider": "gemini-neon", "window": "weekly", "tier": "5x", "remaining_percent": 45.0, "status": "ok"},
                {"provider": "gemini-neon", "window": "5h", "tier": "5x", "remaining_percent": 30.0, "status": "ok"},
            ],
        }
        blocked = auto_patrol_rescue.evaluate_premium_upgrade(blocked_quota, cfg, self._model_chats(), {"rescued": {}})
        self.assertEqual(blocked["needs_owner_items"], [])

        # 20h / 55% / 5h 30% -> allowed with scope=selective_by_time
        ok_quota = {
            "routing": {
                "decision": {"status": "ok", "provider": "gemini-neon"},
                "dynamic_budget": {
                    "sprint_active": False,
                    "gemini-neon": {"hours_to_reset": 20.0, "remaining_percent": 55.0, "effective_reset_at": "2026-12-27T10:00:00Z"},
                },
            },
            "entries": [
                {"provider": "gemini-neon", "window": "weekly", "tier": "5x", "remaining_percent": 55.0, "status": "ok"},
                {"provider": "gemini-neon", "window": "5h", "tier": "5x", "remaining_percent": 30.0, "status": "ok"},
            ],
        }
        ok = auto_patrol_rescue.evaluate_premium_upgrade(ok_quota, cfg, self._model_chats(), {"rescued": {}})
        self.assertEqual(len(ok["needs_owner_items"]), 1)
        self.assertEqual(ok["needs_owner_items"][0]["plan_tier"], "5x")
        self.assertEqual(ok["needs_owner_items"][0]["scope"], "selective_by_time")
        self.assertIn("选择性切用", ok["needs_owner_items"][0]["reason"])

    def test_standard_tier_blocks_both_gemini_consumer_and_gpt_plus(self):
        cfg = self._base_cfg(mode="auto")
        cfg["routing_policy"]["sol_allowed_plans"] = ["pro", "plus"]
        cfg["routing_policy"]["plus_disabled"] = False
        quota = {
            "routing": {
                "decision": {"status": "ok", "provider": "gemini-neon"},
                "dynamic_budget": {
                    "sprint_active": False,
                    "gemini-neon": {"hours_to_reset": 10.0, "remaining_percent": 90.0, "effective_reset_at": "2026-12-27T01:00:00Z"},
                    "gpt-sol": {"hours_to_reset": 10.0, "remaining_percent": 90.0, "effective_reset_at": "2026-12-27T01:00:00Z"},
                },
            },
            "entries": [
                {"provider": "gemini-neon", "window": "weekly", "tier": "consumer", "remaining_percent": 90.0, "status": "ok"},
                {"provider": "gemini-neon", "window": "5h", "tier": "consumer", "remaining_percent": 90.0, "status": "ok"},
                {"provider": "gpt-sol", "window": "weekly", "plan": "plus", "remaining_percent": 90.0, "status": "ok"},
                {"provider": "gpt-sol", "window": "5h", "plan": "plus", "remaining_percent": 90.0, "status": "ok"},
            ],
        }
        res = auto_patrol_rescue.evaluate_premium_upgrade(quota, cfg, self._model_chats(), {"rescued": {}})
        self.assertEqual(res["auto_switchable"], [])
        self.assertEqual(res["needs_owner_items"], [])

    def test_manual_claude_analysis_chat_skipped_in_sprint_restore_and_double_exhausted(self):
        cfg = self._base_cfg(mode="auto")
        claude_chats = {
            "chats": [
                {
                    "bot": "Win",
                    "session_id": "l2-win",
                    "title": "0.🧭主控：分析与规划，Opus",
                    "agent": "claude",
                    "model": "claude-opus-5-6",
                    "model_short": "claude-opus-5-6 (high)",
                    "family": "claude",
                    "busy": False,
                }
            ]
        }
        sprint_quota = {
            "routing": {
                "decision": {"status": "ok", "provider": "gpt-sol", "sprint_active": True, "sprint_provider": "gpt-sol"},
                "dynamic_budget": {
                    "sprint_active": True,
                    "sprint_provider": "gpt-sol",
                    "sprint_reset_at": "2026-12-27T12:00:00Z",
                    "gpt-sol": {"hours_to_reset": 10.0, "remaining_percent": 70.0, "effective_reset_at": "2026-12-27T12:00:00Z"},
                },
            },
            "entries": [
                {"provider": "gpt-sol", "window": "weekly", "plan": "pro", "remaining_percent": 70.0, "status": "ok"},
                {"provider": "gpt-sol", "window": "5h", "plan": "pro", "remaining_percent": 90.0, "status": "ok"},
                {"provider": "gemini-neon", "window": "weekly", "remaining_percent": 50.0, "status": "ok"},
            ],
        }
        res_sprint = auto_patrol_rescue.classify_patrol(
            quota=sprint_quota,
            supervise={"issues": []},
            model_chats=claude_chats,
            failed_queues={"chats": []},
            state={"rescued": {}, "sprint_switched": {"l2-win": {"bot": "Win", "to_preset": "sol"}}},
            config=cfg,
        )
        self.assertEqual(res_sprint["auto_switchable"], [])

        # Double exhausted: Gemini and GPT both below threshold -> NEVER auto-fallback to Claude
        exhausted_quota = {
            "routing": {"decision": {"status": "owner_decision_required", "reason": "both_below"}},
            "entries": [
                {"provider": "gemini-neon", "window": "weekly", "remaining_percent": 1.0, "status": "ok"},
                {"provider": "gpt-sol", "window": "weekly", "plan": "pro", "remaining_percent": 1.0, "status": "ok"},
            ],
        }
        gemini_chat = {
            "chats": [
                {
                    "bot": "Alpha",
                    "session_id": "s-alpha",
                    "title": "0.🧭主控：分析与规划，Neon",
                    "is_home": True,
                    "agent": "antigravity",
                    "model": "gemini-4-neon",
                    "model_short": "gemini-4-neon (high)",
                    "family": "gemini",
                    "busy": False,
                }
            ]
        }
        res_exh = auto_patrol_rescue.classify_patrol(
            quota=exhausted_quota,
            supervise={"issues": []},
            model_chats=gemini_chat,
            failed_queues={"chats": []},
            state={"rescued": {}},
            config=cfg,
        )
        self.assertEqual(res_exh["auto_switchable"], [])
        self.assertEqual(len(res_exh["needs_owner_items"]), 1)
        self.assertEqual(res_exh["needs_owner_items"][0]["category"], "both_quotas_below_threshold")

    def test_quiet_hours_helper_overnight_window(self):
        from datetime import datetime, timezone, timedelta

        tz_sh = timezone(timedelta(hours=8))
        self.assertTrue(auto_patrol_rescue.is_in_quiet_hours(datetime(2026, 12, 28, 23, 30, tzinfo=tz_sh)))
        self.assertTrue(auto_patrol_rescue.is_in_quiet_hours(datetime(2026, 12, 29, 5, 26, tzinfo=tz_sh)))
        self.assertTrue(auto_patrol_rescue.is_in_quiet_hours(datetime(2026, 12, 29, 8, 29, tzinfo=tz_sh)))
        self.assertFalse(auto_patrol_rescue.is_in_quiet_hours(datetime(2026, 12, 29, 8, 30, tzinfo=tz_sh)))
        self.assertFalse(auto_patrol_rescue.is_in_quiet_hours(datetime(2026, 12, 28, 9, 0, tzinfo=tz_sh)))
        self.assertFalse(auto_patrol_rescue.is_in_quiet_hours(datetime(2026, 12, 28, 20, 57, tzinfo=tz_sh)))
        self.assertFalse(auto_patrol_rescue.is_in_quiet_hours(datetime(2026, 12, 28, 22, 59, tzinfo=tz_sh)))

    def test_resolve_reminder_stage_two_stage_and_cutoff(self):
        self.assertIsNone(auto_patrol_rescue.resolve_reminder_stage(30.0, (24, 12), 4.0))
        self.assertEqual(auto_patrol_rescue.resolve_reminder_stage(32.0, (24, 12), 4.0, sprint_active=True), "sprint_early")
        self.assertIsNone(auto_patrol_rescue.resolve_reminder_stage(50.0, (24, 12), 4.0, sprint_active=True))
        self.assertEqual(auto_patrol_rescue.resolve_reminder_stage(28.0, (24, 12), 4.0), "t24h")
        self.assertEqual(auto_patrol_rescue.resolve_reminder_stage(23.95, (24, 12), 4.0), "t24h")
        self.assertEqual(auto_patrol_rescue.resolve_reminder_stage(18.0, (24, 12), 4.0), "t24h")
        self.assertEqual(auto_patrol_rescue.resolve_reminder_stage(17.99, (24, 12), 4.0), "t12h")
        self.assertEqual(auto_patrol_rescue.resolve_reminder_stage(12.0, (24, 12), 4.0), "t12h")
        self.assertEqual(auto_patrol_rescue.resolve_reminder_stage(4.0, (24, 12), 4.0), "t12h")
        self.assertIsNone(auto_patrol_rescue.resolve_reminder_stage(3.5, (24, 12), 4.0))
        self.assertIsNone(auto_patrol_rescue.resolve_reminder_stage(0.6, (24, 12), 4.0))

    def test_reminder_schedule_t24h_t12h_quiet_and_late_skip(self):
        from datetime import datetime, timezone, timedelta

        tz_sh = timezone(timedelta(hours=8))
        reset_dt = datetime(2026, 12, 29, 8, 57, tzinfo=tz_sh)
        reset_iso = reset_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        cfg = self._base_cfg(mode="suggest")
        cfg["premium_upgrade_policy"]["reminder_schedule"] = {
            "timezone": "Asia/Shanghai",
            "advance_hours": [24, 12],
            "quiet_hours_start": "23:00",
            "quiet_hours_end": "08:30",
            "min_hours_to_notify": 4.0,
        }
        state = {"rescued": {}}

        def _make_quota(now_dt):
            hrs = round((reset_dt - now_dt).total_seconds() / 3600.0, 2)
            return {
                "routing": {
                    "decision": {"status": "ok", "provider": "gemini-neon"},
                    "dynamic_budget": {
                        "sprint_active": False,
                        "gemini-neon": {
                            "hours_to_reset": hrs,
                            "remaining_percent": 60.0,
                            "effective_reset_at": reset_iso,
                        },
                    },
                },
                "entries": [
                    {"provider": "gemini-neon", "window": "weekly", "tier": "20x", "remaining_percent": 60.0, "reset_at": reset_iso, "status": "ok"},
                    {"provider": "gemini-neon", "window": "5h", "tier": "20x", "remaining_percent": 50.0, "status": "ok"},
                ],
            }

        # 1) Previous day 09:00 CST (~23.95h before reset) -> t24h fires
        t24_now = datetime(2026, 12, 28, 9, 0, tzinfo=tz_sh)
        r1 = auto_patrol_rescue.evaluate_premium_upgrade(_make_quota(t24_now), cfg, self._model_chats(), state, now=t24_now)
        self.assertEqual(len(r1["needs_owner_items"]), 1)
        self.assertEqual(r1["needs_owner_items"][0]["reminder_stage"], "t24h")
        self.assertIn("[T-24h 提前提醒]", r1["needs_owner_items"][0]["title"])
        self.assertTrue(r1["needs_owner_items"][0]["dedup_key"].endswith(":t24h"))

        # Repeating inside t24h -> deduplicated
        r1_dup = auto_patrol_rescue.evaluate_premium_upgrade(_make_quota(t24_now), cfg, self._model_chats(), state, now=t24_now)
        self.assertEqual(r1_dup["needs_owner_items"], [])

        # 2) Previous day 20:27 CST (12.5h before reset, >12h auto-sprint cutoff) -> t12h reminder fires independently
        t12_now = datetime(2026, 12, 28, 20, 27, tzinfo=tz_sh)
        r2 = auto_patrol_rescue.evaluate_premium_upgrade(_make_quota(t12_now), cfg, self._model_chats(), state, now=t12_now)
        self.assertEqual(len(r2["needs_owner_items"]), 1)
        self.assertEqual(r2["needs_owner_items"][0]["reminder_stage"], "t12h")
        self.assertIn("[T-12h 晚间提醒]", r2["needs_owner_items"][0]["title"])
        self.assertTrue(r2["needs_owner_items"][0]["dedup_key"].endswith(":t12h"))

        # 2b) Previous day 21:00 CST (11.95h <= 12h) -> auto-upgrades directly without Needs you!
        t_auto_now = datetime(2026, 12, 28, 21, 0, tzinfo=tz_sh)
        r_auto = auto_patrol_rescue.evaluate_premium_upgrade(_make_quota(t_auto_now), cfg, self._model_chats(), state, now=t_auto_now)
        self.assertEqual(r_auto["needs_owner_items"], [])
        self.assertTrue(len(r_auto["auto_switchable"]) >= 1)
        self.assertTrue(all(x["to_preset"] == "carbon" and x["owner_approved"] is True for x in r_auto["auto_switchable"]))

        # 3) Quiet hours 23:30 CST & 05:26 CST -> outside <=12h auto-sprint check with >12h quiet check
        fresh_state = {"rescued": {}}
        q1_now = datetime(2026, 12, 28, 23, 30, tzinfo=tz_sh)
        q1_quota = _make_quota(q1_now)
        # Simulate >12h (13h) during quiet hours so we verify quiet-hours deferral for reminders
        q1_quota["routing"]["dynamic_budget"]["gemini-neon"]["hours_to_reset"] = 13.0
        rq1 = auto_patrol_rescue.evaluate_premium_upgrade(q1_quota, cfg, self._model_chats(), fresh_state, now=q1_now)
        self.assertEqual(rq1["needs_owner_items"], [])
        self.assertEqual(rq1["skipped"][0]["reason"], "quiet_hours_deferred")

        q2_now = datetime(2026, 12, 29, 5, 26, tzinfo=tz_sh)
        q2_quota = _make_quota(q2_now)
        q2_quota["routing"]["dynamic_budget"]["gemini-neon"]["hours_to_reset"] = 13.0
        rq2 = auto_patrol_rescue.evaluate_premium_upgrade(q2_quota, cfg, self._model_chats(), fresh_state, now=q2_now)
        self.assertEqual(rq2["needs_owner_items"], [])
        self.assertEqual(rq2["skipped"][0]["reason"], "quiet_hours_deferred")

        # 4) After wake-up 08:30 CST (0.45h left, <4h) -> verify reminder skip when countdown auto-sprint is disabled via low weekly rem
        late_now = datetime(2026, 12, 29, 8, 30, tzinfo=tz_sh)
        late_quota = _make_quota(late_now)
        late_quota["routing"]["dynamic_budget"]["gemini-neon"]["hours_to_reset"] = 3.0
        late_quota["entries"][0]["remaining_percent"] = 0.5  # below 1% sprint floor -> no auto-sprint
        late_quota["routing"]["dynamic_budget"]["gemini-neon"]["remaining_percent"] = 0.5
        rlate = auto_patrol_rescue.evaluate_premium_upgrade(late_quota, cfg, self._model_chats(), fresh_state, now=late_now)
        self.assertEqual(rlate["needs_owner_items"], [])
        self.assertEqual(rlate["auto_switchable"], [])

        # Also 08:23 CST in quiet hours (>12h) is caught by quiet hours
        late_q = datetime(2026, 12, 29, 8, 23, tzinfo=tz_sh)
        lq_quota = _make_quota(late_q)
        lq_quota["routing"]["dynamic_budget"]["gemini-neon"]["hours_to_reset"] = 13.0
        rlq = auto_patrol_rescue.evaluate_premium_upgrade(lq_quota, cfg, self._model_chats(), fresh_state, now=late_q)
        self.assertEqual(rlq["needs_owner_items"], [])
        self.assertEqual(rlq["skipped"][0]["reason"], "quiet_hours_deferred")

    def test_countdown_12h_auto_upgrade_20x_simultaneous_and_standard_blocked(self):
        cfg = self._base_cfg(mode="suggest")
        cfg["analysis_chats"] = {}
        cfg["analysis_chats_by_vendor"] = {
            "Win": {
                "agy": {"session_id": "sid-win-agy", "title": "💎agy主控", "vendor": "agy"},
                "codex": {"session_id": "sid-win-codex", "title": "🧭gpt主控", "vendor": "codex"},
            }
        }
        chats = {
            "chats": [
                {"bot": "Win", "session_id": "sid-win-agy", "title": "💎agy主控", "agent": "antigravity", "model": "gemini-4-neon", "model_short": "neon", "family": "gemini", "busy": False},
                {"bot": "Win", "session_id": "sid-win-codex", "title": "🧭gpt主控", "agent": "codex", "model": "nas/group/gpt-6-2-sol", "model_short": "sol", "family": "gpt", "busy": False},
            ]
        }

        # 1) Single-side GPT 10h countdown (20x) -> auto-upgrade codex controller to astra even in mode=suggest
        quota_gpt = {
            "routing": {
                "decision": {"status": "ok", "provider": "gpt-sol", "reason": "sol_countdown_auto_sprint", "sprint_active": True, "sprint_provider": "gpt-sol"},
                "dynamic_budget": {
                    "sprint_active": True,
                    "sprint_provider": "gpt-sol",
                    "countdown_auto_sprint": True,
                    "simultaneous_reset": False,
                    "gemini-neon": {"hours_to_reset": 100.0, "remaining_percent": 60.0, "countdown_auto_sprint": False},
                    "gpt-sol": {"hours_to_reset": 10.0, "remaining_percent": 30.0, "countdown_auto_sprint": True},
                },
            },
            "entries": [
                {"provider": "gemini-neon", "window": "weekly", "tier": "20x", "remaining_percent": 60.0, "status": "ok"},
                {"provider": "gemini-neon", "window": "5h", "tier": "20x", "remaining_percent": 50.0, "status": "ok"},
                {"provider": "gpt-sol", "window": "weekly", "plan": "pro", "remaining_percent": 30.0, "status": "ok"},
                {"provider": "gpt-sol", "window": "5h", "plan": "pro", "remaining_percent": 40.0, "status": "ok"},
            ],
        }
        r_gpt = auto_patrol_rescue.evaluate_premium_upgrade(quota_gpt, cfg, chats, {"rescued": {}})
        self.assertEqual(len(r_gpt["auto_switchable"]), 1)
        self.assertEqual(r_gpt["auto_switchable"][0]["session_id"], "sid-win-codex")
        self.assertEqual(r_gpt["auto_switchable"][0]["to_preset"], "astra")
        self.assertTrue(r_gpt["auto_switchable"][0]["owner_approved"])
        self.assertEqual(r_gpt["needs_owner_items"], [])

        # 2) Simultaneous reset (Gemini 10h, GPT 11h, 20x) -> BOTH upgrade within their own bases (Carbon + Astra), no cross-switch
        quota_sim = {
            "routing": {
                "decision": {"status": "ok", "provider": "gemini-neon", "sprint_active": True, "sprint_provider": "both", "simultaneous_reset": True},
                "dynamic_budget": {
                    "sprint_active": True,
                    "sprint_provider": "both",
                    "countdown_auto_sprint": True,
                    "simultaneous_reset": True,
                    "gemini-neon": {"hours_to_reset": 10.0, "remaining_percent": 40.0, "countdown_auto_sprint": True},
                    "gpt-sol": {"hours_to_reset": 11.0, "remaining_percent": 30.0, "countdown_auto_sprint": True},
                },
            },
            "entries": quota_gpt["entries"],
        }
        r_sim = auto_patrol_rescue.evaluate_premium_upgrade(quota_sim, cfg, chats, {"rescued": {}})
        by_sid = {x["session_id"]: x for x in r_sim["auto_switchable"]}
        self.assertEqual(set(by_sid.keys()), {"sid-win-agy", "sid-win-codex"})
        self.assertEqual(by_sid["sid-win-agy"]["to_preset"], "carbon")
        self.assertEqual(by_sid["sid-win-codex"]["to_preset"], "astra")

        # 3) Standard ($20+$20) tier <=12h countdown -> NEVER upgrades to Astra or Carbon
        cfg_std = self._base_cfg(mode="suggest", allowed_plans=["pro", "plus"])
        cfg_std["analysis_chats"] = {}
        cfg_std["analysis_chats_by_vendor"] = cfg["analysis_chats_by_vendor"]
        quota_std = json.loads(json.dumps(quota_sim))
        for e in quota_std["entries"]:
            if e["provider"] == "gemini-neon":
                e["tier"] = "consumer"
            if e["provider"] == "gpt-sol":
                e["plan"] = "plus"
        r_std = auto_patrol_rescue.evaluate_premium_upgrade(quota_std, cfg_std, chats, {"rescued": {}})
        self.assertEqual(r_std["auto_switchable"], [])
        self.assertEqual(r_std["needs_owner_items"], [])


class DualBaseVendorLockPatrolTests(unittest.TestCase):
    """30m 巡查绝不对 analysis_chats_by_vendor 中的底座锁定主控做跨底座切换（允许同底座升级）。"""

    def test_final_sprint_rechecks_idle_same_vendor_and_restores_one_provider_at_a_time(self):
        now = datetime(2026, 12, 29, 16, tzinfo=timezone.utc)
        cfg = {
            "premium_upgrade_policy": {
                "mode": "suggest", "final_sprint_checkpoints_hours": [6, 3],
                "account_tier_overrides": {"gemini-neon": "5x", "gpt-sol": "20x"},
                "reminder_schedule": {"timezone": "Asia/Shanghai", "quiet_hours_start": "23:00"},
            },
            "analysis_chats_by_vendor": {"Win": {"agy": {"session_id": "agy"}, "codex": {"session_id": "gpt"}}},
            "analysis_chats": {"Other": {"session_id": "legacy"}},
        }
        chats = {"chats": [
            {"session_id": "agy", "bot": "Win", "title": "agy", "agent": "antigravity", "family": "gemini", "model": "gemini-neon", "busy": True},
            {"session_id": "gpt", "bot": "Win", "title": "gpt", "agent": "codex", "family": "gpt", "model": "gpt-sol"},
            {"session_id": "legacy", "bot": "Win", "title": "legacy", "agent": "codex", "family": "gpt", "model": "gpt-sol"},
        ]}
        reset_times = {"gpt-sol": "2026-12-29T22:00:00Z", "gemini-neon": "2026-12-29T22:20:00Z"}
        budget = {"sprint_active": True, "sprint_provider": "gpt-sol",
                  "gpt-sol": {"hours_to_reset": 6, "effective_reset_at": reset_times["gpt-sol"]},
                  "gemini-neon": {"hours_to_reset": 6, "effective_reset_at": reset_times["gemini-neon"]}}
        quota = {"routing": {"decision": {"provider": "gpt-sol"}, "dynamic_budget": budget},
                 "entries": [
                     {"provider": provider, "window": window, "status": "ok", "remaining_percent": 10,
                      "plan": "pro"} for provider in reset_times for window in ("weekly", "5h")
                 ]}
        first = auto_patrol_rescue.evaluate_premium_upgrade(quota, cfg, chats, {}, now=now)
        self.assertEqual([(x["session_id"], x["to_preset"], x["final_sprint_checkpoint_hours"])
                          for x in first["auto_switchable"]], [("gpt", "astra", 6)])
        self.assertEqual(first["needs_owner_items"], [])

        chats["chats"][0]["busy"] = False
        chats["chats"][1]["model"] = "gpt-astra"
        budget["gpt-sol"]["hours_to_reset"] = 2.5
        budget["gemini-neon"]["hours_to_reset"] = 3
        last = auto_patrol_rescue.evaluate_premium_upgrade(quota, cfg, chats, {}, now=now + timedelta(hours=3))
        self.assertEqual([(x["session_id"], x["to_preset"], x["final_sprint_checkpoint_hours"])
                          for x in last["auto_switchable"]], [("agy", "carbon", 3)])
        self.assertEqual(last["needs_owner_items"], [])

        for remaining in (2, None):
            quota["entries"][-1]["remaining_percent"] = remaining
            gated = auto_patrol_rescue.evaluate_premium_upgrade(quota, cfg, chats, {}, now=now)
            self.assertEqual(gated["auto_switchable"], [])
        quota["entries"][-1]["remaining_percent"] = 10
        cfg["premium_upgrade_policy"]["account_tier_overrides"]["gemini-neon"] = "standard"
        cfg["premium_upgrade_policy"]["plan_tiers"] = {"standard": {"allow_upgrade": True}}
        standard = auto_patrol_rescue.evaluate_premium_upgrade(quota, cfg, chats, {}, now=now)
        self.assertEqual(standard["auto_switchable"], [])

        chats["chats"][0]["model"] = "gemini-carbon"
        state = {"sprint_switched": {
            "gpt": {"bot": "Win", "sprint_provider": "gpt-sol", "sprint_reset_at": reset_times["gpt-sol"]},
            "agy": {"bot": "Win", "sprint_provider": "gemini-neon", "sprint_reset_at": reset_times["gemini-neon"]},
        }}
        budget.update(sprint_provider="gemini-neon")
        budget["gpt-sol"] = {"hours_to_reset": 167, "effective_reset_at": "2027-01-05T22:00:00Z"}
        budget["gemini-neon"]["hours_to_reset"] = 0.15
        restored = auto_patrol_rescue.classify_patrol(
            quota=quota, config=cfg, model_chats=chats, state=state, supervise={}, failed_queues={},
            now=now + timedelta(hours=6, minutes=10),
        )
        self.assertEqual([(x["session_id"], x["to_preset"]) for x in restored["auto_switchable"]
                          if x.get("restore_sprint")], [("gpt", "sol")])

    def test_sprint_and_premium_upgrade_respect_vendor_lock(self):
        cfg = json.loads(
            (Path(auto_patrol_rescue.__file__).resolve().parent / "config.example.json").read_text(encoding="utf-8")
        )
        cfg["premium_upgrade_policy"] = {
            "mode": "auto",
            "gpt_direct_reset_upgrade_model": "astra",
            "gemini_upgrade_model": "carbon",
            "auto_restore_after_reset": True,
        }
        cfg["analysis_chats"] = {
            "Demo": {"session_id": "sid-agy", "title": "💎agy主控"}
        }
        cfg["analysis_chats_by_vendor"] = {
            "Demo": {
                "agy": {"session_id": "sid-agy", "title": "💎agy主控"},
                "codex": {"session_id": "sid-codex", "title": "🧭gpt主控"},
            }
        }
        model_chats = {
            "chats": [
                {
                    "bot": "Demo",
                    "session_id": "sid-agy",
                    "title": "💎agy主控",
                    "agent": "antigravity",
                    "family": "gemini",
                    "model": "gemini-4-neon",
                    "model_short": "neon",
                    "busy": False,
                },
                {
                    "bot": "Demo",
                    "session_id": "sid-codex",
                    "title": "🧭gpt主控",
                    "agent": "codex",
                    "family": "gpt",
                    "model": "nas/group/gpt-6-2-sol",
                    "model_short": "sol",
                    "busy": False,
                },
            ]
        }
        quota = {
            "entries": [
                {"provider": "gpt-sol", "window": "weekly", "plan": "pro", "status": "ok", "remaining_percent": 60.0, "reset_at": "2026-12-30T00:00:00Z"},
                {"provider": "gpt-sol", "window": "5h", "plan": "pro", "status": "ok", "remaining_percent": 80.0},
                {"provider": "gemini-neon", "window": "weekly", "status": "ok", "remaining_percent": 50.0, "reset_at": "2027-01-01T00:00:00Z"},
                {"provider": "gemini-neon", "window": "5h", "status": "ok", "remaining_percent": 80.0},
            ],
            "routing": {
                "decision": {"status": "ok", "provider": "gpt-sol", "sprint_active": True, "sprint_provider": "gpt-sol"},
                "dynamic_budget": {
                    "sprint_active": True,
                    "sprint_provider": "gpt-sol",
                    "sprint_reset_at": "2026-12-30T00:00:00Z",
                    "gpt-sol": {"hours_to_reset": 12.0, "remaining_percent": 60.0, "dynamic_floor": 1.0},
                    "gemini-neon": {"hours_to_reset": 48.0, "remaining_percent": 50.0, "dynamic_floor": 6.0},
                },
            },
        }
        res = auto_patrol_rescue.classify_patrol(
            quota=quota,
            supervise={"issues": [], "failures": []},
            model_chats=model_chats,
            failed_queues={"chats": []},
            state={"rescued": {}, "sprint_switched": {}},
            config=cfg,
            now=datetime(2026, 12, 29, 10, 0, tzinfo=timezone.utc),
        )
        by_sid = {x["session_id"]: x for x in res["auto_switchable"]}
        self.assertNotIn("sid-agy", by_sid, "💎agy主控 绝不能被冲刺或升档切到 Codex Sol/Astra")
        self.assertIn("sid-codex", by_sid, "🧭gpt主控 同底座升级 Sol->Astra 仍正常允许")
        self.assertEqual(by_sid["sid-codex"]["to_preset"], "astra")

    def test_classify_patrol_blocks_agy_503_cross_vendor_switch(self):
        cfg = {
            "analysis_chats_by_vendor": {
                "Demo": {"agy": {"session_id": "sid-agy", "title": "💎agy主控"}}
            },
            "premium_upgrade_policy": {"mode": "off"},
        }
        quota = {
            "agy": {"usage": {"status": "failed"}},
            "entries": [
                {"provider": "gpt-sol", "plan": "pro", "window": "weekly", "status": "ok", "remaining_percent": 60.0},
            ],
            "routing": {
                "threshold_percent": 10.0,
                "decision": {"status": "ok", "provider": "gpt-sol", "plan": "pro"},
                "dynamic_budget": {
                    "gemini-neon": {"remaining_percent": 50.0, "dynamic_floor": 10.0, "budget_tier": "abundant"},
                    "gpt-sol": {"remaining_percent": 60.0, "dynamic_floor": 10.0, "budget_tier": "abundant"},
                },
            },
        }
        supervise = {
            "issues": [
                {
                    "kind": "model_or_quota_failure",
                    "bot": "Demo",
                    "chat_id": "sid-agy",
                    "title": "💎agy主控",
                    "failure_subtype": "agy_transient_model_key",
                    "snippet": "failed to construct executor: unknown model key MODEL_PLACEHOLDER_M532: model not found",
                }
            ]
        }
        model_chats = {
            "chats": [
                {
                    "bot": "Demo",
                    "session_id": "sid-agy",
                    "title": "💎agy主控",
                    "agent": "antigravity",
                    "model": "gemini-neon",
                    "model_short": "neon",
                    "family": "gemini",
                    "busy": False,
                }
            ]
        }
        res = auto_patrol_rescue.classify_patrol(
            quota=quota,
            model_chats=model_chats,
            failed_queues={"chats": []},
            supervise=supervise,
            config=cfg,
            state={},
            automations=[],
            now=datetime(2026, 12, 29, 10, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(res["auto_switchable"], [])
        cats = [i["category"] for i in res["needs_owner_items"]]
        self.assertIn("vendor_locked_cross_switch_blocked", cats)


class TestOrdersLedgerAndReceiptEnvelope(unittest.TestCase):
    def test_parse_receipt_json_defaults_conservative(self):
        parsed = auto_patrol_rescue.parse_receipt_json(
            'done safely\nRECEIPT_JSON: {"delivery":"rolled_back","recoverable":false,"owner":"infra"}'
        )
        self.assertTrue(parsed["parsed"])
        self.assertEqual(parsed["delivery"], "rolled_back")
        self.assertFalse(parsed["recoverable"])
        self.assertEqual(parsed["owner"], "infra")

        missing = auto_patrol_rescue.parse_receipt_json("plain failure without envelope")
        self.assertFalse(missing["parsed"])
        self.assertFalse(missing["recoverable"])
        self.assertEqual(missing["delivery"], "unknown")
        self.assertEqual(missing["owner"], "unknown")

        bad = auto_patrol_rescue.parse_receipt_json('RECEIPT_JSON: {not json}')
        self.assertFalse(bad["parsed"])
        self.assertFalse(bad["recoverable"])

    def test_reconcile_orders_ledger_terminal_and_unknown(self):
        now = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "orders-live.json"
            ledger.write_text(
                json.dumps(
                    {
                        "updated_at": now.isoformat(),
                        "orders": [
                            {"dispatch_id": "ctx_ok", "status": "dispatched", "launched_at": "2027-01-01T11:30:00+00:00"},
                            {"dispatch_id": "ctx_fail", "status": "dispatched", "launched_at": "2027-01-01T11:30:00+00:00"},
                            {"dispatch_id": "ctx_old_missing", "status": "dispatched", "launched_at": "2027-01-01T08:00:00+00:00"},
                            {"dispatch_id": "ctx_recent_missing", "status": "dispatched", "launched_at": "2027-01-01T11:50:00+00:00"},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            workers = [
                {
                    "dispatchId": "ctx_ok",
                    "state": "succeeded",
                    "outcome": "succeeded",
                    "completedAt": "2027-01-01T11:45:00+00:00",
                    "summary": 'all good\nRECEIPT_JSON: {"delivery":"completed","recoverable":false,"owner":"worker"}',
                },
                {
                    "dispatchId": "ctx_fail",
                    "state": "failed",
                    "outcome": "failed",
                    "completedAt": "2027-01-01T11:40:00+00:00",
                },
            ]
            summary = auto_patrol_rescue.reconcile_orders_ledger(workers, ledger_path=ledger, now=now)
            self.assertIsNone(summary["warning"])
            self.assertEqual(summary["updated"], 3)
            data = json.loads(ledger.read_text(encoding="utf-8"))
            by_id = {row["dispatch_id"]: row for row in data["orders"]}
            self.assertEqual(by_id["ctx_ok"]["status"], "succeeded")
            self.assertEqual(by_id["ctx_ok"]["receipt"]["delivery"], "completed")
            self.assertEqual(by_id["ctx_fail"]["status"], "failed")
            self.assertEqual(by_id["ctx_old_missing"]["status"], "unknown")
            self.assertEqual(by_id["ctx_recent_missing"]["status"], "dispatched")

    def test_reconcile_orders_ledger_corrupt_json_warns_without_raising(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "orders-live.json"
            ledger.write_text("{corrupt", encoding="utf-8")
            summary = auto_patrol_rescue.reconcile_orders_ledger([], ledger_path=ledger)
            self.assertIn("解析失败", summary["warning"])


if __name__ == "__main__":
    unittest.main()


class HomeSwitchExemptionTests(unittest.TestCase):
    def test_home_is_never_switched_for_quota_sprint_or_restore(self):
        cfg = copy.deepcopy(quota_router.load_config())
        cfg["analysis_chats"] = {"Test": {"session_id": "home"}, "Other": {"session_id": "analysis"}}
        cfg["analysis_chats_by_vendor"] = {}
        cfg["premium_upgrade_policy"] = {"mode": "off"}
        chats = {"chats": [
            {"bot": "Test", "session_id": "home", "title": "renamed", "is_home": True,
             "family": "gemini", "agent": "antigravity", "model": "gemini-helium", "busy": False},
            {"bot": "Other", "session_id": "analysis", "title": "analysis", "is_home": False,
             "family": "gemini", "agent": "antigravity", "model": "gemini-neon", "busy": False},
        ]}
        for weekly, short, sprint, previous in [(7, 40, False, False), (80, 1, False, False),
                                               (80, 40, True, False), (80, 40, False, True)]:
            with self.subTest(weekly=weekly, short=short, sprint=sprint, previous=previous):
                quota = {"routing": {"decision": {"status": "ok", "provider": "gpt-sol"},
                                     "dynamic_budget": {"sprint_active": sprint, "sprint_provider": "gpt-sol"}},
                         "entries": [{"provider": "gemini-neon", "window": "weekly", "remaining_percent": weekly},
                                     {"provider": "gemini-neon", "window": "5h", "remaining_percent": short, "status": "ok"},
                                     {"provider": "gpt-sol", "window": "weekly", "remaining_percent": 80, "plan": "pro"}]}
                state = {"rescued": {}}
                if previous:
                    state["sprint_switched"] = {"home": {"bot": "Test", "to_preset": "sol"}}
                result = auto_patrol_rescue.classify_patrol(quota=quota, supervise={"issues": []},
                    model_chats=chats, failed_queues={"chats": []}, state=state, config=cfg)
                self.assertNotIn("home", [x["session_id"] for x in result["auto_switchable"]])
                if weekly == 7 or short == 1:
                    self.assertIn("analysis", [x["session_id"] for x in result["auto_switchable"]])
                self.assertNotIn("home_lightweight_fallbacks", state)

    def test_failure_path_cannot_switch_home(self):
        cfg = copy.deepcopy(quota_router.load_config())
        quota = {"routing": {"decision": {"status": "ok", "provider": "gpt-sol"}},
                 "entries": [{"provider": "gemini-neon", "window": "weekly", "remaining_percent": 7}]}
        chat = {"bot": "Test", "session_id": "home", "title": "renamed", "is_home": True,
                "family": "gemini", "agent": "antigravity", "model": "gemini-helium", "busy": False}
        issue = {"kind": "model_or_quota_failure", "bot": "Test", "chat_id": "home", "snippet": "429 quota"}
        result = auto_patrol_rescue.classify_patrol(quota=quota, supervise={"issues": [issue]},
            model_chats={"chats": [chat]}, failed_queues={"chats": []}, state={"rescued": {}}, config=cfg)
        self.assertEqual(result["auto_switchable"], [])


class UnknownFailureAlertDedupTests(unittest.TestCase):
    def _make_inputs(self, snippet: str, last_activity_at: int):
        cfg = copy.deepcopy(quota_router.load_config())
        cfg["analysis_chats"] = {"Prism": {"session_id": "4b8aac4c-0f62-4d35-9b1d-d6c47b8f9e68"}}
        cfg["analysis_chats_by_vendor"] = {}
        cfg["premium_upgrade_policy"] = {"mode": "off"}
        quota = {
            "routing": {"decision": {"status": "ok", "provider": "gemini-neon"}},
            "entries": [
                {"provider": "gemini-neon", "window": "weekly", "remaining_percent": 95.5, "status": "ok"},
                {"provider": "gemini-neon", "window": "5h", "remaining_percent": 81.6, "status": "ok"},
                {"provider": "gpt-sol", "window": "weekly", "remaining_percent": 80.0, "plan": "pro", "status": "ok"},
            ],
        }
        chat = {
            "bot": "Prism",
            "session_id": "4b8aac4c-0f62-4d35-9b1d-d6c47b8f9e68",
            "title": "Home",
            "is_home": True,
            "family": "gemini",
            "agent": "antigravity",
            "model": "gemini-helium",
            "model_short": "gemini-helium (medium)",
            "busy": False,
        }
        issue = {
            "kind": "model_or_quota_failure",
            "bot": "Prism",
            "chat_id": "4b8aac4c-0f62-4d35-9b1d-d6c47b8f9e68",
            "title": "Home",
            "error_source": "trailing_error_entry",
            "snippet": snippet,
            "last_activity_at": last_activity_at,
        }
        return cfg, quota, {"chats": [chat]}, {"issues": [issue]}

    def test_first_alert_execute_persists_then_dedups_and_realerts_on_change(self):
        sid = "4b8aac4c-0f62-4d35-9b1d-d6c47b8f9e68"
        snippet = "⚠ There was a network issue connecting to the server, please try again."
        ts = 1798857002854
        cfg, quota, model_chats, supervise = self._make_inputs(snippet, ts)
        state = {"rescued": {}}

        first = auto_patrol_rescue.classify_patrol(
            quota=quota, supervise=supervise, model_chats=model_chats,
            failed_queues={"chats": []}, state=state, config=cfg,
        )
        items = [x for x in first["needs_owner_items"] if x["category"] == "same_provider_unknown_failure"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["session_id"], sid)
        self.assertEqual(items[0]["last_activity_at"], ts)
        self.assertTrue(items[0]["fingerprint"])

        # Simulate execute_patrol persistence
        saved_state = copy.deepcopy(state)
        with tempfile.TemporaryDirectory() as tmp:
            findings_path = Path(tmp) / "findings.json"
            findings_path.write_text(json.dumps(first, ensure_ascii=False), encoding="utf-8")
            with (
                mock.patch.object(auto_patrol_rescue, "FINDINGS_PATH", findings_path),
                mock.patch.object(auto_patrol_rescue, "load_state", return_value=saved_state),
                mock.patch.object(auto_patrol_rescue, "save_state", side_effect=lambda s: saved_state.update(s)),
                mock.patch.object(auto_patrol_rescue, "_handoff_internal_faults", return_value={"status": "ok"}),
            ):
                auto_patrol_rescue.execute_patrol(fresh=False)

        self.assertIn(sid, saved_state.get("unknown_failure_alerts") or {})

        # Same snippet (with whitespace variance) + same last_activity_at -> suppressed
        _, _, _, supervise_ws = self._make_inputs("  ⚠ There was a network issue  connecting to the server, please try again. ", ts)
        second = auto_patrol_rescue.classify_patrol(
            quota=quota, supervise=supervise_ws, model_chats=model_chats,
            failed_queues={"chats": []}, state=saved_state, config=cfg,
        )
        self.assertEqual(
            [x for x in second["needs_owner_items"] if x["category"] == "same_provider_unknown_failure"],
            [],
        )

        # New last_activity_at -> re-alerts immediately
        _, _, _, supervise_new_ts = self._make_inputs(snippet, ts + 1000)
        third = auto_patrol_rescue.classify_patrol(
            quota=quota, supervise=supervise_new_ts, model_chats=model_chats,
            failed_queues={"chats": []}, state=saved_state, config=cfg,
        )
        self.assertEqual(
            len([x for x in third["needs_owner_items"] if x["category"] == "same_provider_unknown_failure"]),
            1,
        )

        # New snippet with same last_activity_at -> re-alerts immediately
        _, _, _, supervise_new_snip = self._make_inputs("502 Bad Gateway from upstream", ts)
        fourth = auto_patrol_rescue.classify_patrol(
            quota=quota, supervise=supervise_new_snip, model_chats=model_chats,
            failed_queues={"chats": []}, state=saved_state, config=cfg,
        )
        self.assertEqual(
            len([x for x in fourth["needs_owner_items"] if x["category"] == "same_provider_unknown_failure"]),
            1,
        )

    def test_non_dict_unknown_failure_alerts_handled_gracefully(self):
        cfg, quota, model_chats, supervise = self._make_inputs("timeout error", 123456)
        state = {"rescued": {}, "unknown_failure_alerts": None}
        res = auto_patrol_rescue.classify_patrol(
            quota=quota, supervise=supervise, model_chats=model_chats,
            failed_queues={"chats": []}, state=state, config=cfg,
        )
        self.assertEqual(
            len([x for x in res["needs_owner_items"] if x["category"] == "same_provider_unknown_failure"]),
            1,
        )
