#!/usr/bin/env python3
"""rollover_analysis 单测：Router / Hub 等三层豁免 Bot 的 L1 Home 纳入水位采集与自动换卷（L2 保持 exempt）。"""

import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import quota_router
import rollover_analysis


def _context_ok(sid, **kwargs):
    return {
        "checked": True,
        "messages": 3,
        "chars": 120,
        "level": "ok",
        "rollover_recommended": False,
    }


class RouterHomeMonitoringTests(unittest.TestCase):
    def setUp(self):
        self.cfg = copy.deepcopy(quota_router.load_config())
        self.cfg["analysis_chats"] = {
            "Win": {"session_id": "s-win", "title": "0.🧭主控：分析与规划，Neon"}
        }

    def test_collect_context_levels_includes_router_and_hub_home_with_l2_exempt(self):
        home_map = {"Router": "home-router", "Hub": "home-hub", "Win": "home-win"}
        with mock.patch.object(
            rollover_analysis, "get_bot_home_chat_id", side_effect=lambda name: home_map.get(name)
        ), mock.patch.object(
            rollover_analysis, "measure_session_context", side_effect=_context_ok
        ), mock.patch.object(
            rollover_analysis, "measure_recent_dsh_mb", return_value=0.4
        ):
            result = rollover_analysis.collect_context_levels(self.cfg)

        rows = {row["bot"]: row for row in result["bots"]}
        self.assertIn("Router", rows, "Router 必须纳入 L1 Home 水位采集")
        self.assertIn("Hub", rows, "Hub 必须纳入 L1 Home 水位采集")
        self.assertEqual(rows["Router"]["home"]["session_id"], "home-router")
        self.assertEqual(rows["Router"]["home"]["level"], "ok")
        self.assertEqual(rows["Router"]["analysis"]["level"], "exempt")
        self.assertEqual(rows["Hub"]["analysis"]["level"], "exempt")
        self.assertIn("Win", rows)

    def test_router_home_rollover_is_triggered_by_auto_rollover(self):
        levels = {
            "checked_at": "2026-12-22T16:00:00Z",
            "bots": [
                {
                    "bot": "Router",
                    "home": {"session_id": "home-router", "level": "rollover"},
                    "analysis": {"session_id": None, "level": "exempt"},
                }
            ],
            "summary": {"total": 1, "home_rollover": 1},
        }
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "auto-rollover-state.json"
            with mock.patch.object(
                rollover_analysis, "collect_context_levels", return_value=levels
            ), mock.patch.object(
                rollover_analysis, "is_session_idle", return_value=True
            ), mock.patch.object(
                rollover_analysis,
                "nudge_bot_rollover",
                return_value={"ok": True, "bot": "Router", "layer": "home"},
            ) as nudge:
                result = rollover_analysis.run_auto_rollover(
                    self.cfg, state_path=state_path, now_ts=1797900000.0
                )
            saved = json.loads(state_path.read_text(encoding="utf-8"))

        nudge.assert_called_once_with("Router", "home")
        self.assertEqual(len(result["triggered"]), 1)
        self.assertEqual(result["triggered"][0]["bot"], "Router")
        self.assertEqual(result["triggered"][0]["layer"], "home")
        # cooldown 状态落盘
        self.assertIn("Router:home:home-router", saved["last_triggered"])

    def test_hub_home_is_monitored_but_never_gets_l2_row(self):
        home_map = {"Router": "home-router", "Hub": "home-hub"}
        with mock.patch.object(
            rollover_analysis, "get_bot_home_chat_id", side_effect=lambda name: home_map.get(name)
        ), mock.patch.object(
            rollover_analysis, "measure_session_context", side_effect=_context_ok
        ), mock.patch.object(
            rollover_analysis, "measure_recent_dsh_mb", return_value=None
        ):
            result = rollover_analysis.collect_context_levels(self.cfg)
        rows = {row["bot"]: row for row in result["bots"]}
        self.assertEqual(rows["Hub"]["analysis"]["level"], "exempt")
        self.assertIsNone(rows["Hub"]["analysis"]["session_id"])


if __name__ == "__main__":
    unittest.main()
