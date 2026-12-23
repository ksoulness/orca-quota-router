"""v3 断链修复回归：第一层 -> 固定第二层 `0.🧭主控` 必须走原生 orchestration handoff。

覆盖两道硬保险：
1. `dispatch_branch.py` 传了 `--bot` 且无需切模型时，优先 `orca orchestration send --to bot:<Bot>
   --chat <sid> --type handoff --subject ... --body-file ... --json`（临时 UTF-8 文件，发完清理）；
2. `orchestration send` 失败（无发送端环境 / same_chat）或无 `--bot` 时平滑回退 `orca agent send`；
3. `analysis_prompt()` 第 5 条写死目标 `bot:<Bot>` 的 `reply` 原路回执 + `orchestration send` 降级推回。
"""

import json
import os
import unittest
from unittest import mock

import dispatch_branch
import quota_router

ORCA_BIN = quota_router.resolve_orca_bin()


class DispatchBranchHandoffTests(unittest.TestCase):
    def setUp(self):
        self.config = quota_router.load_config()
        self.snap = {
            "routing": {
                "decision": {
                    "status": "ok",
                    "provider": "gemini-neon",
                    "account": "agy/neon-main",
                    "remaining_percent": 41.0,
                }
            },
            "entries": [],
        }

    def _cfg(self):
        cfg = json.loads(json.dumps(self.config))
        cfg["analysis_chats"] = {
            "Win": {"session_id": "fixed-win-l2", "title": "0.🧭主控：分析与规划，Neon"}
        }
        return cfg

    def _run_main(self, argv, cfg, fake_run):
        with mock.patch.object(dispatch_branch, "load_config", return_value=cfg), \
             mock.patch.object(dispatch_branch, "run_collector", return_value=self.snap), \
             mock.patch.object(
                 dispatch_branch,
                 "check_rollover_health",
                 return_value={"checked": True, "messages": 4, "chars": 900, "rollover_recommended": False},
             ), \
             mock.patch.object(
                 dispatch_branch,
                 "resolve_chat_model_cli",
                 return_value={"available": True, "source": "sidecar_pr67731", "command": ["node", "x"]},
             ), \
             mock.patch.object(
                 dispatch_branch,
                 "inspect_chat",
                 return_value={"agent": "antigravity", "model": "gemini-4-neon", "effort": "high"},
             ), \
             mock.patch("subprocess.run", side_effect=fake_run), \
             mock.patch("sys.argv", ["dispatch_branch.py", *argv]), \
             mock.patch("builtins.print") as m_print:
            rc = dispatch_branch.main()
        return rc, json.loads(m_print.call_args[0][0])

    def test_dispatch_branch_prefers_orchestration_handoff_for_bot(self):
        cfg = self._cfg()
        calls = []
        seen = {}

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if cmd[:3] == [ORCA_BIN, "orchestration", "send"]:
                body_path = cmd[cmd.index("--body-file") + 1]
                seen["path"] = body_path
                seen["body"] = open(body_path, encoding="utf-8").read() if os.path.exists(body_path) else ""
            return mock.Mock(
                returncode=0,
                stdout=json.dumps({"ok": True, "result": {"messageId": "msg-1"}}),
                stderr="",
            )

        rc, payload = self._run_main(["--bot", "Win", "--task", "排查登录超时"], cfg, fake_run)

        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 1, calls)
        cmd = calls[0]
        self.assertEqual(cmd[:3], [ORCA_BIN, "orchestration", "send"])
        self.assertEqual(cmd[cmd.index("--to") + 1], "bot:Win")
        self.assertEqual(cmd[cmd.index("--chat") + 1], "fixed-win-l2")
        self.assertEqual(cmd[cmd.index("--type") + 1], "handoff")
        self.assertIn("--subject", cmd)
        self.assertTrue(cmd[cmd.index("--subject") + 1].startswith("0.🧭主控任务："))
        self.assertIn("排查登录超时", cmd[cmd.index("--subject") + 1])
        self.assertIn("--json", cmd)
        # 临时 body 文件里是完整 prompt，且发完即清理
        self.assertIn("排查登录超时", seen["body"])
        self.assertIn("bot:Win", seen["body"])
        self.assertIn("orca orchestration reply --id", seen["body"])
        self.assertFalse(os.path.exists(seen["path"]), "临时 prompt 文件发完必须清理")
        # 输出 JSON 标注投递通道
        self.assertEqual(payload["delivery_mode"], "orchestration_handoff")
        self.assertTrue(payload["reused_fixed_analysis_chat"])
        self.assertFalse(payload["switched"])
        self.assertIsNone(payload["handoff_error"])
        self.assertEqual(payload["handoff"], {"ok": True, "result": {"messageId": "msg-1"}})

    def test_dispatch_branch_falls_back_to_agent_send_when_handoff_refused(self):
        cfg = self._cfg()
        calls = []
        responses = [
            mock.Mock(
                returncode=1,
                stdout=json.dumps(
                    {
                        "ok": False,
                        "error": {
                            "code": "no_active_sender_terminal",
                            "message": "no active sender terminal for this send",
                        },
                    }
                ),
                stderr="",
            ),
            mock.Mock(
                returncode=0,
                stdout=json.dumps({"ok": True, "result": {"sessionId": "fixed-win-l2"}}),
                stderr="",
            ),
        ]

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return responses[len(calls) - 1]

        rc, payload = self._run_main(["--bot", "Win", "--task", "排查登录超时"], cfg, fake_run)

        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 2, calls)
        self.assertEqual(calls[0][:3], [ORCA_BIN, "orchestration", "send"])
        self.assertEqual(calls[1][:3], [ORCA_BIN, "agent", "send"])
        self.assertEqual(calls[1][3], "fixed-win-l2")
        self.assertEqual(payload["delivery_mode"], "agent_send_fallback")
        self.assertIn("no_active_sender_terminal", payload["handoff_error"])
        self.assertEqual(payload["send"], {"ok": True, "result": {"sessionId": "fixed-win-l2"}})

    def test_dispatch_branch_without_bot_uses_plain_agent_send(self):
        cfg = self._cfg()
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return mock.Mock(
                returncode=0,
                stdout=json.dumps({"ok": True, "result": {"sessionId": "fixed-win-l2"}}),
                stderr="",
            )

        rc, payload = self._run_main(
            ["--session", "fixed-win-l2", "--task", "排查登录超时"], cfg, fake_run
        )

        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][:3], [ORCA_BIN, "agent", "send"])
        self.assertEqual(payload["delivery_mode"], "agent_send_fallback")
        self.assertIsNone(payload["handoff_error"])

    def test_analysis_prompt_carries_bot_scoped_reply_and_handoff_fallbacks(self):
        prompt = dispatch_branch.analysis_prompt(
            "修复断链", self.snap, "", is_new_chat=False, bot_name="Win"
        )
        self.assertIn("orca orchestration reply --id <msg_id> --body-file", prompt)
        self.assertIn("orca orchestration send --to bot:Win --type handoff", prompt)
        self.assertIn("terminal_not_found", prompt)
        self.assertIn("严禁只在", prompt)
        self.assertIn("worker_done", prompt)
        self.assertIn("Needs you", prompt)

        anonymous = dispatch_branch.analysis_prompt("修复断链", self.snap, "", is_new_chat=True)
        self.assertIn("orca orchestration send --to bot:<本Bot名> --type handoff", anonymous)
        self.assertIn("你是本 Bot 固定的第二层", anonymous)

    def test_handoff_subject_is_single_line_and_short(self):
        self.assertEqual(
            dispatch_branch.handoff_subject("第一行标题\n第二行正文"),
            "0.🧭主控任务：第一行标题",
        )
        long_subject = dispatch_branch.handoff_subject("长" * 80)
        self.assertTrue(long_subject.endswith("…"))
        self.assertTrue(long_subject.startswith("0.🧭主控任务："))
        self.assertEqual(dispatch_branch.handoff_subject(""), "0.🧭主控任务：分析与规划任务")


if __name__ == "__main__":
    unittest.main()
