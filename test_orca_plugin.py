#!/usr/bin/env python3
"""Contract & helper unit tests for orca-plugin (dual-page Tabs, resetHistory truncation, status bar)."""

import json
import subprocess
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
PLUGIN_DIR = HERE / "orca-plugin"
WORKER_MJS = PLUGIN_DIR / "worker.mjs"
PANEL_HTML = PLUGIN_DIR / "panel" / "index.html"


class OrcaPluginTests(unittest.TestCase):
    def test_panel_has_dual_tabs_reset_cards_and_local_countdown_timer(self):
        html = PANEL_HTML.read_text(encoding="utf-8")
        for token in (
            'id="pageTabLive"',
            'id="pageTabResets"',
            'id="paneLive"',
            'id="paneResets"',
            "⚡ 实时额度",
            "🔄 重置说明",
            'id="gptWeeklyCountdown"',
            'id="gptResetList"',
            'id="geminiWeeklyCountdown"',
            'id="geminiResetList"',
            "updateResetCountdownsOnly",
            "30000",
        ):
            self.assertIn(token, html, f"missing panel token: {token}")

    def test_panel_and_worker_wire_manual_claude_controls(self):
        html = PANEL_HTML.read_text(encoding="utf-8")
        for token in (
            'id="claudeAgent"',
            'id="claudeModel"',
            'id="claudeEffort"',
            'id="claudeEnabled"',
            'id="btnSwitchSelClaude"',
            "L2 手动专属（不自动兜底）",
            "切Claude",
            "ownerApproved: true",
        ):
            self.assertIn(token, html, f"missing claude panel token: {token}")

        worker_js = WORKER_MJS.read_text(encoding="utf-8")
        for token in (
            "'claude'",
            "ownerApproved",
            "'--owner-approved'",
            "'--enabled'",
        ):
            self.assertIn(token, worker_js, f"missing claude worker token: {token}")

    def test_worker_summarize_reset_history_truncates_per_provider(self):
        worker_url = WORKER_MJS.resolve().as_uri()
        script = f"""
import({json.dumps(worker_url)}).then((m) => {{
  const signals = {{}};
  for (let i = 1; i <= 7; i++) {{
    signals['g' + i] = {{
      event_id: 'g' + i, provider: 'gpt-sol', kind: 'direct_reset',
      certainty: 'completed', action: 'refresh_now', status: 'closed',
      reset_at: '2026-12-0' + i + 'T00:00:00Z', updated_at: '2026-12-0' + i + 'T01:00:00Z',
      summary: 'GPT ' + i, source: 'muse'
    }};
    signals['n' + i] = {{
      event_id: 'n' + i, provider: 'gemini-neon', kind: 'reset_card',
      certainty: 'possible', action: 'ignore', status: 'closed',
      reset_at: null, updated_at: '2026-12-0' + i + 'T02:00:00Z',
      summary: 'GEM ' + i, source: 'muse'
    }};
  }}
  const res = m.summarizeResetHistory({{ signals }}, 5);
  const empty = m.summarizeResetHistory(null, 5);
  const bar = m.summarizeStatusBar({{
    config: {{ diy: {{ quota_fields: {{ gpt_pro_weekly_min_remaining_percent: 10 }} }} }},
    dynamicBudget: {{ sprint_active: true, sprint_provider: 'gpt-sol' }},
    quota: {{
      generated_at: '2026-12-26T05:00:00Z',
      entries: [{{ provider: 'gpt-sol', plan: 'pro', window: 'weekly', status: 'ok', remaining_percent: 65, active: true }}]
    }}
  }});
  console.log(JSON.stringify({{ res, empty, bar }}));
}});
"""
        proc = subprocess.run(
            ["node", "-e", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
            check=True,
        )
        data = json.loads(proc.stdout)
        res = data["res"]
        self.assertEqual(len(res["gpt"]), 5)
        self.assertEqual([r["event_id"] for r in res["gpt"]], ["g7", "g6", "g5", "g4", "g3"])
        self.assertEqual(len(res["gemini"]), 5)
        self.assertEqual([r["event_id"] for r in res["gemini"]], ["n7", "n6", "n5", "n4", "n3"])
        self.assertEqual(len(res["all"]), 10)
        self.assertEqual(data["empty"], {"gpt": [], "gemini": [], "all": []})
        self.assertNotIn("⚡", data["bar"]["text"])

    def test_panel_quota_cards_use_dynamic_floor_not_static_threshold(self):
        html = PANEL_HTML.read_text(encoding="utf-8")
        for token in (
            "const db = quota?.routing?.dynamic_budget || {}",
            "db['gemini-neon']?.dynamic_floor",
            "db['gpt-sol']?.dynamic_floor",
            "? rem <= geminiFloor",
            "? rem < gptFloor",
            "冲刺底线 ${activeFloor.toFixed(1)}%",
        ):
            self.assertIn(token, html, f"missing dynamic floor token: {token}")
        self.assertNotIn("? rem <= geminiThreshold", html)
        self.assertNotIn("? rem < gptThreshold", html)


if __name__ == "__main__":
    unittest.main()
