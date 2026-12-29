import unittest
from unittest import mock

import scan_model_chats


class ScanModelChatsTests(unittest.TestCase):
    def test_classify_family_distinguishes_gpt_gemini_claude_dsh_lite_free_other(self):
        self.assertEqual(scan_model_chats.classify_family("codex", "nas/group/gpt-6-2-sol"), "gpt")
        self.assertEqual(scan_model_chats.classify_family("codex", "lite"), "lite")
        self.assertEqual(scan_model_chats.classify_family("dsh", '["magpie","nas/group/lite"]'), "lite")
        self.assertEqual(scan_model_chats.classify_family("dsh", '["magpie","nas/group/free"]'), "free")
        self.assertEqual(scan_model_chats.classify_family("codex", "nas/group/deepseek-v4-1-flash"), "dsh")
        self.assertEqual(scan_model_chats.classify_family("codex", "deepseek-v4-1-flash"), "dsh")
        self.assertEqual(scan_model_chats.classify_family("antigravity", "gemini-4-neon"), "gemini")
        self.assertEqual(scan_model_chats.classify_family("antigravity", "claude-sonnet-5-5"), "claude")
        self.assertEqual(scan_model_chats.classify_family("dsh", "nas/group/deepseek-v4-1-flash"), "dsh")
        self.assertEqual(scan_model_chats.classify_family("dsh", "qwen3-coder"), "other")

    def test_classify_family_codex_only_js_host_models(self):
        self.assertEqual(scan_model_chats.classify_family("codex", "nas-magpie/group/deepseek-v4-1-flash"), "dsh")
        self.assertEqual(scan_model_chats.classify_family("codex", "nas-magpie/group/free"), "free")
        self.assertEqual(scan_model_chats.classify_family("codex", "gpt-6.2-sol"), "gpt")
        self.assertEqual(scan_model_chats.classify_family("antigravity", "gemini-4-neon"), "gemini")
        self.assertEqual(scan_model_chats.classify_family("antigravity", "gemini-helium"), "gemini")

    def test_scan_includes_hub_and_router_and_maps_automations(self):
        fake_bots = [
            {"id": "b1", "name": "Hub"},
            {"id": "b2", "name": "Router"},
            {"id": "b3", "name": "Pre-GCJ"},
        ]
        fake_agents = [
            {"orcaSessionId": "s-hub", "kind": "chat", "agent": "dsh", "state": "done"},
            {"orcaSessionId": "s-router", "kind": "chat", "agent": "antigravity", "state": "working"},
            {"orcaSessionId": "s-gcj-1", "kind": "chat", "agent": "codex", "state": "done"},
        ]
        fake_autos = [
            {
                "id": "a1",
                "name": "Poly-GCJ · 1.🧠 进化主控每日看门狗",
                "enabled": True,
                "bot": {"botId": "b3", "chat": {"sessionId": "s-gcj-1"}},
            }
        ]
        fake_chats_by_bot = {
            "Hub": [{"id": "s-hub", "title": "Home", "isHome": True}],
            "Router": [{"id": "s-router", "title": "Home", "isHome": True}],
            "Pre-GCJ": [{"id": "s-gcj-1", "title": "1.🧠 进化主控"}],
        }

        def fake_orca(args, timeout=30):
            if args == ["bot", "list"]:
                return {"result": {"bots": fake_bots}}
            if args == ["agent", "list"]:
                return {"result": {"agents": fake_agents}}
            if args == ["automations", "list"]:
                return {"result": {"automations": fake_autos}}
            if args[:2] == ["bot", "chats"]:
                return {"result": {"chats": fake_chats_by_bot[args[3]]}}
            raise AssertionError(f"Unexpected args: {args}")

        def fake_inspect(sid, config=None, cli_info=None):
            if sid == "s-router":
                return {"agent": "antigravity", "model": "gemini-4-neon", "effort": "high"}
            if sid == "s-gcj-1":
                return {"agent": "codex", "model": "nas/group/gpt-6-2-sol", "effort": "high"}
            return {"agent": "dsh", "model": "deepseek", "effort": "high"}

        with (
            mock.patch.object(scan_model_chats, "_run_orca_json", side_effect=fake_orca),
            mock.patch.object(scan_model_chats.switch_chat, "inspect_chat", side_effect=fake_inspect),
            mock.patch.object(
                scan_model_chats.switch_chat,
                "resolve_chat_model_cli",
                return_value={"available": True, "source": "sidecar_pr67731", "command": ["node", "x.cjs"]},
            ),
        ):
            res = scan_model_chats.scan_all_bot_chats()

        bots_found = {r["bot"] for r in res["chats"]}
        self.assertEqual(bots_found, {"Hub", "Router", "Pre-GCJ"})
        self.assertEqual(res["counts"]["gpt"], 1)
        self.assertEqual(res["counts"]["gemini"], 1)
        self.assertEqual(res["counts"]["dsh"], 1)
        self.assertEqual(res["counts"]["other"], 0)
        gcj = next(r for r in res["chats"] if r["session_id"] == "s-gcj-1")
        self.assertEqual(len(gcj["automations"]), 1)
        router = next(r for r in res["chats"] if r["session_id"] == "s-router")
        self.assertTrue(router["busy"])

    def test_batch_switch_skips_busy_and_already_target(self):
        fake_scan = {
            "chats": [
                {
                    "bot": "Alpha",
                    "session_id": "s-busy",
                    "title": "BusyChat",
                    "agent": "codex",
                    "model": "nas/group/gpt-6-2-sol",
                    "effort": "medium",
                    "family": "gpt",
                    "state": "working",
                    "busy": True,
                },
                {
                    "bot": "Pre-GCJ",
                    "session_id": "s-idle-gpt",
                    "title": "1.🧠 进化主控",
                    "agent": "codex",
                    "model": "nas/group/gpt-6-2-sol",
                    "effort": "high",
                    "family": "gpt",
                    "state": "done",
                    "busy": False,
                },
                {
                    "bot": "Win",
                    "session_id": "s-already-gem",
                    "title": "0.🧭主控：分析与规划，Neon",
                    "agent": "antigravity",
                    "model": "gemini-4-neon",
                    "effort": "high",
                    "family": "gemini",
                    "state": "done",
                    "busy": False,
                },
            ]
        }

        with (
            mock.patch.object(scan_model_chats, "scan_all_bot_chats", return_value=fake_scan),
            mock.patch.object(
                scan_model_chats.switch_chat,
                "resolve_chat_model_cli",
                return_value={"available": True, "source": "sidecar_pr67731", "command": ["node", "x.cjs"]},
            ),
            mock.patch.object(
                scan_model_chats.switch_chat,
                "switch_chat",
                return_value={
                    "switched": True,
                    "mode": "in_place_cross_agent",
                    "from": {"agent": "codex", "model": "nas/group/gpt-6-2-sol"},
                    "to": {"agent": "antigravity", "model": "gemini-4-neon"},
                    "title_sync": None,
                },
            ) as m_switch,
        ):
            res = scan_model_chats.batch_switch_chats(
                "gemini",
                session_ids=["s-busy", "s-idle-gpt", "s-already-gem"],
            )

        self.assertEqual(res["summary"]["switched"], 1)
        self.assertEqual(res["summary"]["skipped"], 2)
        self.assertEqual(res["summary"]["failed"], 0)
        m_switch.assert_called_once()
        self.assertEqual(m_switch.call_args.kwargs["text"], scan_model_chats.MINIMAL_HANDOFF_TEXT)

    def test_batch_switch_claude_requires_owner_approved_and_explicit_sessions(self):
        with self.assertRaisesRegex(ValueError, "owner-approved"):
            scan_model_chats.batch_switch_chats("claude", session_ids=["s1"], owner_approved=False)

        with mock.patch.object(
            scan_model_chats.switch_chat,
            "resolve_chat_model_cli",
            return_value={"available": True, "source": "sidecar_pr67731", "command": ["node", "x.cjs"]},
        ), mock.patch.object(
            scan_model_chats.switch_chat,
            "resolve_preset",
            return_value={"ok": True, "preset": "claude", "agent": "claude", "model": "claude-opus-5-6", "effort": "high"},
        ), mock.patch.object(
            scan_model_chats,
            "scan_all_bot_chats",
            return_value={"chats": []},
        ):
            with self.assertRaisesRegex(ValueError, "from-family"):
                scan_model_chats.batch_switch_chats("claude", from_family="gpt", owner_approved=True)

    def test_batch_switch_astra_and_carbon_require_owner_approved(self):
        for preset in ("astra", "carbon"):
            with self.subTest(preset=preset):
                with self.assertRaisesRegex(ValueError, "owner-approved"):
                    scan_model_chats.batch_switch_chats(preset, session_ids=["sid-1"], owner_approved=False)


if __name__ == "__main__":
    unittest.main()
