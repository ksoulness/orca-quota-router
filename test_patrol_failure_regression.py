import json
from pathlib import Path
from unittest import mock

import auto_patrol_rescue as patrol
import supervise_bots

SAFETY = "Codex stopped this response after a safety check. Review your request and send again."


def run_execute(tmp_path, state, findings):
    path = tmp_path / "findings.json"
    path.write_text(json.dumps(findings), encoding="utf-8")
    with mock.patch.object(patrol, "FINDINGS_PATH", path), \
         mock.patch.object(patrol, "load_state", return_value=state), \
         mock.patch.object(patrol, "save_state"), \
         mock.patch.object(patrol, "load_config", return_value={}), \
         mock.patch.object(patrol.switch_chat, "resolve_chat_model_cli", return_value={}), \
         mock.patch.object(patrol.switch_chat, "resolve_preset", return_value={"agent": "codex", "model": "sol"}), \
         mock.patch.object(patrol.switch_chat, "switch_chat", return_value={"switched": True}), \
         mock.patch.object(patrol, "_execute_failed_worker_handoffs", return_value=([], [])):
        return patrol.execute_patrol()


def classify(state, issue):
    return patrol.classify_patrol(
        quota={"routing": {"decision": {"status": "ok", "provider": "gpt-sol"}}, "entries": []},
        supervise={"issues": [issue]}, model_chats={"chats": [{"session_id": "s", "title": "Home", "agent": "codex", "family": "gpt", "model": "sol"}]},
        failed_queues={"chats": []}, state=state, config={})


def test_sprint_and_restore_do_not_count_but_real_rescues_do(tmp_path):
    state = {"rescued": {}}
    base = {"bot": "b", "session_id": "s", "title": "analysis", "to_preset": "sol"}
    for flag in ("sprint", "premium_upgrade", "restore_sprint"):
        run_execute(tmp_path, state, {"home_switch_guard_version": 1, "auto_switchable": [{**base, flag: True}], "needs_owner_items": []})
    assert patrol.recent_rescue_count_24h(state, "s") == 0
    for _ in range(2):
        run_execute(tmp_path, state, {"home_switch_guard_version": 1, "auto_switchable": [base], "needs_owner_items": []})
    assert patrol.recent_rescue_count_24h(state, "s") == 2
    state["rescued"]["s"]["at"] = "2000-01-01T00:00:00Z"
    issue = {"kind": "model_or_quota_failure", "chat_id": "s", "snippet": "429 quota exceeded", "error_source": "trailing_error_entry"}
    assert any(x["category"] == "repeated_failure" for x in classify(state, issue)["needs_owner_items"])


def test_safety_alert_ack_and_new_error(tmp_path):
    tail = supervise_bots.analyze_tail_entries([{"kind": "error", "text": SAFETY}])
    assert tail["failure_subtype"] == "codex_safety_check"
    issue = {"kind": "model_or_quota_failure", "chat_id": "s", "snippet": SAFETY, "error_source": "trailing_error_entry", "last_activity_at": 123}
    state = {"rescued": {}}
    first = classify(state, issue)
    assert not first["auto_switchable"]
    assert [x["category"] for x in first["needs_owner_items"]] == ["codex_safety_check"]
    run_execute(tmp_path, state, first)
    assert not classify(state, issue)["needs_owner_items"]
    assert classify(state, {**issue, "last_activity_at": 124})["needs_owner_items"]
    new_error = classify(state, {**issue, "snippet": "429 quota exceeded"})
    assert new_error["has_action"]


def test_old_cached_findings_cannot_switch_a_home(tmp_path):
    state = {"rescued": {}}
    item = {"bot": "b", "session_id": "home", "title": "Home", "to_preset": "sol"}
    result = run_execute(tmp_path, state, {"auto_switchable": [item], "needs_owner_items": []})
    assert not result["switched"]
    assert result["skipped"][0]["skip_reason"] == "home_guard_rescan_required"
    assert not state["rescued"]
