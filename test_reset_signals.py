#!/usr/bin/env python3
"""reset_signals 判定引擎单测：5 条规则 + 状态升级 + Muse 中文原文 ingest。"""

import json
import tempfile
import unittest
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

    def test_parse_unknown_kind_is_unknown(self):
        parsed = rs.parse_muse_text("reset-watch-170 Codex/GPT 有新的额度消息")
        self.assertEqual(parsed["kind"], "unknown")
        self.assertEqual(rs.classify_reset_signal(parsed, now=NOW)["action"], "ignore_keep_plan")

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


if __name__ == "__main__":
    unittest.main()
