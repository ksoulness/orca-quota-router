import time
import unittest
from unittest import mock

import supervise_bots


def _scan(bots, agents=None, neon_allowed=False):
    """Run scan() against a fake bot/chat list: bots = {name: [chats]}."""
    with mock.patch.object(supervise_bots, "bot_list", return_value=[{"name": n} for n in bots]), \
         mock.patch.object(supervise_bots, "chat_list", side_effect=lambda n, include_closed=False: bots[n]), \
         mock.patch.object(supervise_bots, "active_agents", return_value=agents or []), \
         mock.patch.object(supervise_bots, "neon_currently_allowed", return_value=neon_allowed):
        return supervise_bots.scan()


class SuperviseBotsTests(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
