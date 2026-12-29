#!/usr/bin/env python3
"""Unit tests for collect_quota.py sol.quota_source modes (orca native vs magpie)."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import collect_quota


class CollectQuotaSourceModeTests(unittest.TestCase):
    def _orca_payload(self, plan="plus", weekly_used=1, session_used=10):
        return {
            "ok": True,
            "result": {
                "accounts": [],
                "rateLimits": {
                    "codex": {
                        "provider": "codex",
                        "session": {"usedPercent": session_used, "windowMinutes": 300, "resetsAt": 1798264786000},
                        "weekly": {"usedPercent": weekly_used, "windowMinutes": 10080, "resetsAt": 1798851586000},
                        "planType": plan,
                        "status": "ok",
                    }
                },
            },
        }

    def test_orca_mode_skips_ssh_and_produces_codex_entries(self):
        cfg = {
            "threshold_percent": 10.0,
            "routing_policy": {
                "neon_main_weekly_min_remaining_percent": 10.0,
                "sol_weekly_min_remaining_percent": 10.0,
                "short_window_min_remaining_percent": 2.0,
                "sol_allowed_plans": ["pro", "plus"],
                "plus_disabled": False,
            },
            "neon": {"provider": "gemini-neon", "model": "Gemini Neon", "roles": {"main": {"account": "main", "account_id": "id-1", "tier": "20x"}}},
            "sol": {"provider": "gpt-sol", "model": "GPT/Codex Sol", "quota_source": "orca", "ssh_host": ""},
            "fallback": {"provider": "deepseek", "account": "fb", "model": "DeepSeek"},
        }
        with tempfile.TemporaryDirectory() as tmp:
            orca_file = Path(tmp) / "orca.json"
            agy_file = Path(tmp) / "agy.json"
            orca_file.write_text(json.dumps(self._orca_payload("plus", 1, 10)), encoding="utf-8")
            agy_file.write_text(json.dumps({"groups": []}), encoding="utf-8")
            with mock.patch.object(collect_quota, "_run_ssh_json") as m_ssh:
                out = collect_quota.collect(cfg, orca_json=str(orca_file), agy_json=str(agy_file))
                m_ssh.assert_not_called()
        sol_entries = [e for e in out["entries"] if e["provider"] == "gpt-sol"]
        self.assertEqual(len(sol_entries), 2)
        self.assertEqual(out["routing"]["decision"]["status"], "ok")
        self.assertEqual(out["routing"]["decision"]["provider"], "gpt-sol")
        self.assertEqual(out["routing"]["decision"]["account"], "orca-codex")
        src_names = [s["name"] for s in out["sources"]]
        self.assertIn("orca.codex.quota", src_names)
        self.assertNotIn("magpie.quota", src_names)

    def test_magpie_mode_does_not_mix_orca_plus_account(self):
        cfg = {
            "threshold_percent": 10.0,
            "routing_policy": {
                "neon_main_weekly_min_remaining_percent": 10.0,
                "sol_weekly_min_remaining_percent": 10.0,
                "short_window_min_remaining_percent": 2.0,
                "sol_allowed_plans": ["pro"],
                "plus_disabled": True,
            },
            "neon": {"provider": "gemini-neon", "model": "Gemini Neon", "roles": {"main": {"account": "main", "account_id": "id-1", "tier": "20x"}}},
            "sol": {
                "provider": "gpt-sol",
                "model": "GPT/Codex Sol",
                "quota_source": "magpie",
                "ssh_host": "gateway",
                "quota_command": "magpie quota --json",
                "enabled_plans": ["pro"],
                "window_aliases": {"7 days": "weekly", "5 hours": "5h"},
            },
            "fallback": {"provider": "deepseek", "account": "fb", "model": "DeepSeek"},
        }
        with tempfile.TemporaryDirectory() as tmp:
            orca_file = Path(tmp) / "orca.json"
            agy_file = Path(tmp) / "agy.json"
            magpie_file = Path(tmp) / "magpie.json"
            orca_file.write_text(json.dumps(self._orca_payload("plus", 1, 10)), encoding="utf-8")
            agy_file.write_text(json.dumps({"groups": []}), encoding="utf-8")
            magpie_file.write_text(json.dumps([]), encoding="utf-8")
            out = collect_quota.collect(
                cfg,
                orca_json=str(orca_file),
                agy_json=str(agy_file),
                magpie_json=str(magpie_file),
            )
        sol_entries = [e for e in out["entries"] if e["provider"] == "gpt-sol"]
        self.assertEqual(sol_entries, [], "magpie 模式下绝不混入 Orca 原生 Plus 小号")
        src_names = [s["name"] for s in out["sources"]]
        self.assertIn("magpie.quota", src_names)
        self.assertNotIn("orca.codex.quota", src_names)

    def test_read_only_collect_uses_reset_signals_without_writing_runtime_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            reset = state_dir / "reset-signals.json"
            previous = state_dir / "last-quota-snapshot.json"
            reset.write_text('{"events": []}', encoding="utf-8")
            previous.write_text('{"providers": {}}', encoding="utf-8")
            with (
                mock.patch.object(collect_quota, "_run_json", return_value=({}, {"ok": True})),
                mock.patch.object(collect_quota, "decide_route", wraps=collect_quota.decide_route) as decide,
            ):
                collect_quota.collect({}, read_only=True, state_dir=tmp)
            self.assertEqual(decide.call_args.kwargs["reset_signals"], {"events": []})
            self.assertEqual(reset.read_text(encoding="utf-8"), '{"events": []}')
            self.assertEqual(previous.read_text(encoding="utf-8"), '{"providers": {}}')


if __name__ == "__main__":
    unittest.main()
