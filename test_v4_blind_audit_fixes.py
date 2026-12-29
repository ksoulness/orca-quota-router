#!/usr/bin/env python3
"""Regression tests for all 6 P0 vulnerabilities and key P1 defects from the v4 blind audit."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import pytest

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import audit_memory_hygiene
import auto_patrol_rescue
import configure_router
import dispatch_branch
import dispatch_execution
import install_orca_integration
import reset_signals


def test_p0_1_no_literal_quota_router_dir_in_py_sources():
    for name in ("dispatch_branch.py", "supervise_bots.py"):
        src = (HERE / name).read_text(encoding="utf-8")
        assert "<QUOTA_ROUTER_DIR>" not in src, f"literal placeholder in {name}"
        assert "{{QUOTA_ROUTER_DIR}}" not in src, f"literal placeholder in {name}"
    prompt = dispatch_branch.analysis_prompt("demo task", {"routing": {"decision": {"provider": "gemini-neon"}}}, "", is_new_chat=True, bot_name="Win")
    assert str(HERE) in prompt or "dispatch_execution.py" in prompt
    assert "<QUOTA_ROUTER_DIR>" not in prompt


def test_p0_2_approve_sprint_survives_classify_reset_signal_and_active_sprints():
    now_iso = "2026-12-29T06:00:00Z"
    store = reset_signals.empty_store()
    rec_res = reset_signals.record_signal(
        store,
        {
            "event_id": "reset-watch-727",
            "provider": "gpt-sol",
            "kind": "direct_reset",
            "certainty": "confirmed_scheduled",
            "time_precision": "estimated",
            "summary": "Confirmed direct reset without exact timestamp",
        },
        now=now_iso,
    )
    assert rec_res["action"] == "notify_owner"

    approved = reset_signals.approve_sprint(store, "reset-watch-727", now=now_iso)
    assert approved["ok"] is True
    assert approved["owner_approved_sprint"] is True
    assert approved["action"] == "sprint"
    assert approved["effective_reset_at"] is not None

    rec = store["signals"]["reset-watch-727"]
    cls = reset_signals.classify_reset_signal(rec, now="2026-12-29T07:00:00Z")
    assert cls["action"] == "sprint"
    assert cls["sprint_provider"] == "gpt-sol"
    assert cls["needs_owner_push"] is False

    sprints = reset_signals.active_sprints(store, now="2026-12-29T07:00:00Z")
    assert len(sprints) == 1
    assert sprints[0]["event_id"] == "reset-watch-727"


def test_p0_3_audit_memory_hygiene_outputs_official_bot_name_and_dir(tmp_path: Path):
    bots_dir = tmp_path / "bots"
    bot_dir = bots_dir / "poly-9996"
    bot_dir.mkdir(parents=True)
    (bot_dir / "bot.json").write_text(
        json.dumps({"id": "b-1", "name": "双平台-9996"}, ensure_ascii=False),
        encoding="utf-8",
    )
    (bot_dir / "MEMORY.md").write_text("# Memory\n- 2026-12-29 test line\n", encoding="utf-8")

    # Stale folder without bot.json should be ignored when real bots exist
    stale = bots_dir / "orphan-dir"
    stale.mkdir()
    (stale / "MEMORY.md").write_text("# Orphan\n", encoding="utf-8")

    report = audit_memory_hygiene.scan(bots_dir, 3072, 40, 16384, use_orca_map=False)
    assert report["summary"]["bot_count"] == 1
    row = report["bots"][0]
    assert row["bot"] == "双平台-9996"
    assert row["bot_name"] == "双平台-9996"
    assert row["bot_dir"] == "poly-9996"
    md = audit_memory_hygiene.markdown(report)
    assert "双平台-9996" in md
    assert "poly-9996" in md


def test_p0_4_configure_router_ignores_template_magpie_and_binds_neon_account():
    example = json.loads((HERE / "config.example.json").read_text(encoding="utf-8"))
    with mock.patch("configure_router.shutil.which", return_value=None):
        env = configure_router.detect_environment(
            example,
            installed_payload={"result": {"agents": [{"id": "antigravity"}, {"id": "codex"}]}},
            models_payload={"result": {"models": [{"id": "gemini-helium"}, {"id": "gemini-4-neon"}, {"id": "gpt-6.2-sol"}]}},
            bots_payload={"result": {"bots": [{"name": "Alpha"}]}},
            accounts_payload={
                "result": {
                    "activeAccountId": "real-acc-1234",
                    "accounts": [{"id": "real-acc-1234", "email": "owner@example.com", "active": True}],
                }
            },
        )
    assert env["detected_prefix"] == ""
    assert env["magpie_detected"] is False
    assert env["active_neon_account_id"] == "real-acc-1234"
    assert env["recommended_execution_choices"]["dsh"]["enabled"] is False
    assert env["recommended_execution_choices"]["free"]["enabled"] is False

    updated, changes = configure_router.apply_onboarding_config(example, neon_account_id="real-acc-1234")
    assert updated["neon"]["roles"]["main"]["account_id"] == "real-acc-1234"
    assert any("neon.roles.main.account_id" in c for c in changes)


def test_p0_5_dispatch_execution_blocks_model_override_without_owner_approved(monkeypatch):
    snap = {
        "wb2api": {"status": "ok", "remaining_percent": 80.0},
        "routing": {
            "decision": {"provider": "gpt-sol", "status": "ok"},
            "dynamic_budget": {
                "gpt-sol": {"remaining_percent": 80.0, "dynamic_floor": 10.0, "budget_tier": "abundant"},
                "gemini-neon": {"remaining_percent": 80.0, "dynamic_floor": 10.0, "budget_tier": "abundant"},
            },
            "steps": [{"stage": "sol_pro", "eligible": True}],
        },
        "entries": [
            {"provider": "gpt-sol", "window": "weekly", "plan": "pro", "status": "ok", "remaining_percent": 80.0},
            {"provider": "gpt-sol", "window": "5h", "plan": "pro", "status": "ok", "remaining_percent": 80.0},
        ],
    }
    monkeypatch.setattr(dispatch_execution, "load_config", lambda _: {"routing_policy": {"sol_allowed_plans": ["pro", "plus"]}})
    monkeypatch.setattr(dispatch_execution, "load_quota_snapshot_cached", lambda *_: snap)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "dispatch_execution.py",
            "--choice",
            "terra",
            "--model",
            "gpt-6-3-astra",
            "--task",
            "demo",
            "--handoff",
            "demo",
            "--dry-run",
        ],
    )
    with pytest.raises(SystemExit) as exc:
        dispatch_execution.main()
    assert "owner-approved" in str(exc.value)


def test_p0_6_scan_stalled_workers_excludes_manual_independent_chat():
    now_ms = 1_700_000_000_000
    old_ms = now_ms - 40 * 60_000
    agents = {
        "result": {
            "agents": [
                {"orcaSessionId": "manual-1", "kind": "chat", "state": "working", "workspace": "Alpha", "title": "My Manual Chat", "updatedAt": old_ms},
                {"orcaSessionId": "worker-1", "kind": "worker", "state": "working", "workspace": "Alpha", "title": "[工作者] build", "updatedAt": old_ms},
            ]
        }
    }
    res = auto_patrol_rescue.scan_stalled_workers(
        config={"worker_monitor": {"stalled_minutes": 25.0}},
        agents_payload=agents,
        workers_payload={"result": {"workers": []}},
        now_ms=now_ms,
    )
    stalled = [x for x in res["needs_owner_items"] if x["category"] == "worker_stalled"]
    assert [x["session_id"] for x in stalled] == ["worker-1"]


def test_p0_6_startfail_multi_card_skips_batch_clear_and_resend(monkeypatch, tmp_path: Path):
    findings = {
        "needs_owner_items": [],
        "auto_switchable": [],
        "auto_retryable": [],
        "auto_clearable_queues": [],
        "auto_resend_queue": [
            {"bot": "Alpha", "session_id": "s-multi", "title": "Home", "failed_count": 2, "reasons": ["couldn't start", "couldn't start"]}
        ],
        "worker_handoffs": [],
        "stalled_workers": [],
        "advisories": [],
        "internal_faults": [],
    }
    clear_mock = mock.Mock()
    send_mock = mock.Mock()
    monkeypatch.setattr(auto_patrol_rescue, "load_state", lambda: {"rescued": {}})
    monkeypatch.setattr(auto_patrol_rescue, "save_state", lambda *_: None)
    monkeypatch.setattr(auto_patrol_rescue, "run_patrol_scan", lambda *_, **__: findings)
    monkeypatch.setattr(auto_patrol_rescue, "_handoff_internal_faults", lambda *_: None)
    monkeypatch.setattr(auto_patrol_rescue, "_orca_agent_send", send_mock)
    monkeypatch.setattr(auto_patrol_rescue.manage_queues, "clear_failed_queues", clear_mock)

    cfg_file = tmp_path / "config.json"
    cfg_file.write_text("{}", encoding="utf-8")
    out = auto_patrol_rescue.execute_patrol(config_path=cfg_file, fresh=True)
    clear_mock.assert_not_called()
    send_mock.assert_not_called()
    assert any(x["category"] == "startfail_resend_failed" for x in out["internal_faults"] + out["needs_owner_items"])


def test_p1_1_critical_chain_never_falls_back_to_free():
    snap_empty = {
        "wb2api": {"status": "ok", "remaining_percent": 1.0},
        "routing": {
            "decision": {"provider": "none"},
            "dynamic_budget": {
                "gpt-sol": {"remaining_percent": 1.0, "dynamic_floor": 10.0, "budget_tier": "exhausted"},
                "gemini-neon": {"remaining_percent": 1.0, "dynamic_floor": 10.0, "budget_tier": "exhausted"},
            },
        },
    }
    choice, info = dispatch_execution.resolve_auto_choice(
        snap_empty, complexity="low", task_kind="auto", critical_chain=True
    )
    assert choice == "pause_and_ask_owner"
    assert info["action"] == "pause_and_ask_owner"


def test_p1_3_skills_and_installer_v4_consistency():
    assert "v4" in install_orca_integration.MARKER
    policy = install_orca_integration.build_policy("DemoBot")
    assert "templates/patrol-automation-prompt.md" not in policy
    assert "bot-templates/router/patrol-prompt.txt" in policy

    s1 = (HERE / "skills" / "quota-router" / "SKILL.md").read_text(encoding="utf-8")
    s2 = (HERE / "skills" / "quota-router-supervisor" / "SKILL.md").read_text(encoding="utf-8")
    assert "自主无损瘦身" in s1
    assert "自主无损瘦身" in s2
    assert "人拍板再删" not in s1
    assert "bot_name" in s1 and "bot_name" in s2


def test_p1_4_countdown_12h_respects_5x_threshold():
    now = datetime(2026, 12, 29, 10, tzinfo=timezone.utc)
    cfg = {
        "premium_upgrade_policy": {
            "mode": "suggest",
            "account_tier_overrides": {"gpt-sol": "5x"},
            "plan_tiers": {
                "5x": {"allow_upgrade": True, "scope": "selective_by_time", "before_reset_hours": 24.0, "min_weekly_percent": 50.0, "min_5h_percent": 25.0, "allow_direct_reset_sprint": False},
                "standard": {"allow_upgrade": False, "scope": "disabled"},
            },
        },
        "analysis_chats_by_vendor": {"Win": {"codex": {"session_id": "gpt"}}},
    }
    chats = {"chats": [{"session_id": "gpt", "bot": "Win", "title": "🧭gpt主控", "agent": "codex", "family": "gpt", "model": "gpt-sol"}]}
    quota = {
        "routing": {
            "decision": {"provider": "gpt-sol"},
            "dynamic_budget": {
                "gpt-sol": {"hours_to_reset": 10.0, "remaining_percent": 15.0, "countdown_auto_sprint": True}
            },
        },
        "entries": [
            {"provider": "gpt-sol", "window": "weekly", "status": "ok", "remaining_percent": 15.0, "plan": "pro"},
            {"provider": "gpt-sol", "window": "5h", "status": "ok", "remaining_percent": 40.0, "plan": "pro"},
        ],
    }
    res = auto_patrol_rescue.evaluate_premium_upgrade(quota, cfg, chats, {}, now=now)
    assert res["auto_switchable"] == []
