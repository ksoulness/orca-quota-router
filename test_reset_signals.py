#!/usr/bin/env python3
"""reset_signals 判定引擎单测：5 条规则 + 状态升级 + Muse 中文原文 ingest。"""

import json
import tempfile
import unittest
from unittest import mock
from pathlib import Path

import reset_signals as rs


NOW = "2026-12-22T16:00:00Z"
FUTURE = "2026-12-22T20:00:00Z"  # +4h


def sig(**kw):
    base = {
        "event_id": "reset-watch-161",
        "provider": "gpt-sol",
        "kind": "direct_reset",
        "certainty": "confirmed_scheduled",
        "time_precision": "exact",
        "reset_at": FUTURE,
        "summary": "test",
        "source": "unit",
    }
    base.update(kw)
    return base


class ResetSignalRuleTests(unittest.TestCase):
    def test_rule1_reset_card_is_completely_ignored(self):
        cls = rs.classify_reset_signal(
            sig(kind="reset_card", certainty="confirmed_scheduled", time_precision="exact"), now=NOW
        )
        self.assertEqual(cls["action"], "ignore")
        self.assertEqual(cls["reason"], "reset_card_ignored")
        self.assertIsNone(cls["effective_reset_at"])
        self.assertIsNone(cls["sprint_provider"])
        self.assertFalse(cls["needs_owner_push"])
        self.assertFalse(cls["clears_sprints"])

    def test_rule2_possible_reset_keeps_plan(self):
        for payload in (
            sig(certainty="possible", time_precision="estimated"),
            sig(certainty="possible", time_precision="none"),
            sig(kind="unknown", certainty="confirmed_scheduled", time_precision="exact"),
            sig(kind="unknown", certainty="completed"),
        ):
            cls = rs.classify_reset_signal(payload, now=NOW)
            self.assertEqual(cls["action"], "ignore_keep_plan", payload)
            self.assertFalse(cls["needs_owner_push"])
            self.assertIsNone(cls["sprint_provider"])
            self.assertFalse(cls["clears_sprints"])

    def test_rule3_exact_confirmed_direct_reset_in_future_sprints(self):
        cls = rs.classify_reset_signal(sig(), now=NOW)
        self.assertEqual(cls["action"], "sprint")
        self.assertEqual(cls["effective_reset_at"], FUTURE)
        self.assertEqual(cls["sprint_provider"], "gpt-sol")
        self.assertFalse(cls["needs_owner_push"])

    def test_rule3_exact_time_already_passed_requires_refresh(self):
        cls = rs.classify_reset_signal(sig(reset_at="2026-12-22T10:00:00Z"), now=NOW)
        self.assertEqual(cls["action"], "refresh_now")
        self.assertEqual(cls["reason"], "exact_reset_time_reached_refresh_now")

    def test_rule4_confirmed_direct_reset_without_exact_time_notifies_owner(self):
        for precision in ("estimated", "none"):
            cls = rs.classify_reset_signal(sig(time_precision=precision), now=NOW)
            self.assertEqual(cls["action"], "notify_owner", precision)
            self.assertTrue(cls["needs_owner_push"])
            self.assertIsNone(cls["sprint_provider"])
            self.assertFalse(cls["clears_sprints"])

    def test_rule5_completed_direct_reset_refreshes_and_clears_sprints(self):
        cls = rs.classify_reset_signal(sig(certainty="completed", time_precision="none"), now=NOW)
        self.assertEqual(cls["action"], "refresh_now")
        self.assertTrue(cls["clears_sprints"])
        self.assertEqual(cls["reason"], "direct_reset_completed_refresh_now")


class ResetSignalStoreTests(unittest.TestCase):
    def test_state_upgrade_overwrites_and_lower_state_is_deduped(self):
        store = rs.empty_store()
        first = rs.record_signal(
            store,
            sig(certainty="possible", time_precision="none", summary="可能重置"),
            now=NOW,
        )
        self.assertTrue(first["accepted"])
        self.assertEqual(first["action"], "ignore_keep_plan")

        upgraded = rs.record_signal(store, sig(certainty="confirmed_scheduled", time_precision="exact"), now=NOW)
        self.assertTrue(upgraded["accepted"], "possible -> exact 必须覆盖更新")
        self.assertEqual(upgraded["action"], "sprint")
        self.assertEqual(store["signals"]["reset-watch-161"]["time_precision"], "exact")
        self.assertEqual(len(store["signals"]), 1)

        duplicate = rs.record_signal(store, sig(certainty="confirmed_scheduled", time_precision="estimated"), now=NOW)
        self.assertFalse(duplicate["accepted"], "同一事件更低状态必须被去重忽略")
        self.assertEqual(duplicate["reason"], "duplicate_or_lower_state")
        self.assertEqual(store["signals"]["reset-watch-161"]["time_precision"], "exact")

        same = rs.record_signal(store, sig(certainty="confirmed_scheduled", time_precision="exact"), now=NOW)
        self.assertFalse(same["accepted"])

    def test_completed_signal_closes_previous_active_sprints_for_same_provider(self):
        store = rs.empty_store()
        rs.record_signal(store, sig(), now=NOW)
        self.assertEqual(len(rs.active_sprints(store, now=NOW)), 1)
        done = rs.record_signal(
            store,
            sig(event_id="reset-watch-999", certainty="completed", time_precision="none"),
            now=NOW,
        )
        self.assertEqual(done["action"], "refresh_now")
        self.assertEqual(done["cleared_signals"], ["reset-watch-161"])
        self.assertEqual(rs.active_sprints(store, now=NOW), [])
        self.assertEqual(store["signals"]["reset-watch-161"]["status"], "closed")

    def test_notify_owner_pending_list_and_ack(self):
        store = rs.empty_store()
        rs.record_signal(store, sig(event_id="reset-watch-162", time_precision="estimated"), now=NOW)
        pending = rs.pending_owner_notifications(store, now=NOW)
        self.assertEqual([p["event_id"] for p in pending], ["reset-watch-162"])
        acked = rs.ack_notify(store, "reset-watch-162", now=NOW)
        self.assertTrue(acked["ok"])
        self.assertEqual(rs.pending_owner_notifications(store, now=NOW), [])

    def test_reset_card_and_possible_never_appear_in_active_or_pending(self):
        store = rs.empty_store()
        rs.record_signal(store, sig(event_id="reset-watch-163", kind="reset_card"), now=NOW)
        rs.record_signal(store, sig(event_id="reset-watch-164", certainty="possible"), now=NOW)
        self.assertEqual(rs.active_sprints(store, now=NOW), [])
        self.assertEqual(rs.pending_owner_notifications(store, now=NOW), [])

    def test_summary_and_prune(self):
        store = rs.empty_store()
        rs.record_signal(store, sig(event_id="reset-watch-161"), now="2026-12-01T00:00:00Z")
        rs.record_signal(store, sig(event_id="reset-watch-162", kind="reset_card"), now="2026-12-01T00:00:00Z")
        pruned = rs.prune_store(store, now=NOW, keep_days=7)
        self.assertEqual(pruned["removed_count"], 2)
        self.assertEqual(store["signals"], {})

        store2 = rs.empty_store()
        rs.record_signal(store2, sig(event_id="reset-watch-165"), now=NOW)
        summary = rs.summarize(store2, now=NOW)
        self.assertEqual(summary["counts"]["sprint"], 1)
        self.assertEqual(summary["active_sprints"][0]["event_id"], "reset-watch-165")

    def test_prune_keeps_recent_per_provider(self):
        store = rs.empty_store()
        for i in range(1, 8):
            ts = f"2026-12-0{i}T00:00:00Z"
            rs.record_signal(store, sig(event_id=f"reset-watch-g-{i}", provider="gpt-sol", kind="reset_card"), now=ts)
            rs.record_signal(store, sig(event_id=f"reset-watch-n-{i}", provider="gemini-neon", kind="reset_card"), now=ts)
        pruned = rs.prune_store(store, now="2026-12-30T00:00:00Z", keep_days=7, keep_recent_per_provider=5)
        self.assertEqual(pruned["protected_recent_count"], 10)
        self.assertEqual(pruned["removed_count"], 4)
        self.assertEqual(pruned["kept"], 10)
        kept_ids = set(store["signals"].keys())
        for i in range(3, 8):
            self.assertIn(f"reset-watch-g-{i}", kept_ids)
            self.assertIn(f"reset-watch-n-{i}", kept_ids)
        self.assertNotIn("reset-watch-g-1", kept_ids)
        self.assertNotIn("reset-watch-n-2", kept_ids)

    def test_store_roundtrip_on_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "reset-signals.json"
            store = rs.load_store(path)
            self.assertEqual(store["signals"], {})
            rs.save_store(store, path)
            self.assertTrue(path.is_file())
            rs.record_signal(rs.load_store(path), sig(), now=NOW)
            # re-load after write via CLI-style save
            store2 = rs.load_store(path)
            res = rs.record_signal(store2, sig(), now=NOW)
            self.assertTrue(res["accepted"])
            rs.save_store(store2, path)
            self.assertEqual(list(rs.load_store(path)["signals"]), ["reset-watch-161"])


class MuseIngestTests(unittest.TestCase):
    def test_parse_exact_scheduled_direct_reset_161_style(self):
        text = "【Muse】reset-watch-161 Codex/GPT 直接重置·已确认预告，精确时间：2026-12-23 04:00 北京时间"
        parsed = rs.parse_muse_text(text)
        self.assertEqual(parsed["event_id"], "reset-watch-161")
        self.assertEqual(parsed["provider"], "gpt-sol")
        self.assertEqual(parsed["kind"], "direct_reset")
        self.assertEqual(parsed["certainty"], "confirmed_scheduled")
        self.assertEqual(parsed["time_precision"], "exact")
        self.assertEqual(parsed["reset_at"], "2026-12-22T20:00:00Z")
        cls = rs.classify_reset_signal(parsed, now=NOW)
        self.assertEqual(cls["action"], "sprint")

    def test_parse_reset_card_163_style(self):
        text = "Muse reset-watch-163 Gemini 重置卡到账，到期提醒，原文未给重置时间"
        parsed = rs.parse_muse_text(text)
        self.assertEqual(parsed["event_id"], "reset-watch-163")
        self.assertEqual(parsed["provider"], "gemini-neon")
        self.assertEqual(parsed["kind"], "reset_card")
        self.assertEqual(parsed["time_precision"], "none")
        self.assertEqual(rs.classify_reset_signal(parsed, now=NOW)["action"], "ignore")

    def test_parse_possible_reset_keeps_plan(self):
        text = "reset-watch-166 Codex/GPT 直接重置 可能重置（未确认落地），原文未给重置时间"
        parsed = rs.parse_muse_text(text)
        self.assertEqual(parsed["certainty"], "possible")
        self.assertEqual(rs.classify_reset_signal(parsed, now=NOW)["action"], "ignore_keep_plan")

    def test_parse_completed_and_estimated(self):
        done = rs.parse_muse_text("reset-watch-167 Gemini 已重置，直接重置已完成")
        self.assertEqual(done["certainty"], "completed")
        self.assertEqual(done["provider"], "gemini-neon")
        self.assertEqual(rs.classify_reset_signal(done, now=NOW)["action"], "refresh_now")

        approx = rs.parse_muse_text("reset-watch-168 Codex/GPT 直接重置 已确认预告，预计 2026-12-24 10:00 北京时间")
        self.assertEqual(approx["time_precision"], "estimated")
        self.assertEqual(approx["reset_at"], "2026-12-24T02:00:00Z")
        cls = rs.classify_reset_signal(approx, now=NOW)
        self.assertEqual(cls["action"], "notify_owner")
        self.assertTrue(cls["needs_owner_push"])

    def test_parse_offset_time_converts_to_utc(self):
        parsed = rs.parse_muse_text("reset-watch-169 Codex/GPT 直接重置 已确认预告，精确时间：2026-12-23T04:00+08:00")
        self.assertEqual(parsed["time_precision"], "exact")
        self.assertEqual(parsed["reset_at"], "2026-12-22T20:00:00Z")

    def test_parse_337_negated_reset_card_and_numeric_event_id(self):
        """#337 回归：含「不是重置卡，不要手动兑换」+ 纯数字事件唯一ID的直接重置落地通知。"""
        text = (
            "【直接重置｜已重置（传播中）】Codex/GPT 额度重置\n"
            "类型与排产含义：直接重置（额度自动重置、无需手动兑换）；已重置，按传播中口径核验。\n"
            "不是重置卡，不要手动兑换。\n"
            "事件唯一ID：2136950463580999714"
        )
        parsed = rs.parse_muse_text(text)
        self.assertEqual(parsed["event_id"], "2136950463580999714")
        self.assertEqual(parsed["provider"], "gpt-sol")
        self.assertEqual(parsed["kind"], "direct_reset")
        self.assertEqual(parsed["certainty"], "completed")
        cls = rs.classify_reset_signal(parsed, now=NOW)
        self.assertEqual(cls["action"], "refresh_now")
        self.assertTrue(cls["clears_sprints"])

        store = rs.empty_store()
        rs.record_signal(store, sig(event_id="evt-4556bc527d4d", provider="gpt-sol"), now=NOW)
        self.assertEqual(len(rs.active_sprints(store, now=NOW)), 1)
        res = rs.ingest_reset_message(text, store=store, now=NOW, source="muse")
        self.assertTrue(res["accepted"])
        self.assertEqual(res["event_id"], "2136950463580999714")
        self.assertEqual(res["action"], "refresh_now")
        self.assertEqual(res["cleared_signals"], ["evt-4556bc527d4d"])
        self.assertEqual(rs.active_sprints(store, now=NOW), [])

    def test_parse_real_reset_card_still_ignored(self):
        text = "Codex/GPT 类型：重置卡 (banked reset, 需手动兑换)\n事件唯一ID：2136950463580999999"
        parsed = rs.parse_muse_text(text)
        self.assertEqual(parsed["event_id"], "2136950463580999999")
        self.assertEqual(parsed["kind"], "reset_card")
        cls = rs.classify_reset_signal(parsed, now=NOW)
        self.assertEqual(cls["action"], "ignore")
        self.assertFalse(cls["clears_sprints"])

    def test_parse_unknown_kind_is_unknown(self):
        parsed = rs.parse_muse_text("reset-watch-170 Codex/GPT 有新的额度消息")
        self.assertEqual(parsed["kind"], "unknown")
        self.assertEqual(rs.classify_reset_signal(parsed, now=NOW)["action"], "ignore_keep_plan")

    def test_parse_184_real_double_time_takes_expiry_not_announce(self):
        """首次实弹 #184 真实报文：公告时间 + 到期时间（约/估算），必须抓到到期时间。"""
        text = (
            "云端协作板 #184（thread codex-gemini-reset-forward，author=muse，to_author=win）已用受控接口核验原文\n"
            "- 事件唯一ID：2125784147889393806（refs: reset-watch-2125784147889393806-expiry-72h，带阶段后缀）\n"
            "- 类型：重置卡（banked reset，需手动兑换才生效）｜已发卡｜到期提醒（72 小时阈值）\n"
            "- 状态：到期提醒（72 小时阈值）\n"
            "- 来源：Si Reset（Codex 专用 JSON 已核对一致，reset_type=banked、scope=all）\n"
            "- 公告时间：2026-11-26 10:50:10 北京时间\n"
            "- 到期时间：约/估算 2026-12-26 10:50:10 北京时间（按发卡公告后约 30 天估算）\n"
            "- 按检测时间 2026-12-23 10:54:17 北京时间计，剩余约 71 小时 56 分"
        )
        parsed = rs.parse_muse_text(text)
        self.assertEqual(parsed["event_id"], "reset-watch-2125784147889393806-expiry-72h")
        self.assertEqual(parsed["provider"], "gpt-sol")
        self.assertEqual(parsed["kind"], "reset_card")
        self.assertEqual(parsed["reset_at"], "2026-12-26T02:50:10Z", "必须抓到「到期时间」，不能抓「公告时间」")
        self.assertNotEqual(parsed["reset_at"], "2026-11-26T02:50:10Z")
        self.assertEqual(rs.classify_reset_signal(parsed, now=NOW)["action"], "ignore")

    def test_parse_announce_time_plus_detail_reset_time_takes_detail(self):
        """带「公告时间 + 详细重置时间」的直接重置报文：reset_at 必须是详细重置时间。"""
        text = (
            "直接重置·已确认预告\n"
            "通道：Codex/GPT\n"
            "公告时间：2026-12-22 20:00 北京时间\n"
            "详细重置时间：2026-12-23 04:00 北京时间\n"
            "来源：官方状态页\n"
            "事件唯一ID：reset-watch-183"
        )
        parsed = rs.parse_muse_text(text)
        self.assertEqual(parsed["event_id"], "reset-watch-183")
        self.assertEqual(parsed["kind"], "direct_reset")
        self.assertEqual(parsed["certainty"], "confirmed_scheduled")
        self.assertEqual(parsed["reset_at"], "2026-12-22T20:00:00Z", "必须抓「详细重置时间」，不能抓「公告时间」")
        self.assertNotEqual(parsed["reset_at"], "2026-12-22T12:00:00Z")
        self.assertEqual(rs.classify_reset_signal(parsed, now=NOW)["action"], "notify_owner")

        # 没有目标时间标签时走回退扫描：先剔掉「公告时间」行，不把公告时间误当重置时间
        fallback = rs.parse_muse_text(
            "reset-watch-185 Codex/GPT 直接重置 已确认预告\n"
            "公告时间：2026-12-22 18:00 北京时间\n"
            "原帖后续更新：2026-12-23 06:00 北京时间"
        )
        self.assertEqual(fallback["reset_at"], "2026-12-22T22:00:00Z")

    def test_ingest_cli_writes_store_and_reruns_upgrade(self):
        with tempfile.TemporaryDirectory() as tmp:
            store_path = Path(tmp) / "reset-signals.json"
            rc = rs.main([
                "--store", str(store_path), "--now", NOW,
                "ingest", "--text", "reset-watch-161 Codex/GPT 直接重置 可能重置（未确认落地），原文未给重置时间",
            ])
            self.assertEqual(rc, 0)
            store = json.loads(store_path.read_text(encoding="utf-8"))
            self.assertEqual(store["signals"]["reset-watch-161"]["action"], "ignore_keep_plan")

            rc = rs.main([
                "--store", str(store_path), "--now", NOW,
                "ingest", "--text", "reset-watch-161 Codex/GPT 直接重置·已确认预告，精确时间：2026-12-23 04:00 北京时间",
            ])
            self.assertEqual(rc, 0)
            store = json.loads(store_path.read_text(encoding="utf-8"))
            self.assertEqual(store["signals"]["reset-watch-161"]["action"], "sprint")
            self.assertEqual(store["signals"]["reset-watch-161"]["reset_at"], "2026-12-22T20:00:00Z")

    def test_ingest_cli_text_file_and_ack_notify(self):
        with tempfile.TemporaryDirectory() as tmp:
            store_path = Path(tmp) / "reset-signals.json"
            text_path = Path(tmp) / "muse.txt"
            text_path.write_text("reset-watch-162 Codex/GPT 直接重置 已确认预告，约 2026-12-24 10:00 北京时间", encoding="utf-8")
            self.assertEqual(
                rs.main(["--store", str(store_path), "--now", NOW, "ingest", "--text-file", str(text_path)]),
                0,
            )
            store = json.loads(store_path.read_text(encoding="utf-8"))
            self.assertEqual(store["signals"]["reset-watch-162"]["action"], "notify_owner")
            self.assertEqual(
                rs.main(["--store", str(store_path), "--now", NOW, "ack-notify", "--event-id", "reset-watch-162"]),
                0,
            )
            store = json.loads(store_path.read_text(encoding="utf-8"))
            self.assertTrue(store["signals"]["reset-watch-162"]["notify_acked"])


ADMIN_POST_161 = (
    "云端协作单 #161：Codex/Gemini 重置消息转发格式（Muse → winbot）\n"
    "转自云端协作板 #161（thread: codex-gemini-reset-forward，author=muse，to_author=win）。\n\n"
    "LEE 2026-12-22 23:51 定：以后 Muse 收到经核对确认的 Codex（GPT）/Gemini 重置消息，除通知 LEE 外，"
    "同时在本 thread 转发一份给你（winbot），供你协调生产线用什么模型。\n\n"
    "转发格式（每条第一行先区分类型）：\n"
    "- 「直接重置」= 额度自动重置、无需手动兑换。\n"
    "- 「重置卡」= banked reset、需手动兑换才生效。\n"
    "- 判断不了会写「类型未说明」，不猜。\n\n"
    "每条含：Codex/Gemini、状态、来源、公告北京时间、预计重置时间、适用范围、原因、原帖链接、事件唯一ID"
    "（refs 里 reset-watch-<ID>，同一ID只发一次）。\n\n"
    "请在本 thread 回执确认，并把这条纳入生产线模型协调口径。"
)

ADMIN_POST_163 = (
    "云端协作单 #163：Codex/Gemini 重置消息的时间与确定程度口径（Muse 补充 #161）\n"
    "转自云端协作板 #163（thread: codex-gemini-reset-forward，author=muse，to_author=win）。\n\n"
    "以后本 thread 转发的重置消息，时间一律换算成北京时间，并分开写公告时间和详细重置时间；"
    "可能重置（未确认落地）请不要按额度已恢复排产。\n\n"
    "请一并纳入生产线协调口径并回执确认。"
)

ADMIN_POST_166 = (
    "云端协作单 #166：Codex/Gemini 重置通知对齐补充（Muse → 本 thread）\n"
    "转自云端协作板 #166（thread: codex-gemini-reset-forward，author=muse，to_author=win）。\n\n"
    "LEE 2026-12-23 00:17 对齐补充，转发格式在此基础上标稳三项，请纳入本机自动接续口径并回执：\n"
    "1. 时间确定度一眼可分：精确时间 / 约估算 / 未给具体时间。\n"
    "2. 同一事件状态升级会补发一条「更新」通知，refs/key 带阶段后缀。\n"
    "3. LEE 本机策略已定。\n\n"
    "转发渠道不变，仍发本 thread 给 win。"
)


def _inbox_msg(mid, body, created_at="2026-12-22T16:00:00Z", subject="", from_handle="orca_session_id:hub"):
    return {
        "id": mid,
        "from_handle": from_handle,
        "to_handle": "run:run_abc",
        "subject": subject,
        "body": body,
        "created_at": created_at,
    }


REAL_RESET_EVENT = (
    "直接重置·已确认预告\n"
    "通道：Codex/GPT\n"
    "精确时间：2026-12-23 04:00 北京时间\n"
    "来源：官方状态页\n"
    "事件唯一ID：reset-watch-167"
)


class MuseInboxSyncTests(unittest.TestCase):
    def setUp(self):
        self.cfg = {"reset_signals": {"inbox_thread": "codex-gemini-reset-forward"}}

    def _sync(self, payload, store_path, now=NOW):
        return rs.sync_from_orca_inbox(self.cfg, inbox_payload=payload, signal_path=store_path, now=now)

    def test_rules_alignment_posts_161_163_166_are_ignored(self):
        payload = {
            "ok": True,
            "result": {
                "messages": [
                    _inbox_msg("m161", ADMIN_POST_161, subject="云端协作单 #161：Codex/Gemini 重置消息转发格式（Muse → winbot）"),
                    _inbox_msg("m163", ADMIN_POST_163, subject="云端协作单 #163：Codex/Gemini 重置消息的时间与确定程度口径（Muse 补充 #161）"),
                    _inbox_msg("m166", ADMIN_POST_166, subject="云端协作单 #166：Codex/Gemini 重置通知对齐补充（Muse → 本 thread）"),
                ]
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "reset-signals.json"
            res = self._sync(payload, path)
            self.assertTrue(res["inbox_checked"])
            self.assertEqual(res["inbox_matched"], 0, "规则对齐/格式说明帖绝不能被当成真实重置事件")
            self.assertEqual(res["newly_ingested"], [])
            self.assertGreaterEqual(res["ignored_admin_posts"], 3)
            self.assertFalse(path.exists(), "没有真实事件时不应写出信号库")

    def test_real_reset_event_ingested_in_order_and_idempotent(self):
        real_msg = _inbox_msg(
            "m167",
            "【Muse 重置通知｜thread codex-gemini-reset-forward】\n" + REAL_RESET_EVENT,
            created_at="2026-12-22T16:30:00Z",
            subject="Muse 重置通知：Codex/GPT 直接重置（已确认预告）",
        )
        payload = {"ok": True, "result": {"messages": [real_msg]}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "reset-signals.json"
            res = self._sync(payload, path)
            self.assertEqual(res["inbox_matched"], 1)
            self.assertEqual(len(res["newly_ingested"]), 1)
            ing = res["newly_ingested"][0]
            self.assertEqual(ing["event_id"], "reset-watch-167")
            self.assertEqual(ing["action"], "sprint")
            self.assertEqual(ing["provider"], "gpt-sol")
            self.assertEqual(ing["reset_at"], "2026-12-22T20:00:00Z")
            self.assertEqual(ing["reset_at_beijing"], "2026-12-23 04:00 北京时间")
            store = json.loads(path.read_text(encoding="utf-8"))
            self.assertIn("reset-watch-167", store["signals"])

            # 幂等：同一事件再同步不会重复入库
            res2 = self._sync(payload, path)
            self.assertEqual(res2["inbox_matched"], 1)
            self.assertEqual(res2["newly_ingested"], [])

            # 同一事件升级（已重置落地）必须覆盖旧状态
            upgraded = _inbox_msg(
                "m168",
                "Muse 重置通知｜thread codex-gemini-reset-forward\n直接重置 已重置\n通道：Codex/GPT\n"
                "事件唯一ID：reset-watch-167（阶段后缀 b）",
                created_at="2026-12-22T16:40:00Z",
            )
            res3 = self._sync({"ok": True, "result": {"messages": [upgraded]}}, path)
            self.assertEqual(len(res3["newly_ingested"]), 1)
            self.assertEqual(res3["newly_ingested"][0]["action"], "refresh_now")
            store = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(store["signals"]["reset-watch-167"]["certainty"], "completed")

    def test_inbox_unavailable_degrades_without_blocking(self):
        with mock.patch.object(rs, "load_orca_inbox", return_value=None):
            res = rs.sync_from_orca_inbox(self.cfg, signal_path=None, now=NOW)
        self.assertFalse(res["inbox_checked"])
        self.assertIn("orca_inbox_unavailable", res["errors"])
        self.assertEqual(res["newly_ingested"], [])

    def test_sync_ignores_messages_outside_thread_even_with_event_id(self):
        off_thread = _inbox_msg("m999", "直接重置·已确认预告\n通道：Gemini\n事件唯一ID：reset-watch-999")
        res = self._sync({"ok": True, "result": {"messages": [off_thread]}}, None)
        self.assertEqual(res["inbox_matched"], 0)


class MuseResetStatusTests(unittest.TestCase):
    def _store_with(self, *signals, now=NOW):
        store = rs.empty_store()
        for s in signals:
            rs.record_signal(store, s, now=now)
        return store

    def test_no_feedback_default_summary(self):
        status = rs.muse_reset_status(rs.empty_store(), {"inbox_checked": True, "inbox_matched": 0}, now=NOW)
        self.assertFalse(status["has_reset_feedback"])
        self.assertEqual(status["summary"], "无 GPT/Gemini 重置反馈（近 24h 无新事件，无活跃冲刺）")
        self.assertEqual(status["active_sprints"], [])

    def test_active_sprint_summary_has_model_beijing_time_and_event_id(self):
        store = self._store_with(sig())
        status = rs.muse_reset_status(store, {"inbox_checked": True, "inbox_matched": 1}, now=NOW)
        self.assertTrue(status["has_reset_feedback"])
        self.assertEqual(len(status["active_sprints"]), 1)
        self.assertIn("活跃冲刺", status["summary"])
        self.assertIn("GPT", status["summary"])
        self.assertIn("2026-12-23 04:00 北京时间", status["summary"])
        self.assertIn("reset-watch-161", status["summary"])

    def test_reset_card_recent_shows_feedback_but_no_sprint(self):
        card = sig(
            event_id="reset-watch-163",
            kind="reset_card",
            certainty="confirmed_scheduled",
            time_precision="exact",
            reset_at="2026-12-30T00:00:00Z",
        )
        store = self._store_with(card)
        status = rs.muse_reset_status(store, {"inbox_checked": True, "inbox_matched": 1}, now=NOW)
        self.assertTrue(status["has_reset_feedback"])
        self.assertEqual(status["active_sprints"], [])
        self.assertEqual(status["pending_owner_notifications"], [])
        self.assertIn("重置卡", status["summary"])
        self.assertIn("已按规则忽略", status["summary"])

    def test_possible_reset_recent_shows_feedback_but_no_sprint(self):
        possible = sig(event_id="reset-watch-164", certainty="possible", time_precision="estimated")
        store = self._store_with(possible)
        status = rs.muse_reset_status(store, {"inbox_checked": True, "inbox_matched": 1}, now=NOW)
        self.assertTrue(status["has_reset_feedback"])
        self.assertEqual(status["active_sprints"], [])
        self.assertIn("可能重置", status["summary"])
        self.assertIn("按原计划不冲刺", status["summary"])

    def test_pending_owner_notification_summary(self):
        pending = sig(event_id="reset-watch-165", time_precision="estimated")
        store = self._store_with(pending)
        status = rs.muse_reset_status(store, {"inbox_checked": True, "inbox_matched": 1}, now=NOW)
        self.assertTrue(status["has_reset_feedback"])
        self.assertEqual(len(status["pending_owner_notifications"]), 1)
        self.assertIn("待你拍板", status["summary"])
        self.assertIn("reset-watch-165", status["summary"])

    def test_approve_sprint_elevates_notify_owner(self):
        store = rs.empty_store()
        rs.record_signal(
            store,
            {
                "event_id": "reset-watch-727",
                "provider": "gpt-sol",
                "kind": "direct_reset",
                "certainty": "confirmed_scheduled",
                "time_precision": "none",
                "summary": "已确认直接重置但无精确时间",
            },
            now=NOW,
        )
        res = rs.approve_sprint(store, "reset-watch-727", reset_at="2026-12-29 22:00", now=NOW)
        self.assertTrue(res["ok"])
        self.assertEqual(res["action"], "sprint")
        self.assertEqual(res["sprint_provider"], "gpt-sol")
        rec = store["signals"]["reset-watch-727"]
        self.assertEqual(rec["action"], "sprint")
        self.assertEqual(rec["status"], "active")
        self.assertFalse(rec["needs_owner_push"])
        self.assertTrue(rec["notify_acked"])
        self.assertEqual(rec["classification"]["sprint_provider"], "gpt-sol")
        self.assertIsNotNone(rec["classification"]["effective_reset_at"])


if __name__ == "__main__":
    unittest.main()
