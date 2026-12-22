import unittest

import auto_patrol_rescue
import quota_router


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


if __name__ == "__main__":
    unittest.main()
