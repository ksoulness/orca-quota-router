#!/usr/bin/env python3
"""dispatch_review 单测：按需轻量只读盲审 `--reviewer dsh|lite` + 原有 bilateral/trilateral 会审向后兼容。

覆盖 Win 事项 433 方案 2 硬要求：
1. `--reviewer dsh` / `--reviewer lite` 正确构造**严格只读盲审** spec（只读、不继承作者偏见、复跑验证、
   逐条验收、结构化 `VERDICT: PASS | FAIL` + 缺陷清单、2 分钟自动关闭归档）与 `worker-start` 参数；
2. 原有 `--mode bilateral|trilateral|single`（Carbon/Astra/Opus）逻辑 100% 不受影响；
3. 铁律：盲审会耗 Token，默认绝不自动触发 —— 输出标注 `trigger = explicit_manual`，
   且 `dispatch_execution.py` 不做任何自动阻塞式会审调用。
"""

import json
import sys
import unittest
from pathlib import Path
from unittest import mock

import dispatch_review
import quota_router

HERE = Path(__file__).resolve().parent


def _test_config():
    example = HERE / "config.example.json"
    return quota_router.load_config(example if example.is_file() else None)


class DispatchReviewBlindTests(unittest.TestCase):
    def setUp(self):
        self.config = _test_config()

    def _run(self, argv, config=None):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return mock.Mock(
                returncode=0,
                stdout=json.dumps({"ok": True, "result": {"dispatchId": "ctx_new"}}),
                stderr="",
            )

        with mock.patch.object(dispatch_review, "load_config", return_value=config or self.config), \
             mock.patch("subprocess.run", side_effect=fake_run), \
             mock.patch("sys.argv", ["dispatch_review.py", *argv]), \
             mock.patch("builtins.print") as m_print:
            rc = dispatch_review.main()
        return rc, json.loads(m_print.call_args[0][0]), calls

    def _worker_start(self, cmd):
        self.assertEqual(cmd[1:3], ["orchestration", "worker-start"], cmd)
        return {
            "agent": cmd[cmd.index("--agent") + 1],
            "model": cmd[cmd.index("--model") + 1],
            "effort": cmd[cmd.index("--effort") + 1],
            "task_title": cmd[cmd.index("--task-title") + 1],
            "spec": cmd[cmd.index("--spec") + 1],
            "worktree": cmd[cmd.index("--worktree") + 1],
        }

    def test_reviewer_dsh_launches_readonly_blind_worker(self):
        rc, payload, calls = self._run(
            ["--reviewer", "dsh", "--task", "验收 quota-router 改动", "--context", "改动文件 a.py；pytest -q；清单 1/2/3"]
        )
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 1)
        params = self._worker_start(calls[0])
        self.assertEqual(params["agent"], "dsh")
        self.assertEqual(params["model"], "nas/group/deepseek-v4-1-flash")
        self.assertEqual(params["effort"], "high")
        self.assertTrue(params["task_title"].startswith("盲审[dsh] · "))
        self.assertEqual(params["worktree"], "current")
        self.assertIn("--json", calls[0])

        spec = params["spec"]
        self.assertIn("只读盲审", spec)
        self.assertIn("绝对只读", spec)
        self.assertIn("不继承作者偏见", spec)
        self.assertIn("git diff", spec)
        self.assertIn("严禁重跑全量测试套件", spec)
        self.assertIn("<=10s", spec)
        self.assertIn("VERDICT: PASS | FAIL", spec)
        self.assertIn("缺陷清单", spec)
        self.assertIn("2 分钟自动关闭", spec)
        self.assertIn("验收 quota-router 改动", spec)
        self.assertIn("pytest -q", spec)

        self.assertEqual(payload["mode"], "blind")
        self.assertEqual(payload["reviewer"], "dsh")
        self.assertTrue(payload["read_only"])
        self.assertTrue(payload["auto_close_after_done"])
        self.assertEqual(payload["auto_close_after_minutes"], 2)
        self.assertEqual(payload["trigger"], "explicit_manual")
        self.assertIn("默认绝不自动触发", payload["note"])
        self.assertEqual(payload["reviewers"][0]["reviewer"], "dsh")
        self.assertTrue(payload["reviewers"][0]["read_only"])
        self.assertEqual(payload["reviewers"][0]["worker"], {"ok": True, "result": {"dispatchId": "ctx_new"}})

    def test_reviewer_lite_aliases_to_free_blind_worker(self):
        rc, payload, calls = self._run(["--reviewer", "lite", "--task", "验收免费盲审"])
        self.assertEqual(rc, 0)
        params = self._worker_start(calls[0])
        self.assertEqual(params["agent"], "dsh")
        self.assertEqual(params["model"], "nas/group/free")
        self.assertEqual(params["effort"], "high")
        self.assertTrue(params["task_title"].startswith("盲审[free] · "))
        self.assertIn("只读盲审", params["spec"])
        self.assertIn("VERDICT: PASS | FAIL", params["spec"])
        self.assertEqual(payload["reviewer"], "free")
        self.assertIn("free", payload["label"])
        # 不传 --context 也要能跑
        self.assertIn("无", params["spec"])

    def test_blind_reviewer_reads_model_from_config_execution_choices(self):
        cfg = json.loads(json.dumps(self.config))
        cfg["diy"]["layers"]["execution"]["choices"]["free"]["model"] = "nas/group/free-custom"
        reviewer = dispatch_review.blind_reviewer("free", cfg)
        self.assertEqual(reviewer["model"], "nas/group/free-custom")
        self.assertEqual(reviewer["agent"], "dsh")
        self.assertEqual(reviewer["effort"], "high")
        with self.assertRaises(ValueError):
            dispatch_review.blind_reviewer("carbon", cfg)

    def test_blind_reviewer_rejects_mixing_with_mode(self):
        with self.assertRaises(SystemExit) as ctx:
            self._run(["--reviewer", "dsh", "--mode", "bilateral", "--task", "x"])
        self.assertEqual(ctx.exception.code, 2)

    def test_mode_required_when_not_blind(self):
        with self.assertRaises(SystemExit) as ctx:
            self._run(["--reviewer", "carbon", "--task", "x"])
        self.assertEqual(ctx.exception.code, 2)

    def test_blind_review_is_never_triggered_by_dispatch_execution(self):
        execution_src = (HERE / "dispatch_execution.py").read_text(encoding="utf-8")
        self.assertNotIn("dispatch_review", execution_src, "铁律：dispatch_execution 不得自动阻塞式触发 @verifier 盲审")
        self.assertNotIn("verifier", execution_src.lower())


class DispatchReviewLegacyPanelTests(unittest.TestCase):
    """原有 Carbon/Astra/Opus 双/三方会审必须 100% 向后兼容。"""

    def setUp(self):
        self.config = _test_config()

    def _run(self, argv):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return mock.Mock(returncode=0, stdout=json.dumps({"ok": True}), stderr="")

        with mock.patch.object(dispatch_review, "load_config", return_value=self.config), \
             mock.patch("subprocess.run", side_effect=fake_run), \
             mock.patch("sys.argv", ["dispatch_review.py", *argv]), \
             mock.patch("builtins.print") as m_print:
            rc = dispatch_review.main()
        return rc, json.loads(m_print.call_args[0][0]), calls

    def test_bilateral_launches_two_panel_reviewers(self):
        rc, payload, calls = self._run(["--mode", "bilateral", "--task", "会审这个方案"])
        self.assertEqual(rc, 0)
        self.assertEqual(payload["mode"], "bilateral")
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(payload["reviewers"]), 2)
        names = [r["name"] for r in payload["reviewers"]]
        self.assertEqual(names, ["Carbon", "Astra 6.3"])
        for cmd in calls:
            self.assertEqual(cmd[1:3], ["orchestration", "worker-start"])
            spec = cmd[cmd.index("--spec") + 1]
            self.assertIn("会审成员", spec)
            self.assertIn("不要执行外部操作", spec)
            self.assertNotIn("VERDICT", spec)
        self.assertNotIn("read_only", payload)

    def test_trilateral_launches_three_panel_reviewers(self):
        rc, payload, calls = self._run(["--mode", "trilateral", "--task", "三方会审"])
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 3)
        self.assertEqual(
            [r["name"] for r in payload["reviewers"]], ["Carbon", "Astra 6.3", "Opus"]
        )

    def test_single_mode_with_panel_reviewer(self):
        rc, payload, calls = self._run(["--mode", "single", "--reviewer", "opus", "--task", "单向复审"])
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(payload["reviewers"][0]["name"], "Opus")
        self.assertEqual(payload["reviewers"][0]["agent"], "antigravity")
        self.assertEqual(payload["reviewers"][0]["model"], "claude-opus-5-5")
        self.assertEqual(payload["reviewers"][0]["effort"], "high")
        self.assertNotIn("opus_backend", payload)

    def test_single_opus_backend_claude(self):
        rc, payload, calls = self._run(
            ["--mode", "single", "--reviewer", "opus", "--opus-backend", "claude", "--task", "Claude Opus 复审"]
        )
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 1)
        cmd = calls[0]
        self.assertEqual(cmd[cmd.index("--agent") + 1], "claude")
        self.assertEqual(cmd[cmd.index("--model") + 1], "claude-opus-5-6")
        self.assertEqual(cmd[cmd.index("--effort") + 1], "high")
        self.assertEqual(payload["opus_backend"], "claude")
        reviewer = payload["reviewers"][0]
        self.assertEqual(reviewer["name"], "Opus")
        self.assertEqual(reviewer["agent"], "claude")
        self.assertEqual(reviewer["model"], "claude-opus-5-6")
        self.assertEqual(reviewer["effort"], "high")
        self.assertEqual(reviewer["opus_backend"], "claude")

    def test_single_opus_backend_agy(self):
        rc, payload, calls = self._run(
            ["--mode", "single", "--reviewer", "opus", "--opus-backend", "agy", "--task", "AGY Opus 复审"]
        )
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 1)
        cmd = calls[0]
        self.assertEqual(cmd[cmd.index("--agent") + 1], "antigravity")
        self.assertEqual(cmd[cmd.index("--model") + 1], "claude-opus-5-5")
        self.assertEqual(cmd[cmd.index("--effort") + 1], "high")
        self.assertEqual(payload["opus_backend"], "agy")
        reviewer = payload["reviewers"][0]
        self.assertEqual(reviewer["name"], "Opus")
        self.assertEqual(reviewer["agent"], "antigravity")
        self.assertEqual(reviewer["model"], "claude-opus-5-5")
        self.assertEqual(reviewer["effort"], "high")
        self.assertEqual(reviewer["opus_backend"], "agy")

    def test_trilateral_opus_backend_claude_replaces_only_opus(self):
        rc, payload, calls = self._run(
            ["--mode", "trilateral", "--opus-backend", "claude", "--task", "三方会审指定 Claude Opus"]
        )
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 3)
        self.assertEqual(payload["opus_backend"], "claude")
        by_name = {r["name"]: r for r in payload["reviewers"]}
        self.assertEqual(list(by_name.keys()), ["Carbon", "Astra 6.3", "Opus"])
        self.assertEqual((by_name["Carbon"]["agent"], by_name["Carbon"]["model"], by_name["Carbon"]["effort"]), ("antigravity", "gemini-4-carbon", "high"))
        self.assertEqual((by_name["Astra 6.3"]["agent"], by_name["Astra 6.3"]["model"], by_name["Astra 6.3"]["effort"]), ("codex", "nas/group/gpt-6-3-astra", "medium"))
        self.assertEqual((by_name["Opus"]["agent"], by_name["Opus"]["model"], by_name["Opus"]["effort"]), ("claude", "claude-opus-5-6", "high"))
        self.assertEqual(by_name["Opus"]["opus_backend"], "claude")
        self.assertNotIn("opus_backend", by_name["Carbon"])
        self.assertNotIn("opus_backend", by_name["Astra 6.3"])

    def test_keep_open_flag_is_forwarded(self):
        rc, payload, calls = self._run(["--mode", "bilateral", "--task", "会审", "--keep-open"])
        self.assertEqual(rc, 0)
        self.assertIn("--keep-open", calls[0])
        self.assertFalse(payload["auto_close_after_done"])

    def test_cli_help_exits_zero_and_lists_opus_backend(self):
        import io
        from contextlib import redirect_stdout

        buf = io.StringIO()
        with mock.patch("sys.argv", ["dispatch_review.py", "--help"]), redirect_stdout(buf):
            with self.assertRaises(SystemExit) as ctx:
                dispatch_review.main()
        self.assertEqual(ctx.exception.code, 0)
        help_text = buf.getvalue()
        self.assertIn("--opus-backend", help_text)
        self.assertIn("100% 沿用既有配置", help_text)


if __name__ == "__main__":
    unittest.main()
