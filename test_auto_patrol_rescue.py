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
            config=self.cfg,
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
            config=self.cfg,
        )
        cats = {x["category"] for x in res["needs_owner_items"]}
        self.assertIn("session_corrupted", cats)
        self.assertIn("both_quotas_below_threshold", cats)
        self.assertIn("unknown_failed_queue", cats)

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
            config=self.cfg,
        )
        self.assertTrue(res["has_action"])
        self.assertEqual(len(res["auto_switchable"]), 1)
        self.assertEqual(res["auto_switchable"][0]["to_preset"], "sol")
        self.assertIn("5h", res["auto_switchable"][0]["reason"])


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
            config=self.cfg,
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
                    "title": "Home",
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


if __name__ == "__main__":
    unittest.main()
