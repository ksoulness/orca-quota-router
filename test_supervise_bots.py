import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import supervise_bots


def _scan(bots, agents=None, neon_allowed=False, tails=None, tmpdir=None):
    """Run scan() against a fake bot/chat list: bots = {name: [chats]}.

    `tails` maps chat_id -> {"entries": [...], "state": "..."} (or a callable / Exception),
    so the trailing `orca agent read` pass never spawns a real subprocess.
    """
    tails = tails or {}
    calls = []

    def _reader(chat_id, **kwargs):
        calls.append(chat_id)
        value = tails.get(chat_id) if isinstance(tails, dict) else None
        if callable(value):
            value = value(chat_id)
        if isinstance(value, Exception):
            raise value
        return value if isinstance(value, dict) else {"entries": [], "state": "done"}

    def _run(cache_path):
        with mock.patch.object(supervise_bots, "bot_list", return_value=[{"name": n} for n in bots]), \
             mock.patch.object(supervise_bots, "chat_list", side_effect=lambda n, include_closed=False: bots[n]), \
             mock.patch.object(supervise_bots, "active_agents", return_value=agents or []), \
             mock.patch.object(supervise_bots, "neon_currently_allowed", return_value=neon_allowed):
            return supervise_bots.scan(tail_cache_path=cache_path, tail_reader=_reader)

    if tmpdir is None:
        with tempfile.TemporaryDirectory() as tmp:
            result = _run(Path(tmp) / "supervise-tail-cache.json")
    else:
        result = _run(Path(tmpdir) / "supervise-tail-cache.json")
    result["_reader_calls"] = calls
    return result


class SuperviseBotsTests(unittest.TestCase):
    # Real Alpha Home 16:00 wb2api 429 red error box (orca agent read `kind == "error"` entry).
    ALPHA_429 = (
        '429: {"code":null,"message":"Remote magpie: wb2api: {\\"code\\":6004,\\"msg\\":\\"您的使用量已超出频率限制，'
        '将在 2026-12-23 20:00:49 UTC+8 重置，您也可以切换其他模型继续使用。\\",\\"requestId\\":\\"01a2a1ebf2b470b3\\",'
        '\\"resetAt\\":1798027249}} (out of its allowance: not asked again before 08:03 UTC+0) '
        '(HTTP 429, rate_limit_error)","param":null,"type":"rate_limit_error"}'
    )

    def test_detects_chinese_usage_limit(self):
        self.assertIsNotNone(supervise_bots.FAILURE_RE.search("Antigravity 用量上限"))

    def test_keeps_model_error_detection(self):
        self.assertIsNotNone(
            supervise_bots.FAILURE_RE.search("Model metadata not found")
        )

    def test_ignores_quota_router_mentions_in_prompt_and_reply(self):
        result = _scan(
            {
                "Win": [
                    {
                        "id": "w1",
                        "title": "Router: v3初始化：新建固定第二层Analysis聊天",
                        "lastAsked": "全机 Bot 已升级为 quota-router v3",
                        "lastSaid": "已建好并登记到 quota-router 的 config.json",
                    }
                ]
            }
        )
        self.assertEqual(result["summary"]["model_or_quota_failures"], 0)

    def test_ignores_completed_report_quoting_upstream_limit(self):
        result = _scan(
            {
                "Poly-GCN": [
                    {
                        "id": "g1",
                        "title": "Poly-GCN · 1.🩺 run 17",
                        "lastAsked": "例行体检",
                        "lastSaid": "本轮【1.🩺】已完结（因目标 chat 触达用量上限，已排队投递）",
                    }
                ]
            }
        )
        self.assertEqual(result["summary"]["model_or_quota_failures"], 0)

    def test_ignores_stale_historical_chats_beyond_max_age(self):
        old_ms = int((time.time() - 12 * 3600) * 1000)
        result = _scan(
            {
                "Poly-GCN": [
                    {
                        "id": "old1",
                        "title": "Poly-GCN · run 11",
                        "lastActivityAt": old_ms,
                        "lastAsked": "",
                        "lastSaid": "Antigravity 用量上限",
                    }
                ]
            }
        )
        self.assertEqual(result["summary"]["model_or_quota_failures"], 0)

    def test_scan_flags_active_chinese_usage_limit_chat(self):
        result = _scan(
            {
                "Poly-GCN": [
                    {
                        "id": "c1",
                        "title": "Poly-GCN · 1.🩺 实时体检与风控监护（每4h） run 12",
                        "lastActivityAt": int(time.time() * 1000),
                        "lastAsked": "",
                        "lastSaid": "该 chat 目前已到用量上限，消息入队等待恢复",
                    }
                ]
            }
        )
        self.assertEqual(result["summary"]["model_or_quota_failures"], 1)
        self.assertEqual(result["issues"][0]["chat_id"], "c1")

    def test_scan_skips_router_own_chats_and_active_neon_when_allowed(self):
        result = _scan(
            {
                "Router": [
                    {
                        "id": "r1",
                        "title": "Win: 首次全局巡查",
                        "lastAsked": "运行 quota-router 的只读监督器，巡查所有 Bot 的额度失败",
                        "lastSaid": "",
                    }
                ]
            },
            agents=[
                {"agent": "antigravity", "state": "working", "workspace": "Router", "orcaSessionId": "s0"},
                {"agent": "antigravity", "state": "working", "workspace": "Win", "orcaSessionId": "s1"},
            ],
            neon_allowed=True,
        )
        self.assertEqual(result["summary"]["model_or_quota_failures"], 0)
        self.assertEqual(result["summary"]["active_neon_candidates"], 0)
        self.assertEqual(result["chat_counts"], {"Router": 1})
        self.assertEqual(result["_reader_calls"], [], "Router 自身聊天不做尾部错误实读")

    def test_suppresses_incident_prose_but_catches_hard_system_error(self):
        now_ms = int(time.time() * 1000)
        result = _scan(
            {
                "Win": [
                    {
                        "id": "prose1",
                        "title": "0.🧭主控",
                        "lastActivityAt": now_ms,
                        "lastAsked": "排查 ENOENT",
                        "lastSaid": "老大，ENOENT: no such file 误清事故已全部恢复并实测通过。— 执行端：Win",
                    },
                    {
                        "id": "hard1",
                        "title": "Home",
                        "lastActivityAt": now_ms,
                        "lastAsked": "继续",
                        "lastSaid": "[error] ENOENT: no such file or directory, open 'session.v4.jsonl'",
                    },
                ]
            }
        )
        self.assertEqual(result["summary"]["model_or_quota_failures"], 1)
        self.assertEqual(result["issues"][0]["chat_id"], "hard1")

    # ---- trailing `kind == "error"` entry detection -------------------------------------

    def test_trailing_error_detected_even_when_last_said_is_stale_completed_report(self):
        now_ms = int(time.time() * 1000)
        result = _scan(
            {
                "Alpha": [
                    {
                        "id": "alpha-home",
                        "title": "Home",
                        "lastActivityAt": now_ms,
                        "lastAsked": "继续",
                        # 旧的成功回复仍停在 lastSaid，且带「— 执行端：」命中 COMPLETED_REPORT_RE
                        "lastSaid": "老大，研究主控 15:54 上报的两件事已处理完并实测通过。— 执行端：Alpha",
                    }
                ]
            },
            tails={
                "alpha-home": {
                    "state": "done",
                    "entries": [
                        {"kind": "message", "role": "user", "text": "继续"},
                        {"kind": "error", "text": self.ALPHA_429},
                    ],
                }
            },
        )
        self.assertEqual(result["summary"]["model_or_quota_failures"], 1)
        self.assertEqual(result["summary"]["trailing_error_failures"], 1)
        item = result["issues"][0]
        self.assertEqual(item["kind"], "model_or_quota_failure")
        self.assertEqual(item["chat_id"], "alpha-home")
        self.assertEqual(item["error_source"], "trailing_error_entry")
        self.assertIn("429", item["snippet"])
        self.assertIn("6004", item["snippet"])
        self.assertLessEqual(len(item["snippet"]), supervise_bots.TAIL_SNIPPET_CHARS)

    def test_trailing_error_cleared_after_continue_gets_assistant_reply(self):
        now_ms = int(time.time() * 1000)
        result = _scan(
            {
                "Alpha": [
                    {
                        "id": "alpha-home",
                        "title": "Home",
                        "lastActivityAt": now_ms,
                        "lastAsked": "继续",
                        "lastSaid": "老大，已恢复正常。",
                    }
                ]
            },
            tails={
                "alpha-home": {
                    "state": "done",
                    "entries": [
                        {"kind": "error", "text": self.ALPHA_429},
                        {"kind": "message", "role": "user", "text": "继续"},
                        {"kind": "message", "role": "assistant", "text": "已恢复正常，继续未完成事项。"},
                    ],
                }
            },
        )
        self.assertEqual(result["summary"]["model_or_quota_failures"], 0, "用户发「继续」并已有成功 assistant 回复 -> 不得误报")
        self.assertEqual(result["summary"]["trailing_error_failures"], 0)

    def test_trailing_error_while_working_is_retrying_not_failure(self):
        now_ms = int(time.time() * 1000)
        result = _scan(
            {
                "Alpha": [
                    {
                        "id": "alpha-home",
                        "title": "Home",
                        "lastActivityAt": now_ms,
                        "lastAsked": "继续",
                        "lastSaid": "已完结 — 执行端：Alpha",
                    }
                ]
            },
            tails={
                "alpha-home": {
                    "state": "working",
                    "entries": [
                        {"kind": "message", "role": "user", "text": "继续"},
                        {"kind": "error", "text": self.ALPHA_429},
                    ],
                }
            },
        )
        self.assertEqual(result["summary"]["model_or_quota_failures"], 0, "state=working 正在重试，不得误打断")
        self.assertEqual(result["summary"]["trailing_error_retrying"], 1)
        retrying = result["trailing_error_check"]["retrying"]
        self.assertEqual(retrying[0]["chat_id"], "alpha-home")
        self.assertEqual(retrying[0]["state"], "working")

    def test_tail_cache_hits_by_last_activity_and_invalidates_on_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / "supervise-tail-cache.json"
            calls = []

            def reader(chat_id, **kwargs):
                calls.append((chat_id, kwargs.get("limit")))
                return {"state": "done", "entries": [{"kind": "error", "text": self.ALPHA_429}]}

            chats = [{"id": "c1", "lastActivityAt": 1111}]
            first = supervise_bots.check_trailing_errors(
                chats, now_ms=1111, max_age_hours=0, cache_path=cache_path, reader=reader
            )
            self.assertTrue(first["c1"]["trailing_error"])
            self.assertFalse(first["c1"]["cached"])
            self.assertTrue(cache_path.is_file())
            self.assertEqual(
                sorted(p.name for p in Path(tmp).iterdir()),
                ["supervise-tail-cache.json"],
                "缓存必须原子写入（tmp + os.replace），不留临时文件",
            )

            second = supervise_bots.check_trailing_errors(
                chats, now_ms=1111, max_age_hours=0, cache_path=cache_path, reader=reader
            )
            self.assertEqual(len(calls), 1, "lastActivityAt 未变应命中缓存，不再 orca agent read")
            self.assertTrue(second["c1"]["cached"])
            self.assertTrue(second["c1"]["trailing_error"])

            moved = [{"id": "c1", "lastActivityAt": 2222}]
            third = supervise_bots.check_trailing_errors(
                moved, now_ms=2222, max_age_hours=0, cache_path=cache_path, reader=reader
            )
            self.assertEqual(len(calls), 2, "lastActivityAt 变更后缓存必须失效并重读")
            self.assertFalse(third["c1"]["cached"])
            self.assertEqual(calls[0][1], supervise_bots.TAIL_READ_LIMIT)

    def test_failure_re_covers_wb2api_429_signatures(self):
        for text in (
            self.ALPHA_429,
            'code":6004',
            "您的使用量已超出频率限制，将在 20:00 重置",
            "soft_rate limit reached",
            "503 UNAVAILABLE: model overloaded",
            "type: rate_limit_error",
        ):
            self.assertIsNotNone(supervise_bots.FAILURE_RE.search(text), text)

    def test_ignores_self_healed_report_quoting_503_unavailable(self):
        """真实误报回归：Alpha Home 自愈汇报正文引用 503 UNAVAILABLE 不得被新 FAILURE_RE 误伤。"""
        result = _scan(
            {
                "Alpha": [
                    {
                        "id": "alpha-home",
                        "title": "Home",
                        "lastActivityAt": int(time.time() * 1000),
                        "lastAsked": "继续",
                        "lastSaid": (
                            "老大，研究主控 15:54 上报的两件事已处理完： **① 设计官模型报错：瞬时 503，已自愈，不用换卷** "
                            "- 不是绑定坏了（session `options.model=gemini-4-neon` 在目录里有效）；查 antigravity acp-server "
                            "日志，14:24–14:29 cloudcode 服务连续 `503 UNAVAILABLE`（loadCodeAssist/availableModels 抖动）"
                        ),
                    }
                ]
            }
        )
        self.assertEqual(result["summary"]["model_or_quota_failures"], 0)

    def test_tail_check_skips_stale_and_closed_chats(self):
        now_ms = int(time.time() * 1000)
        old_ms = int((time.time() - 12 * 3600) * 1000)
        calls = []

        def reader(chat_id, **kwargs):
            calls.append(chat_id)
            return {"state": "done", "entries": [{"kind": "error", "text": "429: boom"}]}

        res = supervise_bots.check_trailing_errors(
            [
                {"id": "old", "lastActivityAt": old_ms},
                {"id": "closed", "lastActivityAt": now_ms, "closed": True},
                {"id": "live", "lastActivityAt": now_ms},
            ],
            now_ms=now_ms,
            use_cache=False,
            reader=reader,
        )
        self.assertEqual(sorted(res), ["live"])
        self.assertEqual(calls, ["live"])


if __name__ == "__main__":
    unittest.main()
