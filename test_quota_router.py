#!/usr/bin/env python3
"""Quota router tests for the two-account policy (Neon 20x main + GPT Pro Sol)."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import collect_quota
import dispatch_branch
import dispatch_execution
import dispatch_worker
import quota_router


HERE = Path(__file__).resolve().parent
_EXAMPLE_CONFIG_PATH = HERE / "config.example.json"
CONFIG = json.loads(
    (_EXAMPLE_CONFIG_PATH if _EXAMPLE_CONFIG_PATH.is_file() else HERE / "config.json").read_text(encoding="utf-8")
)
FIXTURES = HERE / "fixtures"


RETIRED_SUB = {"account": "retired-2x", "account_id": "retired", "tier": "2x"}


def neon(role, window, remaining, status="ok", reset_at="2026-12-27T01:00:00Z", active=True):
    role_config = CONFIG["neon"]["roles"].get(role, RETIRED_SUB)
    return quota_router.make_entry(
        provider="gemini-neon",
        account=role_config["account"],
        model="Gemini Neon",
        window=window,
        remaining_percent=remaining,
        reset_at=reset_at,
        status=status,
        read_at="2026-12-21T04:50:00Z",
        account_role=role,
        account_id=role_config["account_id"],
        tier=role_config["tier"],
        active=active,
    )


def sol(plan="pro", window="weekly", remaining=95, account="codex/pro", reset_at="2026-12-27T01:00:00Z"):
    return quota_router.make_entry(
        provider="gpt-sol",
        account=account,
        model="GPT/Codex Sol",
        window=window,
        remaining_percent=remaining,
        reset_at=reset_at,
        status="ok",
        read_at="2026-12-21T04:50:00Z",
        plan=plan,
        active=False,
    )


class RouterTests(unittest.TestCase):
    def decide(self, entries):
        return quota_router.decide_route(entries, CONFIG, now="2026-12-21T04:50:00Z")

    def test_main_respects_5h_short_window_guard(self):
        # Weekly > 10% and 5h > 2% -> Gemini Neon selected
        ok_res = self.decide([neon("main", "weekly", 11), neon("main", "5h", 15)])
        self.assertEqual(ok_res["decision"]["account"], CONFIG["neon"]["roles"]["main"]["account"])
        self.assertEqual(ok_res["decision"]["window"], "weekly")
        # Weekly > 10% but 5h <= 2% -> blocks Neon and routes around to Sol when Sol is eligible
        exhausted_res = self.decide([neon("main", "weekly", 80), neon("main", "5h", 0), sol(remaining=45)])
        self.assertEqual(exhausted_res["decision"]["account"], "codex/pro")
        self.assertTrue(exhausted_res["steps"][0]["reason"].startswith("5h_window_exhausted"))
        # Both blocked by 5h / weekly -> schedule recommendation prefers earlier 5h reset
        both_bad = self.decide([
            neon("main", "weekly", 80, reset_at="2026-12-29T00:00:00Z"),
            neon("main", "5h", 0, reset_at="2026-12-21T06:00:00Z"),
            sol("pro", "weekly", 8, reset_at="2026-12-27T00:00:00Z"),
        ])
        self.assertEqual(both_bad["decision"]["status"], "owner_decision_required")
        self.assertEqual(both_bad["owner_recommendations"]["schedule_recommendation"]["run_at"], "2026-12-21T06:00:00Z")

    def test_parse_orca_codex_quota_sanitized_no_email(self):
        payload = {
            "ok": True,
            "result": {
                "accounts": [{"email": "sample-owner@example.com"}],
                "rateLimits": {
                    "codex": {
                        "provider": "codex",
                        "session": {"usedPercent": 10, "windowMinutes": 300, "resetsAt": 1798264786000},
                        "weekly": {"usedPercent": 1, "windowMinutes": 10080, "resetsAt": 1798851586000},
                        "planType": "plus",
                        "status": "ok",
                    }
                },
            },
        }
        cfg = {"sol": {"provider": "gpt-sol", "model": "GPT/Codex Sol"}}
        entries = quota_router.parse_orca_codex_quota(payload, cfg, read_at="2026-12-26T05:00:00Z")
        self.assertEqual(len(entries), 2)
        by_w = {e["window"]: e for e in entries}
        self.assertEqual(by_w["weekly"]["remaining_percent"], 99.0)
        self.assertEqual(by_w["5h"]["remaining_percent"], 90.0)
        self.assertEqual(by_w["weekly"]["plan"], "plus")
        self.assertEqual(by_w["weekly"]["account"], "orca-codex")
        self.assertTrue(by_w["weekly"]["reset_at"].endswith("Z"))
        self.assertNotIn("sample-owner", json.dumps(entries))
        self.assertNotIn("example.com", json.dumps(entries))

    def test_resolve_sol_quota_source_modes(self):
        self.assertEqual(quota_router.resolve_sol_quota_source({"sol": {"quota_source": "orca", "ssh_host": "host"}}), "orca")
        self.assertEqual(quota_router.resolve_sol_quota_source({"sol": {"quota_source": "magpie", "ssh_host": ""}}), "magpie")
        self.assertEqual(quota_router.resolve_sol_quota_source({"sol": {"quota_source": "auto", "ssh_host": ""}}), "orca")
        self.assertEqual(quota_router.resolve_sol_quota_source({"sol": {"quota_source": "auto", "ssh_host": "your-magpie-host"}}), "orca")
        self.assertEqual(quota_router.resolve_sol_quota_source({"sol": {"quota_source": "auto", "ssh_host": "gateway"}}), "magpie")
        self.assertEqual(quota_router.resolve_sol_quota_source({"sol": {"quota_source": "auto", "local_command": ["magpie", "quota", "--json"]}}), "magpie")

    def test_main_at_ten_switches_to_sol_even_if_retired_account_has_quota(self):
        result = self.decide([neon("main", "weekly", 10), neon("sub", "weekly", 100), neon("sub", "5h", 100), sol(remaining=46)])
        self.assertEqual(result["decision"]["account"], "codex/pro")

    def test_retired_sub_account_is_never_routed(self):
        result = self.decide([neon("main", "weekly", 9), neon("sub", "weekly", 100), neon("sub", "5h", 100)])
        self.assertEqual(result["decision"]["status"], "owner_decision_required")
        self.assertEqual([step["stage"] for step in result["steps"]], ["neon_main", "sol_pro"])

    def test_inactive_neon_main_cannot_use_retired_active_account(self):
        result = self.decide([neon("main", "weekly", 100, active=False), sol(remaining=46)])
        self.assertEqual(result["decision"]["account"], "codex/pro")

    def test_sol_requires_pro_and_ten_percent_weekly(self):
        result = self.decide([neon("main", "weekly", 9), sol("pro", "weekly", 10)])
        self.assertEqual(result["decision"]["account"], "codex/pro")

    def test_sol_below_ten_requires_owner_choice(self):
        result = self.decide([neon("main", "weekly", 9), sol("pro", "weekly", 9.99)])
        self.assertEqual(result["decision"]["status"], "owner_decision_required")

    def test_plus_is_never_selected(self):
        pro_cfg = json.loads(json.dumps(CONFIG))
        pro_cfg["routing_policy"]["sol_allowed_plans"] = ["pro"]
        pro_cfg["routing_policy"]["plus_disabled"] = True
        result = quota_router.decide_route(
            [neon("main", "weekly", 9), sol("plus", "weekly", 100, account="codex/plus")],
            pro_cfg,
            now="2026-12-21T04:50:00Z",
        )
        self.assertEqual(result["decision"]["status"], "owner_decision_required")
        self.assertEqual(result["sol_candidates"][0]["reason"], "plan_disabled")

    def test_monthly_only_account_is_not_selected(self):
        result = self.decide([neon("main", "weekly", 9), sol("free", "monthly", 100, account="codex/free")])
        self.assertEqual(result["decision"]["status"], "owner_decision_required")

    def test_all_unavailable_returns_owner_decision_required(self):
        result = self.decide([])
        self.assertEqual(result["decision"]["status"], "owner_decision_required")
        self.assertEqual(result["decision"]["reason"], "all_enabled_accounts_unavailable_ask_owner_force_or_schedule")
        report = result["owner_decision_report"]
        self.assertEqual(report["message"], "当前没有符合自动路由条件的额度")
        self.assertIn("neon_20x", report["accounts"])
        self.assertIn("force", report["options"])
        self.assertIn("schedule", report["options"])

    def test_owner_report_excludes_retired_sub_account(self):
        result = self.decide([
            neon("main", "weekly", 10),
            neon("sub", "weekly", 29),
            neon("sub", "5h", 19),
            sol("pro", "weekly", 9),
        ])
        self.assertEqual(set(result["owner_decision_report"]["accounts"]), {"neon_20x", "gpt_pro"})

    def test_force_recommendation_prefers_more_remaining(self):
        # 距重置 20h / 44h -> 动态底线分别为 3% / 6%（二维动态预算），故用 2% 与 5% 保持两条通道都不可用。
        result = self.decide([
            neon("main", "weekly", 2, reset_at="2026-12-22T01:00:00Z"),
            sol("pro", "weekly", 5, reset_at="2026-12-23T01:00:00Z"),
        ])
        self.assertEqual(result["dynamic_budget"]["gemini-neon"]["dynamic_floor"], 3.0)
        self.assertEqual(result["dynamic_budget"]["gpt-sol"]["dynamic_floor"], 6.0)
        recommendation = result["owner_recommendations"]["force_recommendation"]
        self.assertEqual(recommendation["label"], "GPT Pro Sol")
        self.assertEqual(result["owner_recommendations"]["schedule_recommendation"]["run_at"], "2026-12-22T01:00:00Z")

    def test_sol_tie_breaks_on_earliest_reset(self):
        result = self.decide([
            neon("main", "weekly", 9),
            sol("pro", "weekly", 95, account="codex/pro-a", reset_at="2026-12-27T02:00:00Z"),
            sol("pro", "weekly", 95, account="codex/pro-b", reset_at="2026-12-27T01:00:00Z"),
        ])
        self.assertEqual(result["decision"]["account"], "codex/pro-b")

    def test_offline_collection_is_sanitized(self):
        result = collect_quota.collect(CONFIG, offline_dir=str(FIXTURES))
        self.assertTrue(result["read_only"])
        self.assertEqual(len(result["sources"]), 3)
        self.assertTrue(all(source["ok"] for source in result["sources"]))
        dumped = json.dumps(result, ensure_ascii=False)
        self.assertNotIn("@", dumped)
        self.assertNotIn("example.invalid", dumped)
        self.assertNotIn('"holds":', dumped)
        self.assertNotIn('"tokens":', dumped)

    def test_layer_model_mapping_is_configurable(self):
        self.assertEqual(
            dispatch_branch.branch_spec({"provider": "gemini-neon"}, CONFIG),
            ("antigravity", "gemini-4-neon", "high"),
        )
        self.assertEqual(
            dispatch_branch.branch_spec({"provider": "gpt-sol", "plan": "pro"}, CONFIG),
            ("codex", "nas/group/gpt-6-2-sol", "medium"),
        )

    def test_execution_layer_has_deepseek_default_and_helium_option(self):
        execution = CONFIG["diy"]["layers"]["execution"]
        self.assertEqual(execution["default_choice"], "auto")
        self.assertEqual(execution["choices"]["dsh"]["agent"], "dsh")
        self.assertEqual(execution["choices"]["dsh"]["effort"], "low")
        self.assertNotIn("lite", execution["choices"])
        self.assertEqual(execution["choices"]["free"]["model"], "nas/group/free")
        self.assertEqual(execution["choices"]["helium"]["agent"], "antigravity")
        self.assertEqual(execution["choices"]["helium"]["model"], "gemini-helium")
        self.assertEqual(execution["choices"]["helium"]["effort"], "medium")
        self.assertTrue(execution["choices"]["self-neon"]["owner_approved_only"])
        self.assertTrue(execution["choices"]["self-sol"]["owner_approved_only"])

    def test_review_modes_have_requested_models_and_efforts(self):
        reviews = CONFIG["diy"]["layers"]["reviews"]
        self.assertEqual(
            [(reviewer["name"], reviewer["effort"]) for reviewer in reviews["bilateral"]["reviewers"]],
            [("Carbon", "high"), ("Astra 6.3", "medium")],
        )
        self.assertEqual(
            [(reviewer["name"], reviewer["effort"]) for reviewer in reviews["trilateral"]["reviewers"]],
            [("Carbon", "high"), ("Astra 6.3", "medium"), ("Opus", "high")],
        )

    def test_special_workers_use_armor_and_explicit_prompt_profiles(self):
        workers = CONFIG["diy"]["layers"]["special_workers"]["choices"]
        self.assertEqual(
            (workers["pjdsh"]["agent"], workers["pjdsh"]["model"], workers["pjdsh"]["prompt_id"]),
            ("dsh", "nas/armor/group-deepseek-v4-1-flash", "pjdsh"),
        )
        self.assertEqual(
            (workers["pjpi"]["agent"], workers["pjpi"]["model"], workers["pjpi"]["prompt_id"]),
            ("pi", "nas/armor/group-deepseek-v4-1-flash", "pjpi"),
        )
        self.assertEqual(workers["pjdsh"]["effort"], "high")
        self.assertEqual(workers["pjpi"]["effort"], "high")

    def test_special_worker_prompt_contains_selected_profile(self):
        selected = dispatch_worker.worker_spec("pjpi", CONFIG)
        prompt = dispatch_worker.build_prompt(selected, "检查 NAS", "已有结论")
        self.assertIn("特殊指定 Worker pjpi", prompt)
        self.assertIn("原始任务：\n检查 NAS", prompt)
        self.assertIn("已有上下文：\n已有结论", prompt)

    def test_helium_shares_neon_quota_gate(self):
        allowed, reason = dispatch_execution.execution_choice_allowed(
            "helium",
            {"routing": {"decision": {"provider": "gemini-neon"}}},
        )
        self.assertTrue(allowed)
        self.assertEqual(reason, "helium_shares_neon_eligible_agy_quota")
        allowed, reason = dispatch_execution.execution_choice_allowed(
            "helium",
            {"routing": {"decision": {"provider": "gpt-sol"}}},
        )
        self.assertFalse(allowed)
        self.assertEqual(reason, "helium_requires_neon_eligible_agy_quota")

    def test_hub_and_router_exempt_from_three_layer(self):
        exempt = {str(x).lower() for x in CONFIG.get("three_layer_exempt_bots", [])}
        self.assertIn("router", exempt)
        self.assertIn("hub", exempt)
        self.assertNotIn("Hub", CONFIG.get("analysis_chats", {}))


class DynamicBudgetTests(unittest.TestCase):
    NOW = "2026-12-21T04:50:00Z"

    def budget(self, remaining, reset_at, sprint_signal=None, config=None):
        return quota_router.compute_dynamic_budget(
            remaining, reset_at, self.NOW, config or CONFIG, sprint_signal=sprint_signal
        )

    def test_floor_schedule_bands(self):
        cases = [
            ("2026-12-27T04:50:00Z", 144.0, 10.0, "floor_schedule"),  # >48h
            ("2026-12-23T05:50:00Z", 49.0, 10.0, "floor_schedule"),
            ("2026-12-23T04:50:00Z", 48.0, 6.0, "floor_schedule"),  # 24~48h 上界
            ("2026-12-23T00:50:00Z", 44.0, 6.0, "floor_schedule"),
            ("2026-12-22T04:50:00Z", 24.0, 3.0, "floor_schedule"),  # 12~24h 上界
            ("2026-12-22T00:50:00Z", 20.0, 3.0, "floor_schedule"),
            ("2026-12-21T22:50:00Z", 18.0, 1.0, "sprint"),  # 临近自然重置 <=18h
            ("2026-12-21T16:50:00Z", 12.0, 1.0, "sprint"),
            ("2026-12-21T07:50:00Z", 3.0, 1.0, "sprint"),
        ]
        for reset_at, hours, floor, source in cases:
            out = self.budget(50.0, reset_at)
            self.assertAlmostEqual(out["hours_to_reset"], hours, places=1)
            self.assertEqual(out["dynamic_floor"], floor, reset_at)
            self.assertEqual(out["floor_source"], source, reset_at)

    def test_no_reset_at_falls_back_to_static_ten_percent(self):
        out = self.budget(50.0, None)
        self.assertEqual(out["dynamic_floor"], 10.0)
        self.assertEqual(out["floor_source"], "static_fallback")
        self.assertIsNone(out["hours_to_reset"])
        self.assertEqual(out["budget_tier"], "abundant")

    def test_budget_tiers_cover_five_levels(self):
        far = "2026-12-27T04:50:00Z"  # 144h -> floor 10
        mid = "2026-12-23T00:50:00Z"  # 44h -> floor 6
        near = "2026-12-21T07:50:00Z"  # 3h -> sprint floor 1
        self.assertEqual(self.budget(80.0, far)["budget_tier"], "abundant")
        self.assertEqual(self.budget(12.0, far)["budget_tier"], "conserve")
        self.assertEqual(self.budget(12.0, mid)["budget_tier"], "normal")
        self.assertEqual(self.budget(5.0, mid)["budget_tier"], "exhausted")
        self.assertEqual(self.budget(30.0, near)["budget_tier"], "sprint")
        self.assertEqual(self.budget(None, far)["budget_tier"], "exhausted")

    def test_sprint_signal_lowers_floor_and_marks_sprint_tier(self):
        signal = {
            "event_id": "reset-watch-161",
            "provider": "gpt-sol",
            "kind": "direct_reset",
            "certainty": "confirmed_scheduled",
            "time_precision": "exact",
            "reset_at": "2026-12-25T04:50:00Z",  # 96h 后（超出 48h 冲刺窗）
        }
        out = self.budget(20.0, "2026-12-27T04:50:00Z", sprint_signal=signal)
        # 精确直接重置时间更早 -> effective_reset_at 提前，但 >48h 不激活冲刺
        self.assertEqual(out["effective_reset_at"], "2026-12-25T04:50:00Z")
        self.assertAlmostEqual(out["hours_to_reset"], 96.0, places=1)
        self.assertEqual(out["dynamic_floor"], 10.0)
        self.assertFalse(out["sprint_active"])

        in_window = dict(signal, reset_at="2026-12-22T04:50:00Z")  # 24h 后 -> 冲刺窗内
        out2 = self.budget(20.0, "2026-12-27T04:50:00Z", sprint_signal=in_window)
        self.assertTrue(out2["sprint_active"])
        self.assertEqual(out2["sprint_provider"], "gpt-sol")
        self.assertEqual(out2["dynamic_floor"], 1.0)
        self.assertEqual(out2["budget_tier"], "sprint")


class SprintRoutingTests(unittest.TestCase):
    NOW = "2026-12-21T04:50:00Z"

    def route(self, entries, reset_signals=None, now=None):
        return quota_router.decide_route(entries, CONFIG, now=now or self.NOW, reset_signals=reset_signals)

    @staticmethod
    def _sprint_signal(provider="gpt-sol", reset_at="2026-12-21T08:50:00Z", **kw):
        base = {
            "event_id": "reset-watch-161",
            "provider": provider,
            "kind": "direct_reset",
            "certainty": "confirmed_scheduled",
            "time_precision": "exact",
            "reset_at": reset_at,
            "status": "active",
        }
        base.update(kw)
        return base

    def test_codex_exact_direct_reset_routes_to_sol_sprint_even_when_neon_has_more(self):
        entries = [
            neon("main", "weekly", 90, reset_at="2026-12-27T01:00:00Z"),
            neon("main", "5h", 60, reset_at="2026-12-21T09:00:00Z"),
            sol("pro", "weekly", 30, reset_at="2026-12-27T01:00:00Z"),
            sol("pro", "5h", 40, reset_at="2026-12-21T09:00:00Z", account="codex/pro"),
        ]
        result = self.route(entries, reset_signals={"signals": {"reset-watch-161": self._sprint_signal()}})
        self.assertEqual(result["decision"]["provider"], "gpt-sol")
        self.assertEqual(result["decision"]["reason"], "sol_direct_reset_sprint")
        self.assertTrue(result["decision"]["sprint_active"])
        self.assertEqual(result["decision"]["sprint_provider"], "gpt-sol")
        self.assertTrue(result["dynamic_budget"]["sprint_active"])
        self.assertEqual(result["dynamic_budget"]["sprint_provider"], "gpt-sol")
        self.assertEqual(result["dynamic_budget"]["gpt-sol"]["budget_tier"], "sprint")
        self.assertEqual(result["dynamic_budget"]["gpt-sol"]["dynamic_floor"], 1.0)
        self.assertEqual(result["dynamic_budget"]["sprint_event_id"], "reset-watch-161")

    def test_sprint_still_blocked_by_5h_hard_gate(self):
        entries = [
            neon("main", "weekly", 90, reset_at="2026-12-27T01:00:00Z"),
            neon("main", "5h", 60, reset_at="2026-12-21T09:00:00Z"),
            sol("pro", "weekly", 30, reset_at="2026-12-27T01:00:00Z"),
            sol("pro", "5h", 0.5, reset_at="2026-12-21T09:00:00Z", account="codex/pro"),
        ]
        result = self.route(entries, reset_signals=[self._sprint_signal()])
        # 5h <= 2% 硬门控不可被冲刺绕过 -> 回落到常规优先级选 Neon
        self.assertEqual(result["decision"]["provider"], "gemini-neon")
        self.assertFalse(result["dynamic_budget"]["sprint_active"])

    def test_completed_or_expired_signal_does_not_sprint_and_returns_to_neon(self):
        entries = [
            neon("main", "weekly", 60, reset_at="2026-12-27T01:00:00Z"),
            neon("main", "5h", 60, reset_at="2026-12-21T09:00:00Z"),
            sol("pro", "weekly", 30, reset_at="2026-12-27T01:00:00Z"),
        ]
        completed = self._sprint_signal(certainty="completed", time_precision="none", reset_at=None)
        result = self.route(entries, reset_signals=[completed])
        self.assertEqual(result["decision"]["provider"], "gemini-neon")
        self.assertEqual(result["decision"]["reason"], "neon_main_available")
        self.assertFalse(result["dynamic_budget"]["sprint_active"])

        # 精确时间已过（now >= reset_at）-> 也不冲刺
        past = self._sprint_signal(reset_at="2026-12-21T04:00:00Z")
        result2 = self.route(entries, reset_signals=[past])
        self.assertEqual(result2["decision"]["provider"], "gemini-neon")
        self.assertFalse(result2["dynamic_budget"]["sprint_active"])

    def test_single_side_countdown_12h_auto_sprints_gpt_sol(self):
        # GPT 10h left, Gemini 100h left -> auto-sprint GPT Sol
        entries = [
            neon("main", "weekly", 80, reset_at="2026-12-25T08:50:00Z"),
            neon("main", "5h", 60, reset_at="2026-12-21T09:00:00Z"),
            sol("pro", "weekly", 35, reset_at="2026-12-21T14:50:00Z"),
            sol("pro", "5h", 50, reset_at="2026-12-21T09:00:00Z", account="codex/pro"),
        ]
        result = self.route(entries)
        self.assertEqual(result["decision"]["provider"], "gpt-sol")
        self.assertEqual(result["decision"]["reason"], "sol_countdown_auto_sprint")
        self.assertTrue(result["dynamic_budget"]["sprint_active"])
        self.assertEqual(result["dynamic_budget"]["sprint_provider"], "gpt-sol")
        self.assertTrue(result["dynamic_budget"]["countdown_auto_sprint"])
        self.assertFalse(result["dynamic_budget"]["simultaneous_reset"])

    def test_confirmed_estimated_deadline_triggers_12h_auto_sprint(self):
        # Confirmed direct reset with estimated deadline 8h away -> triggers 12h auto-sprint
        entries = [
            neon("main", "weekly", 80, reset_at="2026-12-25T08:50:00Z"),
            neon("main", "5h", 60, reset_at="2026-12-21T09:00:00Z"),
            sol("pro", "weekly", 35, reset_at="2026-12-25T08:50:00Z"),
            sol("pro", "5h", 50, reset_at="2026-12-21T09:00:00Z", account="codex/pro"),
        ]
        est_sig = self._sprint_signal(
            event_id="reset-watch-est",
            provider="gpt-sol",
            time_precision="estimated",
            reset_at="2026-12-21T12:50:00Z",  # 8h after NOW
        )
        result = self.route(entries, reset_signals=[est_sig])
        self.assertEqual(result["decision"]["provider"], "gpt-sol")
        self.assertEqual(result["decision"]["reason"], "sol_countdown_auto_sprint")
        self.assertTrue(result["dynamic_budget"]["sprint_active"])
        self.assertTrue(result["dynamic_budget"]["countdown_auto_sprint"])
        self.assertEqual(result["dynamic_budget"]["sprint_provider"], "gpt-sol")

    def test_none_reset_time_or_possible_signal_does_not_auto_sprint(self):
        entries = [
            neon("main", "weekly", 80, reset_at="2026-12-25T08:50:00Z"),
            neon("main", "5h", 60, reset_at="2026-12-21T09:00:00Z"),
            sol("pro", "weekly", 35, reset_at="2026-12-25T08:50:00Z"),
            sol("pro", "5h", 50, reset_at="2026-12-21T09:00:00Z", account="codex/pro"),
        ]
        no_time = self._sprint_signal(event_id="rw-none", time_precision="none", reset_at=None)
        possible = self._sprint_signal(event_id="rw-poss", certainty="possible", time_precision="estimated", reset_at="2026-12-21T10:50:00Z")
        result = self.route(entries, reset_signals=[no_time, possible])
        self.assertEqual(result["decision"]["provider"], "gemini-neon")
        self.assertEqual(result["decision"]["reason"], "neon_main_available")
        self.assertFalse(result["dynamic_budget"]["sprint_active"])
        self.assertFalse(result["dynamic_budget"]["countdown_auto_sprint"])

    def test_simultaneous_reset_marks_both_and_keeps_normal_allocation(self):
        # Gemini 10h left, GPT 11h left -> simultaneous_reset=True, sprint_provider="both", floors=1.0
        entries = [
            neon("main", "weekly", 40, reset_at="2026-12-21T14:50:00Z"),
            neon("main", "5h", 60, reset_at="2026-12-21T09:00:00Z"),
            sol("pro", "weekly", 35, reset_at="2026-12-21T15:50:00Z"),
            sol("pro", "5h", 50, reset_at="2026-12-21T09:00:00Z", account="codex/pro"),
        ]
        result = self.route(entries)
        self.assertEqual(result["decision"]["provider"], "gemini-neon")
        self.assertEqual(result["decision"]["reason"], "neon_main_available")
        self.assertTrue(result["dynamic_budget"]["simultaneous_reset"])
        self.assertTrue(result["dynamic_budget"]["sprint_active"])
        self.assertEqual(result["dynamic_budget"]["sprint_provider"], "both")
        self.assertEqual(result["dynamic_budget"]["gemini-neon"]["dynamic_floor"], 1.0)
        self.assertEqual(result["dynamic_budget"]["gpt-sol"]["dynamic_floor"], 1.0)

    def test_gemini_exact_direct_reset_sprints_neon(self):
        entries = [
            neon("main", "weekly", 4, reset_at="2026-12-27T01:00:00Z"),
            neon("main", "5h", 50, reset_at="2026-12-21T09:00:00Z"),
            sol("pro", "weekly", 80, reset_at="2026-12-27T01:00:00Z"),
        ]
        result = self.route(entries, reset_signals=[self._sprint_signal(provider="gemini-neon", reset_at="2026-12-21T08:50:00Z")])
        self.assertEqual(result["decision"]["provider"], "gemini-neon")
        self.assertEqual(result["decision"]["reason"], "neon_direct_reset_sprint")
        self.assertTrue(result["decision"]["sprint_active"])
        self.assertEqual(result["decision"]["sprint_provider"], "gemini-neon")

    def test_reset_card_and_possible_signals_never_route_or_sprint(self):
        entries = [
            neon("main", "weekly", 60, reset_at="2026-12-27T01:00:00Z"),
            neon("main", "5h", 60, reset_at="2026-12-21T09:00:00Z"),
            sol("pro", "weekly", 30, reset_at="2026-12-27T01:00:00Z"),
        ]
        card = self._sprint_signal(kind="reset_card")
        possible = self._sprint_signal(certainty="possible", event_id="reset-watch-162")
        result = self.route(entries, reset_signals=[card, possible])
        self.assertEqual(result["decision"]["provider"], "gemini-neon")
        self.assertEqual(result["decision"]["reason"], "neon_main_available")
        self.assertFalse(result["dynamic_budget"]["sprint_active"])
        self.assertEqual(result["dynamic_budget"]["sprint_signals"], [])

    def test_dynamic_floor_allows_low_remaining_close_to_reset(self):
        # 距周重置 20h -> Neon 底线 3%：4% 也能路由到 Neon
        entries = [
            neon("main", "weekly", 4, reset_at="2026-12-22T00:50:00Z"),
            neon("main", "5h", 50, reset_at="2026-12-21T09:00:00Z"),
        ]
        result = self.route(entries)
        self.assertEqual(result["decision"]["provider"], "gemini-neon")
        self.assertEqual(result["dynamic_budget"]["gemini-neon"]["dynamic_floor"], 3.0)
        self.assertEqual(result["threshold_percent"], 3.0)

    def test_sol_dynamic_floor_used_for_eligibility(self):
        entries = [
            neon("main", "weekly", 1, reset_at="2026-12-27T01:00:00Z"),
            neon("main", "5h", 50, reset_at="2026-12-21T09:00:00Z"),
            sol("pro", "weekly", 7, reset_at="2026-12-23T00:50:00Z"),  # 44h -> floor 6
        ]
        result = self.route(entries)
        self.assertEqual(result["decision"]["provider"], "gpt-sol")
        self.assertEqual(result["dynamic_budget"]["gpt-sol"]["dynamic_floor"], 6.0)

    def test_routing_without_reset_signals_matches_legacy_signature(self):
        result = quota_router.decide_route(
            [neon("main", "weekly", 50), neon("main", "5h", 50)], CONFIG, now=self.NOW
        )
        self.assertEqual(result["decision"]["provider"], "gemini-neon")
        self.assertIn("dynamic_budget", result)


class QuotaSurgeTests(unittest.TestCase):
    def test_surge_threshold_is_fifteen_percent(self):
        prev = {"providers": {"gpt-sol": {"remaining_percent": 20.0}, "gemini-neon": {"remaining_percent": 10.0}}}
        cur = {"gpt-sol": {"remaining_percent": 35.0}, "gemini-neon": {"remaining_percent": 24.9}}
        surges = collect_quota.detect_quota_surges(cur, prev, CONFIG, detected_at="2026-12-22T16:00:00Z")
        self.assertEqual(len(surges), 1)
        self.assertEqual(surges[0]["provider"], "gpt-sol")
        self.assertEqual(surges[0]["previous_percent"], 20.0)
        self.assertEqual(surges[0]["current_percent"], 35.0)
        self.assertEqual(surges[0]["delta_percent"], 15.0)
        self.assertEqual(surges[0]["detected_at"], "2026-12-22T16:00:00Z")

    def test_surge_end_to_end_against_last_snapshot_file(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            snapshot = {
                "captured_at": "2026-12-22T15:00:00Z",
                "providers": {"gpt-sol": {"remaining_percent": 10.0}, "gemini-neon": {"remaining_percent": 0.0}},
            }
            (Path(tmp) / "last-quota-snapshot.json").write_text(
                json.dumps(snapshot, ensure_ascii=False), encoding="utf-8"
            )
            pro_cfg = json.loads(json.dumps(CONFIG))
            pro_cfg["routing_policy"]["sol_allowed_plans"] = ["pro"]
            pro_cfg["routing_policy"]["plus_disabled"] = True
            pro_cfg["sol"]["enabled_plans"] = ["pro"]
            first = collect_quota.collect(pro_cfg, offline_dir=str(FIXTURES), state_dir=tmp)
            surges = {s["provider"]: s for s in first["quota_surges"]}
            self.assertIn("gpt-sol", surges)  # fixture 51% - 10% = 41%
            self.assertAlmostEqual(surges["gpt-sol"]["delta_percent"], 41.0, places=1)
            # 快照已更新 -> 第二次采集不再报突增
            second = collect_quota.collect(pro_cfg, offline_dir=str(FIXTURES), state_dir=tmp)
            self.assertEqual(second["quota_surges"], [])

    def test_collect_reads_reset_signals_store_for_routing(self):
        import tempfile
        from datetime import datetime, timedelta, timezone

        reset_at = (datetime.now(timezone.utc) + timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M:%SZ")
        sprint_signal = {
            "event_id": "reset-watch-161",
            "provider": "gpt-sol",
            "kind": "direct_reset",
            "certainty": "confirmed_scheduled",
            "time_precision": "exact",
            "reset_at": reset_at,
            "status": "active",
            "summary": "test",
        }
        store = {"schema_version": 1, "updated_at": "2026-12-22T16:00:00Z", "signals": {"reset-watch-161": sprint_signal}}
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "reset-signals.json").write_text(json.dumps(store), encoding="utf-8")
            result = collect_quota.collect(CONFIG, offline_dir=str(FIXTURES), state_dir=tmp)
        self.assertTrue(result["reset_signals"]["loaded"])
        self.assertEqual(len(result["reset_signals"]["active_sprints"]), 1)
        self.assertEqual(result["routing"]["decision"]["reason"], "sol_direct_reset_sprint")
        self.assertEqual(result["routing"]["dynamic_budget"]["sprint_provider"], "gpt-sol")


class DispatchExecutionChoiceTests(unittest.TestCase):
    SNAPSHOT = {
        "routing": {
            "decision": {"provider": "gpt-sol"},
            "dynamic_budget": {
                "gemini-neon": {"budget_tier": "normal"},
                "gpt-sol": {"budget_tier": "normal"},
            },
        }
    }

    def test_lite_and_free_choices_are_always_allowed_without_owner_approval(self):
        for choice in ("lite", "free"):
            allowed, _ = dispatch_execution.execution_choice_allowed(choice, None)
            self.assertTrue(allowed, choice)
            self.assertIn(choice, dispatch_execution.EXECUTION_DEFAULTS)

    def test_auto_choice_maps_complexity(self):
        self.assertEqual(dispatch_execution.resolve_auto_choice(self.SNAPSHOT, complexity="low")[0], "free")
        self.assertEqual(dispatch_execution.resolve_auto_choice(self.SNAPSHOT, complexity="medium")[0], "dsh")
        choice, info = dispatch_execution.resolve_auto_choice(self.SNAPSHOT, complexity="high")
        self.assertEqual(choice, "dsh")
        self.assertEqual(info["complexity"], "high")
        self.assertFalse(info["helium_available"])

    def test_auto_high_prefers_helium_when_neon_is_eligible(self):
        snapshot = {
            "routing": {
                "decision": {"provider": "gemini-neon"},
                "dynamic_budget": {"gemini-neon": {"budget_tier": "normal"}, "gpt-sol": {"budget_tier": "normal"}},
            }
        }
        choice, info = dispatch_execution.resolve_auto_choice(snapshot, complexity="high")
        self.assertEqual(choice, "helium")
        self.assertTrue(info["helium_available"])
        self.assertTrue(info["helium_abundant"])
        self.assertEqual(info["reason"], "worker_pool_score")

    def test_auto_medium_falls_back_to_free_when_budget_exhausted(self):
        snapshot = {
            "wb2api": {"status": "ok", "remaining_percent": 2.0},
            "routing": {
                "decision": {"provider": "gpt-sol"},
                "dynamic_budget": {"gpt-sol": {"budget_tier": "exhausted"}},
            }
        }
        choice, info = dispatch_execution.resolve_auto_choice(snapshot, complexity="medium")
        self.assertEqual(choice, "pause_and_ask_owner")
        self.assertEqual(info["action"], "pause_and_ask_owner")
        self.assertEqual(info["reason"], "all_primary_unavailable_pause_and_ask_owner")

        no_route = {"routing": {"decision": {"provider": "none", "status": "owner_decision_required"}}}
        self.assertEqual(dispatch_execution.resolve_auto_choice(no_route, complexity="medium")[0], "dsh")

    def test_self_choices_still_require_owner_approval(self):
        allowed, reason = dispatch_execution.execution_choice_allowed("self-sol", self.SNAPSHOT)
        self.assertFalse(allowed)
        self.assertIn("owner_approval", reason)
        allowed, _ = dispatch_execution.execution_choice_allowed("self-sol", self.SNAPSHOT, owner_approved=True)
        self.assertTrue(allowed)


class BinaryResolutionTests(unittest.TestCase):
    def test_resolve_orca_bin_prefers_env_override(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "orca.exe"
            fake.write_text("", encoding="utf-8")
            with mock.patch.dict(os.environ, {"ORCA_BIN": str(fake)}):
                self.assertEqual(quota_router.resolve_orca_bin(), str(fake))

    def test_resolve_orca_bin_uses_path_lookup(self):
        with mock.patch.dict(os.environ, {"ORCA_BIN": ""}), mock.patch.object(
            quota_router.shutil, "which", side_effect=lambda name: "/fake/orca" if name == "orca" else None
        ):
            self.assertEqual(quota_router.resolve_orca_bin(), "/fake/orca")

    def test_resolve_orca_bin_uses_common_install_candidates(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "orca.exe"
            exe.write_text("", encoding="utf-8")
            with mock.patch.dict(os.environ, {"ORCA_BIN": ""}), mock.patch.object(
                quota_router.shutil, "which", return_value=None
            ), mock.patch.object(quota_router, "_orca_candidate_paths", return_value=[exe]):
                self.assertEqual(quota_router.resolve_orca_bin(), str(exe))

    def test_resolve_orca_bin_falls_back_to_literal_orca(self):
        with mock.patch.dict(os.environ, {"ORCA_BIN": ""}), mock.patch.object(
            quota_router.shutil, "which", return_value=None
        ), mock.patch.object(quota_router, "_orca_candidate_paths", return_value=[]):
            self.assertEqual(quota_router.resolve_orca_bin(), "orca")

    def test_resolve_agy_bin_env_path_and_fallback(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "agy.exe"
            fake.write_text("", encoding="utf-8")
            with mock.patch.dict(os.environ, {"AGY_BIN": str(fake)}):
                self.assertEqual(quota_router.resolve_agy_bin(), str(fake))

        with mock.patch.dict(os.environ, {"AGY_BIN": ""}), mock.patch.object(
            quota_router.shutil, "which", side_effect=lambda name: "/fake/agy.cmd" if name == "agy.cmd" else None
        ):
            self.assertEqual(quota_router.resolve_agy_bin(), "/fake/agy.cmd")

        with mock.patch.dict(os.environ, {"AGY_BIN": ""}), mock.patch.object(
            quota_router.shutil, "which", return_value=None
        ), mock.patch.object(quota_router, "_agy_candidate_paths", return_value=[]):
            self.assertEqual(quota_router.resolve_agy_bin(), "agy")

    def test_common_candidate_paths_do_not_hardcode_usernames(self):
        with mock.patch.dict(os.environ, {"LOCALAPPDATA": r"C:\Users\someone\AppData\Local"}):
            orca_paths = [str(p) for p in quota_router._orca_candidate_paths()]
            agy_paths = [str(p) for p in quota_router._agy_candidate_paths()]
        self.assertTrue(any(p.endswith(r"Programs\Orca\resources\bin\orca.exe") for p in orca_paths))
        self.assertTrue(any(p.endswith(r"agy\bin\agy.exe") for p in agy_paths))
        # 未设置 LOCALAPPDATA 时不凭空猜用户名路径
        with mock.patch.dict(os.environ, {"LOCALAPPDATA": ""}):
            self.assertEqual([str(p) for p in quota_router._agy_candidate_paths()], [])


class Wb2apiSummaryTests(unittest.TestCase):
    def test_summarize_excludes_disabled_accounts(self):
        payload = {
            "total": 3,
            "healthy": 1,
            "cooling": 1,
            "disabled": 1,
            "sticky_sessions": 4,
            "accounts": [
                {"credits": 100.0, "credits_total": 400.0, "disabled": False},
                {"credits": 50.5, "credits_total": 200.0, "disabled": False},
                {"credits": 999.0, "credits_total": 999.0, "disabled": True},
            ],
        }
        out = quota_router.summarize_wb2api_overview(payload, read_at="2026-12-22T17:00:00Z")
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["credits_remaining"], 150.5)
        self.assertEqual(out["credits_total"], 600.0)
        self.assertEqual(out["remaining_percent"], 25.1)
        self.assertEqual(out["total_accounts"], 3)
        self.assertEqual(out["healthy_accounts"], 1)
        self.assertEqual(out["cooling_accounts"], 1)
        self.assertEqual(out["disabled_accounts"], 1)
        self.assertEqual(out["sticky_sessions"], 4)
        self.assertEqual(out["read_at"], "2026-12-22T17:00:00Z")
        self.assertNotIn("api_key", json.dumps(out))

    def test_summarize_accepts_numbers_only_payload(self):
        out = quota_router.summarize_wb2api_overview(
            {
                "credits_remaining": 23532,
                "credits_total": 111956,
                "remaining_percent": None,
                "total_accounts": 43,
                "healthy_accounts": 36,
                "cooling_accounts": 5,
                "disabled_accounts": 2,
                "sticky_sessions": 21,
            }
        )
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["credits_remaining"], 23532.0)
        self.assertEqual(out["credits_total"], 111956.0)
        self.assertEqual(out["remaining_percent"], 21.0)
        self.assertEqual(out["healthy_accounts"], 36)

    def test_summarize_invalid_payload_is_error(self):
        self.assertEqual(quota_router.summarize_wb2api_overview({"foo": "bar"})["status"], "error")
        self.assertEqual(quota_router.summarize_wb2api_overview(None)["status"], "error")
        self.assertEqual(quota_router.summarize_wb2api_overview("nope")["status"], "error")

    def test_wb2api_disabled_never_calls_ssh_and_keeps_three_sources(self):
        cfg = json.loads(json.dumps(CONFIG))
        cfg["wb2api"] = {"enabled": False, "ssh_host": "linux"}
        with mock.patch.object(
            collect_quota, "_run_json", side_effect=AssertionError("no live call expected")
        ):
            res = collect_quota.collect(cfg, offline_dir=str(FIXTURES))
        self.assertEqual(res["wb2api"], {"enabled": False, "status": "disabled"})
        self.assertEqual(len(res["sources"]), 3)

    def test_wb2api_fixture_aggregates_and_never_changes_routing(self):
        import tempfile

        payload = {
            "total": 43,
            "healthy": 36,
            "cooling": 5,
            "disabled": 2,
            "sticky_sessions": 21,
            "accounts": [
                {"credits": 20000, "credits_total": 100000, "disabled": False},
                {"credits": 3532, "credits_total": 11956, "disabled": False},
                {"credits": 777, "credits_total": 777, "disabled": True},
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / "wb2api_overview.json"
            fixture.write_text(json.dumps(payload), encoding="utf-8")
            with mock.patch.object(
                collect_quota, "_run_json", side_effect=AssertionError("no live call expected")
            ):
                res = collect_quota.collect(
                    CONFIG, offline_dir=str(FIXTURES), wb2api_json=str(fixture), state_dir=None
                )
        self.assertTrue(res["wb2api"]["enabled"])
        self.assertEqual(res["wb2api"]["status"], "ok")
        self.assertEqual(res["wb2api"]["credits_remaining"], 23532.0)
        self.assertEqual(res["wb2api"]["credits_total"], 111956.0)
        self.assertEqual(res["wb2api"]["remaining_percent"], 21.0)
        self.assertEqual(res["wb2api"]["total_accounts"], 43)
        self.assertEqual(res["wb2api"]["disabled_accounts"], 2)
        self.assertEqual(len(res["sources"]), 4)
        # fixture 基线路由决策不受 wb2api 影响
        self.assertEqual(res["routing"]["decision"]["provider"], "gpt-sol")

    def test_wb2api_failure_does_not_break_routing(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "wb2api_overview.json"
            bad.write_text("{not json", encoding="utf-8")
            res = collect_quota.collect(
                CONFIG, offline_dir=str(FIXTURES), wb2api_json=str(bad), state_dir=None
            )
        self.assertEqual(res["wb2api"]["status"], "error")
        self.assertEqual(res["routing"]["decision"]["provider"], "gpt-sol")

    def test_build_wb2api_remote_argv_is_base64_safe(self):
        argv = collect_quota.build_wb2api_remote_argv(
            "ssh.exe",
            {
                "ssh_host": "linux",
                "ssh_connect_timeout_seconds": 8,
                "config_path": "/opt/x/conf/config.json",
                "overview_url": "http://127.0.0.1:7863/panel/api/overview",
            },
        )
        self.assertEqual(argv[0], "ssh.exe")
        self.assertIn("ConnectTimeout=8", argv)
        self.assertEqual(argv[-2], "linux")
        code = argv[-1]
        self.assertTrue(code.startswith('sudo -n python3 -c "import base64;exec(base64.b64decode(\''), code[:70])
        self.assertTrue(code.endswith("'))\""))
        self.assertNotIn("api_key", code, "脚本本体也要 base64，命令行不出现任何查询串明文")
        plain = collect_quota.build_wb2api_remote_argv("ssh.exe", {"ssh_host": "h"}, use_sudo=False)
        self.assertTrue(plain[-1].startswith('python3 -c "import base64;'))


class DynamicBudgetGptHoursTests(unittest.TestCase):
    def test_gpt_hours_to_reset_present_even_when_neon_is_chosen(self):
        entries = [
            neon("main", "weekly", 80, reset_at="2026-12-27T01:00:00Z"),
            neon("main", "5h", 50, reset_at="2026-12-27T01:00:00Z"),
            sol("pro", "weekly", 7, reset_at="2026-12-27T01:00:00Z"),
        ]
        pro_cfg = json.loads(json.dumps(CONFIG))
        pro_cfg["routing_policy"]["sol_allowed_plans"] = ["pro"]
        pro_cfg["routing_policy"]["plus_disabled"] = True
        result = quota_router.decide_route(entries, pro_cfg, now="2026-12-22T17:00:00Z")
        self.assertEqual(result["decision"]["provider"], "gemini-neon")
        gpt = result["dynamic_budget"]["gpt-sol"]
        self.assertIsNotNone(gpt["hours_to_reset"], "GPT 距重置不能再是空（面板显示 —）")
        self.assertAlmostEqual(gpt["hours_to_reset"], 104.0, places=1)
        self.assertEqual(gpt["effective_reset_at"], "2026-12-27T01:00:00Z")
        self.assertEqual(gpt["budget_tier"], "exhausted")

    def test_best_known_sol_ignores_disabled_plans(self):
        entries = [
            neon("main", "weekly", 80, reset_at="2026-12-27T01:00:00Z"),
            neon("main", "5h", 50, reset_at="2026-12-27T01:00:00Z"),
            sol("pro", "weekly", 7, account="codex/pro-a", reset_at="2026-12-26T22:21:23Z"),
            sol("plus", "weekly", 35, account="codex/plus-disabled", reset_at="2026-12-23T01:00:00Z"),
            sol("free", "weekly", 100, account="codex/free-disabled", reset_at="2026-12-23T01:00:00Z"),
        ]
        pro_cfg = json.loads(json.dumps(CONFIG))
        pro_cfg["routing_policy"]["sol_allowed_plans"] = ["pro"]
        pro_cfg["routing_policy"]["plus_disabled"] = True
        result = quota_router.decide_route(entries, pro_cfg, now="2026-12-22T17:00:00Z")
        self.assertEqual(result["decision"]["provider"], "gemini-neon")
        gpt = result["dynamic_budget"]["gpt-sol"]
        self.assertEqual(gpt["account"], "codex/pro-a", "只能选 allowed_plans 里的 pro 账号")
        self.assertEqual(gpt["remaining_percent"], 7.0)
        self.assertEqual(gpt["budget_tier"], "exhausted")
        self.assertEqual(gpt["effective_reset_at"], "2026-12-26T22:21:23Z")
        self.assertAlmostEqual(gpt["hours_to_reset"], 101.4, places=1)
        # plus_disabled=true 时名单里误加 plus 也不能算：plus_disabled 优先级高于 sol_allowed_plans
        cfg = json.loads(json.dumps(CONFIG))
        cfg["routing_policy"]["sol_allowed_plans"] = ["pro", "plus"]
        cfg["routing_policy"]["plus_disabled"] = True
        loose = quota_router.decide_route(entries, cfg, now="2026-12-22T17:00:00Z")
        gpt_loose = loose["dynamic_budget"]["gpt-sol"]
        self.assertEqual(gpt_loose["account"], "codex/pro-a", "plus_disabled 生效时 plus 仍不能代表 GPT")
        self.assertEqual(gpt_loose["remaining_percent"], 7.0)

    def test_sprint_route_also_keeps_gpt_hours_to_reset(self):
        entries = [
            neon("main", "weekly", 80, reset_at="2026-12-27T01:00:00Z"),
            neon("main", "5h", 50, reset_at="2026-12-27T01:00:00Z"),
            sol("pro", "weekly", 30, reset_at="2026-12-26T22:00:00Z"),
        ]
        signal = {
            "event_id": "reset-watch-167",
            "provider": "gemini-neon",
            "kind": "direct_reset",
            "certainty": "confirmed_scheduled",
            "time_precision": "exact",
            "reset_at": "2026-12-22T20:00:00Z",
            "status": "active",
        }
        result = quota_router.decide_route(entries, CONFIG, now="2026-12-22T17:00:00Z", reset_signals=[signal])
        self.assertEqual(result["decision"]["provider"], "gemini-neon")
        self.assertTrue(result["dynamic_budget"]["sprint_active"])
        self.assertIsNotNone(result["dynamic_budget"]["gpt-sol"]["hours_to_reset"])


class SshResilienceTests(unittest.TestCase):
    """ssh 源加固：-F ~/.ssh/config、255/超时退避重试一次、脱敏错误类别。"""

    @staticmethod
    def _done(returncode=0, stdout="", stderr=""):
        return subprocess.CompletedProcess(args=["ssh.exe"], returncode=returncode, stdout=stdout, stderr=stderr)

    def test_first_attempt_255_is_retried_once_and_recovers(self):
        outputs = [
            self._done(255, "", "ssh: Could not resolve hostname gw.internal: Name or service not known"),
            self._done(0, json.dumps([{"pin": "codex/pro", "windows": []}]), ""),
        ]
        calls = []
        slept = []

        def fake_run(argv, **kwargs):
            calls.append(list(argv))
            return outputs.pop(0)

        with mock.patch.object(collect_quota.subprocess, "run", side_effect=fake_run), \
                mock.patch.object(collect_quota.time, "sleep", side_effect=slept.append):
            data, status = collect_quota._run_ssh_json(["ssh.exe", "gw.internal", "magpie quota --json"], 30)

        self.assertEqual(data, [{"pin": "codex/pro", "windows": []}])
        self.assertTrue(status["ok"])
        self.assertEqual(status["attempts"], 2)
        self.assertEqual(len(calls), 2)
        self.assertEqual(slept, [collect_quota.SSH_RETRY_DELAY_SECONDS])
        self.assertEqual(collect_quota.SSH_RETRY_DELAY_SECONDS, 0.8)

    def test_timeout_is_retried_once(self):
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(list(argv))
            raise subprocess.TimeoutExpired(argv, 30)

        with mock.patch.object(collect_quota.subprocess, "run", side_effect=fake_run), \
                mock.patch.object(collect_quota.time, "sleep", return_value=None):
            data, status = collect_quota._run_ssh_json(["ssh.exe", "gw.internal", "cmd"], 30)

        self.assertIsNone(data)
        self.assertEqual(status["error"], "timeout")
        self.assertEqual(status["attempts"], 2)
        self.assertEqual(len(calls), 2)

    def test_non_transport_failure_is_not_retried(self):
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(list(argv))
            return self._done(1, "", "sudo: a terminal is required to read the password")

        with mock.patch.object(collect_quota.subprocess, "run", side_effect=fake_run), \
                mock.patch.object(collect_quota.time, "sleep", side_effect=AssertionError("must not sleep")):
            data, status = collect_quota._run_ssh_json(["ssh.exe", "gw.internal", "cmd"], 30)

        self.assertIsNone(data)
        self.assertEqual(status["error"], "exit_code=1")
        self.assertEqual(status["attempts"], 1)
        self.assertEqual(len(calls), 1)

    def test_error_category_is_sanitized(self):
        cases = [
            ("ssh: Could not resolve hostname gw.privatelab.internal: Name or service not known", "hostname_unresolved"),
            ("ssh: connect to host gw.privatelab.internal port 22: Connection refused", "connection_refused"),
            ("ssh: connect to host gw.privatelab.internal port 22: Connection timed out", "connection_timed_out"),
            ("PermittedUser: Permission denied (publickey).", "permission_denied"),
            ("ssh: connect to host gw.privatelab.internal port 22: Network is unreachable", "network_unreachable"),
            ("Host key verification failed.", "host_key_unverified"),
            ("something nobody taught us", "ssh_failed"),
        ]
        for stderr, expected in cases:
            with self.subTest(expected=expected):
                with mock.patch.object(collect_quota.subprocess, "run", return_value=self._done(255, "", stderr)), \
                        mock.patch.object(collect_quota.time, "sleep", return_value=None):
                    data, status = collect_quota._run_ssh_json(["ssh.exe", "gw.privatelab.internal", "cmd"], 30)
                self.assertIsNone(data)
                self.assertFalse(status["ok"])
                self.assertEqual(status["error"], f"exit_code=255:{expected}")
                self.assertNotIn("privatelab", status["error"])
                self.assertNotIn("PermittedUser", status["error"])

    def test_dash_f_ssh_config_is_passed_when_file_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config"
            cfg.write_text("Host gw\n  HostName gw.internal\n", encoding="utf-8")
            argv = collect_quota.build_ssh_common_argv("ssh.exe", 8, ssh_config=cfg)
            self.assertEqual(argv[:3], ["ssh.exe", "-F", str(cfg)])
            self.assertIn("BatchMode=yes", argv)
            self.assertIn("ConnectTimeout=8", argv)
            # 文件不存在时绝不能塞一个不存在的 -F（ssh 会直接报错退出）
            missing = Path(tmp) / "absent"
            self.assertIsNone(collect_quota.resolve_ssh_config(missing))
            self.assertEqual(
                collect_quota.build_ssh_common_argv("ssh.exe", 8, ssh_config=missing),
                ["ssh.exe", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8"],
            )
            wb2api_argv = collect_quota.build_wb2api_remote_argv(
                "ssh.exe",
                {
                    "ssh_host": "gw",
                    "ssh_connect_timeout_seconds": 5,
                    "config_path": "/opt/conf/config.json",
                    "overview_url": "http://127.0.0.1:1/overview",
                },
                ssh_config=cfg,
            )
            self.assertEqual(wb2api_argv[:3], ["ssh.exe", "-F", str(cfg)])
            self.assertEqual(wb2api_argv[-2], "gw")

    def test_magpie_ssh_failure_surfaces_sanitized_error_without_breaking_collect(self):
        cfg = json.loads(json.dumps(CONFIG))
        cfg.setdefault("sol", {})["quota_source"] = "magpie"
        cfg["sol"]["ssh_host"] = "gateway"
        cfg["wb2api"] = {"enabled": False}
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(list(argv))
            return self._done(255, "", "ssh: connect to host gw.privatelab.internal port 22: Connection refused")

        with mock.patch.object(collect_quota.subprocess, "run", side_effect=fake_run), \
                mock.patch.object(collect_quota.time, "sleep", return_value=None), \
                mock.patch.object(collect_quota, "_first_existing", return_value="ssh.exe"):
            res = collect_quota.collect(
                cfg,
                orca_json=str(FIXTURES / "orca_account_list.json"),
                agy_json=str(FIXTURES / "agy_usage.json"),
                state_dir=None,
            )

        magpie_src = next(s for s in res["sources"] if s["name"] == "magpie.quota")
        self.assertFalse(magpie_src["ok"])
        self.assertEqual(magpie_src["error"], "exit_code=255:connection_refused")
        self.assertEqual(magpie_src["attempts"], 2)
        self.assertEqual(len(calls), 2, "magpie ssh 只重试一次")
        self.assertNotIn("privatelab", json.dumps(res, ensure_ascii=False))
        self.assertTrue(any("magpie quota unavailable" in w for w in res["warnings"]))


class PanelFallbackContractTests(unittest.TestCase):
    """panel/index.html（只读看盘）：GPT 失败/缺条目也有占位卡，wb2api 卡独立于 GPT 渲染。"""

    PANEL = HERE / "orca-plugin" / "panel" / "index.html"

    def setUp(self):
        self.html = self.PANEL.read_text(encoding="utf-8")

    def test_post_loop_fallbacks_exist(self):
        gpt_at = self.html.index("pushProvider(gpt,")
        fallback_at = self.html.index("key: 'gpt-sol:fallback'")
        wb_at = self.html.index("if (wbEnabled) {")
        self.assertGreater(fallback_at, gpt_at, "GPT 占位卡必须在 GPT 条目渲染之后")
        self.assertGreater(wb_at, gpt_at, "wb2api 卡独立渲染，不绑死在 GPT 循环内")
        self.assertIn("'magpie.quota'", self.html)
        self.assertIn("${srcName} 失败", self.html)

    def test_gpt_placeholder_no_longer_requires_magpie_failure(self):
        # 只要本轮没有 GPT 周条目就必须补一张卡，不允许任何条件下消失
        anchor = self.html.index("if (!gpt.some((e) => e.window === 'weekly')) {")
        snippet = self.html[anchor:anchor + 900]
        self.assertIn("quota?.last_known?.gpt_sol_weekly", snippet)
        self.assertIn("srcRow.ok === false", snippet)
        self.assertIn("escText(", self.html)

    def test_restored_snapshot_state_has_its_own_header(self):
        # worker 回退到 last-quota-snapshot.json 时，面板给「历史快照 + 快照时间」，不误报额度不足
        self.assertIn("quota.restored_from_snapshot", self.html)
        self.assertIn("· 历史快照", self.html)
        self.assertIn("显示上次成功快照", self.html)

    def test_both_rows_render_unconditionally_with_last_known(self):
        self.assertIn("'拉取失败'", self.html)
        self.assertIn("'待刷新'", self.html)
        self.assertIn("quota?.last_known?.wb2api", self.html)
        self.assertIn("wbCfgEnabled === false", self.html)
        self.assertIn("wbCfgEnabled === true || Boolean(lastWb)", self.html)


class SshEnvBackfillTests(unittest.TestCase):
    """Windows OpenSSH 缺 PROGRAMDATA 会 12ms 秒退 255（Orca 插件 worker 的 env 就缺）。"""

    @unittest.skipUnless(os.name == "nt", "Windows only")
    def test_programdata_backfilled_when_missing(self):
        base = {
            k: v
            for k, v in os.environ.items()
            if k.lower() not in ("programdata", "systemroot", "windir", "home", "comspec")
        }
        base["USERPROFILE"] = os.environ.get("USERPROFILE") or r"C:\Users\tester"
        env = collect_quota._ssh_subprocess_env(base)
        low = {k.lower(): v for k, v in env.items()}
        self.assertTrue(low.get("programdata", "").lower().endswith("\\programdata"), low.get("programdata"))
        self.assertTrue(low.get("systemroot"))
        self.assertTrue(low.get("windir"))
        self.assertTrue(low.get("comspec", "").lower().endswith("cmd.exe"))
        self.assertTrue(low.get("home"), "HOME 要补上：python Path.home() / ssh 都靠它")
        # 已经存在的变量不许被覆盖
        kept = collect_quota._ssh_subprocess_env({**base, "PROGRAMDATA": "X:\\Custom"})
        self.assertIn("X:\\Custom", kept.values())


@unittest.skipUnless(shutil.which("node"), "node 不在 PATH 上，跳过状态栏行为测试")
class StatusBarFailureHintTests(unittest.TestCase):
    """worker.mjs -> summarizeStatusBar()：magpie.quota 明确失败时报「GPT: 拉取失败」。"""

    WORKER = HERE / "orca-plugin" / "worker.mjs"

    def _summarize(self, state):
        script = (
            "import { pathToFileURL } from 'node:url';"
            "const mod = await import(pathToFileURL(process.argv[1]).href);"
            "const state = JSON.parse(process.argv[2]);"
            "console.log(JSON.stringify(mod.summarizeStatusBar(state)));"
        )
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", script, str(self.WORKER), json.dumps(state)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=90,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout.strip().splitlines()[-1])

    def _state(self, sources, entries=None):
        return {
            "quota": {
                "generated_at": "2026-12-23T02:21:23Z",
                "sources": sources,
                "entries": entries or [],
            },
            "config": {"diy": {"quota_fields": {"gpt_pro_weekly_min_remaining_percent": 10}}},
        }

    def test_magpie_source_failure_reports_fetch_failure(self):
        bar = self._summarize(
            self._state([{"name": "magpie.quota", "ok": False, "error": "exit_code=255:hostname_unresolved"}])
        )
        self.assertEqual(bar["text"], "GPT: 拉取失败")
        self.assertEqual(bar["tone"], "warning")
        self.assertIn("exit_code=255:hostname_unresolved", bar["tooltip"])
        self.assertLessEqual(len(bar["text"]), 64)
        self.assertLessEqual(len(bar["tooltip"]), 256)

    def test_magpie_source_ok_without_entries_still_says_pending(self):
        bar = self._summarize(self._state([{"name": "magpie.quota", "ok": True}]))
        self.assertEqual(bar["text"], "GPT: 待刷新")
        self.assertEqual(bar["tone"], "neutral")

    def test_failure_with_last_known_shows_previous_percent(self):
        state = self._state([{"name": "magpie.quota", "ok": False, "error": "exit_code=255:hostname_unresolved"}])
        state["quota"]["last_known"] = {
            "gpt_sol_weekly": {"remaining_percent": 6.0, "captured_at": "2026-12-23T02:21:23Z"}
        }
        bar = self._summarize(state)
        self.assertEqual(bar["text"], "GPT: 上次 6%（拉取失败）")
        self.assertEqual(bar["tone"], "warning")
        self.assertIn("上次 6%", bar["tooltip"])
        self.assertIn("exit_code=255:hostname_unresolved", bar["tooltip"])

    def test_pending_with_last_known_mentions_previous_percent(self):
        state = self._state([{"name": "magpie.quota", "ok": True}])
        state["quota"]["last_known"] = {
            "gpt_sol_weekly": {"remaining_percent": 6.0, "captured_at": "2026-12-23T02:21:23Z"}
        }
        bar = self._summarize(state)
        self.assertEqual(bar["text"], "GPT: 待刷新")
        self.assertIn("上次 6%", bar["tooltip"])

    def test_no_sources_at_all_still_says_pending(self):
        bar = self._summarize(self._state(None))
        self.assertEqual(bar["text"], "GPT: 待刷新")

    def test_healthy_weekly_entry_keeps_normal_text(self):
        bar = self._summarize(
            self._state(
                [{"name": "magpie.quota", "ok": True}],
                entries=[{
                    "provider": "gpt-sol",
                    "plan": "pro",
                    "window": "weekly",
                    "status": "ok",
                    "active": False,
                    "remaining_percent": 42,
                    "reset_at": "2026-12-26T22:21:23Z",
                }],
            )
        )
        self.assertTrue(bar["text"].startswith("GPT 周42%"), bar["text"])
        self.assertEqual(bar["tone"], "success")


class LastKnownCacheTests(unittest.TestCase):
    """采集失败也要有「上次读数」：snapshot 缓存 gpt-sol 周读数与 wb2api 聚合读数。"""

    WB2API_PAYLOAD = {
        "total": 43,
        "healthy": 41,
        "cooling": 0,
        "disabled": 2,
        "sticky_sessions": 12,
        "accounts": [
            {"credits": 28134.0, "credits_total": 116072.0, "disabled": False},
            {"credits": 5.0, "credits_total": 5.0, "disabled": True},
        ],
    }

    def _cfg(self, wb2api_enabled=False):
        cfg = json.loads(json.dumps(CONFIG))
        cfg["routing_policy"]["sol_allowed_plans"] = ["pro"]
        cfg["routing_policy"]["plus_disabled"] = True
        cfg.setdefault("sol", {})["quota_source"] = "magpie"
        cfg["sol"]["enabled_plans"] = ["pro"]
        cfg["sol"]["ssh_host"] = "gateway"
        if wb2api_enabled:
            cfg["wb2api"] = {
                "enabled": True,
                "ssh_host": "linux",
                "ssh_connect_timeout_seconds": 8,
                "config_path": "/opt/conf/config.json",
                "overview_url": "http://127.0.0.1:1/overview",
            }
        else:
            cfg["wb2api"] = {"enabled": False}
        return cfg

    def test_success_writes_last_known_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            wb_fixture = Path(tmp) / "wb2api_overview.json"
            wb_fixture.write_text(json.dumps(self.WB2API_PAYLOAD), encoding="utf-8")
            res = collect_quota.collect(
                self._cfg(), offline_dir=str(FIXTURES), wb2api_json=str(wb_fixture), state_dir=tmp
            )
            snapshot = json.loads((Path(tmp) / "last-quota-snapshot.json").read_text(encoding="utf-8"))
        self.assertEqual(res["last_known"]["gpt_sol_weekly"]["remaining_percent"], 51.0)
        self.assertEqual(res["last_known"]["wb2api"]["credits_remaining"], 28134.0)
        self.assertEqual(res["last_known"]["wb2api"]["credits_total"], 116072.0)
        self.assertIn("captured_at", res["last_known"]["wb2api"])
        self.assertEqual(snapshot["last_known"]["gpt-sol"]["remaining_percent"], 51.0)
        self.assertEqual(snapshot["last_known"]["wb2api"]["credits_remaining"], 28134.0)

    def test_failed_round_keeps_last_known_and_error_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            wb_fixture = Path(tmp) / "wb2api_overview.json"
            wb_fixture.write_text(json.dumps(self.WB2API_PAYLOAD), encoding="utf-8")
            first = collect_quota.collect(
                self._cfg(), offline_dir=str(FIXTURES), wb2api_json=str(wb_fixture), state_dir=tmp
            )
            self.assertEqual(first["last_known"]["gpt_sol_weekly"]["remaining_percent"], 51.0)

            # 第二轮：magpie 与 wb2api 两个 ssh 源同时 255（复现 10:19 事故现场）
            def fake_run(argv, **kwargs):
                return subprocess.CompletedProcess(
                    list(argv), 255, "", "ssh: connect to host gw.internal port 22: Connection refused"
                )

            with mock.patch.object(collect_quota.subprocess, "run", side_effect=fake_run), \
                    mock.patch.object(collect_quota.time, "sleep", return_value=None), \
                    mock.patch.object(collect_quota, "_first_existing", return_value="ssh.exe"):
                second = collect_quota.collect(
                    self._cfg(wb2api_enabled=True),
                    orca_json=str(FIXTURES / "orca_account_list.json"),
                    agy_json=str(FIXTURES / "agy_usage.json"),
                    state_dir=tmp,
                )
            snapshot = json.loads((Path(tmp) / "last-quota-snapshot.json").read_text(encoding="utf-8"))

        self.assertEqual([e for e in second["entries"] if e["provider"] == "gpt-sol"], [])
        self.assertEqual(second["wb2api"]["status"], "error")
        self.assertEqual(second["wb2api"]["last_known"]["credits_remaining"], 28134.0)
        self.assertEqual(second["last_known"]["gpt_sol_weekly"]["remaining_percent"], 51.0)
        self.assertEqual(second["last_known"]["wb2api"]["credits_total"], 116072.0)
        self.assertTrue(any("magpie quota unavailable" in w for w in second["warnings"]))
        self.assertTrue(any("wb2api overview unavailable" in w for w in second["warnings"]))
        # 快照不能被失败轮清空
        self.assertEqual(snapshot["last_known"]["gpt-sol"]["remaining_percent"], 51.0)
        self.assertEqual(snapshot["last_known"]["wb2api"]["credits_remaining"], 28134.0)

    def test_no_cache_means_null_last_known(self):
        with tempfile.TemporaryDirectory() as tmp:
            res = collect_quota.collect(self._cfg(), offline_dir=str(FIXTURES), state_dir=tmp)
        self.assertIsNone(res["last_known"]["wb2api"])
        self.assertEqual(res["last_known"]["gpt_sol_weekly"]["remaining_percent"], 51.0)


@unittest.skipUnless(shutil.which("node") and os.name == "nt", "需要 Windows + node：worker childEnv 兜底")
class WorkerChildEnvTests(unittest.TestCase):
    """Orca 插件 worker 的 Electron 风格 env 缺 PROGRAMDATA，Windows ssh 会 12ms 秒退 255。"""

    WORKER = HERE / "orca-plugin" / "worker.mjs"

    def test_child_env_backfills_programdata_and_systemroot(self):
        script = (
            "import { pathToFileURL } from 'node:url';"
            "const drop = ['programdata','systemroot','windir','comspec','userprofile','home','systemdrive'];"
            "for (const key of Object.keys(process.env)) {"
            "  if (drop.includes(key.toLowerCase())) delete process.env[key];"
            "}"
            "const mod = await import(pathToFileURL(process.argv[1]).href);"
            "console.log(JSON.stringify(mod.childEnv()));"
        )
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", script, str(self.WORKER)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=90,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        env = json.loads(proc.stdout.strip().splitlines()[-1])
        low = {k.lower(): v for k, v in env.items()}
        self.assertTrue(
            str(low.get("programdata", "")).lower().endswith("\\programdata"),
            f"缺 PROGRAMDATA 会让 Windows ssh 秒退 255，实际={low.get('programdata')!r}",
        )
        self.assertTrue(low.get("systemroot"))
        self.assertTrue(low.get("windir"))
        self.assertTrue(low.get("comspec", "").lower().endswith("cmd.exe"))
        self.assertTrue(low.get("userprofile") or low.get("home"))
        self.assertEqual(low.get("pythonioencoding"), "utf-8")


class AtomicWriteTests(unittest.TestCase):
    """--out 与 last-quota-snapshot.json 必须原子写：同目录临时文件 + os.replace。"""

    def test_atomic_write_replaces_target_and_leaves_no_temp(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "unified-quota-live.json"
            target.write_text('{"old": 1}\n', encoding="utf-8")
            collect_quota._atomic_write_text(target, '{"new": 2}\n')
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"new": 2})
            leftovers = [p.name for p in Path(tmp).iterdir() if p.name != "unified-quota-live.json"]
            self.assertEqual(leftovers, [])

    def test_failed_replace_keeps_old_file_and_cleans_temp(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "unified-quota-live.json"
            target.write_text('{"old": 1}\n', encoding="utf-8")
            with mock.patch.object(collect_quota.os, "replace", side_effect=OSError("boom")):
                with self.assertRaises(OSError):
                    collect_quota._atomic_write_text(target, '{"new": 2}\n')
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"old": 1})
            self.assertEqual([p.name for p in Path(tmp).iterdir()], ["unified-quota-live.json"])

    def test_main_writes_out_and_snapshot_atomically_in_temp_dir(self):
        import contextlib
        import io

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out" / "unified-quota-live.json"
            with contextlib.redirect_stdout(io.StringIO()):
                rc = collect_quota.main(
                    [
                        "--offline-dir", str(FIXTURES),
                        "--out", str(out),
                        "--state-dir", str(Path(tmp) / "out"),
                    ]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(out.read_text(encoding="utf-8"))
            self.assertIn("sources", payload)
            self.assertIn("last_known", payload)
            snap = Path(tmp) / "out" / "last-quota-snapshot.json"
            self.assertTrue(snap.is_file())
            self.assertIn("last_known", json.loads(snap.read_text(encoding="utf-8")))
            temps = [p.name for p in (Path(tmp) / "out").iterdir() if p.name.endswith(".tmp")]
            self.assertEqual(temps, [])


@unittest.skipUnless(shutil.which("node"), "node 不在 PATH 上，跳过 worker 配额回退测试")
class WorkerQuotaFallbackTests(unittest.TestCase):
    """worker.mjs：QUOTA_OUT 读失败时回退到内存 lastValidQuota / last-quota-snapshot.json。"""

    WORKER = HERE / "orca-plugin" / "worker.mjs"

    def _resolve(self, args):
        script = (
            "import { pathToFileURL } from 'node:url';"
            "const mod = await import(pathToFileURL(process.argv[1]).href);"
            "console.log(JSON.stringify(mod.resolveQuota(JSON.parse(process.argv[2]))));"
        )
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", script, str(self.WORKER), json.dumps(args)],
            capture_output=True, text=True, encoding="utf-8", timeout=90,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout.strip().splitlines()[-1])

    def test_live_wins_and_is_used_as_memory(self):
        out = self._resolve({"live": {"generated_at": "2026-12-23T02:37:12Z", "entries": []}, "memory": None, "snapshot": None})
        self.assertEqual(out["origin"], "live")
        self.assertEqual(out["quota"]["generated_at"], "2026-12-23T02:37:12Z")

    def test_memory_fallback_when_live_is_missing(self):
        memory = {"generated_at": "2026-12-23T02:37:12Z", "entries": [{"provider": "gpt-sol"}]}
        out = self._resolve({"live": None, "memory": memory, "snapshot": None})
        self.assertEqual(out["origin"], "memory")
        self.assertEqual(out["quota"]["generated_at"], "2026-12-23T02:37:12Z")
        self.assertTrue(out["quota"]["entries"])

    def test_snapshot_fallback_keeps_time_and_last_known(self):
        snapshot = {
            "captured_at": "2026-12-23T02:37:12Z",
            "providers": {"gpt-sol": {"remaining_percent": 6.0}},
            "last_known": {
                "gpt-sol": {"remaining_percent": 6.0, "captured_at": "2026-12-23T02:37:12Z"},
                "wb2api": {"credits_remaining": 27982.0, "credits_total": 116072.0, "remaining_percent": 24.1,
                           "captured_at": "2026-12-23T02:37:12Z"},
            },
        }
        out = self._resolve({"live": None, "memory": None, "snapshot": snapshot})
        self.assertEqual(out["origin"], "snapshot")
        q = out["quota"]
        self.assertTrue(q["restored_from_snapshot"])
        self.assertEqual(q["generated_at"], "2026-12-23T02:37:12Z")
        self.assertEqual(q["last_known"]["gpt_sol_weekly"]["remaining_percent"], 6.0)
        self.assertEqual(q["wb2api"]["status"], "error")
        self.assertEqual(q["wb2api"]["last_known"]["credits_remaining"], 27982.0)
        self.assertEqual(q["entries"], [])

    def test_legacy_snapshot_without_last_known_still_restores(self):
        snapshot = {"captured_at": "2026-12-22T15:00:00Z", "providers": {"gpt-sol": {"remaining_percent": 51.0}}}
        out = self._resolve({"live": None, "memory": None, "snapshot": snapshot})
        self.assertEqual(out["origin"], "snapshot")
        self.assertEqual(out["quota"]["last_known"]["gpt_sol_weekly"]["remaining_percent"], 51.0)

    def test_nothing_to_show_returns_none(self):
        out = self._resolve({"live": None, "memory": None, "snapshot": None})
        self.assertEqual(out["origin"], "none")
        self.assertIsNone(out["quota"])

    def test_load_state_fallback_chain_in_temp_tree(self):
        """在临时目录里跑真实 loadState：无 live 文件 -> snapshot；有 live -> live；再缺 -> memory。

        全程只碰 tempfile，绝不碰生产 out/unified-quota-live.json。
        """
        with tempfile.TemporaryDirectory() as tmp:
            plugin_dir = Path(tmp) / "orca-plugin"
            out_dir = Path(tmp) / "out"
            plugin_dir.mkdir(parents=True)
            out_dir.mkdir(parents=True)
            shutil.copyfile(self.WORKER, plugin_dir / "worker.mjs")
            snapshot = {
                "captured_at": "2026-12-23T02:37:12Z",
                "providers": {"gpt-sol": {"remaining_percent": 6.0}},
                "last_known": {
                    "gpt-sol": {"remaining_percent": 6.0, "captured_at": "2026-12-23T02:37:12Z"},
                    "wb2api": {"credits_remaining": 27982.0, "credits_total": 116072.0, "remaining_percent": 24.1,
                               "captured_at": "2026-12-23T02:37:12Z"},
                },
            }
            (out_dir / "last-quota-snapshot.json").write_text(json.dumps(snapshot), encoding="utf-8")
            live_file = out_dir / "unified-quota-live.json"
            live_payload = {
                "generated_at": "2026-12-23T02:40:00Z",
                "entries": [{"provider": "gpt-sol", "window": "weekly", "plan": "pro", "remaining_percent": 6.0, "status": "ok"}],
                "sources": [{"name": "magpie.quota", "ok": True}],
                "routing": {"decision": {"status": "ok", "provider": "gemini-neon", "remaining_percent": 70.0}},
            }
            script = (
                "import { pathToFileURL } from 'node:url';"
                "import { writeFileSync, unlinkSync } from 'node:fs';"
                "const mod = await import(pathToFileURL(process.argv[1]).href);"
                "const live = process.argv[2];"
                "const out = [];"
                "const first = await mod.loadState();"
                "out.push({ step: 'snapshot', origin: first.quotaOrigin, gen: first.quota?.generated_at, restored: Boolean(first.quota?.restored_from_snapshot), lastGpt: first.quota?.last_known?.gpt_sol_weekly?.remaining_percent });"
                "writeFileSync(live, process.argv[3], 'utf-8');"
                "const second = await mod.loadState();"
                "out.push({ step: 'live', origin: second.quotaOrigin, gen: second.quota?.generated_at, entries: (second.quota?.entries || []).length });"
                "unlinkSync(live);"
                "const third = await mod.loadState();"
                "out.push({ step: 'memory', origin: third.quotaOrigin, gen: third.quota?.generated_at, entries: (third.quota?.entries || []).length });"
                "console.log(JSON.stringify(out));"
            )
            proc = subprocess.run(
                ["node", "--input-type=module", "-e", script, str(plugin_dir / "worker.mjs"), str(live_file), json.dumps(live_payload)],
                capture_output=True, text=True, encoding="utf-8", timeout=90,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            steps = {s["step"]: s for s in json.loads(proc.stdout.strip().splitlines()[-1])}

        self.assertEqual(steps["snapshot"]["origin"], "snapshot")
        self.assertTrue(steps["snapshot"]["restored"])
        self.assertEqual(steps["snapshot"]["gen"], "2026-12-23T02:37:12Z")
        self.assertEqual(steps["snapshot"]["lastGpt"], 6.0)
        self.assertEqual(steps["live"]["origin"], "live")
        self.assertEqual(steps["live"]["entries"], 1)
        self.assertEqual(steps["memory"]["origin"], "memory")
        self.assertEqual(steps["memory"]["gen"], "2026-12-23T02:40:00Z")
        self.assertEqual(steps["memory"]["entries"], 1)


if __name__ == "__main__":
    unittest.main()
