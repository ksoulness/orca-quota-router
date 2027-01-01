#!/usr/bin/env python3
"""Contract & behaviour tests for orca-plugin (read-only glance panel, v4 architecture map, worker helpers)."""

import json
import re
import subprocess
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
PLUGIN_DIR = HERE / "orca-plugin"
WORKER_MJS = PLUGIN_DIR / "worker.mjs"
PANEL_HTML = PLUGIN_DIR / "panel" / "index.html"


def _panel_pure_source() -> str:
    html = PANEL_HTML.read_text(encoding="utf-8")
    start = html.index("// <qr-pure>")
    end = html.index("// </qr-pure>")
    return html[start:end]


def _run_panel_logic(body: str) -> dict:
    """Execute the panel's pure-function block in node and return the JSON printed by ``body``."""
    script = (
        "const vm = require('vm');\n"
        f"const src = {json.dumps(_panel_pure_source())};\n"
        "const ctx = {};\n"
        "vm.createContext(ctx);\n"
        "vm.runInContext(src + '\\n;globalThis.__qr = { planQuotaCards, buildArchitecture, buildHealth, buildHeadline, buildAlerts, buildBoostBadge, buildOrdersSummary, isTwentyXTier, resolveGptSource };', ctx);\n"
        "const qr = ctx.__qr;\n"
        f"{body}\n"
    )
    proc = subprocess.run(
        ["node", "-"],
        input=script,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
        check=True,
    )
    return json.loads(proc.stdout)


def _entry(provider, window, rem, **extra):
    e = {
        "provider": provider,
        "account": extra.pop("account", f"{provider}-main"),
        "model": provider,
        "window": window,
        "remaining_percent": rem,
        "reset_at": "2027-01-05T00:57:34Z",
        "status": "ok",
    }
    e.update(extra)
    return e


BASE_CONFIG = {
    "routing_policy": {"short_window_min_remaining_percent": 2.0, "sol_allowed_plans": ["pro"], "plus_disabled": True},
    "diy": {
        "quota_fields": {"neon_20x_weekly_min_remaining_percent": 10, "gpt_pro_weekly_min_remaining_percent": 10},
        "layers": {
            "router": {"default_choice": "dsh", "agent": "antigravity", "model": "gemini-helium", "effort": "medium",
                       "choices": {"dsh": {"agent": "antigravity", "model": "gemini-helium"}}},
            "analysis": {"choices": {
                "neon": {"agent": "antigravity", "model": "gemini-4-neon", "effort": "high"},
                "sol": {"agent": "codex", "model": "nas/group/gpt-6-2-sol", "effort": "medium"},
            }},
            "execution": {"default_choice": "auto", "choices": {
                "helium": {"agent": "antigravity", "model": "gemini-helium"},
                "terra": {"agent": "codex", "model": "nas/group/gpt-6-1-terra"},
                "dsh": {"agent": "dsh", "model": "nas/group/deepseek-v4-1-flash"},
                "free": {"agent": "dsh", "model": "nas/group/free"},
            }},
        },
    },
    "sol": {"quota_source": "magpie"},
    "freecode": {"enabled": False},
    "wb2api": {"enabled": True},
    "execution_routing": {"wb2api_min_remaining_percent": 10.0},
    "analysis_chats_by_vendor": {"A": {"agy": {}, "codex": {}}, "B": {"agy": {}, "codex": {}}, "C": {"agy": {}}},
    "three_layer_exempt_bots": ["Router", "Hub"],
}


def _state(entries, config=None, **quota_extra):
    quota = {
        "generated_at": "2026-12-29T03:12:30Z",
        "entries": entries,
        "routing": {
            "decision": {"status": "ok", "provider": "gpt-sol", "remaining_percent": 98},
            "dynamic_budget": {
                "gemini-neon": {"dynamic_floor": 10.0, "budget_tier": "abundant", "hours_to_reset": 160},
                "gpt-sol": {"dynamic_floor": 1.0, "budget_tier": "sprint", "hours_to_reset": 20},
                "sprint_active": True,
                "sprint_provider": "gpt-sol",
                "sprint_reset_at": "2026-12-30T00:00:00Z",
            },
        },
        "wb2api": {"enabled": True, "status": "ok", "remaining_percent": 14.2, "credits_remaining": 19811,
                   "credits_total": 139088, "healthy_accounts": 45, "total_accounts": 47},
        "freecode": {"enabled": False, "status": "disabled", "reason": "freecode_disabled"},
    }
    quota.update(quota_extra)
    return {"config": config or BASE_CONFIG, "quota": quota}


class OrcaPluginTests(unittest.TestCase):
    def test_panel_is_pure_read_only_glance_dashboard(self):
        html = PANEL_HTML.read_text(encoding="utf-8")
        markup = html.split("<script>")[0]
        self.assertEqual(markup.count("<button"), 1, "only the single refresh button may remain")
        self.assertIn('id="btnRefresh"', markup)
        for forbidden in ("<input", "<select", "<details", "<textarea", "<form"):
            self.assertNotIn(forbidden, html, f"interactive control must be removed: {forbidden}")
        for removed in (
            "btnScanModels", "btnScanQueues", "btnLevels", "btnScan\"", "btnSwitchSel", "btnAllGptToGemini",
            "btnClearAllQueues", "btnSaveQuota", "btnSaveLayers", "btnSavePremium", "execChoice", "claudeEnabled",
            "pageTabLive", "pageTabResets",
            "qr.batchSwitchChats", "qr.clearFailedQueues", "qr.saveLayers", "qr.saveQuota", "qr.savePremiumPolicy",
        ):
            self.assertNotIn(removed, html, f"interactive leftover: {removed}")
        createdButtons = re.findall(r"createElement\(['\"](button|input|select)['\"]\)", html)
        self.assertEqual(createdButtons, [], "panel must not create interactive DOM controls at runtime")
        for token in (
            'id="decisionTitle"',
            'id="quotaTime"',
            'id="alertStrips"',
            'id="quotaList"',
            'id="archMap"',
            'id="patrolHeartbeat"',
            'id="modelCounts"',
            "qr.refreshQuota",
            "qr.updated",
            "15m 巡查",
        ):
            self.assertIn(token, html, f"missing glance token: {token}")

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

        state = _state([_entry("gpt-sol", "weekly", 5, plan="pro", source="magpie quota --json")])
        data = _run_panel_logic(
            f"const p = qr.planQuotaCards({json.dumps(state)});\n"
            "const c = p.cards.find((x) => x.title === 'GPT · 周');\n"
            "console.log(JSON.stringify({ breached: c.breached, floor: c.floor, meta: c.meta.map((m) => m.text) }));"
        )
        self.assertFalse(data["breached"], "5% must stay usable above the 1% sprint dynamic floor")
        self.assertEqual(data["floor"], 1.0)
        self.assertIn("冲刺底线 1.0%", data["meta"])

    def test_twenty_x_hides_five_hour_card_unless_tight(self):
        gem_week = _entry("gemini-neon", "weekly", 92, tier="20x", source="agy usage --json")
        cases = {
            "relaxed": [gem_week, _entry("gemini-neon", "5h", 85, tier="20x", source="agy usage --json")],
            "tight": [gem_week, _entry("gemini-neon", "5h", 15, tier="20x", source="agy usage --json")],
        }
        std_cfg = json.loads(json.dumps(BASE_CONFIG))
        std_cfg["premium_upgrade_policy"] = {"account_tier_overrides": {"gemini-neon": "standard"}}
        plus_cfg = json.loads(json.dumps(BASE_CONFIG))
        plus_cfg["routing_policy"]["sol_allowed_plans"] = ["plus"]
        plus_cfg["routing_policy"]["plus_disabled"] = False
        plus_entries = [
            _entry("gpt-sol", "weekly", 70, plan="plus", source="magpie quota --json"),
            _entry("gpt-sol", "5h", 85, plan="plus", source="magpie quota --json"),
        ]
        body = (
            "const titles = (s) => qr.planQuotaCards(s).cards.map((c) => c.title);\n"
            f"const relaxed = qr.planQuotaCards({json.dumps(_state(cases['relaxed']))});\n"
            "console.log(JSON.stringify({\n"
            "  relaxed: relaxed.cards.map((c) => c.title),\n"
            "  relaxedWeeklyTags: relaxed.cards.find((c) => c.title === 'Gemini · 周').tags.map((t) => t.text),\n"
            f"  tight: titles({json.dumps(_state(cases['tight']))}),\n"
            f"  standard: titles({json.dumps(_state(cases['relaxed'], std_cfg))}),\n"
            f"  plus: titles({json.dumps(_state(plus_entries, plus_cfg))}),\n"
            "}));"
        )
        data = _run_panel_logic(body)
        self.assertNotIn("Gemini · 5h", data["relaxed"], "20x relaxed 5h must not take first-screen space")
        self.assertIn("5h 85%", data["relaxedWeeklyTags"], "hidden 20x 5h folds into the weekly card chip")
        self.assertIn("Gemini · 5h", data["tight"], "20x 5h <= 20% must surface as a warning card")
        self.assertIn("Gemini · 5h", data["standard"], "standard tier always shows its 5h card")
        self.assertIn("GPT · 5h", data["plus"], "GPT Plus (standard) always shows its 5h card")

    def test_quota_source_badges_magpie_vs_orca_bound_account(self):
        entries = [
            _entry("gemini-neon", "weekly", 92, tier="20x", source="agy usage --json"),
            _entry("gpt-sol", "weekly", 98, plan="pro", account="codex/a", source="magpie quota --json"),
            _entry("gpt-sol", "weekly", 60, plan="pro", account="orca-codex", source="orca account list --json"),
        ]
        orca_cfg = json.loads(json.dumps(BASE_CONFIG))
        orca_cfg["sol"] = {"quota_source": "orca"}
        body = (
            "const pick = (s) => qr.planQuotaCards(s).cards.filter((c) => c.provider === 'gpt-sol' || c.provider === 'gemini-neon')"
            ".map((c) => ({ title: c.title, source: c.source, pct: c.pct }));\n"
            f"const arch = qr.buildArchitecture({json.dumps(_state(entries, orca_cfg))});\n"
            "console.log(JSON.stringify({\n"
            f"  magpie: pick({json.dumps(_state(entries))}),\n"
            f"  orca: pick({json.dumps(_state(entries, orca_cfg))}),\n"
            "  orcaArchBase: arch.l2.find((n) => n.key === 'codex').base,\n"
            "}));"
        )
        data = _run_panel_logic(body)
        magpie_gpt = [c for c in data["magpie"] if c["title"].startswith("GPT")]
        orca_gpt = [c for c in data["orca"] if c["title"].startswith("GPT")]
        self.assertEqual([(c["source"], c["pct"]) for c in magpie_gpt], [("Magpie", 98)])
        self.assertEqual([(c["source"], c["pct"]) for c in orca_gpt], [("Orca 绑定账号", 60)])
        self.assertEqual([c["source"] for c in data["magpie"] if c["title"].startswith("Gemini")], ["AGY"])
        self.assertEqual(data["orcaArchBase"], "Codex · Orca 绑定账号")

    def test_freecode_hidden_when_disabled_and_wb2api_shown(self):
        enabled_cfg = json.loads(json.dumps(BASE_CONFIG))
        enabled_cfg["freecode"] = {"enabled": True}
        fc_on = {"enabled": True, "status": "ok", "eligible": True, "shared_daily": {"remaining_percent": 55}}
        body = (
            "const keys = (s) => qr.planQuotaCards(s).cards.map((c) => c.key);\n"
            "console.log(JSON.stringify({\n"
            f"  off: keys({json.dumps(_state([]))}),\n"
            f"  on: keys({json.dumps(_state([], enabled_cfg, freecode=fc_on))}),\n"
            "}));"
        )
        data = _run_panel_logic(body)
        self.assertNotIn("freecode", data["off"])
        self.assertIn("wb2api", data["off"])
        self.assertIn("gpt-sol:fallback", data["off"], "GPT weekly card must never disappear")
        self.assertIn("freecode", data["on"])

    def test_v4_architecture_map_and_health_rows(self):
        html = PANEL_HTML.read_text(encoding="utf-8")
        for token in ("L1 Leader", "L2 Analyze", "L3 Worker", "💎agy主控", "🧭gpt主控", "三主力 + Free 简单任务",
                      'id="archExempt"', "三层豁免 Bot", "a.exempt.map("):
            self.assertIn(token, html, f"missing architecture token: {token}")
        entries = [
            _entry("gemini-neon", "weekly", 92, tier="20x", source="agy usage --json"),
            _entry("gemini-neon", "5h", 85, tier="20x", source="agy usage --json"),
            _entry("gpt-sol", "weekly", 98, plan="pro", source="magpie quota --json"),
        ]
        state = _state(entries)
        state["patrol"] = {
            "checked_at": "2026-12-29T03:03:53Z",
            "summary": {"auto_switchable": 0, "needs_owner_items": 0},
            "rollover_health": {"stalled": False, "last_run_at": "2026-12-29T03:00:26Z"},
        }
        state["autoRollover"] = {"last_run_at": "2026-12-29T03:00:26Z"}
        state["modelChats"] = {"scanned_at": "2026-12-29T03:00:00Z",
                               "counts": {"total_bots": 13, "gpt": 11, "gemini": 24, "dsh": 2, "free": 2}}
        body = (
            f"const s = {json.dumps(state)};\n"
            "const a = qr.buildArchitecture(s);\n"
            "const h = qr.buildHealth(s, Date.parse('2026-12-29T03:10:00Z'));\n"
            "console.log(JSON.stringify({ a, h, head: qr.buildHeadline(s), alerts: qr.buildAlerts(s) }));"
        )
        data = _run_panel_logic(body)
        a = data["a"]
        self.assertEqual(a["l1"]["label"], "AGY · Gemini Helium")
        agy = next(n for n in a["l2"] if n["key"] == "agy")
        codex = next(n for n in a["l2"] if n["key"] == "codex")
        self.assertEqual((agy["bots"], codex["bots"]), (3, 2))
        self.assertTrue(codex["primary"] and codex["sprint"], "GPT base must be highlighted as main route + sprint")
        self.assertFalse(agy["primary"])
        self.assertEqual(agy["models"], "Neon / Carbon")
        self.assertEqual(codex["models"], "Sol 6.2 / Astra")
        self.assertEqual([p["name"] for p in a["l3"]["pools"]], ["Helium", "Terra", "DeepSeek"])
        free = a["l3"]["free"]
        self.assertEqual((free["name"], free["sub"], free["state"], free["effort"]), ("Free", "简单任务 / 兜底", "ok", "low"))
        self.assertNotIn("node ghost", html, "Free must render as a visible active L3 card, not a dim ghost row")
        self.assertIn("extraCls: 'free'", html)
        self.assertIn("auto · 智能分流", a["l3"]["note"])
        self.assertEqual(a["exempt"], ["Router", "Hub"])
        row1 = [c["text"] for c in data["h"]["row1"]]
        row2 = [c["text"] for c in data["h"]["row2"]]
        self.assertTrue(row1[0].startswith("15m 巡查") and row1[0].endswith("全绿"), row1)
        self.assertTrue(row1[1].startswith("换卷") and row1[1].endswith("正常"), row1)
        self.assertEqual(row2, ["13 Bot", "GPT 11", "Gemini 24", "Flash 2", "Free 2"])
        self.assertEqual(data["head"]["title"], "当前在用: GPT (周 98%)")
        self.assertTrue(any(x["cls"] == "sprint" for x in data["alerts"]), "active sprint shows the amber strip")

    def test_l2_manual_bases_and_adaptive_partial_install(self):
        html = PANEL_HTML.read_text(encoding="utf-8")
        self.assertIn("新增/调整底座与模型：直接告诉 Router", html)
        self.assertIn("configure_router.py onboarding-plan", html)
        self.assertNotIn("Opus 5.5'", html, "AGY Opus must come from config, never hardcoded")
        self.assertNotIn("'Fable'", html, "Claude Code models must come from config, never hardcoded")

        full = json.loads(json.dumps(BASE_CONFIG))
        full["diy"]["layers"]["analysis"]["choices"]["claude"] = {
            "agent": "claude", "model": "claude-opus-5-6", "enabled": True, "display_models": ["Opus 5.6", "Fable"],
        }
        full["diy"]["layers"]["reviews"] = {"trilateral": {"reviewers": [
            {"name": "Opus", "agent": "antigravity", "model": "claude-opus-5-5"},
            {"name": "Astra", "agent": "codex", "model": "nas/group/gpt-6-3-astra"},
        ]}}
        no_claude = json.loads(json.dumps(full))
        no_claude["diy"]["layers"]["analysis"]["choices"]["claude"]["enabled"] = False
        plain_claude = json.loads(json.dumps(full))
        del plain_claude["diy"]["layers"]["analysis"]["choices"]["claude"]["display_models"]

        codex_only = json.loads(json.dumps(full))
        layers = codex_only["diy"]["layers"]
        layers["router"] = {"default_choice": "sol", "agent": "codex", "model": "nas/group/gpt-6-2-sol", "choices": {}}
        layers["analysis"]["choices"] = {"sol": {"agent": "codex", "model": "nas/group/gpt-6-2-sol"}}
        layers["execution"]["choices"] = {
            "terra": {"agent": "codex", "model": "nas/group/gpt-6-1-terra"},
            "free": {"agent": "dsh", "model": "nas/group/free", "effort": "low"},
        }

        gemini_only = json.loads(json.dumps(BASE_CONFIG))
        del gemini_only["sol"]
        del gemini_only["diy"]["layers"]["analysis"]["choices"]["sol"]
        del gemini_only["diy"]["layers"]["execution"]["choices"]["terra"]

        entries = [_entry("gemini-neon", "weekly", 92, tier="20x", source="agy usage --json")]
        body = (
            "const arch = (c) => qr.buildArchitecture({ config: c, quota: null });\n"
            "console.log(JSON.stringify({\n"
            f"  full: arch({json.dumps(full)}).manualLine,\n"
            f"  noClaude: arch({json.dumps(no_claude)}).manualLine,\n"
            f"  plainClaude: arch({json.dumps(plain_claude)}).manualLine,\n"
            f"  codexOnly: arch({json.dumps(codex_only)}),\n"
            f"  geminiOnly: arch({json.dumps(gemini_only)}),\n"
            f"  geminiOnlyCards: qr.planQuotaCards({json.dumps(_state(entries, gemini_only))}).cards.map((c) => c.key),\n"
            "}));"
        )
        data = _run_panel_logic(body)
        self.assertEqual(data["full"], "+ 手动专属：Claude Code 底座 (Opus 5.6 / Fable) · AGY 底座 (Opus 5.5)")
        self.assertEqual(data["noClaude"], "+ 手动专属：AGY 底座 (Opus 5.5)")
        self.assertEqual(data["plainClaude"], "+ 手动专属：Claude Code 底座 (Opus 5.6) · AGY 底座 (Opus 5.5)")

        codex = data["codexOnly"]
        self.assertEqual(codex["manualLine"], "", "no AGY / Claude Code base installed -> no manual line")
        self.assertEqual([n["key"] for n in codex["l2"]], ["codex"])
        self.assertEqual(codex["l1"]["label"], "Codex · Sol 6.2")
        self.assertEqual([p["name"] for p in codex["l3"]["pools"]], ["Terra"])
        self.assertEqual(codex["l3"]["free"]["name"], "Free")

        gem = data["geminiOnly"]
        self.assertEqual([n["key"] for n in gem["l2"]], ["agy"])
        self.assertEqual([p["name"] for p in gem["l3"]["pools"]], ["Helium", "DeepSeek"])
        self.assertNotIn("gpt-sol:fallback", data["geminiOnlyCards"], "no GPT base -> no blank GPT placeholder")

    def test_worker_keeps_manual_claude_controls(self):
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

    def test_worker_summarize_temporary_boost_pool_and_orders(self):
        worker_url = WORKER_MJS.resolve().as_uri()
        script = f"""
import({json.dumps(worker_url)}).then((m) => {{
  const cfg = {{
    execution_routing: {{
      temporary_boost_pool: {{
        enabled: true,
        choice: 'pi-ultra',
        expires_at: '2027-01-09T00:00:00Z',
        max_concurrency: 2,
        yield_to_single_sprint: true
      }}
    }},
    diy: {{
      layers: {{
        execution: {{
          choices: {{
            'pi-ultra': {{ agent: 'pi', model: 'google-ai-ultra/gemini-helium', display: 'Pi Ultra Helium' }}
          }}
        }}
      }}
    }}
  }};
  const nowActive = Date.parse('2027-01-01T06:00:00Z');
  const nowExpired = Date.parse('2027-01-10T00:00:00Z');
  const singleSprint = {{ routing: {{ dynamic_budget: {{ sprint_active: true, sprint_provider: 'gpt-sol', simultaneous_reset: false }} }} }};
  const bothSprint = {{ routing: {{ dynamic_budget: {{ sprint_active: true, sprint_provider: 'gpt-sol', simultaneous_reset: true }} }} }};

  const active = m.summarizeTemporaryBoostPool(cfg, null, nowActive);
  const yielding = m.summarizeTemporaryBoostPool(cfg, singleSprint, nowActive);
  const notYieldingBoth = m.summarizeTemporaryBoostPool(cfg, bothSprint, nowActive);
  const expired = m.summarizeTemporaryBoostPool(cfg, null, nowExpired);
  const missing = m.summarizeTemporaryBoostPool({{}}, null, nowActive);
  const disabledCfg = JSON.parse(JSON.stringify(cfg));
  disabledCfg.execution_routing.temporary_boost_pool.enabled = false;
  const disabled = m.summarizeTemporaryBoostPool(disabledCfg, null, nowActive);

  const orders = m.summarizeOrders({{
    updated_at: '2027-01-01T05:39:11Z',
    orders: [
      {{ dispatch_id: 'd1', title: 'one', choice: 'dsh', model: 'm1', merge_mode: 'supervised', status: 'succeeded', launched_at: '2027-01-01T01:00:00Z' }},
      {{ dispatch_id: 'd2', title: 'two', choice: 'pi-ultra', model: 'm2', merge_mode: 'supervised', status: 'dispatched', launched_at: '2027-01-01T04:00:00Z' }},
      {{ dispatch_id: 'd3', title: 'three', choice: 'terra', model: 'm3', merge_mode: 'auto', status: 'failed', launched_at: '2027-01-01T03:00:00Z' }},
      {{ dispatch_id: 'd4', title: 'four', choice: 'pi-ultra', model: 'm4', merge_mode: 'supervised', status: 'weird', launched_at: '2027-01-01T05:00:00Z' }}
    ]
  }}, 3);
  const emptyOrders = m.summarizeOrders(null, 3);
  const badOrders = m.summarizeOrders({{ orders: 'not-an-array' }}, 3);
  console.log(JSON.stringify({{ active, yielding, notYieldingBoth, expired, missing, disabled, orders, emptyOrders, badOrders }}));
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
        self.assertTrue(data["active"]["active"])
        self.assertEqual(data["active"]["choice"], "pi-ultra")
        self.assertEqual(data["active"]["model"], "google-ai-ultra/gemini-helium")
        self.assertEqual(data["active"]["display"], "Pi Ultra Helium")
        self.assertEqual(data["active"]["max_concurrency"], 2)
        self.assertFalse(data["active"]["yielding_now"])
        self.assertTrue(data["yielding"]["active"])
        self.assertTrue(data["yielding"]["yielding_now"])
        self.assertFalse(data["notYieldingBoth"]["yielding_now"])
        self.assertFalse(data["expired"]["active"])
        self.assertFalse(data["disabled"]["active"])
        self.assertIsNone(data["missing"])

        orders = data["orders"]
        self.assertEqual(orders["total"], 4)
        self.assertEqual(orders["counts"], {"dispatched": 1, "succeeded": 1, "failed": 1, "unknown": 1})
        self.assertEqual([r["dispatch_id"] for r in orders["recent"]], ["d4", "d2", "d3"])
        self.assertEqual(orders["recent"][0]["status"], "unknown")
        self.assertEqual(data["emptyOrders"], {"total": 0, "counts": {"dispatched": 0, "succeeded": 0, "failed": 0, "unknown": 0}, "recent": [], "updated_at": None})
        self.assertEqual(data["badOrders"]["total"], 0)
        self.assertEqual(data["badOrders"]["recent"], [])

    def test_panel_boost_badge_and_orders_summary_rendering(self):
        html = PANEL_HTML.read_text(encoding="utf-8")
        for token in ('id="ordersSection"', "boost-strip", "renderOrders(state)", "buildBoostBadge(state)", "buildOrdersSummary(state)"):
            self.assertIn(token, html, f"missing boost/orders token: {token}")

        body = """
const active = qr.buildBoostBadge({
  temporary_boost_pool: {
    enabled: true, active: true, choice: 'pi-ultra',
    model: 'google-ai-ultra/gemini-helium', expires_at: '2027-01-09T00:00:00Z',
    max_concurrency: 2, yielding_now: false
  }
});
const yielding = qr.buildBoostBadge({
  temporary_boost_pool: {
    enabled: true, active: true, choice: 'pi-ultra',
    model: 'google-ai-ultra/gemini-helium', expires_at: '2027-01-09T00:00:00Z',
    max_concurrency: 2, yielding_now: true
  }
});
const inactive = qr.buildBoostBadge({ temporary_boost_pool: { enabled: true, active: false } });
const absent = qr.buildBoostBadge({});
const summary = qr.buildOrdersSummary({
  orders_summary: {
    total: 32,
    counts: { dispatched: 19, succeeded: 12, failed: 0, unknown: 1 },
    recent: [
      { dispatch_id: 'ctx_1', title: '任务一', choice: 'pi-ultra', model: 'google-ai-ultra/gemini-helium', merge_mode: 'supervised', status: 'dispatched' },
      { dispatch_id: 'ctx_2', title: '任务二', choice: 'dsh', model: 'nas/group/deepseek-v4-1-flash', merge_mode: 'supervised', status: 'succeeded' }
    ]
  }
});
const emptySummary = qr.buildOrdersSummary({ orders_summary: { total: 0, counts: {}, recent: [] } });
console.log(JSON.stringify({ active, yielding, inactive, absent, summary, emptySummary }));
"""
        data = _run_panel_logic(body)
        self.assertIn("pi-ultra", data["active"]["text"])
        self.assertIn("google-ai-ultra/gemini-helium", data["active"]["text"])
        self.assertIn("截止 01-09", data["active"]["text"])
        self.assertIn("并发 ≤2", data["active"]["text"])
        self.assertFalse(data["active"]["yielding"])
        self.assertEqual(data["active"]["statusText"], "")
        self.assertTrue(data["yielding"]["yielding"])
        self.assertEqual(data["yielding"]["statusText"], "冲刺让位中")
        self.assertIsNone(data["inactive"])
        self.assertIsNone(data["absent"])
        self.assertIn("近 32 单", data["summary"]["headline"])
        self.assertIn("进行中 19", data["summary"]["headline"])
        self.assertIn("完成 12", data["summary"]["headline"])
        self.assertIn("失败 0", data["summary"]["headline"])
        self.assertIn("未知 1", data["summary"]["headline"])
        self.assertEqual([r["dotCls"] for r in data["summary"]["recent"]], ["warn", "ok"])
        self.assertIsNone(data["emptySummary"])


if __name__ == "__main__":
    unittest.main()
