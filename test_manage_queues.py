import unittest
from unittest import mock

import manage_queues
import quota_router

ORCA_BIN = quota_router.resolve_orca_bin()


class ManageQueuesTests(unittest.TestCase):
    def test_is_failed_card_ignores_healthy_waiting(self):
        self.assertFalse(manage_queues.is_failed_card({"messageId": "m1", "state": "waiting"}))
        self.assertTrue(manage_queues.is_failed_card({"messageId": "m2", "state": "returned"}))
        self.assertTrue(
            manage_queues.is_failed_card({"messageId": "m3", "state": "waiting", "paused": True, "pausedReason": "send_failed"})
        )

    def test_scan_and_clear_failed_queues(self):
        fake_bots = [{"id": "b1", "name": "Poly-GCTJS"}]
        fake_agents = [{"orcaSessionId": "s1", "kind": "chat"}, {"orcaSessionId": "s2", "kind": "chat"}]
        fake_chats = [
            {"id": "s1", "title": "6.💰 实盘专管"},
            {"id": "s2", "title": "Home"},
        ]

        def fake_run(cmd, timeout=30):
            if cmd[:3] == [ORCA_BIN, "bot", "list"]:
                return {"result": {"bots": fake_bots}}
            if cmd[:3] == [ORCA_BIN, "agent", "list"]:
                return {"result": {"agents": fake_agents}}
            if cmd[:3] == [ORCA_BIN, "bot", "chats"]:
                return {"result": {"chats": fake_chats}}
            if "queue" in cmd and "--clear-failed" in cmd:
                return {"result": {"requested": 2, "deletedCount": 2, "deleted": [{"messageId": "m1", "ok": True}, {"messageId": "m2", "ok": True}]}}
            if "queue" in cmd and "s1" in cmd:
                return {
                    "result": {
                        "queuedMessages": [
                            {
                                "messageId": "m1",
                                "state": "returned",
                                "returnedReason": "Antigravity couldn't reach Google",
                                "body": {"origin": "automation-run", "automationRun": {"automation": {"name": "Poly-GCTJS · 5.💰"}}},
                            },
                            {"messageId": "m-ok", "state": "waiting", "body": {"origin": "user", "blocks": [{"type": "text", "text": "正常排队"}]}},
                        ]
                    }
                }
            if "queue" in cmd and "s2" in cmd:
                return {"result": {"queuedMessages": []}}
            raise AssertionError(f"Unexpected cmd: {cmd}")

        with (
            mock.patch.object(manage_queues, "resolve_queue_cli", return_value=["node", "cli.cjs"]),
            mock.patch.object(manage_queues, "_run_json", side_effect=fake_run),
        ):
            scanned = manage_queues.scan_failed_queues()
            self.assertEqual(scanned["summary"]["chats_with_failed"], 1)
            self.assertEqual(scanned["summary"]["failed_cards"], 1)
            self.assertEqual(scanned["chats"][0]["cards"][0]["label"], "Poly-GCTJS · 5.💰")

            cleared = manage_queues.clear_failed_queues(all_failed=True)
            self.assertEqual(cleared["summary"]["chats_processed"], 1)
            self.assertEqual(cleared["summary"]["messages_deleted"], 2)
            self.assertEqual(cleared["summary"]["failed"], 0)


if __name__ == "__main__":
    unittest.main()
