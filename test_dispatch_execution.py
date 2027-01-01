#!/usr/bin/env python3
"""Unit tests for dispatch_execution.py P1 wb2api credit-saving routing & snapshot cache."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import pytest

import dispatch_execution


def _make_snapshot(
    *,
    provider: str = "gemini-neon",
    neon_weekly: float = 66.5,
    neon_5h: float = 90.0,
    neon_tier: str = "abundant",
    wb2api_pct: float | None = 14.6,
    sol_tier: str = "exhausted",
) -> dict:
    entries = [
        {
            "provider": "gemini-neon",
            "window": "weekly",
            "remaining_percent": neon_weekly,
            "status": "ok",
            "active": True,
        },
        {
            "provider": "gemini-neon",
            "window": "5h",
            "remaining_percent": neon_5h,
            "status": "ok",
            "active": True,
        },
    ]
    return {
        "entries": entries,
        "wb2api": {"status": "ok", "remaining_percent": wb2api_pct} if wb2api_pct is not None else {},
        "routing": {
            "decision": {
                "provider": provider,
                "weekly_remaining_percent": neon_weekly if provider == "gemini-neon" else 100.0,
                "short_window": {"window": "5h", "remaining_percent": neon_5h},
            },
            "dynamic_budget": {
                "gemini-neon": {"budget_tier": neon_tier, "remaining_percent": neon_weekly},
                "gpt-sol": {"budget_tier": sol_tier, "remaining_percent": 100.0},
            },
        },
    }


class DispatchExecutionP1Tests(unittest.TestCase):
    def test_defaults_use_low_effort_for_dsh_and_free_pool_for_low(self):
        self.assertEqual(dispatch_execution.EXECUTION_DEFAULTS["dsh"][2], "low")
        self.assertEqual(dispatch_execution.EXECUTION_DEFAULTS["free"], ("dsh", "nas/group/free", "xhigh"))
        self.assertEqual(dispatch_execution.EXECUTION_DEFAULTS["lite"], ("dsh", "nas/group/free", "xhigh"))
        self.assertEqual(dispatch_execution.EXECUTION_DEFAULTS["helium"], ("antigravity", "gemini-helium", "medium"))

    def test_auto_routes_low_to_free(self):
        choice, info = dispatch_execution.resolve_auto_choice(_make_snapshot(), complexity="low")
        self.assertEqual(choice, "free")
        self.assertEqual(info["reason"], "complexity_low_free")

    def test_auto_routes_medium_and_high_to_helium_when_neon_abundant(self):
        snap = _make_snapshot(neon_weekly=66.5, neon_5h=90.0, wb2api_pct=14.6)
        choice_m, info_m = dispatch_execution.resolve_auto_choice(snap, complexity="medium")
        self.assertEqual(choice_m, "helium")
        self.assertEqual(info_m["reason"], "worker_pool_score")
        self.assertTrue(info_m["helium_abundant"])
        self.assertEqual(info_m["wb2api_remaining_percent"], 14.6)

        choice_h, info_h = dispatch_execution.resolve_auto_choice(snap, complexity="high")
        self.assertEqual(choice_h, "helium")
        self.assertEqual(info_h["reason"], "worker_pool_score")
        self.assertIsNone(info_h["recommended_effort"])

    def test_auto_falls_back_to_dsh_when_neon_below_thresholds(self):
        low_weekly = _make_snapshot(neon_weekly=20.0, neon_5h=80.0, wb2api_pct=35.0)
        c_m, i_m = dispatch_execution.resolve_auto_choice(low_weekly, complexity="medium")
        self.assertEqual(c_m, "dsh")
        self.assertFalse(i_m["helium_abundant"])
        self.assertIsNone(i_m["recommended_effort"])

        c_h, i_h = dispatch_execution.resolve_auto_choice(low_weekly, complexity="high")
        self.assertEqual(c_h, "dsh")
        self.assertEqual(i_h["pool_scores"]["helium"]["quota_score"], 20.0)

        low_5h = _make_snapshot(neon_weekly=80.0, neon_5h=5.0, wb2api_pct=14.6)
        c_m2, _ = dispatch_execution.resolve_auto_choice(low_5h, complexity="medium")
        self.assertEqual(c_m2, "dsh")

    def test_auto_medium_balances_wb2api_and_helium_by_lower_window(self):
        wb_low = _make_snapshot(neon_weekly=45.0, wb2api_pct=15.0)
        self.assertEqual(
            dispatch_execution.resolve_auto_choice(wb_low, complexity="medium")[0],
            "helium",
        )
        wb_high = _make_snapshot(neon_weekly=45.0, wb2api_pct=55.0)
        self.assertEqual(
            dispatch_execution.resolve_auto_choice(wb_high, complexity="medium")[0],
            "dsh",
        )

    def test_auto_medium_falls_back_to_free_when_budget_exhausted(self):
        snap = _make_snapshot(provider="gpt-sol", neon_tier="exhausted", sol_tier="exhausted", wb2api_pct=3.0)
        choice, info = dispatch_execution.resolve_auto_choice(snap, complexity="medium")
        self.assertEqual(choice, "pause_and_ask_owner")
        self.assertEqual(info["action"], "pause_and_ask_owner")
        self.assertEqual(info["reason"], "all_primary_unavailable_pause_and_ask_owner")

    def test_load_quota_snapshot_cached_fresh_vs_expired_vs_corrupt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "config.json"
            out_dir = root / "out"
            out_dir.mkdir(parents=True)
            snap_file = out_dir / "unified-quota-live.json"
            cached_data = {"source": "cached", "routing": {"decision": {"provider": "gemini-neon"}}}
            snap_file.write_text(json.dumps(cached_data), encoding="utf-8")
            cfg = {"execution_routing": {"snapshot_cache_max_age_minutes": 20}}

            with mock.patch.object(dispatch_execution, "read_quota_snapshot") as mock_read:
                got = dispatch_execution.load_quota_snapshot_cached(str(cfg_path), cfg)
                self.assertEqual(got["source"], "cached")
                mock_read.assert_not_called()

            # Expire mtime by 30 minutes
            old_ts = time.time() - 1800
            os.utime(snap_file, (old_ts, old_ts))
            with mock.patch.object(dispatch_execution, "read_quota_snapshot", return_value={"source": "fresh"}) as mock_read:
                got = dispatch_execution.load_quota_snapshot_cached(str(cfg_path), cfg)
                self.assertEqual(got["source"], "fresh")
                mock_read.assert_called_once_with(str(cfg_path))

            # Fresh but corrupted JSON -> fallback
            snap_file.write_text("{broken json", encoding="utf-8")
            now_ts = time.time()
            os.utime(snap_file, (now_ts, now_ts))
            with mock.patch.object(dispatch_execution, "read_quota_snapshot", return_value={"source": "recovered"}) as mock_read:
                got = dispatch_execution.load_quota_snapshot_cached(str(cfg_path), cfg)
                self.assertEqual(got["source"], "recovered")
                mock_read.assert_called_once_with(str(cfg_path))

    def test_build_worker_spec_includes_step_budget_guard(self):
        spec = dispatch_execution.build_worker_spec("t", "task", "handoff", "helium")
        self.assertIn("超 80 步", spec)

    def test_main_uses_recommended_effort_and_emits_auto_routing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "config.json"
            out_dir = root / "out"
            out_dir.mkdir(parents=True)
            cfg = {
                "diy": {
                    "layers": {
                        "execution": {
                            "default_choice": "auto",
                            "choices": {
                                "dsh": {"agent": "dsh", "model": "nas/group/deepseek-v4-1-flash", "effort": "low"},
                                "helium": {"agent": "antigravity", "model": "gemini-helium", "effort": "medium"},
                            },
                        }
                    }
                },
                "execution_routing": {"snapshot_cache_max_age_minutes": 20},
            }
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            # DeepSeek has more quota than Helium and should use the high effort for this task.
            (out_dir / "unified-quota-live.json").write_text(
                json.dumps(_make_snapshot(neon_weekly=18.0, neon_5h=80.0, wb2api_pct=50.0)),
                encoding="utf-8",
            )
            fake_proc = mock.Mock(stdout=json.dumps({"dispatchId": "ctx_1"}))
            argv = [
                "dispatch_execution.py",
                "--config",
                str(cfg_path),
                "--complexity",
                "high",
                "--task",
                "demo",
                "--handoff",
                "do it",
            ]
            with (
                mock.patch.object(sys, "argv", argv),
                mock.patch.object(dispatch_execution, "resolve_orca_bin", return_value="orca"),
                mock.patch.object(dispatch_execution.subprocess, "run", return_value=fake_proc) as mock_run,
            ):
                from io import StringIO
                buf = StringIO()
                with mock.patch.object(sys, "stdout", buf):
                    rc = dispatch_execution.main()
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["choice"], "dsh")
            self.assertEqual(payload["effort"], "high")
            self.assertEqual(payload["effort_source"], "complexity_adaptive")
            called_cmd = mock_run.call_args.args[0]
            self.assertIn("--effort", called_cmd)
            self.assertEqual(called_cmd[called_cmd.index("--effort") + 1], "high")

    def _run_main_with_config(self, cfg: dict, snapshot: dict, extra_args: list[str]) -> tuple[dict, list[str]]:
        from io import StringIO

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "config.json"
            out_dir = root / "out"
            out_dir.mkdir(parents=True)
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            (out_dir / "unified-quota-live.json").write_text(json.dumps(snapshot), encoding="utf-8")
            fake_proc = mock.Mock(stdout=json.dumps({"dispatchId": "ctx_redir"}))
            argv = [
                "dispatch_execution.py",
                "--config",
                str(cfg_path),
                "--task",
                "demo",
                "--handoff",
                "do it",
                *extra_args,
            ]
            buf = StringIO()
            with (
                mock.patch.object(sys, "argv", argv),
                mock.patch.object(dispatch_execution, "resolve_orca_bin", return_value="orca"),
                mock.patch.object(dispatch_execution.subprocess, "run", return_value=fake_proc) as mock_run,
                mock.patch.object(sys, "stdout", buf),
            ):
                rc = dispatch_execution.main()
            self.assertEqual(rc, 0)
            return json.loads(buf.getvalue()), mock_run.call_args.args[0]

    def test_redirect_dsh_to_helium_intercepts_and_normalizes_effort(self):
        cfg = {
            "diy": {
                "layers": {
                    "execution": {
                        "default_choice": "auto",
                        "choices": {
                            "dsh": {"agent": "dsh", "model": "nas/group/deepseek-v4-1-flash", "effort": "low"},
                            "helium": {"agent": "antigravity", "model": "gemini-helium", "effort": "medium"},
                        },
                    }
                }
            },
            "execution_routing": {
                "redirect_dsh_to_helium": True,
                "prefer_helium_when_neon_weekly_min_percent": 30.0,
                "prefer_helium_when_neon_5h_min_percent": 10.0,
                "snapshot_cache_max_age_minutes": 20,
            },
        }
        abundant = _make_snapshot(neon_weekly=66.5, neon_5h=90.0, wb2api_pct=14.6)

        payload, cmd = self._run_main_with_config(cfg, abundant, ["--choice", "dsh"])
        self.assertEqual(payload["choice"], "helium")
        self.assertEqual(payload["agent"], "antigravity")
        self.assertEqual(payload["model"], "gemini-helium")
        self.assertEqual(payload["effort"], "medium")
        self.assertEqual(payload["redirected_from"], "dsh")
        self.assertEqual(payload["redirect_reason"], "redirect_dsh_to_helium")
        self.assertEqual(cmd[cmd.index("--agent") + 1], "antigravity")

        payload_max, cmd_max = self._run_main_with_config(cfg, abundant, ["--choice", "dsh", "--effort", "max"])
        self.assertEqual(payload_max["choice"], "helium")
        self.assertEqual(payload_max["effort"], "medium")
        self.assertEqual(cmd_max[cmd_max.index("--effort") + 1], "medium")

    def test_redirect_dsh_skipped_with_strict_choice_or_low_neon(self):
        cfg = {
            "diy": {
                "layers": {
                    "execution": {
                        "default_choice": "auto",
                        "choices": {
                            "dsh": {"agent": "dsh", "model": "nas/group/deepseek-v4-1-flash", "effort": "low"},
                            "helium": {"agent": "antigravity", "model": "gemini-helium", "effort": "medium"},
                        },
                    }
                }
            },
            "execution_routing": {
                "redirect_dsh_to_helium": True,
                "prefer_helium_when_neon_weekly_min_percent": 30.0,
                "prefer_helium_when_neon_5h_min_percent": 10.0,
                "snapshot_cache_max_age_minutes": 20,
            },
        }
        abundant = _make_snapshot(neon_weekly=66.5, neon_5h=90.0, wb2api_pct=14.6)
        payload_strict, _ = self._run_main_with_config(cfg, abundant, ["--choice", "dsh", "--strict-choice"])
        self.assertEqual(payload_strict["choice"], "dsh")
        self.assertIsNone(payload_strict["redirected_from"])
        self.assertIsNone(payload_strict["redirect_reason"])

        low_neon = _make_snapshot(neon_weekly=20.0, neon_5h=80.0, wb2api_pct=14.6)
        payload_low, _ = self._run_main_with_config(cfg, low_neon, ["--choice", "dsh"])
        self.assertEqual(payload_low["choice"], "dsh")
        self.assertIsNone(payload_low["redirected_from"])
        self.assertIsNone(payload_low["redirect_reason"])

    def test_legacy_choice_lite_redirects_to_free(self):
        cfg = {
            "diy": {
                "layers": {
                    "execution": {
                        "default_choice": "auto",
                        "choices": {
                            "free": {"agent": "dsh", "model": "nas/group/free", "effort": "default"},
                        },
                    }
                }
            },
            "execution_routing": {"redirect_dsh_to_helium": True},
        }
        snap = _make_snapshot()
        payload, cmd = self._run_main_with_config(cfg, snap, ["--choice", "lite"])
        self.assertEqual(payload["choice"], "free")
        self.assertEqual(payload["model"], "nas/group/free")
        self.assertEqual(payload["redirected_from"], "lite")
        self.assertEqual(payload["redirect_reason"], "lite_retired_use_free")
        self.assertEqual(cmd[cmd.index("--model") + 1], "nas/group/free")

    def test_normalize_effort_for_agent_across_hosts(self):
        self.assertEqual(dispatch_execution.normalize_effort_for_agent("dsh", "medium", "low"), "low")
        self.assertEqual(dispatch_execution.normalize_effort_for_agent("dsh", "xhigh", "low"), "high")
        self.assertEqual(dispatch_execution.normalize_effort_for_agent("dsh", "default", "low"), "default")
        self.assertEqual(dispatch_execution.normalize_effort_for_agent("antigravity", "default", "medium"), "medium")
        self.assertEqual(dispatch_execution.normalize_effort_for_agent("antigravity", "max", "medium"), "medium")
        self.assertEqual(dispatch_execution.normalize_effort_for_agent("antigravity", "high", "medium"), "high")
        self.assertEqual(dispatch_execution.normalize_effort_for_agent("codex", "default", "medium"), "low")
        self.assertEqual(dispatch_execution.normalize_effort_for_agent("codex", "max", "medium"), "high")
        self.assertEqual(dispatch_execution.normalize_effort_for_agent("codex", "xhigh", "medium"), "xhigh")

    def test_legacy_before_reset_window_is_not_a_sprint_signal(self):
        snap = _make_snapshot(neon_weekly=22.0, neon_5h=80.0, wb2api_pct=None)
        snap["routing"]["dynamic_budget"]["gemini-neon"]["hours_to_reset"] = 22.0
        choice_m, info_m = dispatch_execution.resolve_auto_choice(snap, complexity="medium")
        self.assertEqual(choice_m, "dsh")
        self.assertIsNone(info_m["sprint_pool"])
        self.assertTrue(info_m["before_reset_window"])
        self.assertFalse(info_m["regular_abundant"])
        self.assertEqual(info_m["neon_hours_to_reset"], 22.0)

        choice_h, info_h = dispatch_execution.resolve_auto_choice(snap, complexity="high")
        self.assertEqual(choice_h, "dsh")
        self.assertIsNone(info_h["sprint_pool"])

        snap["routing"]["dynamic_budget"]["gemini-neon"]["hours_to_reset"] = 72.0
        choice_far, info_far = dispatch_execution.resolve_auto_choice(snap, complexity="medium")
        self.assertEqual(choice_far, "dsh")
        self.assertFalse(info_far["before_reset_window"])

    def test_codex_only_host_normalizes_effort_and_uses_before_reset_redirect(self):
        cfg = {
            "diy": {
                "layers": {
                    "execution": {
                        "default_choice": "auto",
                        "choices": {
                            "dsh": {"agent": "codex", "model": "nas-magpie/group/deepseek-v4-1-flash", "effort": "default"},
                            "free": {"agent": "codex", "model": "nas-magpie/group/free", "effort": "default"},
                            "helium": {"agent": "antigravity", "model": "gemini-helium", "effort": "medium"},
                        },
                    }
                }
            },
            "execution_routing": {
                "redirect_dsh_to_helium": True,
                "prefer_helium_when_neon_weekly_min_percent": 30.0,
                "prefer_helium_when_neon_5h_min_percent": 10.0,
                "prefer_helium_before_reset_hours": 48.0,
                "prefer_helium_before_reset_min_weekly_percent": 15.0,
                "snapshot_cache_max_age_minutes": 20,
            },
        }
        snap_before_reset = _make_snapshot(neon_weekly=22.0, neon_5h=90.0, wb2api_pct=None)
        snap_before_reset["routing"]["dynamic_budget"]["gemini-neon"]["hours_to_reset"] = 22.0
        payload_r, _ = self._run_main_with_config(cfg, snap_before_reset, ["--choice", "dsh"])
        self.assertEqual(payload_r["choice"], "helium")
        self.assertEqual(payload_r["redirect_reason"], "before_reset_redirect_dsh_to_helium")

        # Strict fallback on codex host normalizes `default` -> `low`
        payload_c, cmd_c = self._run_main_with_config(cfg, snap_before_reset, ["--choice", "dsh", "--strict-choice"])
        self.assertEqual(payload_c["agent"], "codex")
        self.assertEqual(payload_c["model"], "nas-magpie/group/deepseek-v4-1-flash")
        self.assertEqual(payload_c["effort"], "medium")
        self.assertEqual(cmd_c[cmd_c.index("--effort") + 1], "medium")

    def test_helium_allowed_during_gpt_sol_sprint_when_neon_main_eligible(self):
        # GPT Sol direct reset sprint active, decision.provider == "gpt-sol",
        # but AGY Neon bucket itself is completely healthy (weekly 62%, 5h 76%).
        snap = _make_snapshot(provider="gpt-sol", neon_weekly=62.0, neon_5h=76.0, neon_tier="abundant", sol_tier="sprint")
        snap["routing"]["decision"]["reason"] = "sol_direct_reset_sprint"
        snap["routing"]["dynamic_budget"].update(sprint_active=True, sprint_provider="gpt-sol")
        snap["routing"]["steps"] = [
            {"stage": "neon_main", "eligible": True, "reason": "ok"},
            {"stage": "sol_pro", "eligible": True, "reason": "sol_direct_reset_sprint"},
        ]

        allowed, reason = dispatch_execution.execution_choice_allowed("helium", snap)
        self.assertTrue(allowed)
        self.assertEqual(reason, "helium_shares_neon_eligible_agy_quota")

        choice, info = dispatch_execution.resolve_auto_choice(snap, complexity="medium", concurrency={"terra": 1})
        self.assertEqual(choice, "helium")
        self.assertEqual(info["sprint_pool"], "terra")
        self.assertTrue(info["helium_available"])

        cfg = {
            "diy": {
                "layers": {
                    "execution": {
                        "default_choice": "auto",
                        "choices": {
                            "dsh": {"agent": "dsh", "model": "nas/group/deepseek-v4-1-flash", "effort": "low"},
                            "helium": {"agent": "antigravity", "model": "gemini-helium", "effort": "medium"},
                        },
                    }
                }
            },
            "execution_routing": {
                "redirect_dsh_to_helium": True,
                "prefer_helium_when_neon_weekly_min_percent": 30.0,
                "prefer_helium_when_neon_5h_min_percent": 10.0,
                "snapshot_cache_max_age_minutes": 20,
            },
        }
        payload, _ = self._run_main_with_config(cfg, snap, ["--choice", "dsh"])
        self.assertEqual(payload["choice"], "helium")
        self.assertEqual(payload["redirected_from"], "dsh")
        self.assertEqual(payload["redirect_reason"], "redirect_dsh_to_helium")

        # When neon_main is truly ineligible, helium MUST remain rejected.
        snap_ineligible = _make_snapshot(provider="gpt-sol", neon_weekly=2.0, neon_5h=0.0, neon_tier="exhausted", sol_tier="sprint")
        snap_ineligible["routing"]["steps"] = [
            {"stage": "neon_main", "eligible": False, "reason": "weekly_exhausted"},
        ]
        allowed_bad, reason_bad = dispatch_execution.execution_choice_allowed("helium", snap_ineligible)
        self.assertFalse(allowed_bad)
        self.assertEqual(reason_bad, "helium_requires_neon_eligible_agy_quota")

    def test_helium_allowed_during_gpt_sol_sprint_short_circuit_without_neon_step(self):
        # Exact reproduction of real sol_direct_reset_sprint snapshot where routing.steps
        # only contains sol_pro (no neon_main step).
        def _make_sprint_short_circuit_snap(*, neon_weekly: float, neon_5h: float, neon_tier: str, floor: float = 10.0):
            snap = _make_snapshot(
                provider="gpt-sol",
                neon_weekly=neon_weekly,
                neon_5h=neon_5h,
                neon_tier=neon_tier,
                sol_tier="sprint",
            )
            snap["routing"]["decision"]["reason"] = "sol_direct_reset_sprint"
            snap["routing"]["decision"]["sprint_active"] = True
            snap["routing"]["threshold_percent"] = 1.0
            snap["routing"]["dynamic_budget"].update(sprint_active=True, sprint_provider="gpt-sol")
            snap["routing"]["dynamic_budget"]["gemini-neon"]["dynamic_floor"] = floor
            snap["routing"]["steps"] = [
                {
                    "stage": "sol_pro",
                    "sprint": True,
                    "eligible": ["codex/example-account"],
                    "chosen": "codex/example-account",
                    "dynamic_floor": 1.0,
                    "hours_to_reset": 17.97,
                }
            ]
            return snap

        # 1) Healthy AGY Neon quota -> helium allowed & auto(medium|high) picks helium
        snap_ok = _make_sprint_short_circuit_snap(neon_weekly=58.47, neon_5h=91.23, neon_tier="abundant")
        allowed, reason = dispatch_execution.execution_choice_allowed("helium", snap_ok)
        self.assertTrue(allowed)
        self.assertEqual(reason, "helium_shares_neon_eligible_agy_quota")

        choice_med, info_med = dispatch_execution.resolve_auto_choice(snap_ok, complexity="medium", concurrency={"terra": 1})
        self.assertEqual(choice_med, "helium")
        self.assertTrue(info_med["helium_available"])

        choice_high, info_high = dispatch_execution.resolve_auto_choice(snap_ok, complexity="high", concurrency={"terra": 1})
        self.assertEqual(choice_high, "helium")
        self.assertTrue(info_high["helium_available"])

        # 2) Neon weekly exhausted (<= floor or budget_tier == "exhausted") -> False
        snap_weekly_low = _make_sprint_short_circuit_snap(neon_weekly=5.0, neon_5h=91.23, neon_tier="conserve")
        self.assertEqual(
            dispatch_execution.execution_choice_allowed("helium", snap_weekly_low),
            (False, "helium_requires_neon_eligible_agy_quota"),
        )
        snap_tier_exhausted = _make_sprint_short_circuit_snap(neon_weekly=58.47, neon_5h=91.23, neon_tier="exhausted")
        self.assertEqual(
            dispatch_execution.execution_choice_allowed("helium", snap_tier_exhausted),
            (False, "helium_requires_neon_eligible_agy_quota"),
        )

        # 3) Neon 5h exhausted (<= 2.0%) -> False
        snap_5h_low = _make_sprint_short_circuit_snap(neon_weekly=58.47, neon_5h=1.5, neon_tier="abundant")
        self.assertEqual(
            dispatch_execution.execution_choice_allowed("helium", snap_5h_low),
            (False, "helium_requires_neon_eligible_agy_quota"),
        )

        # 4) Explicit neon_main eligible=False MUST be respected even if dynamic_budget looks healthy
        snap_explicit_reject = _make_sprint_short_circuit_snap(neon_weekly=58.47, neon_5h=91.23, neon_tier="abundant")
        snap_explicit_reject["routing"]["steps"].append(
            {"stage": "neon_main", "eligible": False, "reason": "explicit_block"}
        )
        self.assertEqual(
            dispatch_execution.execution_choice_allowed("helium", snap_explicit_reject),
            (False, "helium_requires_neon_eligible_agy_quota"),
        )


class ContinueDispatchTests(unittest.TestCase):
    """Decoupled unit tests for --continue-dispatch using config.example.json only."""

    EXAMPLE_CONFIG = Path(__file__).resolve().with_name("config.example.json")

    def test_normalize_dispatch_target_accepts_plain_and_prefixed(self):
        self.assertEqual(dispatch_execution.normalize_dispatch_target("ctx_abc123"), "dispatch:ctx_abc123")
        self.assertEqual(dispatch_execution.normalize_dispatch_target("dispatch:ctx_abc123"), "dispatch:ctx_abc123")
        self.assertEqual(dispatch_execution.normalize_dispatch_target("  dispatch: ctx_abc123  "), "dispatch:ctx_abc123")

    def test_normalize_dispatch_target_rejects_blank_and_invalid(self):
        for bad in ("", "   ", "dispatch:", "dispatch:   ", "ctx abc", "ctx/123", "--flag", "bad;id"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    dispatch_execution.normalize_dispatch_target(bad)

    def test_build_continue_body_contains_guardrails(self):
        body = dispatch_execution.build_continue_body("续接标题", "修一个边界条件", "只改 foo.py")
        self.assertIn("续接指令", body)
        self.assertIn("严禁重做已完成部分", body)
        self.assertIn("升级模型档位", body)
        self.assertIn("回报派发方", body)
        self.assertIn("修一个边界条件", body)
        self.assertIn("只改 foo.py", body)

    def test_continue_dispatch_plain_and_prefixed_send_without_worker_start(self):
        from io import StringIO

        self.assertTrue(self.EXAMPLE_CONFIG.is_file())
        for raw_id, extra_args, expected_subject in (
            ("ctx_abc123", [], "补齐边界单测"),
            ("dispatch:ctx_abc123", ["--subject", "返工：补齐边界单测"], "返工：补齐边界单测"),
        ):
            with self.subTest(raw_id=raw_id):
                fake_proc = mock.Mock(stdout=json.dumps({"ok": True, "messageId": "msg_1"}))
                argv = [
                    "dispatch_execution.py",
                    "--config",
                    str(self.EXAMPLE_CONFIG),
                    "--continue-dispatch",
                    raw_id,
                    "--task",
                    "补齐边界单测\n第二行细节",
                    "--handoff",
                    "只补 test_foo.py",
                    *extra_args,
                ]
                buf = StringIO()
                with (
                    mock.patch.object(sys, "argv", argv),
                    mock.patch.object(dispatch_execution, "resolve_orca_bin", return_value="orca"),
                    mock.patch.object(dispatch_execution.subprocess, "run", return_value=fake_proc) as mock_run,
                    mock.patch.object(dispatch_execution, "load_quota_snapshot_cached") as mock_quota,
                    mock.patch.object(sys, "stdout", buf),
                ):
                    rc = dispatch_execution.main()
                self.assertEqual(rc, 0)
                mock_quota.assert_not_called()
                payload = json.loads(buf.getvalue())
                self.assertTrue(payload["dispatched"])
                self.assertEqual(payload["mode"], "continue_dispatch")
                self.assertEqual(payload["to"], "dispatch:ctx_abc123")
                self.assertEqual(payload["dispatch_id"], "ctx_abc123")
                self.assertEqual(payload["subject"], expected_subject)
                self.assertEqual(payload["result"], {"ok": True, "messageId": "msg_1"})
                cmd = mock_run.call_args.args[0]
                self.assertEqual(cmd[:5], ["orca", "orchestration", "send", "--to", "dispatch:ctx_abc123"])
                self.assertNotIn("worker-start", cmd)
                self.assertEqual(cmd[cmd.index("--subject") + 1], expected_subject)
                self.assertIn("--body", cmd)
                self.assertEqual(cmd[-1], "--json")

    def test_continue_dispatch_keeps_raw_stdout_when_not_json(self):
        from io import StringIO

        fake_proc = mock.Mock(stdout="sent ok (plain text)")
        argv = [
            "dispatch_execution.py",
            "--config",
            str(self.EXAMPLE_CONFIG),
            "--continue-dispatch",
            "ctx_plain",
            "--task",
            "收尾校验",
            "--handoff",
            "只跑校验",
        ]
        buf = StringIO()
        with (
            mock.patch.object(sys, "argv", argv),
            mock.patch.object(dispatch_execution, "resolve_orca_bin", return_value="orca"),
            mock.patch.object(dispatch_execution.subprocess, "run", return_value=fake_proc),
            mock.patch.object(sys, "stdout", buf),
        ):
            rc = dispatch_execution.main()
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["result"], "sent ok (plain text)")

    def test_continue_dispatch_rejects_invalid_id_safely(self):
        for bad in ("", "   ", "dispatch:", "bad id"):
            with self.subTest(bad=bad):
                argv = [
                    "dispatch_execution.py",
                    "--config",
                    str(self.EXAMPLE_CONFIG),
                    "--continue-dispatch",
                    bad,
                    "--task",
                    "t",
                    "--handoff",
                    "h",
                ]
                with (
                    mock.patch.object(sys, "argv", argv),
                    mock.patch.object(dispatch_execution.subprocess, "run") as mock_run,
                ):
                    with self.assertRaises(SystemExit) as ctx:
                        dispatch_execution.main()
                self.assertIn("非法 --continue-dispatch", str(ctx.exception))
                mock_run.assert_not_called()

    def test_example_config_auto_routing_no_regression(self):
        # Verify routing logic using config.example.json (no production config.json dependency).
        cfg = json.loads(self.EXAMPLE_CONFIG.read_text(encoding="utf-8"))
        snap = _make_snapshot(neon_weekly=66.5, neon_5h=90.0, wb2api_pct=20.0)
        self.assertEqual(dispatch_execution.resolve_auto_choice(snap, complexity="low", config=cfg)[0], "free")
        self.assertEqual(dispatch_execution.resolve_auto_choice(snap, complexity="medium", config=cfg)[0], "helium")
        self.assertEqual(dispatch_execution.resolve_auto_choice(snap, complexity="high", config=cfg)[0], "helium")

        low_neon = _make_snapshot(neon_weekly=15.0, neon_5h=80.0, wb2api_pct=20.0)
        self.assertEqual(dispatch_execution.resolve_auto_choice(low_neon, complexity="medium", config=cfg)[0], "dsh")
        c_h, i_h = dispatch_execution.resolve_auto_choice(low_neon, complexity="high", config=cfg)
        self.assertEqual(c_h, "dsh")
        self.assertEqual(i_h["pool_scores"]["dsh"]["quota_score"], 20.0)


class FreecodeFirstRoutingTests(unittest.TestCase):
    def _cfg(self, *, enabled: bool = True, min_rem: float = 10.0, wb2api_min: float = 10.0) -> dict:
        return {
            "freecode": {
                "enabled": enabled,
                "min_remaining_percent": min_rem,
                "skip_all_on_promotion_exhausted": True,
                "model_priority": {
                    "low": ["deepseek-flash-1214", "muse-ember"],
                    "medium": ["deepseek-flash-1214", "muse-ember"],
                    "high": ["deepseek-flash-1214", "muse-ember"],
                },
            },
            "execution_routing": {
                "prefer_freecode_first": True,
                "wb2api_min_remaining_percent": wb2api_min,
                "redirect_dsh_to_helium": True,
            },
        }

    def _fc_status(
        self,
        *,
        enabled: bool = True,
        running: bool = True,
        relay: bool = True,
        quota_ok: bool = True,
        promo_ratio: float = 0.92,
        promo_available: bool = True,
        shared_daily: dict | None = None,
    ) -> dict:
        quota = {
            "ok": quota_ok,
            "code": None if quota_ok else "quota_cache_missing",
            "observedAt": "2026-12-27T16:56:45Z",
            "models": [
                {"id": "deepseek-flash-1214", "label": "DeepSeek 4.1 Flash 12-14"},
                {"id": "muse-ember", "label": "Muse Ember 1.1"},
                {"id": "gemini-helium", "label": "Gemini Helium"},
            ],
            "promotion": {
                "model": "gemini-helium",
                "label": "Gemini Helium",
                "remainingRatio": promo_ratio,
                "usedRatio": round(1.0 - promo_ratio, 5),
                "available": promo_available,
                "resetsAt": "2027-01-03T13:36:24.504Z",
            },
        }
        if shared_daily is not None:
            quota["shared_daily"] = shared_daily
        return {
            "enabled": enabled,
            "process_running": running,
            "relay_reachable": relay,
            "relay_endpoint": "127.0.0.1:7814",
            "relay_error": None if relay else "relay_unreachable",
            "quota": quota,
        }

    def test_freecode_first_for_all_complexities(self):
        snap = _make_snapshot(neon_weekly=80.0, neon_5h=90.0, wb2api_pct=20.0)
        cfg = self._cfg()
        st = self._fc_status()
        # P1: --complexity low 永远优先走 free 免费池
        c_l, i_l = dispatch_execution.resolve_auto_choice(snap, complexity="low", config=cfg, freecode_status=st)
        self.assertEqual(c_l, "free")
        self.assertEqual(i_l["reason"], "complexity_low_free")
        c_m, i_m = dispatch_execution.resolve_auto_choice(snap, complexity="medium", config=cfg, freecode_status=st)
        self.assertEqual(c_m, "freecode")
        self.assertEqual(i_m["selected_model"], "freecode/deepseek-flash-1214")
        c_h, i_h = dispatch_execution.resolve_auto_choice(snap, complexity="high", config=cfg, freecode_status=st)
        self.assertEqual(c_h, "freecode")
        self.assertEqual(i_h["selected_model"], "freecode/deepseek-flash-1214")
        self.assertEqual(i_h["recommended_effort"], "high")

    def test_freecode_excludes_gemini_helium_even_if_configured(self):
        cfg = self._cfg()
        cfg["freecode"]["model_priority"]["high"] = ["gemini-helium", "muse-ember"]
        st = self._fc_status()
        fc_model, fc_reason, _ = dispatch_execution.select_freecode_model(st, complexity="high", config=cfg)
        self.assertEqual(fc_reason, "freecode_first_selected")
        self.assertEqual(fc_model, "freecode/muse-ember")

        # When only gemini-helium is in quota.models, select_freecode_model skips freecode
        st_only_helium = self._fc_status()
        st_only_helium["quota"]["models"] = [{"id": "gemini-helium", "label": "Gemini Helium"}]
        fc_model2, fc_reason2, _ = dispatch_execution.select_freecode_model(st_only_helium, complexity="high", config=cfg)
        self.assertIsNone(fc_model2)
        self.assertEqual(fc_reason2, "freecode_no_models")

    def test_fallback_chain_freecode_to_wb2api_to_helium_to_free(self):
        cfg = self._cfg(min_rem=10.0, wb2api_min=10.0)
        # 1) freecode down, wb2api ok -> dsh (not hijacked by redirect_dsh_to_helium)
        snap_wb = _make_snapshot(neon_weekly=80.0, neon_5h=90.0, wb2api_pct=15.0)
        c1, i1 = dispatch_execution.resolve_auto_choice(
            snap_wb, complexity="medium", config=cfg, freecode_status=self._fc_status(running=False)
        )
        self.assertEqual(c1, "dsh")
        self.assertIn("freecode_process_not_running", i1["reason"])

        # 2) freecode relay down, wb2api ok -> dsh
        c2, i2 = dispatch_execution.resolve_auto_choice(
            snap_wb, complexity="medium", config=cfg, freecode_status=self._fc_status(relay=False)
        )
        self.assertEqual(c2, "dsh")
        self.assertIn("freecode_relay_unreachable", i2["reason"])

        # 3) helium promotion exhausted (0%, available=False) does NOT block DeepSeek/Muse
        snap_low_wb = _make_snapshot(neon_weekly=80.0, neon_5h=90.0, wb2api_pct=5.0)
        c_promo_zero, i_promo_zero = dispatch_execution.resolve_auto_choice(
            snap_low_wb,
            complexity="medium",
            config=cfg,
            freecode_status=self._fc_status(promo_ratio=0.0, promo_available=False),
        )
        self.assertEqual(c_promo_zero, "freecode")
        self.assertEqual(i_promo_zero["selected_model"], "freecode/deepseek-flash-1214")
        self.assertNotIn("promotion_remaining_percent", i_promo_zero["freecode"])
        self.assertIsNone(i_promo_zero["freecode"]["shared_daily_remaining_percent"])

        # 4) shared_daily exhausted (<10%), wb2api low, helium ok -> helium
        c3, i3 = dispatch_execution.resolve_auto_choice(
            snap_low_wb,
            complexity="medium",
            config=cfg,
            freecode_status=self._fc_status(
                shared_daily={"remainingRatio": 0.05, "usedRatio": 0.95, "resetsAt": "2026-12-28T00:00:00Z", "source": "status_url:direct"}
            ),
        )
        self.assertEqual(c3, "helium")
        self.assertIn("freecode_quota_exhausted", i3["reason"])
        self.assertEqual(i3["freecode"]["shared_daily_remaining_percent"], 5.0)
        self.assertEqual(i3["freecode"]["shared_daily_source"], "status_url:direct")

        # 5) shared_daily exhausted, wb2api low, helium exhausted, terra exhausted -> free
        snap_none = _make_snapshot(provider="none", neon_weekly=2.0, neon_5h=1.0, neon_tier="exhausted", wb2api_pct=5.0)
        snap_none["routing"]["dynamic_budget"]["gpt-sol"] = {"remaining_percent": 1.0, "dynamic_floor": 10.0, "budget_tier": "exhausted"}
        c4, i4 = dispatch_execution.resolve_auto_choice(
            snap_none,
            complexity="medium",
            config=cfg,
            freecode_status=self._fc_status(
                shared_daily={"remainingRatio": 0.0, "usedRatio": 1.0, "available": False, "source": "status_url:direct"}
            ),
        )
        self.assertEqual(c4, "pause_and_ask_owner")
        self.assertEqual(i4["action"], "pause_and_ask_owner")
        self.assertIn("all_primary_unavailable_pause_and_ask_owner", i4["reason"])

    def test_extract_usage_today_shared_daily_and_panel_drops_promotion(self):
        sd_direct = dispatch_execution._extract_usage_today_shared_daily(
            {"direct": {"usage": {"today": {"usedRatio": 0.2, "resetsAt": "2026-12-28T00:00:00Z"}}}}
        )
        self.assertEqual(sd_direct["remainingRatio"], 0.8)
        self.assertEqual(sd_direct["usedRatio"], 0.2)
        self.assertEqual(sd_direct["source"], "status_url:direct")

        sd_acc = dispatch_execution._extract_usage_today_shared_daily(
            {
                "accounts": [
                    {"active": False, "usage": {"today": {"remainingRatio": 0.1}}},
                    {"active": True, "usage": {"today": {"remainingRatio": 1.0, "resetsAt": "2026-12-28T00:00:00Z"}}},
                ]
            }
        )
        self.assertEqual(sd_acc["remainingRatio"], 1.0)
        self.assertEqual(sd_acc["source"], "status_url:account")

        panel_html = (Path(__file__).resolve().parent / "orca-plugin" / "panel" / "index.html").read_text(encoding="utf-8")
        self.assertNotIn("fc.promotion", panel_html)
        self.assertNotIn("data.promotion", panel_html)
        self.assertIn("fc?.shared_daily?.remaining_percent", panel_html)
        self.assertIn("DeepSeek / Muse", panel_html)

    def test_relay_endpoint_ignores_apikey_and_rejects_non_loopback(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "opencode.json"
            p.write_text(
                json.dumps(
                    {
                        "providers": {
                            "freecode": {
                                "settings": {"baseURL": "http://127.0.0.1:9999/v1", "apiKey": "SECRET_DO_NOT_LEAK"}
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            host, port, err = dispatch_execution._read_freecode_relay_endpoint(p)
            self.assertEqual((host, port, err), ("127.0.0.1", 9999, None))

            p.write_text(
                json.dumps({"providers": {"freecode": {"settings": {"baseURL": "http://example.com:9999/v1"}}}}),
                encoding="utf-8",
            )
            self.assertEqual(dispatch_execution._read_freecode_relay_endpoint(p), (None, None, "relay_not_loopback"))


class V4TerraAndTaskKindTests(unittest.TestCase):
    EXAMPLE_CONFIG = Path(__file__).resolve().parent / "config.example.json"

    def _cfg(self) -> dict:
        return json.loads(self.EXAMPLE_CONFIG.read_text(encoding="utf-8"))

    def _snap_with_pools(
        self,
        *,
        provider: str = "gemini-neon",
        neon_weekly: float = 60.0,
        neon_5h: float = 80.0,
        neon_eligible: bool = True,
        gpt_weekly: float = 55.0,
        gpt_floor: float = 10.0,
        gpt_tier: str = "abundant",
        gpt_5h_status: str = "not_reported",
        gpt_5h_pct: float | None = None,
    ) -> dict:
        entries = []
        if gpt_5h_status != "not_reported" or gpt_5h_pct is not None:
            entries.append(
                {
                    "provider": "gpt-sol",
                    "plan": "pro",
                    "window": "5h",
                    "status": gpt_5h_status,
                    "remaining_percent": gpt_5h_pct,
                }
            )
        return {
            "entries": entries,
            "routing": {
                "threshold_percent": 10.0,
                "decision": {
                    "status": "ok",
                    "provider": provider,
                    "plan": "pro" if provider == "gpt-sol" else None,
                },
                "steps": [
                    {"stage": "neon_main", "eligible": neon_eligible},
                ],
                "dynamic_budget": {
                    "gemini-neon": {
                        "remaining_percent": neon_weekly,
                        "dynamic_floor": 10.0,
                        "budget_tier": "abundant" if neon_eligible else "exhausted",
                    },
                    "gpt-sol": {
                        "remaining_percent": gpt_weekly,
                        "dynamic_floor": gpt_floor,
                        "budget_tier": gpt_tier,
                    },
                },
            },
        }

    def test_terra_choice_eligibility_and_rejection(self):
        # Eligible via dynamic_budget gpt-sol (5h not_reported)
        ok_snap = self._snap_with_pools(gpt_weekly=45.0, gpt_floor=10.0, gpt_tier="normal")
        allowed, reason = dispatch_execution.execution_choice_allowed("terra", ok_snap)
        self.assertTrue(allowed)
        self.assertEqual(reason, "terra_uses_eligible_gpt_pro_quota")

        # Rejected when exhausted
        ex_snap = self._snap_with_pools(gpt_weekly=0.0, gpt_floor=10.0, gpt_tier="exhausted")
        allowed, reason = dispatch_execution.execution_choice_allowed("terra", ex_snap)
        self.assertFalse(allowed)
        self.assertEqual(reason, "terra_requires_eligible_gpt_quota")

        # Rejected when remaining <= floor
        low_snap = self._snap_with_pools(gpt_weekly=10.0, gpt_floor=10.0, gpt_tier="conserve")
        allowed, reason = dispatch_execution.execution_choice_allowed("terra", low_snap)
        self.assertFalse(allowed)
        self.assertEqual(reason, "terra_requires_eligible_gpt_quota")

        # Rejected when 5h window exhausted
        h5_snap = self._snap_with_pools(gpt_weekly=50.0, gpt_5h_status="ok", gpt_5h_pct=1.0)
        allowed, reason = dispatch_execution.execution_choice_allowed("terra", h5_snap)
        self.assertFalse(allowed)
        self.assertEqual(reason, "terra_requires_eligible_gpt_quota")

        # Eligible via sol_candidates (plan == pro)
        cand_snap = {
            "routing": {
                "threshold_percent": 10.0,
                "decision": {"status": "ok", "provider": "gemini-neon"},
                "sol_candidates": [
                    {"plan": "pro", "status": "ok", "remaining_percent": 30.0, "dynamic_floor": 10.0, "eligible": True}
                ],
            }
        }
        allowed, _ = dispatch_execution.execution_choice_allowed("terra", cand_snap)
        self.assertTrue(allowed)

    def test_task_kind_routing_matrix(self):
        cfg = self._cfg()
        both_ok = self._snap_with_pools(neon_eligible=True, gpt_weekly=50.0, gpt_tier="abundant")
        self.assertEqual(dispatch_execution.resolve_auto_choice(both_ok, task_kind="frontend", config=cfg)[0], "helium")
        self.assertEqual(dispatch_execution.resolve_auto_choice(both_ok, task_kind="ui", config=cfg)[0], "helium")
        self.assertEqual(dispatch_execution.resolve_auto_choice(both_ok, task_kind="docs", config=cfg)[0], "helium")
        self.assertEqual(dispatch_execution.resolve_auto_choice(both_ok, task_kind="backend", config=cfg)[0], "terra")
        self.assertEqual(dispatch_execution.resolve_auto_choice(both_ok, task_kind="fix", config=cfg)[0], "terra")
        self.assertEqual(dispatch_execution.resolve_auto_choice(both_ok, task_kind="ops", config=cfg)[0], "terra")
        self.assertEqual(dispatch_execution.resolve_auto_choice(both_ok, task_kind="bulk", config=cfg)[0], "dsh")

        # frontend falls back to terra when helium unavailable
        only_terra = self._snap_with_pools(provider="gpt-sol", neon_eligible=False, neon_weekly=2.0, gpt_weekly=50.0, gpt_tier="abundant")
        self.assertEqual(dispatch_execution.resolve_auto_choice(only_terra, task_kind="frontend", config=cfg)[0], "terra")
        # auto medium also falls back to terra when helium unavailable and terra eligible
        self.assertEqual(dispatch_execution.resolve_auto_choice(only_terra, complexity="medium", task_kind="auto", config=cfg)[0], "terra")

        # backend falls back to helium when terra unavailable
        only_helium = self._snap_with_pools(provider="gemini-neon", neon_eligible=True, gpt_weekly=2.0, gpt_tier="exhausted")
        self.assertEqual(dispatch_execution.resolve_auto_choice(only_helium, task_kind="backend", config=cfg)[0], "helium")

        # both unavailable -> dsh
        neither = self._snap_with_pools(provider="none", neon_eligible=False, neon_weekly=2.0, gpt_weekly=2.0, gpt_tier="exhausted")
        self.assertEqual(dispatch_execution.resolve_auto_choice(neither, task_kind="frontend", config=cfg)[0], "dsh")
        self.assertEqual(dispatch_execution.resolve_auto_choice(neither, task_kind="backend", config=cfg)[0], "dsh")

    def test_example_config_contains_terra_choice(self):
        cfg = self._cfg()
        terra = cfg["diy"]["layers"]["execution"]["choices"]["terra"]
        self.assertEqual(terra["agent"], "codex")
        self.assertEqual(terra["model"], "nas/group/gpt-6-1-terra")
        self.assertEqual(terra["effort"], "medium")
        self.assertIn("analysis_chats_by_vendor", cfg)

    def test_standard_tier_5h_protection_for_helium_and_terra(self):
        cfg = self._cfg()
        cfg.setdefault("routing_policy", {})["sol_allowed_plans"] = ["pro", "plus"]
        cfg["routing_policy"]["plus_disabled"] = False
        # standard tier (consumer + plus): both below 20% 5h -> fall back to dsh
        snap_both_low = {
            "entries": [
                {"provider": "gemini-neon", "window": "weekly", "status": "ok", "tier": "consumer", "remaining_percent": 60.0},
                {"provider": "gemini-neon", "window": "5h", "status": "ok", "tier": "consumer", "remaining_percent": 15.0},
                {"provider": "gpt-sol", "plan": "plus", "window": "weekly", "status": "ok", "remaining_percent": 55.0},
                {"provider": "gpt-sol", "plan": "plus", "window": "5h", "status": "ok", "remaining_percent": 12.0},
            ],
            "routing": {
                "threshold_percent": 10.0,
                "decision": {"status": "ok", "provider": "gemini-neon"},
                "steps": [{"stage": "neon_main", "eligible": True}],
                "dynamic_budget": {
                    "gemini-neon": {"remaining_percent": 60.0, "dynamic_floor": 10.0, "budget_tier": "abundant"},
                    "gpt-sol": {"remaining_percent": 55.0, "dynamic_floor": 10.0, "budget_tier": "abundant"},
                },
            },
        }
        c_fe, i_fe = dispatch_execution.resolve_auto_choice(snap_both_low, task_kind="frontend", config=cfg)
        self.assertEqual(c_fe, "dsh")
        self.assertEqual(i_fe["neon_plan_tier"], "standard")
        self.assertFalse(i_fe["neon_5h_ok"])
        self.assertFalse(i_fe["gpt_5h_ok"])

        c_be, _ = dispatch_execution.resolve_auto_choice(snap_both_low, task_kind="backend", config=cfg)
        self.assertEqual(c_be, "dsh")

        # standard tier: helium 15% (<20%), terra 40% (>=20%) -> frontend shifts to terra
        snap_only_terra_healthy = json.loads(json.dumps(snap_both_low))
        snap_only_terra_healthy["entries"][3]["remaining_percent"] = 40.0
        c_fe2, i_fe2 = dispatch_execution.resolve_auto_choice(snap_only_terra_healthy, task_kind="frontend", config=cfg)
        self.assertEqual(c_fe2, "terra")
        self.assertFalse(i_fe2["helium_auto_available"])
        self.assertTrue(i_fe2["terra_auto_available"])

        # 20x tier: 15% (>= 10% floor) -> routes normally to helium / terra
        snap_20x = {
            "entries": [
                {"provider": "gemini-neon", "window": "weekly", "status": "ok", "tier": "20x", "remaining_percent": 60.0},
                {"provider": "gemini-neon", "window": "5h", "status": "ok", "tier": "20x", "remaining_percent": 15.0},
                {"provider": "gpt-sol", "plan": "pro", "window": "weekly", "status": "ok", "remaining_percent": 55.0},
                {"provider": "gpt-sol", "plan": "pro", "window": "5h", "status": "ok", "remaining_percent": 15.0},
            ],
            "routing": {
                "threshold_percent": 10.0,
                "decision": {"status": "ok", "provider": "gemini-neon"},
                "steps": [{"stage": "neon_main", "eligible": True}],
                "dynamic_budget": {
                    "gemini-neon": {"remaining_percent": 60.0, "dynamic_floor": 10.0, "budget_tier": "abundant"},
                    "gpt-sol": {"remaining_percent": 55.0, "dynamic_floor": 10.0, "budget_tier": "abundant"},
                },
            },
        }
        self.assertEqual(dispatch_execution.resolve_auto_choice(snap_20x, task_kind="frontend", config=cfg)[0], "helium")
        self.assertEqual(dispatch_execution.resolve_auto_choice(snap_20x, task_kind="backend", config=cfg)[0], "terra")
        # P1: --complexity low 必须优先于 --task-kind
        c_low_fe, i_low_fe = dispatch_execution.resolve_auto_choice(snap_20x, complexity="low", task_kind="frontend", config=cfg)
        self.assertEqual(c_low_fe, "free")
        self.assertEqual(i_low_fe["reason"], "complexity_low_free")
        # P1: --task-kind review 明确路由到 terra
        c_rev, i_rev = dispatch_execution.resolve_auto_choice(snap_20x, complexity="medium", task_kind="review", config=cfg)
        self.assertEqual(c_rev, "terra")
        self.assertEqual(i_rev["pool_scores"]["terra"]["task_kind_bonus"], 50)

    def test_sol_allowed_plans_filters_tier_and_eligibility(self):
        cfg = self._cfg()
        cfg.setdefault("routing_policy", {})["sol_allowed_plans"] = ["pro"]
        snap = {
            "entries": [
                {"provider": "gpt-sol", "plan": "plus", "window": "weekly", "status": "ok", "remaining_percent": 90.0},
                {"provider": "gpt-sol", "plan": "plus", "window": "5h", "status": "ok", "remaining_percent": 1.0},
                {"provider": "gpt-sol", "plan": "pro", "window": "weekly", "status": "ok", "remaining_percent": 50.0},
                {"provider": "gpt-sol", "plan": "pro", "window": "5h", "status": "ok", "remaining_percent": 80.0},
            ],
            "routing": {
                "threshold_percent": 10.0,
                "decision": {"status": "ok", "provider": "gpt-sol", "plan": "pro"},
                "dynamic_budget": {"gpt-sol": {"remaining_percent": 50.0, "dynamic_floor": 10.0, "budget_tier": "abundant"}},
            },
        }
        self.assertEqual(dispatch_execution._extract_pool_tier("gpt-sol", snap, cfg), "20x")
        self.assertEqual(dispatch_execution._extract_sol_remaining(snap, cfg), (50.0, 80.0))
        self.assertTrue(dispatch_execution._gpt_pro_quota_eligible(snap, cfg))


if __name__ == "__main__":
    unittest.main()


def _three_pool_snapshot(neon=65.0, gpt=65.0, flash=65.0):
    snapshot = _make_snapshot(neon_weekly=neon, neon_5h=90.0, wb2api_pct=flash, sol_tier="normal")
    snapshot["routing"]["dynamic_budget"]["gpt-sol"].update(
        remaining_percent=gpt, short_window={"window": "5h", "remaining_percent": 90.0},
    )
    return snapshot


@pytest.mark.parametrize("provider, sprint_pool", [("gemini-neon", "helium"), ("gpt-sol", "terra")])
def test_sprint_first_then_spreads_across_all_three_main_pools(provider, sprint_pool):
    snapshot = _three_pool_snapshot(neon=42, gpt=45, flash=95)
    snapshot["routing"]["dynamic_budget"].update(sprint_active=True, sprint_provider=provider)
    active = dict.fromkeys(dispatch_execution.MAIN_POOLS, 0)
    selected = []
    for _ in dispatch_execution.MAIN_POOLS:
        choice, info = dispatch_execution.resolve_auto_choice(snapshot, task_kind="bulk", concurrency=active.copy())
        selected.append(choice)
        active[choice] += 1
    assert selected[0] == sprint_pool
    assert set(selected) == set(dispatch_execution.MAIN_POOLS)
    assert info["pool_scores"][sprint_pool]["sprint_bonus"] == 0


@pytest.mark.parametrize("neon, gpt, flash, expected", [(80, 70, 66, "helium"), (34, 75, 66, "terra"), (34, 45, 85, "dsh")])
def test_idle_pools_follow_live_quota(neon, gpt, flash, expected):
    snapshot = _three_pool_snapshot(neon, gpt, flash)
    choice, _ = dispatch_execution.resolve_auto_choice(snapshot, concurrency={})
    assert choice == expected


def test_dual_reset_has_no_sprint_bias_and_task_kind_is_weighted():
    snapshot = _three_pool_snapshot(neon=24, gpt=26, flash=95)
    snapshot["routing"]["dynamic_budget"].update(sprint_active=True, sprint_provider="gpt-sol", simultaneous_reset=True)
    choice, info = dispatch_execution.resolve_auto_choice(snapshot, task_kind="backend", concurrency={})
    assert choice == "dsh"
    assert info["sprint_pool"] is None
    assert info["pool_scores"]["terra"]["task_kind_bonus"] == 50


def test_soft_caps_prefer_open_pools_and_allow_least_loaded_when_all_full():
    snapshot = _three_pool_snapshot()
    config = {"execution_routing": {"concurrency_soft_limits": {"terra": 2}}}
    choice, info = dispatch_execution.resolve_auto_choice(
        snapshot, task_kind="frontend", config=config, concurrency={"helium": 1, "terra": 1, "dsh": 1},
    )
    assert choice == "terra"
    assert info["pool_scores"]["helium"]["at_soft_limit"]
    assert info["pool_scores"]["terra"]["soft_limit"] == 2
    choice, _ = dispatch_execution.resolve_auto_choice(
        snapshot, task_kind="frontend", config=config, concurrency={"helium": 2, "terra": 2, "dsh": 1},
    )
    assert choice == "dsh"


def test_sprint_cannot_override_5h_reserve_and_probe_failure_keeps_routing():
    snapshot = _three_pool_snapshot(neon=60, gpt=95, flash=45)
    budget = snapshot["routing"]["dynamic_budget"]
    budget.update(sprint_active=True, sprint_provider="gpt-sol")
    budget["gpt-sol"]["short_window"]["remaining_percent"] = 5.0
    choice, info = dispatch_execution.resolve_auto_choice(snapshot, concurrency={})
    assert choice == "helium"
    assert "terra" not in info["pool_scores"]
    budget["gpt-sol"]["short_window"]["remaining_percent"] = 90.0
    choice, info = dispatch_execution.resolve_auto_choice(snapshot, task_kind="frontend", concurrency=None)
    assert choice == "helium"
    assert info["concurrency"] is None
    assert info["pool_scores"]["terra"]["active"] is None


def test_probe_counts_only_live_primary_workers_across_pages(monkeypatch):
    def worker(dispatch, agent, **overrides):
        return {"dispatchId": dispatch, "agent": agent, "state": "ready", "liveness": "live",
                "outcome": "in_progress", "terminalState": "active", **overrides}

    terra = worker("terra-1", "codex/nas/group/gpt-6-1-terra")
    pages = [
        {"ok": True, "result": {"scope": {"source": "all"}, "nextCursor": "page-2", "workers": [
            terra, worker("helium-1", "antigravity/gemini-helium"), worker("sol-1", "codex/nas/group/gpt-6-2-sol"),
        ]}},
        {"workers": [terra, worker("flash-1", "codex/custom/group/flash"),
                     worker("free-1", "dsh/nas/group/free"),
                     worker("finished", "antigravity/gemini-helium", state="succeeded"),
                     worker("released", "antigravity/gemini-helium", terminalState="released")]},
    ]
    run = mock.Mock(side_effect=[mock.Mock(stdout=json.dumps(page)) for page in pages])
    monkeypatch.setattr(dispatch_execution.subprocess, "run", run)
    config = {"diy": {"layers": {"execution": {"choices": {"dsh": {"agent": "codex", "model": "custom/group/flash"}}}}}}
    assert dispatch_execution.probe_worker_concurrency(config) == {"helium": 1, "terra": 1, "dsh": 1}
    assert run.call_args_list[1].args[0][-2:] == ["--cursor", "page-2"]


@pytest.mark.parametrize("stdout", ["bad json", '{"ok":false}', '{"result":{"workers":[],"scope":{"source":"bound"}}}'])
def test_probe_failure_or_incomplete_scope_is_unknown(monkeypatch, stdout):
    monkeypatch.setattr(dispatch_execution.subprocess, "run", mock.Mock(return_value=mock.Mock(stdout=stdout)))
    assert dispatch_execution.probe_worker_concurrency() is None


def test_cli_dry_run_probes_auto_but_low_skips_live_reads(monkeypatch, capsys):
    quota = mock.Mock(return_value=_three_pool_snapshot())
    probe = mock.Mock(return_value={"helium": 1, "terra": 1, "dsh": 0})
    monkeypatch.setattr(dispatch_execution, "load_config", lambda _: {})
    monkeypatch.setattr(dispatch_execution, "load_quota_snapshot_cached", quota)
    monkeypatch.setattr(dispatch_execution, "probe_worker_concurrency", probe)
    cli = ["dispatch_execution.py", "--choice", "auto", "--task", "demo", "--handoff", "demo", "--dry-run"]
    monkeypatch.setattr(sys, "argv", cli + ["--complexity", "low", "--task-kind", "docs"])
    assert dispatch_execution.main() == 0
    assert json.loads(capsys.readouterr().out)["choice"] == "free"
    quota.assert_not_called()
    probe.assert_not_called()
    monkeypatch.setattr(sys, "argv", cli + ["--task-kind", "backend"])
    assert dispatch_execution.main() == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["choice"] == "dsh"
    assert payload["auto_routing"]["concurrency"]["terra"] == 1
    quota.assert_called_once()
    probe.assert_called_once()


class AdaptiveExecutionEffortTests(unittest.TestCase):
    def test_free_and_paid_effort(self):
        fn = dispatch_execution.resolve_execution_effort
        for agent, expected in (("codex", "xhigh"), ("antigravity", "xhigh"), ("dsh", "high")):
            self.assertEqual(fn("free", agent), (expected, "free_max_effort"))
        for choice, agent in (("helium", "antigravity"), ("terra", "codex"), ("dsh", "codex")):
            for complexity, expected in (("low", "medium"), ("medium", "medium"), ("high", "high")):
                self.assertEqual(fn(choice, agent, complexity=complexity, config_effort="xhigh"), (expected, "complexity_adaptive"))
        self.assertEqual(fn("dsh", "dsh", complexity="medium"), ("low", "complexity_adaptive"))
        self.assertEqual(fn("terra", "codex", explicit_effort="xhigh"), ("xhigh", "explicit"))
        self.assertEqual(fn("free", "dsh", explicit_effort="medium"), ("low", "explicit"))


def test_worker_spec_windows_cli_and_non_destructive_retry():
    spec = dispatch_execution.build_worker_spec("title", "task", "handoff", "dsh")
    assert "Windows 下调用含中文、反引号或复杂引号的 CLI" in spec
    assert "UTF-8 Python 脚本使用 subprocess.run([...])" in spec
    assert "严禁在 PowerShell 5.1 命令行硬拼转义" in spec
    assert "单条非破坏性命令报错" in spec
    assert "先自查换法重试 1 次" in spec
    assert "仅确认真正阻塞或触及安全红线时停止并汇报" in spec


def test_worker_spec_outcome_and_temporary_tool_recovery():
    spec = dispatch_execution.build_worker_spec("title", "task", "handoff", "dsh")
    for expected in (
        "按规完成核查",
        "实验证伪并无损回退",
        "外部环境、缺前置授权安全停手并给出完整报告",
        "均以 outcome=succeeded 交卷",
        "标题或首句写明阻塞、已回退或待确认",
        "仅执行崩溃、改坏现场或未交付任何有效结论时，才允许 outcome=failed",
        "遇缺临时工具或非破坏性小障碍",
        "先换路自查或合规获取临时工具 1 次",
    ):
        assert expected in spec


def test_owner_verbatim_guard():
    from dispatch_execution import build_worker_spec, build_continue_body
    for text in (build_worker_spec("title", "task", "handoff", "dsh", "原话\n第二行"), build_continue_body("title", "task", "handoff", "原话\n第二行")):
        assert text.startswith("【主人原文（原样传递，禁止改写、放大或夹带主观解读）】\n原话\n第二行")
        assert "【Skill 优先与防添油加醋铁律】" in text
    assert "【Skill 优先与防添油加醋铁律】" in build_worker_spec("title", "task", "handoff", "dsh")


def _boost_config():
    return {"execution_routing": {"temporary_boost_pool": {"enabled": True, "choice": "pi-ultra", "expires_at": "2099-01-01T00:00:00Z", "max_concurrency": 2}},
            "diy": {"layers": {"execution": {"choices": {"pi-ultra": {"agent": "pi", "model": "google-ai-ultra/gemini-helium", "effort": "medium"}}}}}}


def test_temporary_boost_route_and_fallbacks():
    import copy
    config = _boost_config()
    snap = _make_snapshot()
    resolve = dispatch_execution.resolve_auto_choice
    chosen, info = resolve(snap, config=config, concurrency={"pi-ultra": 0})
    assert (chosen, info["reason"]) == ("pi-ultra", "temporary_boost_pool")
    assert resolve(snap, config=config, concurrency={"pi-ultra": 1})[0] == "pi-ultra"
    assert resolve(snap, config=config, concurrency={"pi-ultra": 2})[0] in dispatch_execution.MAIN_POOLS
    assert resolve(snap, config=config, concurrency=None)[0] in dispatch_execution.MAIN_POOLS
    assert resolve(snap, config=config, concurrency={"pi-ultra": 0}, complexity="low")[0] == "free"
    for expiry in ("2000-01-01T00:00:00Z", "invalid", "2099-01-01T00:00:00"):
        c = copy.deepcopy(config)
        c["execution_routing"]["temporary_boost_pool"]["expires_at"] = expiry
        assert resolve(snap, config=c, concurrency={"pi-ultra": 0})[0] in dispatch_execution.MAIN_POOLS
    c = copy.deepcopy(config)
    c["execution_routing"]["temporary_boost_pool"]["enabled"] = False
    assert resolve(snap, config=c, concurrency={"pi-ultra": 0})[0] in dispatch_execution.MAIN_POOLS
    for guard in ("manual_only", "owner_approved_only"):
        c = copy.deepcopy(config)
        c["diy"]["layers"]["execution"]["choices"]["pi-ultra"][guard] = True
        assert resolve(snap, config=c, concurrency={"pi-ultra": 0})[0] in dispatch_execution.MAIN_POOLS
    c = copy.deepcopy(config)
    del c["diy"]["layers"]["execution"]["choices"]["pi-ultra"]
    assert resolve(snap, config=c, concurrency={"pi-ultra": 0})[0] in dispatch_execution.MAIN_POOLS
    snap["routing"]["decision"].update(sprint_active=True, sprint_provider="gemini-neon")
    chosen, info = resolve(snap, config=config, concurrency={"pi-ultra": 0, "helium": 0})
    assert chosen == "helium" and info["sprint_pool"] == "helium"
    snap["routing"]["decision"]["simultaneous_reset"] = True
    assert resolve(snap, config=config, concurrency={"pi-ultra": 0})[0] == "pi-ultra"


def test_pi_ultra_explicit_approval_gates():
    assert dispatch_execution.execution_choice_allowed("pi-ultra", None)[0]
    for choice in ("pi-ultra-neon", "pi-ultra-carbon"):
        assert not dispatch_execution.execution_choice_allowed(choice, None)[0]
        assert dispatch_execution.execution_choice_allowed(choice, None, owner_approved=True)[0]
        assert choice in dispatch_execution.EXECUTION_CHOICES


def test_resolve_routing_tags_defaults_and_custom():
    r1 = dispatch_execution.resolve_routing_tags("frontend, UI")
    assert r1["tags"] == ["frontend", "ui"]
    assert r1["task_kind"] == "frontend"
    assert r1["critical_chain"] is False
    assert r1["merge_mode"] == "supervised"

    r2 = dispatch_execution.resolve_routing_tags("batch", task_kind="auto")
    assert r2["task_kind"] == "bulk"

    # Explicit --task-kind is preserved
    r3 = dispatch_execution.resolve_routing_tags("frontend", task_kind="ops")
    assert r3["task_kind"] == "ops"

    # Critical tags auto-enable critical_chain and promote merge_mode to manual
    r4 = dispatch_execution.resolve_routing_tags("prod,trading")
    assert r4["critical_chain"] is True
    assert r4["merge_mode"] == "manual"

    # Critical tags forbid downgrading merge_mode even when explicitly requested
    r5 = dispatch_execution.resolve_routing_tags("critical", merge_mode="supervised")
    assert r5["critical_chain"] is True
    assert r5["merge_mode"] == "manual"
    r5b = dispatch_execution.resolve_routing_tags("live", merge_mode="auto")
    assert r5b["critical_chain"] is True
    assert r5b["merge_mode"] == "manual"
    r5c = dispatch_execution.resolve_routing_tags("docs", merge_mode="auto")
    assert r5c["critical_chain"] is False
    assert r5c["merge_mode"] == "auto"

    # Custom config routing_tags mapping
    custom_cfg = {"execution_routing": {"routing_tags": {"landing": "ui", "money": "critical"}}}
    r6 = dispatch_execution.resolve_routing_tags("landing,money", config=custom_cfg)
    assert r6["task_kind"] == "ui"
    assert r6["critical_chain"] is True
    assert r6["merge_mode"] == "manual"


def test_orders_ledger_truncation_and_cli_integration(tmp_path, monkeypatch, capsys):
    ledger = tmp_path / "out" / "orders-live.json"
    for i in range(55):
        dispatch_execution.record_order_entry(
            {"dispatch_id": f"ctx_{i}", "title": f"t{i}", "status": "dispatched"},
            ledger,
        )
    data = json.loads(ledger.read_text(encoding="utf-8"))
    assert len(data["orders"]) == 50
    assert data["orders"][0]["dispatch_id"] == "ctx_5"
    assert data["orders"][-1]["dispatch_id"] == "ctx_54"

    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps({"diy": {"layers": {"execution": {"default_choice": "dsh", "choices": {"dsh": {"agent": "dsh", "model": "nas/group/deepseek-v4-1-flash", "effort": "low"}}}}}}),
        encoding="utf-8",
    )
    snap_path = tmp_path / "out" / "unified-quota-live.json"
    snap_path.write_text(json.dumps(_make_snapshot()), encoding="utf-8")

    # critical tag forbids free
    monkeypatch.setattr(
        sys,
        "argv",
        ["dispatch_execution.py", "--config", str(cfg_path), "--choice", "free", "--tags", "critical,prod", "--task", "t", "--handoff", "h", "--dry-run"],
    )
    with pytest.raises(SystemExit) as exc:
        dispatch_execution.main()
    assert "free" in str(exc.value)

    # dry-run includes tags/merge_mode and does not write orders-live.json
    dry_ledger = tmp_path / "dry" / "out" / "orders-live.json"
    dry_cfg = tmp_path / "dry" / "config.json"
    dry_cfg.parent.mkdir(parents=True, exist_ok=True)
    dry_cfg.write_text(cfg_path.read_text(encoding="utf-8"), encoding="utf-8")
    (dry_cfg.parent / "out").mkdir(exist_ok=True)
    (dry_cfg.parent / "out" / "unified-quota-live.json").write_text(json.dumps(_make_snapshot()), encoding="utf-8")
    monkeypatch.setattr(
        sys,
        "argv",
        ["dispatch_execution.py", "--config", str(dry_cfg), "--choice", "auto", "--complexity", "medium", "--tags", "backend,fix", "--task", "fix bug", "--handoff", "do it", "--dry-run"],
    )
    assert dispatch_execution.main() == 0
    out_dry = json.loads(capsys.readouterr().out)
    assert out_dry["tags"] == ["backend", "fix"]
    assert out_dry["merge_mode"] == "supervised"
    assert out_dry["task_kind"] == "backend"
    assert not dry_ledger.exists()

    # non-dry-run writes orders-live.json
    class _FakeCompleted:
        stdout = json.dumps({"dispatch_id": "ctx_live_1"})

    monkeypatch.setattr(dispatch_execution.subprocess, "run", lambda *a, **kw: _FakeCompleted())
    monkeypatch.setattr(
        sys,
        "argv",
        ["dispatch_execution.py", "--config", str(dry_cfg), "--choice", "dsh", "--tags", "prod", "--item", "77", "--task", "prod task", "--handoff", "run"],
    )
    assert dispatch_execution.main() == 0
    out_live = json.loads(capsys.readouterr().out)
    assert out_live["launched"] is True
    assert out_live["tags"] == ["prod"]
    assert out_live["merge_mode"] == "manual"
    recorded = json.loads(dry_ledger.read_text(encoding="utf-8"))
    assert len(recorded["orders"]) == 1
    row = recorded["orders"][0]
    assert row["dispatch_id"] == "ctx_live_1"
    assert row["tags"] == ["prod"]
    assert row["merge_mode"] == "manual"
    assert row["item"] == "77"
    assert row["status"] == "dispatched"


def test_extract_dispatch_id_nested_result_and_upsert(tmp_path):
    assert dispatch_execution._extract_dispatch_id({"ok": True, "result": {"dispatchId": "ctx_nested_1"}}) == "ctx_nested_1"
    assert dispatch_execution._extract_dispatch_id({"result": {"data": {"dispatch_id": "ctx_nested_2"}}}) == "ctx_nested_2"
    assert dispatch_execution._extract_dispatch_id({"dispatchId": "ctx_top_1"}) == "ctx_top_1"
    assert dispatch_execution._extract_dispatch_id({"dispatch_id": "ctx_top_2"}) == "ctx_top_2"
    assert dispatch_execution._extract_dispatch_id({}) == ""

    ledger = tmp_path / "orders-live.json"
    dispatch_execution.record_order_entry({"dispatch_id": "ctx_dup", "title": "v1", "status": "dispatched"}, ledger)
    dispatch_execution.record_order_entry({"dispatch_id": "ctx_dup", "title": "v2", "status": "succeeded"}, ledger)
    data = json.loads(ledger.read_text(encoding="utf-8"))
    assert len(data["orders"]) == 1
    assert data["orders"][0]["title"] == "v2"
    assert data["orders"][0]["status"] == "succeeded"


def test_worker_spec_injects_merge_mode_and_receipt_envelope():
    manual_spec = dispatch_execution.build_worker_spec("t", "task", "h", "dsh", merge_mode="manual")
    assert "merge_mode=manual" in manual_spec
    assert "Needs you" in manual_spec
    assert "RECEIPT_JSON:" in manual_spec
    assert '"delivery":"completed|blocked|rolled_back"' in manual_spec

    sup_spec = dispatch_execution.build_worker_spec("t", "task", "h", "dsh", merge_mode="supervised")
    assert "merge_mode=supervised" in sup_spec

    auto_spec = dispatch_execution.build_worker_spec("t", "task", "h", "dsh", merge_mode="auto")
    assert "merge_mode=auto" in auto_spec


def test_order_ledger_write_failure_does_not_abort_dispatch(tmp_path, monkeypatch, capsys):
    cfg = tmp_path / "config.json"
    cfg.write_text(
        json.dumps({"diy": {"layers": {"execution": {"default_choice": "dsh", "choices": {"dsh": {"agent": "dsh", "model": "nas/group/deepseek-v4-1-flash", "effort": "low"}}}}}}),
        encoding="utf-8",
    )
    (tmp_path / "out").mkdir(exist_ok=True)
    (tmp_path / "out" / "unified-quota-live.json").write_text(json.dumps(_make_snapshot()), encoding="utf-8")

    class _FakeNested:
        stdout = json.dumps({"result": {"dispatchId": "ctx_safe_1"}})

    monkeypatch.setattr(dispatch_execution.subprocess, "run", lambda *a, **kw: _FakeNested())

    def _boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(dispatch_execution, "record_order_entry", _boom)
    monkeypatch.setattr(
        sys,
        "argv",
        ["dispatch_execution.py", "--config", str(cfg), "--choice", "dsh", "--task", "t", "--handoff", "h"],
    )
    assert dispatch_execution.main() == 0
    out = json.loads(capsys.readouterr().out)
    assert out["launched"] is True
    assert "disk full" in out["order_ledger_warning"]

