import json
import sys
import subprocess
from pathlib import Path
from unittest.mock import patch

import auto_patrol_rescue as patrol


def setup_bot(home, name="New", bot_id="id-new"):
    bot_dir = home / ".orca" / "bots" / name
    bot_dir.mkdir(parents=True)
    (bot_dir / "bot.json").write_text(json.dumps({"name": name, "id": bot_id}), encoding="utf-8")
    return bot_dir


def responses(bots, chats=(), live=()):
    def get(args, key):
        if args[:2] == ["bot", "list"]:
            return bots
        if args[:2] == ["agent", "installed"]:
            return [{"id": "antigravity"}, {"id": "codex"}]
        if args[:2] == ["agent", "list"]:
            return list(live)
        if args[:2] == ["bot", "chats"]:
            return list(chats)
        raise AssertionError(args)
    return get


def test_new_bot_missing_vendors_exempts_paused_and_disabled(tmp_path):
    bot_dir = setup_bot(tmp_path)
    bots = [{"name": "New", "id": "id-new"}, {"name": "Router", "id": "r"},
            {"name": "Hub", "id": "h"}, {"name": "Paused", "id": "p", "paused": True}]
    config = {"three_layer_exempt_bots": ["Router", "Hub"]}
    with patch.object(Path, "home", return_value=tmp_path), patch.object(patrol, "_provision_rows", side_effect=responses(bots)):
        found = patrol.scan_new_bot_provisions(config, {})
        assert len(found) == 1
        assert found[0]["bot_dir"] == str(bot_dir)
        assert found[0]["missing_vendors"] == ["agy", "codex"]
        assert found[0]["missing_skill"]
        assert patrol.scan_new_bot_provisions({**config, "auto_provision_new_bots": False}, {}) == []


def test_complete_and_cooldown_are_clean(tmp_path):
    bot_dir = setup_bot(tmp_path)
    skill = bot_dir / ".agents" / "skills" / "quota-router" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("ready", encoding="utf-8")
    bots = [{"name": "New", "id": "id-new"}]
    chats = [{"id": "a", "title": "💎agy主控"}, {"id": "c", "title": "🧭gpt主控"}]
    live = [{"orcaSessionId": sid, "kind": "chat", "state": "idle"} for sid in ("a", "c")]
    config = {"analysis_chats_by_vendor": {"New": {"agy": {"session_id": "a"}, "codex": {"session_id": "c"}}}}
    with patch.object(Path, "home", return_value=tmp_path), patch.object(patrol, "_provision_rows", side_effect=responses(bots, chats, live)):
        assert patrol.scan_new_bot_provisions(config, {}) == []
        assert patrol.scan_new_bot_provisions({}, {"new_bot_provision_retries": {"id-new": {"at": patrol.utc_now_iso()}}}) == []


def test_execute_exact_workspace_and_verifies_registration(tmp_path):
    bot_dir = setup_bot(tmp_path)
    item = {"bot": "New", "bot_id": "id-new", "bot_dir": str(bot_dir), "missing_vendors": ["agy", "codex"]}
    calls = []
    registry = {}
    def run(cmd, **kwargs):
        calls.append(cmd)
        vendor = cmd[cmd.index("--vendor") + 1]
        sid = "sid-" + vendor
        registry[vendor] = {"session_id": sid, "bot_id": "id-new"}
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"launched": True, "sessionId": sid}))
    with patch.object(patrol.subprocess, "run", side_effect=run), patch.object(patrol, "save_state"), patch.object(patrol, "load_config", side_effect=lambda p: {"analysis_chats_by_vendor": {"New": registry}}):
        state = {}
        done, faults = patrol.execute_new_bot_provisions([item], state)
    assert len(done) == 1 and faults == []
    assert len(calls) == 2
    for cmd in calls:
        assert cmd[cmd.index("--workspace") + 1] == f"path:{bot_dir}"
        assert "--new-chat" in cmd and "dispatch_branch.py" in cmd[1]
    assert not state["new_bot_provision_retries"]


def test_zero_exit_without_launch_or_registration_cools_down(tmp_path):
    bot_dir = setup_bot(tmp_path)
    item = {"bot": "New", "bot_id": "id-new", "bot_dir": str(bot_dir), "missing_vendors": ["agy"]}
    for output, config in [({"launched": False}, {}), ({"launched": True, "sessionId": "sid"}, {})]:
        state = {}
        result = subprocess.CompletedProcess([], 0, json.dumps(output))
        with patch.object(patrol.subprocess, "run", return_value=result), patch.object(patrol, "save_state"), patch.object(patrol, "load_config", return_value=config):
            done, faults = patrol.execute_new_bot_provisions([item], state)
        assert not done and faults[0]["category"] == "new_bot_provision_failed"
        assert state["new_bot_provision_retries"]["id-new"]["at"]
        with patch.object(Path, "home", return_value=tmp_path), patch.object(patrol, "_provision_rows", side_effect=responses([{"name": "New", "id": "id-new"}])):
            assert patrol.scan_new_bot_provisions({}, state) == []


def test_missing_skill_is_installed_before_dispatch(tmp_path):
    bot_dir = setup_bot(tmp_path)
    skill = bot_dir / ".agents" / "skills" / "quota-router" / "SKILL.md"
    item = {"bot": "New", "bot_id": "id-new", "bot_dir": str(bot_dir), "missing_skill": True, "missing_vendors": []}
    def run(cmd, **kwargs):
        assert "install_orca_integration.py" in cmd[1]
        assert "--skip-config-reconcile" in cmd and "--skip-doctor" in cmd
        skill.parent.mkdir(parents=True)
        skill.write_text("ready", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "{}")
    with patch.object(patrol.subprocess, "run", side_effect=run), patch.object(patrol, "save_state"):
        done, faults = patrol.execute_new_bot_provisions([item], {})
    assert done[0]["skill_installed"] and not faults


def test_precheck_wakes_for_new_bot_and_stays_clean_otherwise(tmp_path, capsys):
    healthy = {"stalled": False, "stalled_hours": None, "reason": None,
               "last_run_at": None, "automation_bound_overflow": [], "needs_owner_items": []}
    monitor = {"checked": 0, "waiting_human_count": 0, "stalled_count": 0, "needs_owner_items": [], "errors": []}
    baseline = {"checked_at": patrol.utc_now_iso(), "summary": {}, "needs_owner_items": []}
    item = {"bot": "New", "bot_id": "id-new", "missing_vendors": ["agy", "codex"]}
    with patch.object(patrol, "load_config", return_value={}), patch.object(patrol, "load_state", return_value={}), \
         patch.object(patrol.reset_signal_engine, "sync_from_orca_inbox", return_value={}), \
         patch.object(patrol.reset_signal_engine, "load_store", return_value={}), \
         patch.object(patrol.reset_signal_engine, "muse_reset_status", return_value={}), \
         patch.object(patrol.collect_quota, "collect", return_value={}), \
         patch.object(patrol.supervise_bots, "scan", return_value={}), \
         patch.object(patrol.scan_model_chats, "scan_all_bot_chats", return_value={}), \
         patch.object(patrol.manage_queues, "scan_failed_queues", return_value={}), \
         patch.object(patrol, "scan_stalled_workers", return_value=monitor), \
         patch.object(patrol, "classify_patrol", side_effect=lambda **kw: dict(baseline, summary={}, needs_owner_items=[])), \
         patch.object(patrol, "_scan_runs_in_new_automations", return_value=[]), \
         patch.object(patrol, "check_rollover_health", return_value=healthy), \
         patch.object(patrol, "OUT_DIR", tmp_path), patch.object(patrol, "FINDINGS_PATH", tmp_path / "findings.json"), \
         patch.object(patrol, "PRECHECK_ERROR_PATH", tmp_path / "error.json"), \
         patch.object(sys, "argv", ["auto_patrol_rescue.py", "precheck"]), \
         patch.object(patrol, "scan_new_bot_provisions", side_effect=[[item], []]):
        assert patrol.main() == 0
        assert json.loads((tmp_path / "findings.json").read_text(encoding="utf-8"))["auto_new_bot_provisions"] == [item]
        assert patrol.main() == 1
        assert "ALL_CLEAN" in capsys.readouterr().out
