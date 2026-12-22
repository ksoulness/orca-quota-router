#!/usr/bin/env python3
"""Quota router tests for the two-account policy (Neon 20x main + GPT Pro Sol)."""

import json
import unittest
from pathlib import Path

import collect_quota
import dispatch_branch
import dispatch_execution
import dispatch_worker
import quota_router


HERE = Path(__file__).resolve().parent
CONFIG = quota_router.load_config()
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
        self.assertEqual(ok_res["decision"]["account"], "gemini-main")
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
        result = self.decide([neon("main", "weekly", 9), sol("plus", "weekly", 100, account="codex/plus")])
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
        result = self.decide([
            neon("main", "weekly", 2, reset_at="2026-12-22T01:00:00Z"),
            sol("pro", "weekly", 9, reset_at="2026-12-23T01:00:00Z"),
        ])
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
        self.assertEqual(execution["default_choice"], "dsh")
        self.assertEqual(execution["choices"]["dsh"]["agent"], "dsh")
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


if __name__ == "__main__":
    unittest.main()
