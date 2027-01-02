#!/usr/bin/env python3
"""0-token precheck + automated in-place rescue patrol across all local Orca Bots.

Usage:
  python auto_patrol_rescue.py precheck   # Exit 0 ONLY when actionable/unknown issues exist; exit 1 when clean (0-token skip)
  python auto_patrol_rescue.py execute    # Execute rule-covered auto-switches & queue clears, and list items needing owner
"""

from __future__ import annotations

import argparse
import hashlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from quota_router import CONFIG_PATH, load_config, resolve_orca_bin, sol_plan_allowed
import collect_quota
import manage_queues
import reset_signals as reset_signal_engine
import scan_model_chats
import supervise_bots
import switch_chat
import install_orca_integration

HERE = Path(__file__).resolve().parent
OUT_DIR = HERE / "out"
FINDINGS_PATH = OUT_DIR / "patrol-findings-live.json"
STATE_PATH = OUT_DIR / "auto-rescue-state.json"
ORDERS_LIVE_PATH = OUT_DIR / "orders-live.json"
FAILED_WORKER_HANDOFF_DIR = OUT_DIR / "failed-worker-handoffs"
RESET_SIGNALS_PATH = OUT_DIR / "reset-signals.json"
PRECHECK_ERROR_PATH = OUT_DIR / "patrol-precheck-error.json"
EXECUTION_ERROR_PATH = OUT_DIR / "patrol-execution-error.json"
ROLLOVER_STATE_PATH = OUT_DIR / "auto-rollover-state.json"
ROLLOVER_STALL_HOURS = 6.0
COOLDOWN_HOURS = 2.0
GROUP_CROSS_AGENT_ALERT_COOLDOWN_HOURS = 24.0
RUNS_IN_NEW_STRANDED_ALERT_COOLDOWN_HOURS = 24.0
INTERNAL_PATROL_CATEGORIES = frozenset({
    "worker_failed_handoff_failed", "worker_failed_unhandled", "worker_monitor_error", "patrol_precheck_error",
    "patrol_execution_error", "switch_execution_failed",
})


# ---- Antigravity Cloud Code 瞬时 503（unknown model key）通用两级轻兜底 --------------------
AGY_503_RETRY_COOLDOWN_HOURS = 2.0
AGY_503_MIN_ACTIVITY_SECONDS = 120.0
AUTOMATION_RETRY_GATE_SECONDS = 1800.0
AGY_503_RETRY_PROMPT = (
    "上一轮因 Antigravity Cloud Code 瞬时 503（unknown model key）中断，现服务已恢复，请承接上一条待办继续执行。"
)

# ---- 老大规则（item 428）：startFailed 类失败排队卡默认「清失败卡 → 原样重发原文」 ----------
# 同一会话连续 3 次失败才升级给老大（考虑自动切 dsh；已是 dsh 同理）。
STARTFAIL_RESEND_MAX = 3
STARTFAIL_RESEND_WINDOW_HOURS = 6.0

# ---- 老大铁律（Win 事项 433 · 方案 1）：0-Token 工作者停滞/弹窗看门狗（绝不消耗任何 Token） ----------
# 只看 Orca 本地只读状态：`orca agent list --json`（state / updatedAt / kind / title / workspace）与
# `orca orchestration worker-list --json`（+ 对活跃/非终态 dispatch 按需 `worker-show` 看 waitingOnHuman）。
# 规则 A：任意在途 worker/agent 处于 waitingOnHuman == yes（或 blocked / waiting_permission）→ **立刻**告警；
# 规则 B：state == working 且 updatedAt 距今 >= stalled_minutes（默认 25m，硬夹在 20~30m 之间）→ 停滞告警。
WORKER_MONITOR_DEFAULT_STALLED_MINUTES = 25.0
WORKER_MONITOR_MIN_STALLED_MINUTES = 20.0
WORKER_MONITOR_MAX_STALLED_MINUTES = 30.0
WORKER_WAITING_HUMAN_VALUES = frozenset({
    "yes", "y", "true", "1", "waiting", "waiting_human", "needs_human", "needs-you", "needs you", "human",
})
WORKER_WAITING_HUMAN_STATES = frozenset({
    "blocked", "waiting_permission", "waiting_permission_prompt", "waiting_on_human", "waiting_human", "needs_human",
})
WORKER_TERMINAL_STATES = frozenset({"succeeded", "failed", "stopped", "cancelled", "canceled", "abandoned", "done"})
WORKER_SHOW_PROBE_LIMIT = 12
RECEIPT_JSON_RE = re.compile(r"RECEIPT_JSON:\s*(\{.*?\})")
RECEIPT_DELIVERY_VALUES = frozenset({"completed", "blocked", "rolled_back"})
RECEIPT_OWNER_VALUES = frozenset({"worker", "infra", "owner"})
ORDER_TERMINAL_STATES = frozenset({"succeeded", "failed", "stopped", "cancelled", "canceled", "abandoned", "done", "unknown"})
ORDER_UNKNOWN_AFTER_MINUTES = 120.0


def parse_receipt_json(text: Any) -> dict[str, Any]:
    """Parse optional `RECEIPT_JSON: {...}` attribution envelope; default conservatively to recoverable=False."""
    default = {"parsed": False, "delivery": "unknown", "recoverable": False, "owner": "unknown"}
    if not isinstance(text, str) or "RECEIPT_JSON:" not in text:
        return default
    for match in reversed(list(RECEIPT_JSON_RE.finditer(text))):
        raw = match.group(1)
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            continue
        if not isinstance(data, dict):
            continue
        delivery = str(data.get("delivery") or "").strip().lower()
        owner = str(data.get("owner") or "").strip().lower()
        recoverable = data.get("recoverable")
        return {
            "parsed": True,
            "delivery": delivery if delivery in RECEIPT_DELIVERY_VALUES else "unknown",
            "recoverable": recoverable is True,
            "owner": owner if owner in RECEIPT_OWNER_VALUES else "unknown",
        }
    return default


def reconcile_orders_ledger(
    workers: list[dict[str, Any]],
    *,
    ledger_path: Path | None = None,
    now: datetime | int | float | None = None,
    unknown_after_minutes: float = ORDER_UNKNOWN_AFTER_MINUTES,
) -> dict[str, Any]:
    """Reconcile non-terminal entries in `orders-live.json` against `worker-list` rows without extra CLI calls."""
    path = Path(ledger_path) if ledger_path is not None else ORDERS_LIVE_PATH
    summary: dict[str, Any] = {"checked": 0, "updated": 0, "warning": None}
    if not path.is_file():
        return summary
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        summary["warning"] = f"orders-live.json 解析失败: {type(exc).__name__}: {exc}"
        return summary
    if isinstance(raw, dict) and isinstance(raw.get("orders"), list):
        orders = [row for row in raw["orders"] if isinstance(row, dict)]
    elif isinstance(raw, list):
        orders = [row for row in raw if isinstance(row, dict)]
    else:
        summary["warning"] = "orders-live.json 结构异常"
        return summary

    if isinstance(now, datetime):
        current_dt = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
        now_ms = int(current_dt.timestamp() * 1000)
    elif isinstance(now, (int, float)):
        now_ms = int(now)
        current_dt = datetime.fromtimestamp(now_ms / 1000.0, tz=timezone.utc)
    else:
        current_dt = datetime.now(timezone.utc)
        now_ms = int(current_dt.timestamp() * 1000)
    now_iso = current_dt.isoformat()
    by_dispatch: dict[str, dict[str, Any]] = {}
    for wrow in workers:
        if not isinstance(wrow, dict):
            continue
        did = str(wrow.get("dispatchId") or wrow.get("dispatch_id") or "").strip()
        if did:
            by_dispatch[did] = wrow

    changed = False
    for order in orders:
        did = str(order.get("dispatch_id") or "").strip()
        cur_status = str(order.get("status") or "").strip().lower()
        if not did or cur_status in ORDER_TERMINAL_STATES:
            continue
        summary["checked"] += 1
        wrow = by_dispatch.get(did)
        if wrow is not None:
            wstate = str(wrow.get("state") or "").strip().lower()
            woutcome = str(wrow.get("outcome") or "").strip().lower()
            if wstate == "failed" or woutcome == "failed":
                new_status = "failed"
            elif wstate in ("succeeded", "done") or woutcome == "succeeded":
                new_status = "succeeded"
            elif wstate in ORDER_TERMINAL_STATES:
                new_status = wstate
            else:
                new_status = wstate or cur_status or "dispatched"
            if new_status != cur_status:
                order["status"] = new_status
                order["reconciled_at"] = now_iso
                if new_status in ORDER_TERMINAL_STATES:
                    completed_at = wrow.get("completedAt") or wrow.get("completed_at") or wrow.get("updatedAt") or now_iso
                    order["completed_at"] = completed_at
                changed = True
                summary["updated"] += 1
            for text_key in ("summary", "body", "resultBody", "lastError", "lastFailure"):
                val = wrow.get(text_key)
                if isinstance(val, str) and "RECEIPT_JSON:" in val:
                    receipt = parse_receipt_json(val)
                    if receipt["parsed"] and order.get("receipt") != receipt:
                        order["receipt"] = receipt
                        changed = True
                    break
        else:
            idle_ms = worker_idle_ms(order.get("launched_at"), now_ms)
            if idle_ms is not None and idle_ms >= unknown_after_minutes * 60_000:
                order["status"] = "unknown"
                order["reconciled_at"] = now_iso
                changed = True
                summary["updated"] += 1

    if changed:
        payload = {"updated_at": now_iso, "orders": orders}
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(path.parent),
                prefix=f".{path.name}.",
                suffix=".tmp",
                delete=False,
            ) as fh:
                tmp_path = Path(fh.name)
                fh.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, path)
            tmp_path = None
        except OSError as exc:
            summary["warning"] = f"orders-live.json 回写失败: {type(exc).__name__}: {exc}"
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
    return summary

PROVIDER_FAMILY = {"gemini-neon": "gemini", "gpt-sol": "gpt"}
PRESET_FAMILY = {"neon": "gemini", "sol": "gpt", "astra": "gpt", "carbon": "gemini"}
VENDOR_ALLOWED_FAMILY = {"agy": "gemini", "codex": "gpt"}
VENDOR_REGULAR_PRESET = {"agy": "neon", "codex": "sol"}

PROTECTED_MODELS = ("astra", "carbon", "opus", "claude", "sonnet", "fable", "haiku")


def build_vendor_locked_analysis_map(config: dict[str, Any]) -> dict[str, tuple[str, str]]:
    """Return {session_id: (bot_name, vendor)} for all vendor-locked Layer 2 analysis chats."""
    out: dict[str, tuple[str, str]] = {}
    by_vendor = config.get("analysis_chats_by_vendor")
    if not isinstance(by_vendor, dict):
        return out
    for bot_name, vmap in by_vendor.items():
        if not isinstance(vmap, dict):
            continue
        for vendor, rec in vmap.items():
            v_low = str(vendor).strip().lower()
            if v_low not in VENDOR_ALLOWED_FAMILY or not isinstance(rec, dict):
                continue
            sid = str(rec.get("session_id") or "").strip()
            if sid:
                out[sid] = (str(bot_name), v_low)
    return out


def preset_allowed_for_vendor(preset: str | None, locked_vendor: str | None) -> bool:
    """Return False if switching to `preset` would cross the locked vendor boundary."""
    if not locked_vendor:
        return True
    want_fam = PRESET_FAMILY.get(str(preset or "").strip().lower())
    allowed_fam = VENDOR_ALLOWED_FAMILY.get(str(locked_vendor).strip().lower())
    if not want_fam or not allowed_fam:
        return True
    return want_fam == allowed_fam


def is_manual_claude_chat(chat: dict[str, Any] | None) -> bool:
    """Return True when a chat is currently on the manual-only Claude Layer-2 channel."""
    if not isinstance(chat, dict):
        return False
    agent = str(chat.get("agent") or "").strip().lower()
    family = str(chat.get("family") or "").strip().lower()
    return agent == "claude" or family == "claude"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_now_iso() -> str:
    return utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_reset_time(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else None
    except ValueError:
        return None


def final_sprint_stage(hours: float | None, checkpoints: list[float]) -> float | None:
    if hours is None or hours <= 0:
        return None
    return min((checkpoint for checkpoint in checkpoints if hours <= checkpoint), default=None)


def load_state(path: Path = STATE_PATH) -> dict[str, Any]:
    if not path.is_file():
        return {"rescued": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("rescued", {})
            return data
    except Exception:
        pass
    return {"rescued": {}}


def save_state(state: dict[str, Any], path: Path = STATE_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def in_cooldown(state: dict[str, Any], session_id: str, now: datetime | None = None) -> bool:
    rec = (state.get("rescued") or {}).get(session_id)
    if not isinstance(rec, dict) or not rec.get("at"):
        return False
    try:
        prev = datetime.fromisoformat(str(rec["at"]).replace("Z", "+00:00"))
        ref = now or utc_now()
        return (ref - prev) < timedelta(hours=COOLDOWN_HOURS)
    except Exception:
        return False


def _group_cross_agent_alert_key(session_id: str, to_preset: str) -> str:
    return f"{session_id}:{to_preset}"


def _is_group_cross_agent_alert_active(
    state: dict[str, Any],
    session_id: str,
    to_preset: str,
    current_model: str,
    now: datetime | None = None,
) -> bool:
    alerts = state.get("group_cross_agent_alerts")
    if not isinstance(alerts, dict):
        return False
    rec = alerts.get(_group_cross_agent_alert_key(session_id, to_preset))
    if not isinstance(rec, dict):
        return False
    if (
        str(rec.get("session_id") or "") != session_id
        or str(rec.get("to_preset") or "") != to_preset
        or str(rec.get("current_model") or "") != current_model
    ):
        return False
    ref = now or utc_now()
    expires_at = parse_reset_time(rec.get("expires_at"))
    if expires_at is not None:
        return ref < expires_at
    alerted_at = parse_reset_time(rec.get("alerted_at"))
    if alerted_at is None:
        return False
    return (ref - alerted_at) < timedelta(hours=GROUP_CROSS_AGENT_ALERT_COOLDOWN_HOURS)


def record_group_cross_agent_alert(
    state: dict[str, Any],
    session_id: str,
    to_preset: str,
    current_model: str,
    now: datetime | None = None,
) -> dict[str, str]:
    ref = now or utc_now()
    alerted_at = ref.strftime("%Y-%m-%dT%H:%M:%SZ")
    expires_at = (ref + timedelta(hours=GROUP_CROSS_AGENT_ALERT_COOLDOWN_HOURS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rec = {
        "session_id": session_id,
        "to_preset": to_preset,
        "current_model": current_model,
        "alerted_at": alerted_at,
        "expires_at": expires_at,
    }
    alerts = state.setdefault("group_cross_agent_alerts", {})
    if isinstance(alerts, dict):
        alerts[_group_cross_agent_alert_key(session_id, to_preset)] = rec
    return rec


def _runs_in_new_stranded_alert_key(automation_id: str, to_preset: str) -> str:
    return f"{automation_id}:{to_preset}"


def _is_runs_in_new_stranded_alert_active(
    state: dict[str, Any],
    automation_id: str,
    to_preset: str,
    current_agent: str,
    now: datetime | None = None,
) -> bool:
    alerts = state.get("runs_in_new_stranded_alerts")
    if not isinstance(alerts, dict):
        return False
    rec = alerts.get(_runs_in_new_stranded_alert_key(automation_id, to_preset))
    if not isinstance(rec, dict):
        return False
    if (
        str(rec.get("automation_id") or "") != automation_id
        or str(rec.get("to_preset") or "") != to_preset
        or str(rec.get("current_agent") or "") != current_agent
    ):
        return False
    ref = now or utc_now()
    expires_at = parse_reset_time(rec.get("expires_at"))
    if expires_at is not None:
        return ref < expires_at
    alerted_at = parse_reset_time(rec.get("alerted_at"))
    if alerted_at is None:
        return False
    return (ref - alerted_at) < timedelta(hours=RUNS_IN_NEW_STRANDED_ALERT_COOLDOWN_HOURS)


def record_runs_in_new_stranded_alert(
    state: dict[str, Any],
    automation_id: str,
    to_preset: str,
    current_agent: str,
    now: datetime | None = None,
) -> dict[str, str]:
    ref = now or utc_now()
    alerted_at = ref.strftime("%Y-%m-%dT%H:%M:%SZ")
    expires_at = (ref + timedelta(hours=RUNS_IN_NEW_STRANDED_ALERT_COOLDOWN_HOURS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rec = {
        "automation_id": automation_id,
        "to_preset": to_preset,
        "current_agent": current_agent,
        "alerted_at": alerted_at,
        "expires_at": expires_at,
    }
    alerts = state.setdefault("runs_in_new_stranded_alerts", {})
    if isinstance(alerts, dict):
        alerts[_runs_in_new_stranded_alert_key(automation_id, to_preset)] = rec
    return rec


def _normalize_error_snippet(snippet: Any) -> str:
    return " ".join(str(snippet or "").strip().split())[:260]


def _unknown_failure_fingerprint(
    session_id: str,
    snippet: str,
    last_activity_at: Any,
) -> str:
    return hashlib.sha256(
        json.dumps(
            [str(session_id or ""), _normalize_error_snippet(snippet), last_activity_at],
            ensure_ascii=False,
        ).encode("utf-8")
    ).hexdigest()


def _is_unknown_failure_alert_active(
    state: dict[str, Any],
    session_id: str,
    snippet: str,
    last_activity_at: Any,
) -> bool:
    alerts = state.get("unknown_failure_alerts")
    if not isinstance(alerts, dict):
        return False
    rec = alerts.get(session_id)
    if not isinstance(rec, dict):
        return False
    norm_snippet = _normalize_error_snippet(snippet)
    fp = _unknown_failure_fingerprint(session_id, norm_snippet, last_activity_at)
    if rec.get("fingerprint") == fp:
        return True
    return (
        _normalize_error_snippet(rec.get("error_snippet") or rec.get("snippet")) == norm_snippet
        and rec.get("last_activity_at") == last_activity_at
    )


def record_unknown_failure_alert(
    state: dict[str, Any],
    session_id: str,
    snippet: str,
    last_activity_at: Any,
    *,
    reason: str = "",
    now: datetime | None = None,
) -> dict[str, Any]:
    ref = now or utc_now()
    norm_snippet = _normalize_error_snippet(snippet)
    rec: dict[str, Any] = {
        "session_id": session_id,
        "error_snippet": norm_snippet,
        "fingerprint": _unknown_failure_fingerprint(session_id, norm_snippet, last_activity_at),
        "last_activity_at": last_activity_at,
        "alerted_at": ref.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    if reason:
        rec["reason"] = str(reason)[:260]
    alerts = state.setdefault("unknown_failure_alerts", {})
    if isinstance(alerts, dict):
        alerts[session_id] = rec
    return rec


def recent_rescue_count_24h(state: dict[str, Any], session_id: str, now: datetime | None = None) -> int:
    rec = (state.get("rescued") or {}).get(session_id)
    if not isinstance(rec, dict):
        return 0
    ref = now or utc_now()
    history = rec.get("history_24h") if isinstance(rec.get("history_24h"), list) else []
    valid = []
    for ts in history:
        try:
            dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            if (ref - dt) < timedelta(hours=24):
                valid.append(ts)
        except Exception:
            pass
    return len(valid)


def record_rescue(state: dict[str, Any], session_id: str, action: str, now: datetime | None = None) -> None:
    ref = now or utc_now()
    iso = ref.strftime("%Y-%m-%dT%H:%M:%SZ")
    rescued = state.setdefault("rescued", {})
    prev = rescued.get(session_id) if isinstance(rescued.get(session_id), dict) else {}
    hist = prev.get("history_24h") if isinstance(prev.get("history_24h"), list) else []
    kept = []
    for ts in hist:
        try:
            dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            if (ref - dt) < timedelta(hours=24):
                kept.append(ts)
        except Exception:
            pass
    kept.append(iso)
    rescued[session_id] = {"at": iso, "action": action, "history_24h": kept}


def _run_json(cmd: list[str], timeout: int = 120) -> dict[str, Any]:
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"cmd failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()[:240]}")
    return json.loads(proc.stdout)


def _pending_owner_reset_signals(
    reset_signals: Any,
    quota: dict[str, Any],
    now_iso: str,
) -> list[dict[str, Any]]:
    """未 ack 的 ``action == notify_owner`` 重置信号（只认这一类，reset_card/possible 永不进）。"""
    if isinstance(reset_signals, dict) and isinstance(reset_signals.get("signals"), (dict, list)):
        return reset_signal_engine.pending_owner_notifications(reset_signals, now=now_iso)
    summary = quota.get("reset_signals")
    if isinstance(summary, dict):
        pending = summary.get("pending_notify_owner")
        if isinstance(pending, list):
            return [row for row in pending if isinstance(row, dict)]
    return []


def _owner_payload(val: Any) -> list[dict[str, Any]]:
    return [row for row in (val or []) if isinstance(row, dict)]


def agy_usage_ok(quota: dict[str, Any]) -> bool:
    """本轮采集里 ``agy.usage`` 数据源是否健康（``ok == True``）。"""
    for src in quota.get("sources") or []:
        if isinstance(src, dict) and str(src.get("name") or "") == "agy.usage":
            return bool(src.get("ok"))
    return False


def agy_503_retry_recent(state: dict[str, Any], session_id: str, now: datetime | None = None) -> bool:
    """该聊是否在最近 2 小时内已做过一次 AGY 503 原地轻试（每聊每 2h 至多 1 次）。"""
    rec = (state.get("agy_503_retries") or {}).get(session_id)
    if not isinstance(rec, dict) or not rec.get("at"):
        return False
    try:
        prev = datetime.fromisoformat(str(rec["at"]).replace("Z", "+00:00"))
    except Exception:
        return False
    return ((now or utc_now()) - prev) < timedelta(hours=AGY_503_RETRY_COOLDOWN_HOURS)


def record_agy_503_retry(
    state: dict[str, Any],
    session_id: str,
    *,
    now: datetime | None = None,
    action: str = "in_place_retry",
) -> None:
    """把本次原地轻试写进 ``<state> -> agy_503_retries[session_id]``（含 24h 历史）。"""
    ref = now or utc_now()
    iso = ref.strftime("%Y-%m-%dT%H:%M:%SZ")
    retries = state.setdefault("agy_503_retries", {})
    prev = retries.get(session_id) if isinstance(retries.get(session_id), dict) else {}
    history = prev.get("history_24h") if isinstance(prev.get("history_24h"), list) else []
    kept = []
    for ts in history:
        try:
            dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            if (ref - dt) < timedelta(hours=24):
                kept.append(ts)
        except Exception:
            pass
    kept.append(iso)
    retries[session_id] = {"at": iso, "action": action, "history_24h": kept}


def startfail_resend_count(state: dict[str, Any], session_id: str, now: datetime | None = None) -> int:
    """同一会话连续 startFailed 自动重发的次数（超过窗口自动清零）。"""
    rec = (state.get("startfail_resends") or {}).get(session_id)
    if not isinstance(rec, dict):
        return 0
    try:
        last = datetime.fromisoformat(str(rec.get("last_at") or "").replace("Z", "+00:00"))
    except Exception:
        return 0
    if ((now or utc_now()) - last) >= timedelta(hours=STARTFAIL_RESEND_WINDOW_HOURS):
        return 0
    try:
        return int(rec.get("count") or 0)
    except Exception:
        return 0


def record_startfail_resend(
    state: dict[str, Any], session_id: str, *, now: datetime | None = None
) -> int:
    """记一次 startFailed 自动重发（清卡 + 原样重发），返回累计次数。"""
    ref = now or utc_now()
    iso = ref.strftime("%Y-%m-%dT%H:%M:%SZ")
    bucket = state.setdefault("startfail_resends", {})
    n = startfail_resend_count(state, session_id, ref) + 1
    bucket[session_id] = {"count": n, "first_at": iso, "last_at": iso, "at": iso}
    return n


def _load_automations() -> list[dict[str, Any]]:
    """``orca automations list --json`` -> list；任何异常都平滑返回空列表。"""
    try:
        payload = _run_json([resolve_orca_bin(), "automations", "list", "--json"], timeout=30)
    except Exception:
        return []
    result = payload.get("result") if isinstance(payload, dict) else None
    if isinstance(result, dict):
        autos = result.get("automations")
    else:
        autos = result
    if not isinstance(autos, list):
        return []
    return [a for a in autos if isinstance(a, dict)]


def automation_binding_next_run_seconds(
    automations: list[dict[str, Any]] | None,
    session_id: str,
    now: datetime | None = None,
) -> float | None:
    """该 ``session_id`` 绑定的启用定时任务距今最近的 ``nextRunAt`` 秒数（已过期/未绑定 -> None）。"""
    ref = now or utc_now()
    ref_ms = ref.timestamp() * 1000.0
    best: float | None = None
    for auto in automations or []:
        if not isinstance(auto, dict) or not auto.get("enabled"):
            continue
        bot_meta = auto.get("bot") if isinstance(auto.get("bot"), dict) else {}
        chat = bot_meta.get("chat") if isinstance(bot_meta.get("chat"), dict) else {}
        sid = str(chat.get("sessionId") or "").strip()
        if not sid or sid != session_id:
            continue
        nxt = auto.get("nextRunAt")
        if isinstance(nxt, (int, float)) and float(nxt) > ref_ms:
            delta = (float(nxt) - ref_ms) / 1000.0
            best = delta if best is None else min(best, delta)
    return best


def seconds_since_timestamp(ts_ms: Any, now: datetime | None = None) -> float | None:
    """毫秒时间戳距 ``now`` 的秒数；缺失/非法返回 None（调用方按「放行」处理）。"""
    if not isinstance(ts_ms, (int, float)):
        return None
    ref_ms = (now or utc_now()).timestamp() * 1000.0
    return max(0.0, (ref_ms - float(ts_ms)) / 1000.0)


def gpt_sol_available(quota: dict[str, Any], config: dict[str, Any]) -> bool:
    """GPT Pro（``gpt-sol``）当前是否可切用：周余量高于动态底线且 ``5h > 2%``。"""
    entries = quota.get("entries") or []
    rp = config.get("routing_policy") or {}
    qf = (config.get("diy") or {}).get("quota_fields") or {}
    h5_min = float(rp.get("short_window_min_remaining_percent", 2.0))
    weekly = next(
        (
            e
            for e in entries
            if e.get("provider") == "gpt-sol" and e.get("window") == "weekly" and sol_plan_allowed(e.get("plan"), config)
        ),
        None,
    )
    five_h = next(
        (
            e
            for e in entries
            if e.get("provider") == "gpt-sol"
            and e.get("window") == "5h"
            and sol_plan_allowed(e.get("plan"), config)
            and e.get("status") == "ok"
        ),
        None,
    )
    if weekly is None or weekly.get("remaining_percent") is None:
        return False
    floor: Any = None
    dyn = ((quota.get("routing") or {}).get("dynamic_budget") or {}).get("gpt-sol")
    if isinstance(dyn, dict):
        floor = dyn.get("dynamic_floor")
    if floor is None:
        floor = qf.get("gpt_pro_weekly_min_remaining_percent", 10.0)
    if float(weekly["remaining_percent"]) <= float(floor):
        return False
    if five_h is not None and five_h.get("remaining_percent") is not None:
        if float(five_h["remaining_percent"]) <= h5_min:
            return False
    return True


def _orca_agent_send(session_id: str, text: str) -> dict[str, Any]:
    """原地给该聊发一条消息（不切模型、不切账号）。"""
    return _run_json([resolve_orca_bin(), "agent", "send", session_id, text, "--json"], timeout=60)


DEFAULT_PLAN_TIERS: dict[str, dict[str, Any]] = {
    "20x": {
        "allow_upgrade": True,
        "scope": "all",
        "before_reset_hours": 36.0,
        "min_weekly_percent": 40.0,
        "min_5h_percent": 20.0,
        "allow_direct_reset_sprint": True,
    },
    "5x": {
        "allow_upgrade": True,
        "scope": "selective_by_time",
        "before_reset_hours": 24.0,
        "min_weekly_percent": 50.0,
        "min_5h_percent": 25.0,
        "allow_direct_reset_sprint": False,
    },
    "standard": {
        "allow_upgrade": False,
        "scope": "disabled",
    },
}

REMINDER_STAGE_LABELS: dict[str, str] = {
    "t24h": "[T-24h 提前提醒]",
    "t12h": "[T-12h 晚间提醒]",
    "sprint_early": "[冲刺提前提醒]",
}


def _resolve_tz(tz_name: str = "Asia/Shanghai"):
    name = str(tz_name or "Asia/Shanghai").strip()
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        if name == "Asia/Shanghai":
            return timezone(timedelta(hours=8))
        return timezone.utc


def _parse_hhmm(value: str, fallback_min: int) -> int:
    raw = str(value or "").strip()
    if ":" not in raw:
        return fallback_min
    try:
        h_s, m_s = raw.split(":", 1)
        h, m = int(h_s), int(m_s)
        if 0 <= h <= 23 and 0 <= m <= 59:
            return h * 60 + m
    except (TypeError, ValueError):
        pass
    return fallback_min


def is_in_quiet_hours(
    now_dt: datetime,
    quiet_start: str = "23:00",
    quiet_end: str = "08:30",
    tz_name: str = "Asia/Shanghai",
) -> bool:
    """判断给定时间是否处于静默作息时段（默认 23:00–08:30 Asia/Shanghai）。"""
    tz = _resolve_tz(tz_name)
    aware = now_dt if now_dt.tzinfo is not None else now_dt.replace(tzinfo=timezone.utc)
    local_dt = aware.astimezone(tz)
    cur_min = local_dt.hour * 60 + local_dt.minute
    start_min = _parse_hhmm(quiet_start, 23 * 60)
    end_min = _parse_hhmm(quiet_end, 8 * 60 + 30)
    if start_min == end_min:
        return False
    if start_min > end_min:
        return cur_min >= start_min or cur_min < end_min
    return start_min <= cur_min < end_min


def resolve_reminder_stage(
    hours_to_reset: float | None,
    advance_hours: tuple[float, ...] | list[float] = (24, 12),
    min_hours: float = 4.0,
    *,
    sprint_active: bool = False,
) -> str | None:
    """根据距重置剩余小时返回双阶段提醒标签：`"t24h"` / `"t12h"` / `"sprint_early"` / `None`。"""
    if hours_to_reset is None:
        return None
    try:
        h = float(hours_to_reset)
        min_h = float(min_hours)
    except (TypeError, ValueError):
        return None
    if h < min_h:
        return None
    adv = sorted(
        {float(x) for x in (advance_hours or (24, 12)) if float(x) > 0},
        reverse=True,
    )
    if not adv:
        adv = [24.0, 12.0]
    hi = adv[0]
    lo = adv[-1]
    upper = hi + 4.0
    mid = (hi + lo) / 2.0 if len(adv) >= 2 else min_h

    def _fmt_stage(val: float) -> str:
        num = int(val) if float(val).is_integer() else val
        return f"t{num}h"

    if h > upper:
        if sprint_active and h <= 48.0:
            return "sprint_early"
        return None
    if len(adv) >= 2 and h >= mid:
        return _fmt_stage(hi)
    return _fmt_stage(lo)


def infer_plan_tier(provider: str, entry: dict[str, Any] | None, config: dict[str, Any] | None = None) -> str:
    """将账号套餐归一化为三档：`20x` / `5x` / `standard`（默认保守禁升顶配）。"""
    prov = str(provider or "").strip().lower()
    policy = (config or {}).get("premium_upgrade_policy") if isinstance((config or {}).get("premium_upgrade_policy"), dict) else {}
    overrides = policy.get("account_tier_overrides") if isinstance(policy.get("account_tier_overrides"), dict) else {}
    ov = str(overrides.get(prov) or overrides.get(provider) or "").strip().lower()
    if ov in ("20x", "5x", "standard"):
        return ov

    raw = ""
    if isinstance(entry, dict):
        raw = str(entry.get("tier") or entry.get("plan") or "").strip().lower()

    if prov == "gemini-neon":
        if raw in ("20x", "ultra-20x"):
            return "20x"
        if raw in ("5x", "ultra-5x", "ultra"):
            return "5x"
        return "standard"
    if prov == "gpt-sol":
        if raw in ("pro", "pro-20x", "20x"):
            return "20x"
        if raw in ("5x", "5x-pro", "pro-5x"):
            return "5x"
        return "standard"
    return "standard"


def evaluate_premium_upgrade(
    quota: dict[str, Any],
    config: dict[str, Any],
    model_chats: dict[str, Any],
    state: dict[str, Any],
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """0-Token 判定第二层 `0.🧭主控` 是否满足「按套餐三档（20x / 5x / standard）」升顶配条件。

    - `20x`（GPT 20x Pro / Gemini 20x）：精确直接重置冲刺或重置前 `<=36h` 且周余 `>=40%`（5h `>=20%`），可全量升配 `astra`/`carbon`；
    - `5x`（GPT 5x Pro / Gemini 5x Ultra）：更严门槛（`<=24h` / 周余 `>=50%` / 5h `>=25%`），`scope = selective_by_time`；
    - `standard`（GPT `plus`/`free`；Gemini `consumer`/`2x`/`1x`/`free`/空）：`allow_upgrade = False`，一律禁升顶配。
    """
    policy = config.get("premium_upgrade_policy") if isinstance(config.get("premium_upgrade_policy"), dict) else {}
    mode = str(policy.get("mode") or "off").strip().lower()
    if mode not in ("suggest", "auto"):
        return {"mode": mode, "auto_switchable": [], "needs_owner_items": [], "notified_keys": [], "skipped": []}

    rs = policy.get("reminder_schedule") if isinstance(policy.get("reminder_schedule"), dict) else None
    use_reminder_schedule = rs is not None
    rs_tz = str((rs or {}).get("timezone") or "Asia/Shanghai")
    rs_quiet_start = str((rs or {}).get("quiet_hours_start") or "23:00")
    rs_quiet_end = str((rs or {}).get("quiet_hours_end") or "08:30")
    rs_advance = (rs or {}).get("advance_hours") or (24, 12)
    rs_min_hours = float((rs or {}).get("min_hours_to_notify", 4.0))

    configured_tiers = policy.get("plan_tiers") if isinstance(policy.get("plan_tiers"), dict) else {}

    def _tier_cfg(tier_name: str) -> dict[str, Any]:
        base = dict(DEFAULT_PLAN_TIERS.get(tier_name, DEFAULT_PLAN_TIERS["standard"]))
        override = configured_tiers.get(tier_name)
        if isinstance(override, dict):
            base.update(override)
        return base

    ref = now or utc_now()
    ref_iso = ref.strftime("%Y-%m-%dT%H:%M:%SZ")
    routing = quota.get("routing") or {}
    decision = routing.get("decision") or {}
    dynamic_budget = routing.get("dynamic_budget") or {}
    sprint_active = bool(dynamic_budget.get("sprint_active") or decision.get("sprint_active"))
    sprint_provider = dynamic_budget.get("sprint_provider") or decision.get("sprint_provider")
    simultaneous_reset = bool(
        dynamic_budget.get("simultaneous_reset")
        or decision.get("simultaneous_reset")
        or str(sprint_provider or "").strip().lower() == "both"
    )
    db_cfg = config.get("dynamic_budget") if isinstance(config.get("dynamic_budget"), dict) else {}
    auto_sprint_countdown_hours = float(db_cfg.get("auto_sprint_countdown_hours", 12.0))
    sprint_floor = float(db_cfg.get("sprint_floor_percent", 1.0))
    checkpoints = policy.get("final_sprint_checkpoints_hours", [6, 3])

    entries = quota.get("entries") or []
    rp = config.get("routing_policy") or {}
    h5_min = float(rp.get("short_window_min_remaining_percent", 2.0))
    by_sid = {c["session_id"]: c for c in (model_chats.get("chats") or [])}
    exempt_switch_sids = {str(x) for x in ((config.get("chat_switch") or {}).get("exempt_sessions") or [])}
    notified = state.setdefault("premium_upgrade_notified", {})
    if not isinstance(notified, dict):
        notified = {}
        state["premium_upgrade_notified"] = notified

    vendor_locked_map = build_vendor_locked_analysis_map(config)
    analysis_entries: list[tuple[str, str, dict[str, Any], str | None]] = []
    seen_analysis_sids: set[str] = set()
    for sid, (bot_name, locked_vendor) in vendor_locked_map.items():
        if sid in exempt_switch_sids or sid in seen_analysis_sids:
            continue
        chat = by_sid.get(sid)
        if chat is None or chat.get("busy") or is_manual_claude_chat(chat):
            continue
        analysis_entries.append((bot_name, sid, chat, locked_vendor))
        seen_analysis_sids.add(sid)
    for bot_name, rec in (config.get("analysis_chats") or {}).items():
        if not isinstance(rec, dict):
            continue
        sid = str(rec.get("session_id") or "").strip()
        if not sid or sid in exempt_switch_sids or sid in seen_analysis_sids:
            continue
        chat = by_sid.get(sid)
        if chat is None or chat.get("busy") or is_manual_claude_chat(chat):
            continue
        analysis_entries.append((bot_name, sid, chat, vendor_locked_map.get(sid, (None, None))[1]))
        seen_analysis_sids.add(sid)

    auto_switchable: list[dict[str, Any]] = []
    needs_owner_items: list[dict[str, Any]] = []
    notified_keys: list[str] = []
    skipped: list[dict[str, Any]] = []

    def _gate_suggest_reminder(provider: str, hours: float | None, is_sprint: bool) -> tuple[bool, str | None]:
        """若启用 reminder_schedule，执行静默时段与双阶段提醒窗口过滤。"""
        if not use_reminder_schedule:
            return True, None
        if is_in_quiet_hours(ref, quiet_start=rs_quiet_start, quiet_end=rs_quiet_end, tz_name=rs_tz):
            skipped.append({"provider": provider, "reason": "quiet_hours_deferred", "hours_to_reset": hours})
            return False, None
        stage = resolve_reminder_stage(hours, advance_hours=rs_advance, min_hours=rs_min_hours, sprint_active=is_sprint)
        if stage is None:
            skipped.append({"provider": provider, "reason": "outside_reminder_window", "hours_to_reset": hours})
            return False, None
        return True, stage

    def _hours_fallback(dyn: dict[str, Any], reset_at: str | None) -> float | None:
        h = dyn.get("hours_to_reset")
        if h is not None:
            try:
                return float(h)
            except (TypeError, ValueError):
                pass
        if not reset_at:
            return None
        try:
            dt = datetime.fromisoformat(str(reset_at).replace("Z", "+00:00"))
            return max(0.0, (dt - ref).total_seconds() / 3600.0)
        except Exception:
            return None

    # ---- GPT 侧：按 infer_plan_tier("gpt-sol") 匹配 plan_tiers（standard/plus 一律禁升 astra） ----
    gpt_weekly = next(
        (e for e in entries if e.get("provider") == "gpt-sol" and e.get("window") == "weekly" and sol_plan_allowed(e.get("plan"), config)),
        None,
    )
    gpt_5h = next(
        (e for e in entries if e.get("provider") == "gpt-sol" and e.get("window") == "5h" and sol_plan_allowed(e.get("plan"), config) and e.get("status") == "ok"),
        None,
    )
    gpt_dyn = dynamic_budget.get("gpt-sol") if isinstance(dynamic_budget.get("gpt-sol"), dict) else {}
    gpt_reset_at = str(
        gpt_dyn.get("effective_reset_at")
        or (gpt_weekly.get("reset_at") if gpt_weekly else None)
        or (dynamic_budget.get("sprint_reset_at") if sprint_provider == "gpt-sol" else None)
        or "unknown"
    )
    gpt_hours = _hours_fallback(gpt_dyn, None if gpt_reset_at == "unknown" else gpt_reset_at)
    gpt_weekly_rem = (
        float(gpt_weekly["remaining_percent"])
        if gpt_weekly is not None and gpt_weekly.get("remaining_percent") is not None
        else (float(gpt_dyn["remaining_percent"]) if gpt_dyn.get("remaining_percent") is not None else None)
    )
    gpt_5h_rem = float(gpt_5h["remaining_percent"]) if gpt_5h is not None and gpt_5h.get("remaining_percent") is not None else None
    gpt_target = str(policy.get("gpt_direct_reset_upgrade_model") or "astra").strip().lower()

    gpt_tier = infer_plan_tier("gpt-sol", gpt_weekly or gpt_5h, config)
    gpt_tcfg = _tier_cfg(gpt_tier)
    gpt_scope = str(gpt_tcfg.get("scope") or "all")
    gpt_before_hours = float(gpt_tcfg.get("before_reset_hours", policy.get("gpt_before_reset_hours", 36.0)))
    gpt_min_weekly = float(gpt_tcfg.get("min_weekly_percent", policy.get("gpt_before_reset_min_weekly_percent", 40.0)))
    gpt_min_5h = float(gpt_tcfg.get("min_5h_percent", h5_min))
    gpt_5h_ok = gpt_5h_rem is None or (gpt_5h_rem > h5_min and gpt_5h_rem >= gpt_min_5h)
    gpt_final_stage = final_sprint_stage(gpt_hours, checkpoints)
    gpt_final_ready = (
        gpt_final_stage is not None
        and gpt_weekly_rem is not None and gpt_weekly_rem > sprint_floor
        and gpt_5h_rem is not None and gpt_5h_rem > h5_min
    )

    # 向后兼容 gpt_upgrade_allowed_plans
    raw_allowed_plans = policy.get("gpt_upgrade_allowed_plans")
    allowed_gpt_plans = (
        {str(p).strip().lower() for p in raw_allowed_plans if str(p).strip()}
        if isinstance(raw_allowed_plans, list)
        else {"pro"}
    )
    gpt_plan = str((gpt_weekly or {}).get("plan") or (gpt_5h or {}).get("plan") or "").strip().lower()
    gpt_plan_allowed = (not allowed_gpt_plans) or (bool(gpt_plan) and gpt_plan in allowed_gpt_plans) or (gpt_tier == "5x" and bool(gpt_tcfg.get("allow_upgrade")))

    gpt_sprint_hit = sprint_active and sprint_provider in ("gpt-sol", "both")
    gpt_sprint_allowed = gpt_sprint_hit and bool(gpt_tcfg.get("allow_direct_reset_sprint", False))
    # P1-4: 12h 倒数免审自动直切仅对 20x 档生效；5x 档须走自身 before_reset_hours/min_weekly/min_5h 门槛；standard 禁升
    gpt_countdown_hit = bool(
        gpt_tier == "20x"
        and (
            bool(gpt_dyn.get("countdown_auto_sprint"))
            or (gpt_hours is not None and 0.0 < gpt_hours <= auto_sprint_countdown_hours)
        )
        and gpt_weekly_rem is not None
        and gpt_weekly_rem > sprint_floor
        and (gpt_5h_rem is None or gpt_5h_rem > h5_min)
    )
    gpt_window_hit = (
        gpt_hours is not None
        and 0 < gpt_hours <= gpt_before_hours
        and gpt_weekly_rem is not None
        and gpt_weekly_rem >= gpt_min_weekly
        and gpt_5h_ok
    )
    if (
        gpt_tier != "standard"
        and bool(gpt_tcfg.get("allow_upgrade", False))
        and gpt_plan_allowed
        and (gpt_final_ready if gpt_final_stage is not None else (gpt_sprint_allowed or gpt_countdown_hit or gpt_window_hit))
        and gpt_target
    ):
        eligible_gpt = [
            (b, sid, chat)
            for b, sid, chat, locked_vendor in analysis_entries
            if preset_allowed_for_vendor(gpt_target, locked_vendor)
            and (gpt_final_stage is None or (locked_vendor == "codex" and chat.get("family") == "gpt"))
            and gpt_target not in str(chat.get("model") or "").lower()
            and gpt_target not in str(chat.get("model_short") or "").lower()
        ]
        selective_note = "（5x 档：按时间与重活选择性切用，不要全量常驻）" if gpt_scope == "selective_by_time" else ""
        if eligible_gpt:
            if mode == "auto" or gpt_countdown_hit or gpt_final_ready:
                trigger_text = (
                    f"倒数 {gpt_hours:.1f}h <= {auto_sprint_countdown_hours:g}h 自动冲刺"
                    if (gpt_countdown_hit and gpt_hours is not None)
                    else ("直接重置冲刺" if gpt_sprint_allowed else f"距重置 {gpt_hours:.1f}h 周余 {gpt_weekly_rem:.1f}%")
                )
                for b, sid, chat in eligible_gpt:
                    auto_switchable.append({
                        "bot": b,
                        "session_id": sid,
                        "title": chat.get("title") or "",
                        "from_model": chat.get("model_short") or chat.get("model") or "",
                        "to_preset": gpt_target,
                        "busy": False,
                        "sprint": True,
                        "premium_upgrade": True,
                        "owner_approved": True,
                        "countdown_auto_sprint": bool(gpt_countdown_hit),
                        "plan_tier": gpt_tier,
                        "scope": gpt_scope,
                        "sprint_provider": "gpt-sol",
                        "sprint_reset_at": gpt_reset_at,
                        "final_sprint_checkpoint_hours": gpt_final_stage,
                        "sprint_event_id": dynamic_budget.get("sprint_event_id"),
                        "from_family": chat.get("family"),
                        "reason": (
                            f"顶配升档[{gpt_tier}/{gpt_scope}]"
                            f"{f'（T-{gpt_final_stage:g}h 复检补切）' if gpt_final_stage else '（倒数自动全切）' if gpt_countdown_hit else '（mode=auto）'}：GPT {trigger_text}，"
                            f"空闲主控自动升配至 {gpt_target}{selective_note}（重置后自动回落 Sol）"
                        ),
                    })
            else:
                allow_notify, stage = _gate_suggest_reminder("gpt-sol", gpt_hours, gpt_sprint_allowed)
                dedup_key = f"gpt-sol:{gpt_reset_at}:{gpt_target}:{stage}" if stage else f"gpt-sol:{gpt_reset_at}:{gpt_target}"
                if allow_notify and dedup_key not in notified:
                    stage_tag = f"{REMINDER_STAGE_LABELS.get(stage, f'[{stage}]')} " if stage else ""
                    bots_label = "、".join(b for b, _, _ in eligible_gpt)
                    trigger_desc = (
                        "GPT 直接重置冲刺"
                        if gpt_sprint_allowed
                        else f"GPT 距周重置 {gpt_hours:.1f}h（<= {gpt_before_hours:g}h）且周余 {gpt_weekly_rem:.1f}%（>= {gpt_min_weekly:g}%）"
                    )
                    rem_desc = f"周余 {gpt_weekly_rem:.1f}%" if gpt_weekly_rem is not None else "周余未知"
                    hrs_desc = f"距重置 {gpt_hours:.1f}h" if gpt_hours is not None else f"重置 {gpt_reset_at}"
                    item_gpt: dict[str, Any] = {
                        "category": "premium_upgrade_suggestion",
                        "provider": "gpt-sol",
                        "upgrade_model": gpt_target,
                        "plan_tier": gpt_tier,
                        "scope": gpt_scope,
                        "dedup_key": dedup_key,
                        "bot": "全服",
                        "session_id": "",
                        "affected_bots": [b for b, _, _ in eligible_gpt],
                        "affected_count": len(eligible_gpt),
                        "title": f"{stage_tag}顶配升档建议[{gpt_tier}]：{len(eligible_gpt)} 条 0.🧭主控可升 {gpt_target}（{trigger_desc}）",
                        "options": [f"全部升配至 {gpt_target}", "按重活选择性升配" if gpt_scope == "selective_by_time" else "保持常规主力不动"],
                        "reason": (
                            f"{stage_tag}{trigger_desc}（套餐档位 {gpt_tier}，实时 {rem_desc}，{hrs_desc}），"
                            f"当前有 {len(eligible_gpt)} 条空闲 0.🧭主控（{bots_label}）尚未在 {gpt_target}。"
                            f"{selective_note}建议升顶配吃满智力红利，重置后将自动回落常规主力（Neon/Sol）；本阶段仅提醒 1 次。"
                        ),
                    }
                    if stage:
                        item_gpt["reminder_stage"] = stage
                    needs_owner_items.append(item_gpt)
                    notified[dedup_key] = {"at": ref_iso, "provider": "gpt-sol", "upgrade_model": gpt_target, "plan_tier": gpt_tier, "scope": gpt_scope, "count": len(eligible_gpt), **({"stage": stage} if stage else {})}
                    notified_keys.append(dedup_key)

    # Final checks follow the Gemini reset independently of the currently selected provider.
    neon_dyn = dynamic_budget.get("gemini-neon") if isinstance(dynamic_budget.get("gemini-neon"), dict) else {}
    neon_reset_at = str(
        neon_dyn.get("effective_reset_at")
        or next((row.get("reset_at") for row in entries if row.get("provider") == "gemini-neon" and row.get("window") == "weekly"), None)
        or "unknown"
    )
    neon_hours = _hours_fallback(neon_dyn, None if neon_reset_at == "unknown" else neon_reset_at)
    gem_final_stage = final_sprint_stage(neon_hours, checkpoints)
    if not gpt_sprint_hit or simultaneous_reset or gem_final_stage is not None:
        neon_weekly = next(
            (e for e in entries if e.get("provider") == "gemini-neon" and e.get("window") == "weekly"),
            None,
        )
        neon_5h = next(
            (e for e in entries if e.get("provider") == "gemini-neon" and e.get("window") == "5h" and e.get("status") == "ok"),
            None,
        )
        neon_weekly_rem = (
            float(neon_weekly["remaining_percent"])
            if neon_weekly is not None and neon_weekly.get("remaining_percent") is not None
            else (float(neon_dyn["remaining_percent"]) if neon_dyn.get("remaining_percent") is not None else None)
        )
        neon_5h_rem = (
            float(neon_5h["remaining_percent"])
            if neon_5h is not None and neon_5h.get("remaining_percent") is not None
            else None
        )
        gem_final_ready = (
            gem_final_stage is not None
            and neon_weekly_rem is not None and neon_weekly_rem > sprint_floor
            and neon_5h_rem is not None and neon_5h_rem > h5_min
        )
        gem_tier = infer_plan_tier("gemini-neon", neon_weekly or neon_5h, config)
        gem_tcfg = _tier_cfg(gem_tier)
        gem_scope = str(gem_tcfg.get("scope") or "all")
        gem_before_hours = float(gem_tcfg.get("before_reset_hours", policy.get("gemini_before_reset_hours", 36.0)))
        gem_min_weekly = float(gem_tcfg.get("min_weekly_percent", policy.get("gemini_before_reset_min_weekly_percent", 40.0)))
        gem_min_5h = float(gem_tcfg.get("min_5h_percent", policy.get("gemini_before_reset_min_5h_percent", 20.0)))
        gem_target = str(policy.get("gemini_upgrade_model") or "carbon").strip().lower()
        # P1-4: 12h 倒数免审自动直切仅对 20x 档生效；5x 档须走自身 before_reset_hours/min_weekly/min_5h 门槛；standard 禁升
        gem_countdown_hit = bool(
            gem_tier == "20x"
            and (
                bool(neon_dyn.get("countdown_auto_sprint"))
                or (neon_hours is not None and 0.0 < neon_hours <= auto_sprint_countdown_hours)
            )
            and neon_weekly_rem is not None
            and neon_weekly_rem > sprint_floor
            and (neon_5h_rem is None or neon_5h_rem > h5_min)
        )
        gem_hit = (
            bool(gem_tcfg.get("allow_upgrade", False))
            and (
                gem_countdown_hit
                or (
                    neon_hours is not None
                    and 0 < neon_hours <= gem_before_hours
                    and neon_weekly_rem is not None
                    and neon_weekly_rem >= gem_min_weekly
                    and neon_5h_rem is not None
                    and neon_5h_rem >= gem_min_5h
                )
            )
        )
        gem_triggered = gem_final_ready if gem_final_stage is not None else (
            gem_hit and (not gpt_sprint_hit or simultaneous_reset)
        )
        if gem_tier != "standard" and gem_tcfg.get("allow_upgrade") and gem_triggered and gem_target:
            eligible_gem = [
                (b, sid, chat)
                for b, sid, chat, locked_vendor in analysis_entries
                if preset_allowed_for_vendor(gem_target, locked_vendor)
                and (gem_final_stage is None or (locked_vendor == "agy" and chat.get("family") == "gemini"))
                and (
                    locked_vendor == "agy"
                    or "neon" in (str(chat.get("model") or "").lower() + " " + str(chat.get("model_short") or "").lower())
                )
                and gem_target not in str(chat.get("model") or "").lower()
                and gem_target not in str(chat.get("model_short") or "").lower()
            ]
            selective_note = "（5x 档：按时间与重活选择性切用，不要全量常驻）" if gem_scope == "selective_by_time" else ""
            if eligible_gem:
                if mode == "auto" or gem_countdown_hit or gem_final_ready:
                    h5_desc = f"5h {neon_5h_rem:.1f}%" if neon_5h_rem is not None else "5h 未知"
                    hrs_desc = f"距重置 {neon_hours:.1f}h" if neon_hours is not None else "倒数冲刺"
                    for b, sid, chat in eligible_gem:
                        auto_switchable.append({
                            "bot": b,
                            "session_id": sid,
                            "title": chat.get("title") or "",
                            "from_model": chat.get("model_short") or chat.get("model") or "",
                            "to_preset": gem_target,
                            "busy": False,
                            "sprint": True,
                            "premium_upgrade": True,
                            "owner_approved": True,
                            "countdown_auto_sprint": bool(gem_countdown_hit),
                            "plan_tier": gem_tier,
                            "scope": gem_scope,
                            "sprint_provider": "gemini-neon",
                            "sprint_reset_at": neon_reset_at,
                            "final_sprint_checkpoint_hours": gem_final_stage,
                            "sprint_event_id": dynamic_budget.get("sprint_event_id"),
                            "from_family": chat.get("family"),
                            "reason": (
                                f"顶配升档[{gem_tier}/{gem_scope}]"
                                f"{f'（T-{gem_final_stage:g}h 复检补切）' if gem_final_stage else '（倒数自动全切）' if gem_countdown_hit else '（mode=auto）'}：Gemini {hrs_desc}、周余 {neon_weekly_rem:.1f}%、{h5_desc}，"
                                f"空闲主控自动升配至 {gem_target}{selective_note}（重置后自动回落 Neon）"
                            ),
                        })
                else:
                    gem_sprint_hit = sprint_active and sprint_provider in ("gemini-neon", "both")
                    allow_notify, stage = _gate_suggest_reminder("gemini-neon", neon_hours, gem_sprint_hit)
                    dedup_key = f"gemini-neon:{neon_reset_at}:{gem_target}:{stage}" if stage else f"gemini-neon:{neon_reset_at}:{gem_target}"
                    if allow_notify and dedup_key not in notified:
                        stage_tag = f"{REMINDER_STAGE_LABELS.get(stage, f'[{stage}]')} " if stage else ""
                        bots_label = "、".join(b for b, _, _ in eligible_gem)
                        item_gem: dict[str, Any] = {
                            "category": "premium_upgrade_suggestion",
                            "provider": "gemini-neon",
                            "upgrade_model": gem_target,
                            "plan_tier": gem_tier,
                            "scope": gem_scope,
                            "dedup_key": dedup_key,
                            "bot": "全服",
                            "session_id": "",
                            "affected_bots": [b for b, _, _ in eligible_gem],
                            "affected_count": len(eligible_gem),
                            "title": f"{stage_tag}顶配升档建议[{gem_tier}]：{len(eligible_gem)} 条 0.🧭主控可升 {gem_target}（Gemini 距重置 {neon_hours:.1f}h 周余 {neon_weekly_rem:.1f}%）",
                            "options": [f"全部升配至 {gem_target}", "按重活选择性升配" if gem_scope == "selective_by_time" else "保持 Neon 不动"],
                            "reason": (
                                f"{stage_tag}Gemini 距周重置 {neon_hours:.1f}h（<= {gem_before_hours:g}h）、周余 {neon_weekly_rem:.1f}%（>= {gem_min_weekly:g}%）、"
                                f"5h {neon_5h_rem:.1f}%（>= {gem_min_5h:g}%）（套餐档位 {gem_tier}），当前有 {len(eligible_gem)} 条空闲 0.🧭主控（{bots_label}）在 Neon。"
                                f"{selective_note}建议升配至 {gem_target} 吃满智力红利，重置后将自动回落常规主力（Neon/Sol）；本阶段仅提醒 1 次。"
                            ),
                        }
                        if stage:
                            item_gem["reminder_stage"] = stage
                        needs_owner_items.append(item_gem)
                        notified[dedup_key] = {"at": ref_iso, "provider": "gemini-neon", "upgrade_model": gem_target, "plan_tier": gem_tier, "scope": gem_scope, "count": len(eligible_gem), **({"stage": stage} if stage else {})}
                        notified_keys.append(dedup_key)

    return {
        "mode": mode,
        "auto_switchable": auto_switchable,
        "needs_owner_items": needs_owner_items,
        "notified_keys": notified_keys,
        "skipped": skipped,
    }


def classify_patrol(
    *,
    quota: dict[str, Any],
    supervise: dict[str, Any],
    model_chats: dict[str, Any],
    failed_queues: dict[str, Any],
    state: dict[str, Any],
    config: dict[str, Any],
    now: datetime | None = None,
    reset_signals: Any = None,
    automations: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Classify all detected issues into auto_switchable, auto_clearable_queues, and needs_owner_items."""
    ref = now or utc_now()
    ref_iso = ref.strftime("%Y-%m-%dT%H:%M:%SZ")
    routing = quota.get("routing") or {}
    decision = routing.get("decision") or {}
    route_ok = decision.get("status") == "ok"
    target_provider = decision.get("provider") if route_ok else None
    target_preset = (
        "neon" if target_provider == "gemini-neon" else ("sol" if target_provider == "gpt-sol" else None)
    )
    dynamic_budget = routing.get("dynamic_budget") or {}
    sprint_active = bool(dynamic_budget.get("sprint_active") or decision.get("sprint_active"))
    sprint_provider = dynamic_budget.get("sprint_provider") or decision.get("sprint_provider")
    sprint_preset = "sol" if sprint_provider == "gpt-sol" else ("neon" if sprint_provider == "gemini-neon" else None)
    sprint_family = PRESET_FAMILY.get(sprint_preset or "")

    by_sid = {c["session_id"]: c for c in (model_chats.get("chats") or [])}
    home_sids = {
        str(sid) for sid, chat in by_sid.items()
        if chat.get("is_home", chat.get("title") == "Home")
    }
    home_sids.update(
        str(issue.get("chat_id") or issue.get("session_id") or "")
        for issue in supervise.get("issues") or [] if issue.get("is_home")
    )
    exempt_switch_sids = {str(x) for x in ((config.get("chat_switch") or {}).get("exempt_sessions") or [])}
    # P0-2: 提前构建底座锁定映射，任何 auto_switchable 入队前均须校验 preset_allowed_for_vendor()
    vendor_locked_map = build_vendor_locked_analysis_map(config)
    managed_sids = set(vendor_locked_map)
    for rec in (config.get("analysis_chats") or {}).values():
        if isinstance(rec, dict) and rec.get("session_id"):
            managed_sids.add(str(rec["session_id"]).strip())
    for sid, chat in by_sid.items():
        if chat.get("is_home", chat.get("title") == "Home") or chat.get("automations"):
            managed_sids.add(sid)
    for auto in automations or []:
        bot_meta = auto.get("bot") or {}
        if auto.get("enabled") and bot_meta.get("runsIn") != "new":
            sid = str((bot_meta.get("chat") or {}).get("sessionId") or "").strip()
            if sid:
                managed_sids.add(sid)
    auto_switchable: list[dict[str, Any]] = []
    auto_retryable: list[dict[str, Any]] = []
    skipped_soon_automation_retry: list[dict[str, Any]] = []
    auto_clearable_queues: list[dict[str, Any]] = []
    auto_resend_queue: list[dict[str, Any]] = []
    needs_owner_items: list[dict[str, Any]] = []
    seen_sids: set[str] = set()

    def _can_switch(sid: str) -> bool:
        # Group seats have their own same-agent restriction below.
        return sid not in exempt_switch_sids and (sid in managed_sids or sid.startswith("bot-group-"))

    def _enqueue_switch(item: dict[str, Any]) -> bool:
        s_id = str(item.get("session_id") or "").strip()
        if not _can_switch(s_id):
            return False
        locked_v = vendor_locked_map.get(s_id, (None, None))[1]
        to_p = item.get("to_preset")
        if locked_v and not preset_allowed_for_vendor(to_p, locked_v):
            needs_owner_items.append({
                "category": "vendor_locked_cross_switch_blocked",
                "bot": item.get("bot"),
                "session_id": s_id,
                "title": item.get("title"),
                "model": item.get("from_model"),
                "locked_vendor": locked_v,
                "blocked_to_preset": to_p,
                "reason": (
                    f"底座锁定主控（vendor={locked_v}）严禁跨底座自动切至 {to_p}：{item.get('reason') or ''}。"
                    "请老大确认是否保留在原底座或人工处理。"
                ),
            })
            return False
        auto_switchable.append(item)
        return True

    # 0. 周余量突增（>= surge_reset_delta_percent）-> 手动用了重置卡/发生重置，立刻解掉对应 provider 的救援冷却
    quota_surges = _owner_payload(quota.get("quota_surges"))
    cleared_cooldown_sessions: list[str] = []
    if quota_surges:
        surged_families = {PROVIDER_FAMILY.get(str(s.get("provider"))) for s in quota_surges} - {None}
        rescued = state.get("rescued") if isinstance(state.get("rescued"), dict) else {}
        group_alerts = state.get("group_cross_agent_alerts") if isinstance(state.get("group_cross_agent_alerts"), dict) else {}
        for chat in model_chats.get("chats") or []:
            sid = chat.get("session_id")
            if chat.get("family") in surged_families:
                if sid in rescued:
                    rescued.pop(sid, None)
                    cleared_cooldown_sessions.append(sid)
                for k in [
                    k for k, v in group_alerts.items()
                    if k == sid or (isinstance(v, dict) and v.get("session_id") == sid) or str(k).startswith(f"{sid}:")
                ]:
                    group_alerts.pop(k, None)
        stranded_alerts = (
            state.get("runs_in_new_stranded_alerts")
            if isinstance(state.get("runs_in_new_stranded_alerts"), dict)
            else {}
        )
        for k in list(stranded_alerts.keys()):
            v = stranded_alerts.get(k)
            if not isinstance(v, dict):
                stranded_alerts.pop(k, None)
                continue
            cur_ag = str(v.get("current_agent") or "").lower()
            to_p = str(v.get("to_preset") or "").lower()
            fam = scan_model_chats.classify_family(cur_ag, "")
            target_fam = "gemini" if to_p == "neon" else ("gpt" if to_p == "sol" else "")
            if fam in surged_families or target_fam in surged_families:
                stranded_alerts.pop(k, None)
        state["last_surge_cleared_at"] = ref_iso

    # 1. Process supervise_bots failures (model/quota failures)
    for issue in supervise.get("issues") or []:
        kind = str(issue.get("kind") or "")
        sid = str(issue.get("chat_id") or issue.get("session_id") or "").strip()
        if sid in exempt_switch_sids:
            continue
        bot = str(issue.get("bot") or issue.get("workspace") or "")
        title = str(issue.get("title") or sid[:8])
        if kind != "model_or_quota_failure" or not sid:
            continue
        snippet = str(issue.get("snippet") or issue.get("lastSaid") or issue.get("reason") or "")
        if (issue.get("error_source") == "trailing_error_entry"
                and supervise_bots.is_codex_safety_check(snippet)):
            seen_sids.add(sid)
            fingerprint = hashlib.sha256(json.dumps(
                [sid, snippet, issue.get("last_activity_at")], ensure_ascii=False
            ).encode("utf-8")).hexdigest()
            if (state.get("safety_check_alerts") or {}).get(sid) != fingerprint:
                needs_owner_items.append({
                    "category": "codex_safety_check", "bot": bot, "session_id": sid,
                    "title": title, "snippet": snippet[:260], "fingerprint": fingerprint,
                    "reason": "Codex 安全检查中止了回复，需要人工检查原请求。",
                })
            continue
        if in_cooldown(state, sid, ref):
            continue
        seen_sids.add(sid)
        chat = by_sid.get(sid)
        model_l = str((chat or {}).get("model") or "").lower()
        agent_l = str((chat or {}).get("agent") or "").lower()
        snippet = str(issue.get("snippet") or issue.get("lastSaid") or issue.get("reason") or "")
        error_source = str(issue.get("error_source") or "").strip()
        # 尾部错误实读（orca agent read 最后一条停在 kind == "error"）：lastSaid 仍是旧成功回复，
        # 以前这一整类（429 / code:6004 / 503 / rate_limit_error）全被静默漏报。
        trailing_tail = error_source == "trailing_error_entry"
        issue_extra: dict[str, Any] = {"error_source": error_source} if error_source else {}
        if trailing_tail:
            issue_extra["snippet"] = snippet[:260]

        if chat is None and issue.get("is_home"):
            managed_sids.add(sid)
        if not _can_switch(sid):
            needs_owner_items.append({
                "category": "manual_chat_model_failure",
                "bot": bot,
                "session_id": sid,
                "title": title,
                "model": (chat or {}).get("model_short") or model_l or agent_l,
                "reason": f"独立会话保留原模型，请人工处理失败：{snippet[:140]}",
                **issue_extra,
            })
            continue

        if any(k in model_l for k in PROTECTED_MODELS):
            needs_owner_items.append({
                "category": "protected_model_failure",
                "bot": bot,
                "session_id": sid,
                "title": title,
                "model": (chat or {}).get("model_short") or model_l,
                "reason": f"受保护/主人指定模型出错，禁止自动改切：{snippet[:140]}",
                **issue_extra,
            })
            continue

        # ---- Antigravity Cloud Code 瞬时 503（unknown model key）通用两级轻兜底 --------------
        if (
            str(issue.get("failure_subtype") or "") == "agy_transient_model_key"
            or supervise_bots.is_agy_transient_model_key_error(snippet)
        ):
            agy_ok = agy_usage_ok(quota)
            autos = automations if automations is not None else _load_automations()
            automation_delta = automation_binding_next_run_seconds(autos, sid, ref)
            retried_before = agy_503_retry_recent(state, sid, ref)
            busy = bool((chat or {}).get("busy"))
            last_at = issue.get("last_activity_at")
            if last_at is None:
                last_at = (chat or {}).get("updated_at")
            idle_seconds = seconds_since_timestamp(last_at, ref)
            agy_extra: dict[str, Any] = dict(issue_extra)
            agy_extra["failure_subtype"] = "agy_transient_model_key"

            if automation_delta is not None and automation_delta <= AUTOMATION_RETRY_GATE_SECONDS:
                # 通用自动化防重推门控：该聊绑定的启用定时任务 <=30m 内就要正点触发，
                # 绝不刚推完马上撞正点定时双跑（既覆盖 Alpha 1.🧠 的 :45 窗又全服通用）。
                skipped_soon_automation_retry.append({
                    "bot": bot,
                    "session_id": sid,
                    "title": title,
                    "next_run_in_seconds": round(automation_delta, 1),
                    "reason": (
                        f"AGY 瞬时 503 但该聊绑定的启用定时任务距下次触发仅 {round(automation_delta, 1)}s"
                        f"（<= {int(AUTOMATION_RETRY_GATE_SECONDS)}s），跳过原地补推等正点自动化。"
                    ),
                    **agy_extra,
                })
                seen_sids.add(sid)
                continue

            if busy or (idle_seconds is not None and idle_seconds < AGY_503_MIN_ACTIVITY_SECONDS):
                # 正在跑 / 距上次活动不足 120s：503 瞬时抖动期内不秒撞，本轮静默等下一轮巡查。
                seen_sids.add(sid)
                continue

            if agy_ok and not retried_before:
                # 第 1 级：原地轻试 1 次，不切模型。
                auto_retryable.append({
                    "bot": bot,
                    "session_id": sid,
                    "title": title,
                    "model": (chat or {}).get("model_short") or agent_l or "unknown",
                    "mode": "in_place_retry",
                    "reason": (
                        "Antigravity Cloud Code 瞬时 503（unknown model key）：agy.usage 已恢复 ok、"
                        "距上次活动 >= 120s、2h 内未做过原地轻试、无 <=30m 正点定时冲突 -> "
                        "第 1 级原地轻推 1 次请其承接上一条待办，不切模型、不切 AGY 账号。"
                    ),
                    **agy_extra,
                })
                seen_sids.add(sid)
                continue

            if gpt_sol_available(quota, config):
                # 第 2 级：原地轻试已用过仍再败（或 agy.usage 仍失败），GPT Pro 可用 -> 原地切 sol 兜底（受底座锁保护）。
                _enqueue_switch({
                    "bot": bot,
                    "session_id": sid,
                    "title": title,
                    "from_model": (chat or {}).get("model_short") or agent_l or "unknown",
                    "to_preset": "sol",
                    "busy": busy,
                    "agy_503_level": 2,
                    "reason": (
                        "AGY 瞬时 503（unknown model key）第 2 级：原地轻试已用过仍再败 / agy.usage 仍失败，"
                        f"且 GPT Pro 当前可用（高于动态底线且 5h > 2%）-> 原地切 sol 兜底（{snippet[:80]}）"
                    ),
                    **agy_extra,
                })
                seen_sids.add(sid)
                continue

            needs_owner_items.append({
                "category": "agy_503_no_fallback",
                "bot": bot,
                "session_id": sid,
                "title": title,
                "model": (chat or {}).get("model_short") or agent_l or "unknown",
                "reason": (
                    "Antigravity Cloud Code 瞬时 503（unknown model key）第 2 级：原地轻试已用过仍再败 / "
                    "agy.usage 仍失败，且 GPT Pro 当前不可用（周余量低于动态底线或 5h <= 2%）。"
                    f"严格守红线不擅自强切、绝不切 AGY 账号，请老大拍板：{snippet[:130]}"
                ),
                **agy_extra,
            })
            seen_sids.add(sid)
            continue

        if recent_rescue_count_24h(state, sid, ref) >= 2:
            needs_owner_items.append({
                "category": "repeated_failure",
                "bot": bot,
                "session_id": sid,
                "title": title,
                "model": (chat or {}).get("model_short") or agent_l,
                "reason": f"24 小时内已自动救援 >=2 次仍失败，需人工排查：{snippet[:140]}",
                **issue_extra,
            })
            continue

        if "enoent" in snippet.lower() or "no such file" in snippet.lower():
            needs_owner_items.append({
                "category": "session_corrupted",
                "bot": bot,
                "session_id": sid,
                "title": title,
                "model": (chat or {}).get("model_short") or agent_l,
                "reason": f"底层会话文件缺失/损坏（ENOENT），需人工确认重建：{snippet[:140]}",
                **issue_extra,
            })
            continue

        # Quota / rate limit on Gemini or GPT
        if agent_l in ("antigravity", "codex"):
            if not route_ok or not target_preset:
                needs_owner_items.append({
                    "category": "both_quotas_below_threshold",
                    "bot": bot,
                    "session_id": sid,
                    "title": title,
                    "model": (chat or {}).get("model_short") or agent_l,
                    "reason": "Gemini 与 GPT Pro 周额度均低于阈值，无法自动切换，请老大拍板强行使用或切免费 lite。",
                    **issue_extra,
                })
                continue
            target_agent = "antigravity" if target_preset == "neon" else "codex"
            if agent_l == target_agent:
                # Same provider failed despite quota ok -> likely auth/network/unknown error -> ask owner
                last_activity_at = issue.get("last_activity_at")
                norm_snippet = _normalize_error_snippet(snippet)
                if _is_unknown_failure_alert_active(state, sid, norm_snippet, last_activity_at):
                    continue
                fp = _unknown_failure_fingerprint(sid, norm_snippet, last_activity_at)
                needs_owner_items.append({
                    "category": "same_provider_unknown_failure",
                    "bot": bot,
                    "session_id": sid,
                    "title": title,
                    "model": (chat or {}).get("model_short") or agent_l,
                    "reason": f"当前可用主力通道（{target_preset}）自身报错且并非跨通道额度枯竭，需核查：{snippet[:140]}",
                    "fingerprint": fp,
                    "last_activity_at": last_activity_at,
                    "error_snippet": norm_snippet,
                    **issue_extra,
                })
                continue
            _enqueue_switch({
                "bot": bot,
                "session_id": sid,
                "title": title,
                "from_model": (chat or {}).get("model_short") or agent_l,
                "to_preset": target_preset,
                "busy": bool((chat or {}).get("busy")),
                "reason": f"检测到额度/模型失败（{snippet[:90]}），按实时额度切换至 {target_preset}",
                **issue_extra,
            })
        else:
            if trailing_tail:
                # dsh / wb2api 429（code:6004 / rate_limit_error）等未约定模型出错：不再静默漏报，
                # 立刻进 needs_owner_items 唤醒 30m 巡查建 Needs you 卡片。
                needs_owner_items.append({
                    "category": "trailing_error_needs_owner",
                    "bot": bot,
                    "session_id": sid,
                    "title": title,
                    "model": (chat or {}).get("model_short") or agent_l or "unknown",
                    "reason": (
                        "尾部错误实读命中（orca agent read 最后一条停在 kind=error，不写进 lastSaid，"
                        f"以前全部漏报）：{snippet[:160]} —— 非 Neon/Sol 通道（dsh / wb2api 429 / "
                        "code:6004 / rate_limit_error 等未约定模型）不在自动互切规则内，请老大确认处置。"
                    ),
                    **issue_extra,
                })
            else:
                needs_owner_items.append({
                    "category": "non_routed_agent_failure",
                    "bot": bot,
                    "session_id": sid,
                    "title": title,
                    "model": (chat or {}).get("model_short") or agent_l,
                    "reason": f"非 Neon/Sol 聊天报错（不在自动互切范围内），需确认处置：{snippet[:140]}",
                })

    # 2. Check chats stranded on an exhausted/unavailable Gemini or GPT provider (including 5h window exhaustion)
    entries = quota.get("entries") or []
    neon_weekly = next((e for e in entries if e.get("provider") == "gemini-neon" and e.get("window") == "weekly"), None)
    neon_5h = next((e for e in entries if e.get("provider") == "gemini-neon" and e.get("window") == "5h" and e.get("status") == "ok"), None)
    gpt_weekly = next((e for e in entries if e.get("provider") == "gpt-sol" and e.get("window") == "weekly" and sol_plan_allowed(e.get("plan"), config)), None)
    gpt_5h = next((e for e in entries if e.get("provider") == "gpt-sol" and e.get("window") == "5h" and sol_plan_allowed(e.get("plan"), config) and e.get("status") == "ok"), None)
    qf = (config.get("diy") or {}).get("quota_fields") or {}
    rp = config.get("routing_policy") or {}
    neon_min = float(qf.get("neon_20x_weekly_min_remaining_percent", 10.0))
    gpt_min = float(qf.get("gpt_pro_weekly_min_remaining_percent", 10.0))
    h5_min = float(rp.get("short_window_min_remaining_percent", 2.0))
    # 周底线跟路由决策同口径：优先用 dynamic_budget 的动态底线（冲刺期底层 1%），缺省才回落静态阈值。
    _dyn_budget = routing.get("dynamic_budget") or {}
    _neon_dyn = _dyn_budget.get("gemini-neon") if isinstance(_dyn_budget.get("gemini-neon"), dict) else {}
    _gpt_dyn = _dyn_budget.get("gpt-sol") if isinstance(_dyn_budget.get("gpt-sol"), dict) else {}
    neon_floor = float(_neon_dyn["dynamic_floor"]) if _neon_dyn.get("dynamic_floor") is not None else neon_min
    gpt_floor = float(_gpt_dyn["dynamic_floor"]) if _gpt_dyn.get("dynamic_floor") is not None else gpt_min

    neon_5h_exhausted = neon_5h is not None and neon_5h.get("remaining_percent") is not None and float(neon_5h["remaining_percent"]) <= h5_min
    gpt_5h_exhausted = gpt_5h is not None and gpt_5h.get("remaining_percent") is not None and float(gpt_5h["remaining_percent"]) <= h5_min
    neon_exhausted = (
        (neon_weekly is not None and neon_weekly.get("remaining_percent") is not None and float(neon_weekly["remaining_percent"]) <= neon_floor)
        or neon_5h_exhausted
    )
    gpt_exhausted = (
        (gpt_weekly is not None and gpt_weekly.get("remaining_percent") is not None and float(gpt_weekly["remaining_percent"]) < gpt_floor)
        or gpt_5h_exhausted
    )
    neon_reason_detail = (
        f"Gemini 5h 窗口已耗尽（{neon_5h.get('remaining_percent')}% <= {h5_min:g}%）"
        if neon_5h_exhausted
        else f"Gemini 周余量已达阈值（{neon_weekly.get('remaining_percent') if neon_weekly else 'N/A'}%）"
    )
    gpt_reason_detail = (
        f"GPT Pro 5h 窗口已耗尽（{gpt_5h.get('remaining_percent')}% <= {h5_min:g}%）"
        if gpt_5h_exhausted
        else f"GPT Pro 周余量已低于阈值（{gpt_weekly.get('remaining_percent') if gpt_weekly else 'N/A'}%）"
    )

    for c in model_chats.get("chats") or []:
        sid = c["session_id"]
        if not _can_switch(sid):
            continue
        if sid in seen_sids or in_cooldown(state, sid, ref):
            continue
        if c["bot"] == "Router":
            continue
        fam = c.get("family")
        model_l = str(c.get("model") or "").lower()
        if any(k in model_l for k in PROTECTED_MODELS):
            continue
        locked_vendor = vendor_locked_map.get(sid, (None, None))[1]
        if locked_vendor:
            # 底座锁定固定分析聊（💎agy主控 / 🧭gpt主控）：绝不跨底座互切
            continue
        if fam == "gemini" and neon_exhausted:
            if target_preset == "sol":
                auto_switchable.append({
                    "bot": c["bot"],
                    "session_id": sid,
                    "title": c["title"],
                    "from_model": c.get("model_short"),
                    "to_preset": "sol",
                    "busy": bool(c.get("busy")),
                    "reason": f"{neon_reason_detail}，自动切往 GPT Pro Sol",
                })
                seen_sids.add(sid)
            else:
                needs_owner_items.append({
                    "category": "both_quotas_below_threshold",
                    "bot": c["bot"],
                    "session_id": sid,
                    "title": c["title"],
                    "model": c.get("model_short"),
                    "reason": f"{neon_reason_detail}且 GPT Pro 也不可用，无法自动切换，请老大拍板。",
                })
                seen_sids.add(sid)
        elif fam == "gpt" and gpt_exhausted:
            if target_preset == "neon":
                auto_switchable.append({
                    "bot": c["bot"],
                    "session_id": sid,
                    "title": c["title"],
                    "from_model": c.get("model_short"),
                    "to_preset": "neon",
                    "busy": bool(c.get("busy")),
                    "reason": f"{gpt_reason_detail}，自动切回 Gemini Neon",
                })
                seen_sids.add(sid)
            else:
                needs_owner_items.append({
                    "category": "both_quotas_below_threshold",
                    "bot": c["bot"],
                    "session_id": sid,
                    "title": c["title"],
                    "model": c.get("model_short"),
                    "reason": f"{gpt_reason_detail}且 Gemini 也不可用，无法自动切换，请老大拍板。",
                })
                seen_sids.add(sid)

    # 2b. 临近重置高余量 / 直接重置冲刺 顶配升档（Astra 6.3 / Carbon）
    #     先于常规冲刺切换执行：mode=auto 时直接把空闲 0.🧭主控 升至顶配并记入 seen_sids（避免先被 2c 切去 sol 再漏升）；
    #     mode=suggest 时仅按重置周期推 1 次 Needs you 建议，不阻断常规冲刺切 sol。
    prem_eval = evaluate_premium_upgrade(quota, config, model_chats, state, now=ref)
    for p_item in prem_eval.get("auto_switchable") or []:
        if p_item["session_id"] not in seen_sids:
            _enqueue_switch(p_item)
            seen_sids.add(p_item["session_id"])
    needs_owner_items.extend(prem_eval.get("needs_owner_items") or [])
    premium_notified_keys = list(prem_eval.get("notified_keys") or [])

    # 2c. 精确时间直接重置冲刺：空闲且不在冲刺目标家族的固定 0.🧭主控 分析聊原地切过去；
    #     冲刺/顶配窗口结束（重置落地）后若仍在 sprint_switched 中且不在常规主力模型（含 Astra/Carbon），原地切回常规主力并清空标记。
    sprint_switched = state.get("sprint_switched") if isinstance(state.get("sprint_switched"), dict) else {}
    if sprint_active and sprint_preset and sprint_family:
        for bot_name, rec in (config.get("analysis_chats") or {}).items():
            if not isinstance(rec, dict):
                continue
            sid = str(rec.get("session_id") or "").strip()
            if not sid or not _can_switch(sid) or sid in seen_sids:
                continue
            locked_vendor = vendor_locked_map.get(sid, (None, None))[1]
            if locked_vendor and not preset_allowed_for_vendor(sprint_preset, locked_vendor):
                continue
            chat = by_sid.get(sid)
            if chat is None or chat.get("family") == sprint_family or is_manual_claude_chat(chat):
                continue
            if chat.get("busy") or in_cooldown(state, sid, ref):
                continue
            auto_switchable.append({
                "bot": bot_name,
                "session_id": sid,
                "title": chat.get("title") or rec.get("title") or "",
                "from_model": chat.get("model_short") or chat.get("model") or "",
                "to_preset": sprint_preset,
                "busy": False,
                "sprint": True,
                "sprint_provider": sprint_provider,
                "sprint_event_id": dynamic_budget.get("sprint_event_id"),
                "from_family": chat.get("family"),
                "reason": (
                    f"精确时间直接重置冲刺（{sprint_provider} 重置 "
                    f"{dynamic_budget.get('sprint_reset_at') or 'n/a'}），固定分析聊原地切往 {sprint_preset} 抢先冲刺用完"
                ),
            })
            seen_sids.add(sid)
    cleared_sprint_sessions: list[str] = []
    observed_reset_sessions: list[str] = []
    if (config.get("premium_upgrade_policy") or {}).get("auto_restore_after_reset", True):
        for sid, info in sprint_switched.items():
            if not _can_switch(sid) or sid in seen_sids or not isinstance(info, dict):
                continue
            chat = by_sid.get(sid)
            if not chat or is_manual_claude_chat(chat):
                continue
            manual_until = parse_reset_time(info.get("manual_sprint_until"))
            if manual_until and manual_until > ref:
                continue

            locked_vendor = vendor_locked_map.get(sid, (None, None))[1]
            provider = info.get("sprint_provider")
            planned_reset = parse_reset_time(info.get("sprint_reset_at"))
            if locked_vendor and provider in PROVIDER_FAMILY and planned_reset:
                # A switch in one provider's window must not wait for the other provider's sprint to end.
                provider_budget = dynamic_budget.get(provider) or {}
                current_reset = parse_reset_time(provider_budget.get("effective_reset_at"))
                switched_at = parse_reset_time(info.get("switched_at"))
                reset_observed = bool(info.get("reset_observed_at")) or any(s.get("provider") == provider for s in quota_surges)
                reset_observed = reset_observed or bool(switched_at and any(
                    signal.get("provider") == provider
                    and (signal.get("classification") or {}).get("clears_sprints")
                    and (parse_reset_time(signal.get("updated_at")) or switched_at) > switched_at
                    for signal in reset_signal_engine.iter_signals(reset_signals)
                ))
                if not reset_observed and not (current_reset and ref >= planned_reset and current_reset > planned_reset):
                    continue
                if reset_observed and not info.get("reset_observed_at"):
                    info["reset_observed_at"] = ref_iso
                    observed_reset_sessions.append(sid)
            elif sprint_active or not target_preset:
                continue  # Backward compatibility for undated sprint records.

            if chat.get("busy"):
                continue
            restore_preset = VENDOR_REGULAR_PRESET.get(locked_vendor, target_preset)
            cur_model_text = f"{chat.get('model') or ''} {chat.get('model_short') or ''}".lower()
            if chat.get("family") == PRESET_FAMILY.get(restore_preset) and restore_preset in cur_model_text:
                cleared_sprint_sessions.append(sid)
                continue
            if locked_vendor and not any(p in cur_model_text for p in ("astra", "carbon")):
                continue
            _enqueue_switch({
                "bot": info.get("bot") or chat.get("bot"),
                "session_id": sid,
                "title": chat.get("title") or "",
                "from_model": chat.get("model_short") or chat.get("model") or "",
                "to_preset": restore_preset,
                "busy": False,
                "restore_sprint": True,
                "from_family": chat.get("family"),
                "reason": f"冲刺/顶配窗口结束（重置已落地），原地回落常规主力 {restore_preset}",
            })
            seen_sids.add(sid)
    for sid in cleared_sprint_sessions:
        sprint_switched.pop(sid, None)

    # 3. Check stuck failed queued messages (P0-6: 正向校验受管身份，绝不误清手动独立聊排队卡)
    for row in failed_queues.get("chats") or []:
        sid = row["session_id"]
        cards = row.get("cards") or []
        is_managed_queue = (sid in managed_sids) or sid.startswith("bot-group-")
        if not is_managed_queue or sid in exempt_switch_sids:
            if cards and sid not in seen_sids:
                needs_owner_items.append({
                    "category": "manual_chat_failed_queue",
                    "bot": row["bot"],
                    "session_id": sid,
                    "title": row["title"],
                    "reason": "非受管/手动独立会话的失败排队消息豁免自动清理，需人工处理。",
                })
            continue
        reasons = [str(c.get("reason") or "") for c in cards]
        kinds = [str(c.get("kind") or "") for c in cards]
        # Known transient auth/network unreachable or usage limit cards -> auto-clearable (and if quota-driven, switch handles it)
        all_known_transient = all(
            any(k in (r.lower() + " " + kd.lower()) for k in ("antigravityauthunreachable", "couldn't reach google", "usage limit", "rate limit", "429", "用量上限"))
            for r, kd in zip(reasons, kinds)
        )
        # 老大规则（item 428）：startFailed（Antigravity/DeepSeek couldn't start）默认清卡 + 原样重发；
        # 同一会话连续 3 次失败才升级给老大（考虑自动切 dsh，dsh 同理）。
        all_start_failed = bool(cards) and all("couldn't start" in (r or "").lower() for r in reasons)
        if all_start_failed:
            n_prev = startfail_resend_count(state, sid, ref)
            if n_prev < STARTFAIL_RESEND_MAX:
                auto_resend_queue.append({
                    "bot": row["bot"],
                    "session_id": sid,
                    "title": row["title"],
                    "failed_count": row["failed_count"],
                    "reasons": reasons[:3],
                    "attempt": n_prev + 1,
                    "max_attempts": STARTFAIL_RESEND_MAX,
                })
            else:
                needs_owner_items.append({
                    "category": "startfail_queue_3x",
                    "bot": row["bot"],
                    "session_id": sid,
                    "title": row["title"],
                    "failed_count": row["failed_count"],
                    "reason": (
                        f"同一会话已连续 {n_prev} 次启动失败（{'；'.join(reasons[:2])[:120]}），"
                        f"达 {STARTFAIL_RESEND_MAX} 次阈值，请老大拍板：是否自动切 dsh 续跑（已 dsh 同理）。"
                    ),
                })
            continue

        if all_known_transient and cards:
            auto_clearable_queues.append({
                "bot": row["bot"],
                "session_id": sid,
                "title": row["title"],
                "failed_count": row["failed_count"],
                "reasons": reasons[:3],
            })
        elif cards:
            needs_owner_items.append({
                "category": "unknown_failed_queue",
                "bot": row["bot"],
                "session_id": sid,
                "title": row["title"],
                "failed_count": row["failed_count"],
                "reason": f"发现未定义类型的失败排队消息：{'；'.join(reasons[:2])[:160]}",
            })

    # 4. 未给精确时间的已确认直接重置 -> 推给老大拍板（Needs you），绝不自动冲刺、不擅自切模型
    for rec in _pending_owner_reset_signals(reset_signals, quota, ref_iso):
        provider = rec.get("provider")
        event_id = str(rec.get("event_id") or "")
        if provider == "gpt-sol":
            push_option = "立刻切 Sol 冲刺"
        elif provider == "gemini-neon":
            push_option = "立刻切 Neon 冲刺"
        else:
            push_option = "立刻切 Sol/Neon 冲刺"
        needs_owner_items.append({
            "category": "reset_notify_owner",
            "bot": "全服",
            "session_id": "",
            "title": f"重置信号 {event_id}：{provider} 已确认直接重置但未给精确时间",
            "event_id": event_id,
            "provider": provider,
            "time_precision": rec.get("time_precision"),
            "reset_at": rec.get("reset_at"),
            "summary": rec.get("summary"),
            "options": [push_option, "按原计划等待"],
            "reason": (
                f"Muse 已确认 {provider} 直接重置但未给具体精确时间（{rec.get('summary') or '无摘要'}）："
                f"请老大拍板「{push_option}」还是「按原计划等待」；未拍板前不自动冲刺、不自动切模型。"
            ),
        })

    # Deduplicate both_quotas_below_threshold into a single consolidated owner item if >1 chat affected
    both_low = [x for x in needs_owner_items if x["category"] == "both_quotas_below_threshold"]
    if len(both_low) > 1:
        others = [x for x in needs_owner_items if x["category"] != "both_quotas_below_threshold"]
        affected_bots = sorted({x["bot"] for x in both_low})
        others.append({
            "category": "both_quotas_below_threshold",
            "bot": "全服",
            "session_id": "",
            "title": f"共 {len(both_low)} 条聊天（{', '.join(affected_bots)}）",
            "reason": f"Gemini（{neon_weekly.get('remaining_percent') if neon_weekly else 'N/A'}%）与 GPT Pro（{gpt_weekly.get('remaining_percent') if gpt_weekly else 'N/A'}%）均低于阈值，请老大拍板：强行继续、切免费 lite 还是暂停等待重置。",
        })
        needs_owner_items = others

    # 群会话（bot-group-*）巡查口径（主人 2026-12-25 拍板）：
    #   - 同 agent -> 走 sidecar setOption 改模型（switch_chat 同 agent 分支只跑 `chat model`，不发消息）-> 仍可 auto_switchable
    #   - 跨 agent -> Orca 拒绝对 bot-group-* 走单聊 send 发 handoff -> 不重试，直接挂 Needs you
    kept_switchable: list[dict[str, Any]] = []
    for item in auto_switchable:
        sid = str(item.get("session_id") or "")
        # Home is owner-controlled regardless of why the switch was proposed.
        if sid in home_sids:
            continue
        if not sid.startswith("bot-group-"):
            kept_switchable.append(item)
            continue
        cur_agent = str((by_sid.get(sid) or {}).get("agent") or "").lower()
        try:
            tgt = switch_chat.resolve_preset(str(item.get("to_preset") or ""), config) or {}
            target_agent = str(tgt.get("agent") or "").lower()
        except Exception:
            target_agent = ""
        if cur_agent and target_agent and cur_agent == target_agent:
            item["group_same_agent_sidecar"] = True
            kept_switchable.append(item)
            continue
        to_preset = str(item.get("to_preset") or "")
        current_model = str(item.get("from_model") or "")
        if _is_group_cross_agent_alert_active(state, sid, to_preset, current_model, ref):
            continue
        group_alerts = state.get("group_cross_agent_alerts")
        if isinstance(group_alerts, dict):
            group_alerts.pop(_group_cross_agent_alert_key(sid, to_preset), None)
        needs_owner_items.append({
            "category": "group_session_cross_agent_needs_owner",
            "bot": item.get("bot"),
            "session_id": sid,
            "title": item.get("title"),
            "model": current_model,
            "to_preset": to_preset,
            "reason": (
                f"群会话（bot-group-*）需跨 agent 切换（{cur_agent or '未知'} -> "
                f"{to_preset}/{target_agent or '?'}），Orca 不允许经单聊通道发 handoff"
                "（要求走群会话通道）。按主人 2026-12-25 口径：同 agent 才用 sidecar 改模型，"
                "跨 agent 不重试、直接挂 Needs you。"
            ),
        })
    auto_switchable = kept_switchable

    has_action = bool(
        auto_switchable or auto_retryable or auto_clearable_queues or auto_resend_queue or needs_owner_items
    )
    return {
        "checked_at": utc_now_iso(),
        "home_switch_guard_version": 1,
        "has_action": has_action,
        "quota_decision": decision,
        "quota_surges": quota_surges,
        "cleared_cooldown_sessions": cleared_cooldown_sessions,
        "premium_notified_keys": premium_notified_keys,
        "cleared_sprint_sessions": cleared_sprint_sessions,
        "observed_reset_sessions": observed_reset_sessions,
        "sprint_active": sprint_active,
        "sprint_provider": sprint_provider,
        "summary": {
            "auto_switchable": len(auto_switchable),
            "auto_retryable": len(auto_retryable),
            "skipped_soon_automation_retry": len(skipped_soon_automation_retry),
            "auto_clearable_queues": len(auto_clearable_queues),
            "auto_resend_queue": len(auto_resend_queue),
            "needs_owner_items": len(needs_owner_items),
        },
        "auto_switchable": auto_switchable,
        "auto_retryable": auto_retryable,
        "skipped_soon_automation_retry": skipped_soon_automation_retry,
        "auto_clearable_queues": auto_clearable_queues,
        "auto_resend_queue": auto_resend_queue,
        "needs_owner_items": needs_owner_items,
    }


def _scan_runs_in_new_automations(
    quota: dict[str, Any],
    config: dict[str, Any],
    *,
    state: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Find enabled `runsIn: new` automations bound to an exhausted Gemini/GPT provider."""
    entries = quota.get("entries") or []
    qf = (config.get("diy") or {}).get("quota_fields") or {}
    rp = config.get("routing_policy") or {}
    neon_min = float(qf.get("neon_20x_weekly_min_remaining_percent", 10.0))
    gpt_min = float(qf.get("gpt_pro_weekly_min_remaining_percent", 10.0))
    h5_min = float(rp.get("short_window_min_remaining_percent", 2.0))

    neon_w = next((e for e in entries if e.get("provider") == "gemini-neon" and e.get("window") == "weekly"), None)
    neon_5h = next((e for e in entries if e.get("provider") == "gemini-neon" and e.get("window") == "5h" and e.get("status") == "ok"), None)
    gpt_w = next((e for e in entries if e.get("provider") == "gpt-sol" and e.get("window") == "weekly" and sol_plan_allowed(e.get("plan"), config)), None)
    gpt_5h = next((e for e in entries if e.get("provider") == "gpt-sol" and e.get("window") == "5h" and sol_plan_allowed(e.get("plan"), config) and e.get("status") == "ok"), None)

    # 周底线与路由决策同口径：优先用 dynamic_budget 动态底线（冲刺期 1%），缺省才回落静态阈值。
    _db = (quota.get("routing") or {}).get("dynamic_budget") or {}
    _neon_dyn = _db.get("gemini-neon") if isinstance(_db.get("gemini-neon"), dict) else {}
    _gpt_dyn = _db.get("gpt-sol") if isinstance(_db.get("gpt-sol"), dict) else {}
    neon_floor = float(_neon_dyn["dynamic_floor"]) if _neon_dyn.get("dynamic_floor") is not None else neon_min
    gpt_floor = float(_gpt_dyn["dynamic_floor"]) if _gpt_dyn.get("dynamic_floor") is not None else gpt_min

    neon_bad = (
        (neon_w is not None and neon_w.get("remaining_percent") is not None and float(neon_w["remaining_percent"]) <= neon_floor)
        or (neon_5h is not None and neon_5h.get("remaining_percent") is not None and float(neon_5h["remaining_percent"]) <= h5_min)
    )
    gpt_bad = (
        (gpt_w is not None and gpt_w.get("remaining_percent") is not None and float(gpt_w["remaining_percent"]) < gpt_floor)
        or (gpt_5h is not None and gpt_5h.get("remaining_percent") is not None and float(gpt_5h["remaining_percent"]) <= h5_min)
    )
    if not (neon_bad or gpt_bad):
        return []

    autos = _load_automations()

    hits: list[dict[str, Any]] = []
    for a in autos or []:
        if not a.get("enabled"):
            continue
        bot_meta = a.get("bot") or {}
        if bot_meta.get("runsIn") != "new":
            continue
        setup = bot_meta.get("agentSetup") or {}
        ag = str(setup.get("agent") or a.get("agentId") or "").lower()
        mod = str(((setup.get("launch") or {}).get("model")) or "").lower()
        if any(k in mod for k in PROTECTED_MODELS):
            continue
        fam = scan_model_chats.classify_family(ag, mod)
        if (fam == "gemini" and neon_bad) or (fam == "gpt" and gpt_bad):
            target = "sol" if (fam == "gemini" and not gpt_bad) else ("neon" if (fam == "gpt" and not neon_bad) else None)
            automation_id = str(a.get("id") or "")
            to_preset = target or ""
            if state is not None:
                if _is_runs_in_new_stranded_alert_active(state, automation_id, to_preset, ag, now):
                    continue
                stranded_alerts = state.get("runs_in_new_stranded_alerts")
                if isinstance(stranded_alerts, dict):
                    stranded_alerts.pop(_runs_in_new_stranded_alert_key(automation_id, to_preset), None)
            cmd_hint = ""
            if target:
                res = switch_chat.resolve_preset(target, config)
                cmd_hint = f"orca automations edit {automation_id} --agent {res['agent']} --model {res['model']} --effort {res.get('effort') or 'medium'}"
            hits.append({
                "category": "runs_in_new_automation_stranded",
                "bot": str(a.get("name") or automation_id or "")[:40],
                "session_id": automation_id,
                "automation_id": automation_id,
                "to_preset": to_preset,
                "current_agent": ag,
                "title": str(a.get("name") or ""),
                "model": mod or ag,
                "suggested_command": cmd_hint,
                "reason": f"runsIn=new 定时任务「{a.get('name')}」绑定在已耗尽通道（{fam}），下次触发仍会撞限"
                + (f"，建议切往 {target}：`{cmd_hint}`" if cmd_hint else "，且双通道均不可用，请老大拍板。"),
            })
    return hits


def check_rollover_health(
    *,
    state_path: Path | None = None,
    now: datetime | None = None,
    stall_hours: float = ROLLOVER_STALL_HOURS,
) -> dict[str, Any]:
    """0 额外开销的换卷健康检查（只读本地状态文件，不跑任何子进程）。

    1. ``out/auto-rollover-state.json`` 超过 6 小时未更新（或文件缺失）-> 插件自动换卷停摆；
    2. 自动化固定子聊超硬线（由 ``rollover_analysis.py auto`` 写入 ``automation_bound_rollover``）-> 需人工原子迁绑。
    """
    path = state_path or ROLLOVER_STATE_PATH
    ref = now or utc_now()
    ref_iso = ref.strftime("%Y-%m-%dT%H:%M:%SZ")
    result: dict[str, Any] = {
        "checked_at": ref_iso,
        "state_path": str(path),
        "state_found": False,
        "last_run_at": None,
        "stalled": False,
        "stalled_hours": None,
        "reason": None,
        "automation_bound_overflow": [],
        "needs_owner_items": [],
    }
    data: Any = None
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            data = None
    if not isinstance(data, dict):
        result["stalled"] = True
        result["reason"] = "state_file_missing_or_unreadable"
    else:
        result["state_found"] = True
        last = data.get("last_run_at") or data.get("last_checked_at")
        result["last_run_at"] = last
        age_hours: float | None = None
        if last:
            try:
                age_hours = (ref - datetime.fromisoformat(str(last).replace("Z", "+00:00"))).total_seconds() / 3600.0
            except Exception:
                age_hours = None
        if age_hours is None or age_hours > stall_hours:
            result["stalled"] = True
            result["stalled_hours"] = None if age_hours is None else round(age_hours, 1)
            result["reason"] = "last_run_missing" if age_hours is None else f"last_run_older_than_{stall_hours:g}h"
        for row in data.get("automation_bound_rollover") or []:
            if isinstance(row, dict):
                result["automation_bound_overflow"].append(row)

    if result["stalled"]:
        result["needs_owner_items"].append({
            "category": "auto_rollover_stalled",
            "bot": "全服",
            "session_id": "",
            "title": "插件自动换卷停摆：auto-rollover-state.json 超过 6 小时未更新",
            "reason": (
                f"自动换卷状态文件 {path.name} 距今 "
                f"{result['stalled_hours'] if result['stalled_hours'] is not None else '未知'} 小时未更新"
                f"（原因：{result['reason']}），说明插件 2h 后台自动换卷已停摆，"
                "请检查 rollover_analysis.py auto（插件日志）并把水位巡检改为人工兜底。"
            ),
        })
    for row in result["automation_bound_overflow"]:
        result["needs_owner_items"].append({
            "category": "automation_chat_needs_migration",
            "bot": row.get("bot") or "全服",
            "session_id": row.get("session_id") or "",
            "title": f"自动化固定子聊超硬线：{str(row.get('title') or '')[:60]}",
            "reason": (
                f"自动化绑定聊天上下文已达 {row.get('messages')} 条 / {row.get('chars')} 字，超过硬线"
                "（120 条 / 18 万字）。自动换卷绝不盲目新建（会断绑），请人工原子迁绑："
                "新建同配置聊天 -> 迁移自动化绑定 -> 归档旧聊。"
            ),
        })
    return result


def worker_monitor_settings(config: dict[str, Any] | None) -> dict[str, Any]:
    """Read `config.json -> worker_monitor` with safe defaults (25m, hard-clamped to 20~30m)."""
    raw = config.get("worker_monitor") if isinstance(config, dict) else None
    raw = raw if isinstance(raw, dict) else {}
    enabled_raw = raw.get("enabled", True)
    if isinstance(enabled_raw, str):
        enabled = enabled_raw.strip().lower() not in {"0", "false", "no", "off", ""}
    else:
        enabled = bool(enabled_raw)
    try:
        stalled = float(raw.get("stalled_minutes", WORKER_MONITOR_DEFAULT_STALLED_MINUTES))
    except (TypeError, ValueError):
        stalled = WORKER_MONITOR_DEFAULT_STALLED_MINUTES
    if stalled <= 0:
        stalled = WORKER_MONITOR_DEFAULT_STALLED_MINUTES
    stalled = min(max(stalled, WORKER_MONITOR_MIN_STALLED_MINUTES), WORKER_MONITOR_MAX_STALLED_MINUTES)
    return {"enabled": enabled, "stalled_minutes": stalled}


def _payload_rows(payload: Any, key: str) -> list[dict[str, Any]]:
    """Tolerate every Orca JSON envelope shape (`{result: {<key>: [...]}}`, `{<key>: [...]}`, bare list)."""
    rows: Any = None
    if isinstance(payload, list):
        rows = payload
    elif isinstance(payload, dict):
        result = payload.get("result")
        if isinstance(result, dict):
            rows = result.get(key)
        if rows is None:
            rows = payload.get(key)
    return [row for row in (rows or []) if isinstance(row, dict)]


def worker_waiting_human_flag(value: Any) -> bool:
    """`waitingOnHuman` may be a bool, a string (`yes`/`no`/`unknown`) or missing."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value or "").strip().lower() in WORKER_WAITING_HUMAN_VALUES


def worker_idle_ms(updated_at: Any, now_ms: int) -> int | None:
    """Milliseconds since an epoch-ms / epoch-s / ISO-8601 timestamp (None when unparseable)."""
    if updated_at is None:
        return None
    try:
        if isinstance(updated_at, (int, float)):
            value = float(updated_at)
            if value < 1e11:
                value *= 1000.0
            return max(0, int(now_ms - value))
        text = str(updated_at).strip()
        if not text:
            return None
        if text.isdigit():
            return worker_idle_ms(int(text), now_ms)
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return max(0, int(now_ms - parsed.timestamp() * 1000.0))
    except Exception:
        return None


def _worker_orca_json(args: list[str], timeout: int = 25) -> tuple[Any, str | None]:
    """Run one read-only `orca ... --json`; never raises (smooth degradation)."""
    command = [resolve_orca_bin(), *args, "--json"]
    try:
        proc = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        if proc.returncode != 0:
            return None, f"orca {' '.join(args)} 退出码 {proc.returncode}: {(proc.stderr or proc.stdout).strip()[:160]}"
        return json.loads(proc.stdout), None
    except Exception as exc:
        return None, f"orca {' '.join(args)} 失败: {type(exc).__name__}: {str(exc)[:140]}"


def _worker_show_waiting_probe(dispatch_id: str) -> Any:
    if not dispatch_id:
        return None
    payload, _err = _worker_orca_json(
        ["orchestration", "worker-show", "--dispatch", dispatch_id], timeout=15
    )
    return payload


def _handoff_record_path(dispatch_id: str) -> Path:
    if not re.fullmatch(r"ctx_[A-Za-z0-9_-]+", dispatch_id):
        raise ValueError("无效的 Worker dispatch ID")
    return FAILED_WORKER_HANDOFF_DIR / f"{dispatch_id}.json"


def _read_handoff_record(dispatch_id: str) -> dict[str, Any]:
    path = _handoff_record_path(dispatch_id)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError:
        # An interrupted writer may have created the claim without completing the record.
        return {"status": "pending", "at": path.stat().st_mtime * 1000}


def _write_handoff_record(path: Path, record: dict[str, Any]) -> None:
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8", delete=False) as stream:
        json.dump(record, stream, ensure_ascii=False)
    Path(stream.name).replace(path)


def _failed_worker_owners(
    workspace_ids: set[str], config: dict[str, Any],
) -> dict[str, dict[str, str]]:
    payload, error = _worker_orca_json(["bot", "list", "--environment", "local"])
    if error or not isinstance(payload, dict) or payload.get("ok") is not True:
        raise RuntimeError("无法读取本机 Bot 清单")
    bots = {row["name"]: row for row in _payload_rows(payload, "bots") if row.get("name") and row.get("id")}
    owners: dict[str, set[str]] = {}

    def add(name: str, record: dict[str, Any]) -> None:
        bot = bots.get(name)
        if not bot or (record.get("bot_id") and record["bot_id"] != bot["id"]):
            return
        for field in ("workspaceId", "worktreeId", "worktree", "folderId", "folder"):
            workspace = record.get(field)
            if not isinstance(workspace, str) or not workspace:
                continue
            if field.startswith("folder") and not workspace.startswith("folder:"):
                workspace = f"folder:{workspace}"
            if workspace in workspace_ids:
                owners.setdefault(workspace, set()).add(name)

    for name, bot in bots.items():
        add(name, bot)
    for name, record in (config.get("analysis_chats") or {}).items():
        if isinstance(record, dict):
            add(name, record)
    for name, vendors in (config.get("analysis_chats_by_vendor") or {}).items():
        if isinstance(vendors, dict):
            for record in vendors.values():
                if isinstance(record, dict):
                    add(name, record)

    # Older Orca bot-list receipts omit folder IDs. Corroborate the registry and cover unregistered Bots.
    payload, _ = _worker_orca_json(["worktree", "ps", "--limit", "100", "--environment", "local"])
    for row in _payload_rows(payload, "worktrees"):
        if row.get("hostId", "local") == "local":
            add(row.get("bot"), row)
    return {
        workspace: {"id": str(bots[name]["id"]), "name": name}
        for workspace, names in owners.items() if len(names) == 1
        for name in names
    }


def _send_failed_worker_handoff(dispatch_id: str, bot_id: str) -> None:
    # No --chat: the Bot's active Home is the L1 destination, even after a rollover.
    body = (
        f"15 分钟巡查发现工作者 {dispatch_id} 失败，请在 L1 核对原任务、事项和后续重派结果。"
        "已完成的任务请结单。未完成的任务沿原派发链交回负责的主控或工作者，瞬时或占仓失败按规则救援一次。"
        "确认存在真阻塞或救援再次失败时，沿原链回传，由原事项业主告知主人并建 Needs you。"
    )
    receipt, error = _worker_orca_json([
        "orchestration", "send", "--to", f"bot:{bot_id}", "--type", "handoff",
        "--subject", f"失败工作者救援 {dispatch_id}", "--body", body,
    ])
    if error or not isinstance(receipt, dict) or receipt.get("ok") is not True:
        raise RuntimeError("Orca 未确认 handoff 送达")


def _internal_fault_key(item: dict[str, Any]) -> str:
    identity = item.get("dispatch_id") or item.get("session_id") or item.get("reason") or item.get("title")
    return hashlib.sha256(f"{item['category']}:{identity}".encode("utf-8")).hexdigest()


def _pending_internal_faults(items: list[dict[str, Any]], state: dict[str, Any]) -> list[dict[str, Any]]:
    reported = state.get("reported_internal_faults") or {}
    cutoff = utc_now() - timedelta(hours=COOLDOWN_HOURS)
    return [
        item for item in items if (
            _internal_fault_key(item) not in reported
            or (not item.get("dispatch_id") and (parse_reset_time(reported[_internal_fault_key(item)]) or cutoff) <= cutoff)
        )
    ]


def _handoff_internal_faults(items: list[dict[str, Any]], state: dict[str, Any]) -> dict[str, Any]:
    pending = _pending_internal_faults(items, state)
    if not pending:
        return {"sent": False, "count": 0}
    identities = [
        " ".join(str(part) for part in (item["category"], item.get("dispatch_id"), item.get("workspace_id")) if part)
        for item in pending
    ]
    body = (
        "15 分钟巡查发现内部故障，请在 Router Home 自主诊断与修复并复核巡查。"
        "无需向主人建决策卡或汇报。核对本机 out/patrol-findings-live.json、"
        "out/failed-worker-handoffs/、out/patrol-precheck-error.json 与 out/patrol-execution-error.json。"
        "故障：" + "、".join(identities)
    )
    receipt, error = _worker_orca_json([
        "orchestration", "send", "--to", "bot:Router", "--type", "handoff", "--subject", "巡查内部故障自修", "--body", body,
    ])
    sent = not error and isinstance(receipt, dict) and receipt.get("ok") is True
    if sent:
        state.setdefault("reported_internal_faults", {}).update({_internal_fault_key(item): utc_now_iso() for item in pending})
    return {"sent": sent, "count": len(pending)}


def _execute_failed_worker_handoffs(
    candidates: list[dict[str, Any]], state: dict[str, Any], config: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if not candidates:
        return [], []
    sent = []
    escalations = []
    owners = {}
    owner_error = ""
    candidates = [
        item for item in candidates if not _read_handoff_record(item["dispatch_id"])
        and item["dispatch_id"] not in (state.get("reported_failed_workers") or {})
    ]
    if not candidates:
        return sent, escalations
    def workspace_id(item: dict[str, Any]) -> str:
        return str(item.get("workspace_id") or item.get("bot") or "")

    try:
        owners = _failed_worker_owners({workspace_id(item) for item in candidates}, config)
    except RuntimeError as exc:
        owner_error = str(exc)
    for item in candidates:
        dispatch_id = item["dispatch_id"]
        path = _handoff_record_path(dispatch_id)
        bot = owners.get(workspace_id(item))
        record = {"status": "pending", "at": utc_now_iso(), "finished_at": item.get("finished_at"),
                  "bot": bot["name"] if bot else None}
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            # Exclusive durable claim before delivery: stale findings and concurrent executes cannot send twice.
            with path.open("x", encoding="utf-8") as stream:
                json.dump(record, stream, ensure_ascii=False)
        except FileExistsError:
            continue
        try:
            if not bot:
                raise RuntimeError(owner_error or "无法唯一确认所属 Bot")
            _send_failed_worker_handoff(dispatch_id, bot["id"])
            record.update(status="sent")
            sent.append({**item, "bot": bot["name"], "destination": "Home"})
        except RuntimeError as exc:
            record.update(status="failed", error=str(exc))
            escalations.append({
                **item, "category": "worker_failed_handoff_failed",
                "bot": bot["name"] if bot else item["bot"],
                "reason": f"{item['reason']}。自动交接失败：{exc}",
            })
        _write_handoff_record(path, record)
    return sent, escalations


def _probe_waiting_human(payload: Any) -> bool:
    if not isinstance(payload, dict):
        return False
    result = payload.get("result") if isinstance(payload.get("result"), dict) else payload
    if worker_waiting_human_flag(result.get("waitingOnHuman")):
        return True
    observation = result.get("observation")
    if isinstance(observation, dict):
        if worker_waiting_human_flag(observation.get("waitingOnHuman")):
            return True
        if observation.get("agentWait"):
            return True
    return False


def scan_stalled_workers(
    config: dict[str, Any] | None = None,
    agents_payload: Any = None,
    workers_payload: Any = None,
    now_ms: int | None = None,
    *,
    worker_show: Callable[[str], Any] | None = None,
    patrol_state: dict[str, Any] | None = None,
    failed_show: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """0-Token 工作者停滞/弹窗看门狗（纯确定性；支持单测注入 payload 与 now_ms）。

    - **规则 A（等人工弹窗，立刻告警）**：任意在途 worker/agent 的 `waitingOnHuman == True`（或 `"yes"`）
      或 `state in {blocked, waiting_permission, ...}` → 立刻进 `needs_owner_items`
      （`category = "worker_waiting_human"`），**不等待 25 分钟**。
    - **规则 B（静默停滞，>= stalled_minutes 才告警）**：`state == "working"` 的第三层工作者/子会话
      `updatedAt` 距今 `>= stalled_minutes`（默认 25m）无任何推进 → `category = "worker_stalled"`。
    - 活跃或空闲工作者绝不误报；命令失败只记 `errors`，不阻断主巡查（0 Token 全绿仍 exit 1）。
    """
    settings = worker_monitor_settings(config)
    stalled_minutes = float(settings["stalled_minutes"])
    now = int(now_ms) if now_ms is not None else int(time.time() * 1000)
    result: dict[str, Any] = {
        "enabled": bool(settings["enabled"]),
        "checked_at": utc_now_iso(),
        "stalled_minutes": stalled_minutes,
        "checked": 0,
        "waiting_human_count": 0,
        "stalled_count": 0,
        "auto_failed_worker_handoffs": [],
        "needs_owner_items": [],
        "errors": [],
    }
    if not settings["enabled"]:
        return result

    errors: list[str] = result["errors"]
    try:
        if agents_payload is None:
            agents_payload, err = _worker_orca_json(["agent", "list"])
            if err:
                errors.append(err)
        if workers_payload is None:
            rows = []
            cursor = None
            cursors = set()
            while True:
                args = ["orchestration", "worker-list", "--limit", "100", "--environment", "local"]
                if cursor:
                    args += ["--cursor", cursor]
                payload, err = _worker_orca_json(args)
                if err:
                    errors.append(err)
                    break
                rows.extend(_payload_rows(payload, "workers"))
                envelope = payload.get("result", {}) if isinstance(payload, dict) else {}
                cursor = envelope.get("nextCursor") or (envelope.get("page") or {}).get("nextCursor")
                if not cursor:
                    break
                if cursor in cursors:
                    errors.append("worker-list 返回重复分页游标")
                    break
                cursors.add(cursor)
            workers_payload = {"result": {"workers": rows}}

        agents = _payload_rows(agents_payload, "agents")
        workers = _payload_rows(workers_payload, "workers")
        reconcile_summary = reconcile_orders_ledger(workers, now=now)
        if reconcile_summary.get("warning"):
            result["order_ledger_warning"] = reconcile_summary["warning"]
            errors.append(reconcile_summary["warning"])
        result["orders_reconciled"] = reconcile_summary.get("updated", 0)
        worker_session_ids: set[str] = set()
        for wrow in workers:
            if not isinstance(wrow, dict):
                continue
            for wk in ("workerSessionId", "sessionId", "orcaSessionId", "childSessionId"):
                wsid = str(wrow.get(wk) or "").strip()
                if wsid:
                    worker_session_ids.add(wsid)
        probe = worker_show or _worker_show_waiting_probe
        items: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()

        def _push(item: dict[str, Any]) -> None:
            key = (item["category"], str(item.get("session_id") or item.get("title") or ""))
            if key in seen:
                return
            seen.add(key)
            items.append(item)

        for row in agents:
            state = str(row.get("state") or "").strip().lower()
            sid = str(row.get("orcaSessionId") or row.get("sessionId") or row.get("id") or "").strip()
            bot = str(row.get("workspace") or row.get("bot") or "").strip() or "全服"
            title = str(row.get("title") or sid[:8] or "未命名会话")
            agent_name = str(row.get("agent") or "")
            kind = str(row.get("kind") or "").strip().lower()
            result["checked"] += 1

            if worker_waiting_human_flag(row.get("waitingOnHuman")) or state in WORKER_WAITING_HUMAN_STATES:
                _push({
                    "category": "worker_waiting_human",
                    "bot": bot,
                    "session_id": sid,
                    "title": f"工作者等待人工弹窗：{title}",
                    "agent": agent_name,
                    "kind": kind,
                    "state": state or "waitingOnHuman",
                    "observed_waiting_on_human": row.get("waitingOnHuman", state or "yes"),
                    "source": "agent_list",
                    "reason": (
                        f"{bot} 的在途会话「{title}」（{agent_name or kind or '未知引擎'}，session {sid}）"
                        f"处于等待人工弹窗/权限确认状态（state={state or 'n/a'}，"
                        f"waitingOnHuman={row.get('waitingOnHuman', 'n/a')}）：0-Token 看门狗**立刻**告警，"
                        "不等待 25 分钟。请老大到该会话放行/deny 后才会继续推进。"
                    ),
                })
                continue

            # P0-6: 规则 B 停滞看门狗只管受管第三层 [工作者]，严格排除手动独立/临时聊天与主控/Home
            is_worker_target = (
                kind == "worker"
                or (sid and sid in worker_session_ids)
                or title.strip().startswith("[工作者]")
            )
            if not is_worker_target:
                continue

            if state != "working":
                continue
            idle_ms = worker_idle_ms(row.get("updatedAt"), now)
            if idle_ms is None:
                continue
            stalled_for = idle_ms / 60000.0
            if stalled_for < stalled_minutes:
                continue
            _push({
                "category": "worker_stalled",
                "bot": bot,
                "session_id": sid,
                "title": f"工作者静默停滞：{title}",
                "agent": agent_name,
                "kind": kind,
                "state": state,
                "stalled_minutes": round(stalled_for, 1),
                "threshold_minutes": stalled_minutes,
                "source": "agent_list",
                "reason": (
                    f"{bot} 的第三层工作者/子会话「{title}」（{agent_name or kind or '未知引擎'}，"
                    f"session {sid}）state=working 但已 {round(stalled_for, 1)} 分钟无任何活动推进"
                    f"（阈值 {stalled_minutes:g}m）：疑似静默卡死，请老大核实是否需要急刹车/重派。"
                ),
            })

        probed = 0
        for row in workers:
            state = str(row.get("state") or "").strip().lower()
            liveness = str(row.get("liveness") or "").strip().lower()
            if state == "failed" or str(row.get("outcome") or "").lower() == "failed":
                dispatch_id = str(row.get("dispatchId") or "").strip()
                reported = (patrol_state or {}).get("reported_failed_workers") or {}
                if not dispatch_id or dispatch_id in reported:
                    continue
                record = _read_handoff_record(dispatch_id)
                status = record.get("status")
                if status == "acknowledged" or (
                    status == "pending" and (worker_idle_ms(record.get("at"), now) or 0) < 2 * 60_000
                ):
                    continue
                if failed_show:
                    detail = failed_show(dispatch_id)
                else:
                    detail, err = _worker_orca_json(["orchestration", "worker-show", "--dispatch", dispatch_id, "--full"])
                    if err:
                        errors.append(err)
                        continue
                data = detail.get("result", {}) if isinstance(detail, dict) else {}
                dispatch = data.get("dispatch") or {}
                worker = data.get("worker") or {}
                finished = dispatch.get("completedAt") or dispatch.get("completed_at") or worker.get("updatedAt")
                idle_ms = worker_idle_ms(finished, now)
                if idle_ms is None:
                    errors.append(f"failed worker {dispatch_id} 缺少可解析的完成时间")
                    continue
                if idle_ms > 6 * 60 * 60_000 and status not in ("failed", "pending"):
                    continue
                if status == "sent" and finished == record.get("finished_at"):
                    continue
                failure = dispatch.get("lastFailure") or dispatch.get("last_failure") or worker.get("lastError") or ""
                if isinstance(failure, str):
                    try:
                        failure = json.loads(failure)
                    except (ValueError, TypeError):
                        pass
                title = str((failure.get("subject") if isinstance(failure, dict) else "") or dispatch_id)
                raw_reason = str((failure.get("body") if isinstance(failure, dict) else failure) or "失败原因未提供")
                receipt = parse_receipt_json(raw_reason)
                reason = raw_reason[:300]
                workspace_id = str(worker.get("worktreeId") or row.get("workspace") or "").strip()
                bot = str(record.get("bot") or row.get("bot") or workspace_id or "全服")
                item = {"bot": bot, "session_id": dispatch_id, "dispatch_id": dispatch_id,
                        "workspace_id": workspace_id,
                        "title": f"工作者失败待处理：{title}", "finished_at": finished,
                        "failed_minutes": round(idle_ms / 60_000, 1), "source": "worker_list",
                        "receipt": receipt, "recoverable": receipt["recoverable"],
                        "reason": f"{bot} 的工作者「{title}」失败已 {round(idle_ms / 60_000, 1)} 分钟：{reason}"}
                retry_of = dispatch.get("retryOfDispatchId") or dispatch.get("retry_of_dispatch_id")
                follow_up = dispatch.get("followUpOf") or dispatch.get("follow_up_of")
                if status in ("failed", "pending"):
                    tip = record.get("error") or "无法确认上次自动交接结果"
                    _push({**item, "category": "worker_failed_handoff_failed", "reason": f"{item['reason']}。{tip}"})
                elif status == "sent" or retry_of or (
                    isinstance(follow_up, str) and _read_handoff_record(follow_up).get("status") == "sent"
                ):
                    _push({**item, "category": "worker_failed_recovery_failed",
                           "recovery_of": retry_of or follow_up or dispatch_id})
                elif ((config or {}).get("worker_monitor") or {}).get("failed_worker_auto_handoff", True):
                    _push({**item, "category": "worker_failed_auto_handoff"})
                else:
                    _push({**item, "category": "worker_failed_unhandled"})
                continue
            if state in WORKER_TERMINAL_STATES or liveness == "exited":
                continue  # 终态 dispatch 一概不查（0 Token 预算只花在在途工作者上）
            dispatch_id = str(row.get("dispatchId") or "").strip()
            task_id = str(row.get("taskId") or "").strip()
            bot = str(row.get("workspace") or row.get("bot") or "").strip() or "全服"
            agent_name = str(row.get("agent") or "")
            result["checked"] += 1
            waiting = worker_waiting_human_flag(row.get("waitingOnHuman"))
            observed = row.get("waitingOnHuman")
            if not waiting and probed < WORKER_SHOW_PROBE_LIMIT and dispatch_id:
                probed += 1
                payload = probe(dispatch_id)
                if _probe_waiting_human(payload):
                    waiting = True
                    observed = "yes"
            if waiting:
                _push({
                    "category": "worker_waiting_human",
                    "bot": bot,
                    "session_id": dispatch_id,
                    "title": f"工作者等待人工弹窗：{dispatch_id}",
                    "dispatch_id": dispatch_id,
                    "task_id": task_id,
                    "agent": agent_name,
                    "state": state,
                    "observed_waiting_on_human": observed,
                    "source": "worker_list",
                    "reason": (
                        f"在途第三层工作者 dispatch {dispatch_id}（task {task_id}，{agent_name}，"
                        f"workspace {bot}）waitingOnHuman={observed or 'yes'}：正卡在只有老大能回答的弹窗/权限提示上，"
                        "0-Token 看门狗**立刻**告警（不等待 25 分钟）。请老大到该工作者终端放行、deny 或 worker-stop。"
                    ),
                })

        superseded = {i.get("recovery_of") for i in items if i["category"] == "worker_failed_recovery_failed"}
        result["needs_owner_items"] = [i for i in items if i["category"] != "worker_failed_auto_handoff"]
        result["auto_failed_worker_handoffs"] = [
            i for i in items if i["category"] == "worker_failed_auto_handoff" and i["dispatch_id"] not in superseded
        ]
        result["waiting_human_count"] = sum(1 for i in items if i["category"] == "worker_waiting_human")
        result["stalled_count"] = sum(1 for i in items if i["category"] == "worker_stalled")
    except Exception as exc:  # 单点失败绝不阻断主巡查
        errors.append(f"{type(exc).__name__}: {str(exc)[:160]}")
    return result


def _separate_patrol_alerts(findings: dict[str, Any]) -> None:
    owner_items = []
    for item in findings.get("needs_owner_items") or []:
        category = item.get("category")
        if category in INTERNAL_PATROL_CATEGORIES:
            findings.setdefault("internal_faults", []).append(item)
        elif category == "worker_stalled":
            findings.setdefault("stalled_workers", []).append(item)
        elif category == "premium_upgrade_suggestion":
            findings.setdefault("advisories", []).append(item)
        else:
            owner_items.append(item)
    findings["needs_owner_items"] = owner_items


def _provision_rows(args: list[str], key: str) -> list[dict[str, Any]]:
    payload, error = _worker_orca_json(args)
    if error or not isinstance(payload, dict) or payload.get("ok") is not True:
        raise RuntimeError(error or f"无法读取 {key}")
    result = payload.get("result")
    rows = result.get(key) if isinstance(result, dict) else None
    if not isinstance(rows, list):
        raise RuntimeError(f"无效的 {key} 清单")
    return [row for row in rows if isinstance(row, dict)]


def scan_new_bot_provisions(config: dict[str, Any], state: dict[str, Any]) -> list[dict[str, Any]]:
    if config.get("auto_provision_new_bots", True) is False:
        return []
    bots = _provision_rows(["bot", "list", "--environment", "local"], "bots")
    agents = _provision_rows(["agent", "list"], "agents")
    installed = _provision_rows(["agent", "installed"], "agents")
    available = {str(row.get("id") or row.get("agent") or "").lower() for row in installed if row.get("installed", True) is not False and row.get("enabled", True) is not False}
    vendors = [v for v, agent in (("agy", "antigravity"), ("codex", "codex")) if agent in available]
    live = {str(row.get("orcaSessionId") or ""): row for row in agents if row.get("kind") == "chat" and str(row.get("state") or "").lower() not in PROVISION_TERMINAL_STATES}
    exempt = install_orca_integration.load_exempt_bots(config)
    roots = Path.home() / ".orca" / "bots"
    directories: dict[str, list[Path]] = {}
    for path in roots.glob("*/bot.json"):
        meta = json.loads(path.read_text(encoding="utf-8"))
        key = str(meta.get("id") or "")
        directories.setdefault(key, []).append(path.parent)
    records = config.get("analysis_chats_by_vendor") or {}
    retries = state.get("new_bot_provision_retries") or {}
    found = []
    for bot in bots:
        name, bot_id = str(bot.get("name") or ""), str(bot.get("id") or "")
        if not name or not bot_id or bot.get("paused") is True or name.lower() in exempt:
            continue
        retry = retries.get(bot_id) or {}
        last = parse_reset_time(retry.get("at")) if isinstance(retry, dict) else None
        if last and utc_now() - last < timedelta(hours=COOLDOWN_HOURS):
            continue
        paths = directories.get(bot_id, [])
        if len(paths) != 1:
            found.append({"bot": name, "bot_id": bot_id, "error": "Bot 目录缺失或不唯一"})
            continue
        bot_dir = paths[0]
        meta = json.loads((bot_dir / "bot.json").read_text(encoding="utf-8"))
        if str(meta.get("name") or "") != name:
            found.append({"bot": name, "bot_id": bot_id, "error": "Bot 名称与目录元数据不一致"})
            continue
        chats = _provision_rows(["bot", "chats", "--bot", name], "chats")
        chat_map = {str(row.get("id") or ""): row for row in chats if not row.get("closed")}
        registry = records.get(name) or {}
        missing = []
        for vendor in vendors:
            rec = registry.get(vendor) if isinstance(registry, dict) else None
            sid = str(rec.get("session_id") or "") if isinstance(rec, dict) else ""
            title = "💎agy主控" if vendor == "agy" else "🧭gpt主控"
            if not (sid and sid in live and sid in chat_map and chat_map[sid].get("title") == title and (not rec.get("bot_id") or rec.get("bot_id") == bot_id)):
                missing.append(vendor)
        missing_skill = not (bot_dir / ".agents" / "skills" / "quota-router" / "SKILL.md").is_file()
        if missing or missing_skill:
            found.append({"bot": name, "bot_id": bot_id, "bot_dir": str(bot_dir), "missing_skill": missing_skill, "missing_vendors": missing})
    return found


PROVISION_TERMINAL_STATES = frozenset({"failed", "stopped", "cancelled", "canceled", "abandoned", "exited"})


def execute_new_bot_provisions(items: list[dict[str, Any]], state: dict[str, Any], config_path: str | Path | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    done, faults = [], []
    for item in items:
        name, bot_id = item["bot"], item["bot_id"]
        state.setdefault("new_bot_provision_retries", {})[bot_id] = {"at": utc_now_iso()}
        save_state(state)  # 防止进程中断或启动后超时造成重复创建
        try:
            if item.get("error"):
                raise RuntimeError(item["error"])
            bot_dir = Path(item["bot_dir"])
            meta = json.loads((bot_dir / "bot.json").read_text(encoding="utf-8"))
            if meta.get("id") != bot_id or meta.get("name") != name:
                raise RuntimeError("目标 Bot 身份已变更")
            if item.get("missing_skill"):
                subprocess.run([sys.executable, str(HERE / "install_orca_integration.py"), "--skip-config-reconcile", "--skip-doctor"], check=True, capture_output=True, text=True, encoding="utf-8", timeout=180)
                if not (bot_dir / ".agents" / "skills" / "quota-router" / "SKILL.md").is_file():
                    raise RuntimeError("技能安装后仍缺失")
            for vendor in item.get("missing_vendors") or []:
                title = "💎agy主控" if vendor == "agy" else "🧭gpt主控"
                prompt = f"初始化注册 {name} 的常驻第二层 {title}：只回复「就绪」，严禁派发任何工作者或修改任何文件。"
                cmd = [sys.executable, str(HERE / "dispatch_branch.py"), "--bot", name, "--vendor", vendor, "--workspace", f"path:{bot_dir}", "--new-chat", "--effort", "medium", "--task", prompt]
                if config_path is not None:
                    cmd.extend(["--config", str(config_path)])
                result = subprocess.run(cmd, check=True, capture_output=True, text=True, encoding="utf-8", timeout=240)
                result_data = json.loads(result.stdout)
                sid = result_data.get("sessionId")
                latest = load_config(config_path)
                rec = ((latest.get("analysis_chats_by_vendor") or {}).get(name) or {}).get(vendor) or {}
                if result_data.get("launched") is not True or not sid or rec.get("session_id") != sid or rec.get("bot_id") != bot_id:
                    raise RuntimeError(f"{vendor} 启动或目标 Bot 注册未确认")
            state["new_bot_provision_retries"].pop(bot_id, None)
            done.append({"bot": name, "bot_id": bot_id, "vendors": item.get("missing_vendors") or [], "skill_installed": bool(item.get("missing_skill"))})
        except Exception as exc:
            faults.append({"category": "new_bot_provision_failed", "bot": name, "session_id": bot_id, "title": "新 Bot 自动配齐失败", "reason": f"{type(exc).__name__}: {str(exc)[:300]}"})
        save_state(state)
    return done, faults


def run_patrol_scan(config_path: str | Path | None = None) -> dict[str, Any]:
    t0 = time.monotonic()
    config = load_config(config_path)

    # 0-Token 收件箱兜底：先把 Muse 重置反馈同步进 out/reset-signals.json，随后 collect_quota 才能用最新信号定冲刺
    muse_sync = reset_signal_engine.sync_from_orca_inbox(config)

    # Run all 4 independent scans concurrently (cuts wall-clock latency from ~61s down to ~12-18s).
    with ThreadPoolExecutor(max_workers=5) as pool:
        f_quota = pool.submit(collect_quota.collect, config, timeout=60.0, state_dir=str(OUT_DIR))
        f_sup = pool.submit(supervise_bots.scan)
        f_models = pool.submit(scan_model_chats.scan_all_bot_chats, config_path)
        f_queues = pool.submit(manage_queues.scan_failed_queues, config_path)
        f_workers = pool.submit(scan_stalled_workers, config, patrol_state=load_state())
        quota = f_quota.result()
        supervise = f_sup.result()
        model_chats = f_models.result()
        failed_queues = f_queues.result()
        try:
            worker_monitor = f_workers.result()
        except Exception as exc:  # 0-Token 看门狗自身异常只降级记录，绝不阻断主巡查
            worker_monitor = {
                "checked": 0,
                "waiting_human_count": 0,
                "stalled_count": 0,
                "needs_owner_items": [],
                "errors": [f"{type(exc).__name__}: {str(exc)[:160]}"],
            }

    state = load_state()
    reset_store = reset_signal_engine.load_store(RESET_SIGNALS_PATH)
    findings = classify_patrol(
        quota=quota,
        supervise=supervise,
        model_chats=model_chats,
        failed_queues=failed_queues,
        state=state,
        config=config,
        reset_signals=reset_store,
    )
    findings["muse_reset_status"] = reset_signal_engine.muse_reset_status(reset_store, muse_sync)
    if any(findings.get(key) for key in (
        "quota_surges", "cleared_cooldown_sessions", "premium_notified_keys", "cleared_sprint_sessions", "observed_reset_sessions",
    )):
        save_state(state)
    extra_autos = _scan_runs_in_new_automations(quota, config, state=state)
    if extra_autos:
        findings["needs_owner_items"].extend(extra_autos)
        findings["summary"]["needs_owner_items"] = len(findings["needs_owner_items"])
        findings["has_action"] = True

    # 换卷健康：只读本地状态文件（自动换卷停摆 / 自动化固定子聊超硬线）
    rollover_health = check_rollover_health()
    findings["rollover_health"] = {
        "stalled": rollover_health["stalled"],
        "stalled_hours": rollover_health["stalled_hours"],
        "reason": rollover_health["reason"],
        "last_run_at": rollover_health["last_run_at"],
        "automation_bound_overflow": len(rollover_health["automation_bound_overflow"]),
    }
    if rollover_health["needs_owner_items"]:
        findings["needs_owner_items"].extend(rollover_health["needs_owner_items"])
        findings["summary"]["needs_owner_items"] = len(findings["needs_owner_items"])
        findings["has_action"] = True

    # 方案 1：0-Token 工作者停滞 / 等人工弹窗看门狗（waitingOnHuman 立刻告警 + >=25m 无活动停滞告警）
    findings["worker_monitor_summary"] = {
        "checked": int(worker_monitor.get("checked") or 0),
        "waiting_human_count": int(worker_monitor.get("waiting_human_count") or 0),
        "stalled_count": int(worker_monitor.get("stalled_count") or 0),
        "stalled_minutes": worker_monitor.get("stalled_minutes", WORKER_MONITOR_DEFAULT_STALLED_MINUTES),
    }
    if worker_monitor.get("errors"):
        findings["worker_monitor_summary"]["errors"] = list(worker_monitor["errors"])
        findings["needs_owner_items"].append({"category": "worker_monitor_error", "bot": "Router",
            "title": "工作者巡查不完整", "reason": "; ".join(worker_monitor["errors"])[:500]})
        findings["summary"]["needs_owner_items"] = len(findings["needs_owner_items"])
        findings["has_action"] = True
    findings["summary"]["worker_waiting_human"] = findings["worker_monitor_summary"]["waiting_human_count"]
    findings["summary"]["worker_stalled"] = findings["worker_monitor_summary"]["stalled_count"]
    if worker_monitor.get("needs_owner_items"):
        findings["needs_owner_items"].extend(worker_monitor["needs_owner_items"])
        findings["summary"]["needs_owner_items"] = len(findings["needs_owner_items"])
        findings["has_action"] = True

    findings["auto_failed_worker_handoffs"] = worker_monitor.get("auto_failed_worker_handoffs") or []
    findings["auto_new_bot_provisions"] = scan_new_bot_provisions(config, state)
    findings["summary"]["auto_new_bot_provisions"] = len(findings["auto_new_bot_provisions"])
    findings["summary"]["auto_failed_worker_handoffs"] = len(findings["auto_failed_worker_handoffs"])
    _separate_patrol_alerts(findings)
    findings["summary"]["needs_owner_items"] = len(findings["needs_owner_items"])
    pending_internal = _pending_internal_faults(findings.get("internal_faults") or [], state)
    findings["summary"]["internal_faults"] = len(pending_internal)
    findings["has_action"] = bool(pending_internal or any(findings.get(key) for key in (
        "auto_switchable", "auto_retryable", "auto_clearable_queues", "auto_resend_queue",
        "auto_failed_worker_handoffs", "auto_new_bot_provisions", "stalled_workers", "needs_owner_items", "advisories",
    )))
    findings["should_wake"] = findings["has_action"]
    findings["duration_ms"] = int((time.monotonic() - t0) * 1000)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    FINDINGS_PATH.write_text(json.dumps(findings, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return findings


def execute_patrol(config_path: str | Path | None = None, *, fresh: bool = False) -> dict[str, Any]:
    config = load_config(config_path)
    if fresh or not FINDINGS_PATH.is_file():
        findings = run_patrol_scan(config_path)
    else:
        findings = json.loads(FINDINGS_PATH.read_text(encoding="utf-8"))
        checked_at = parse_reset_time(findings.get("checked_at"))
        if checked_at and utc_now() - checked_at >= timedelta(minutes=15):
            findings = run_patrol_scan(config_path)

    state = load_state()
    _separate_patrol_alerts(findings)
    provisioned_bots = []
    if config.get("auto_provision_new_bots", True) is not False and findings.get("auto_new_bot_provisions"):
        # 执行前重新读取 Bot、存活和注册，避免过期预检重复创建。
        requested = {item.get("bot_id") for item in findings["auto_new_bot_provisions"]}
        current = [item for item in scan_new_bot_provisions(load_config(config_path), state) if item.get("bot_id") in requested]
        provisioned_bots, provision_faults = execute_new_bot_provisions(current, state, config_path)
        findings.setdefault("internal_faults", []).extend(provision_faults)
        if provision_faults:
            FINDINGS_PATH.write_text(json.dumps(findings, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    cli_info = switch_chat.resolve_chat_model_cli(config)
    switched: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    retried: list[dict[str, Any]] = []
    extra_owner_items: list[dict[str, Any]] = []
    handoffs, handoff_escalations = _execute_failed_worker_handoffs(
        findings.get("auto_failed_worker_handoffs") or [], state, config,
    )
    extra_owner_items.extend(handoff_escalations)
    for sid in findings.get("cleared_sprint_sessions") or []:
        (state.get("sprint_switched") or {}).pop(sid, None)

    # 周余量突增 -> 响应扫描阶段已经记下的解冷却会话，确保本次执行也生效
    for sid in findings.get("cleared_cooldown_sessions") or []:
        (state.get("rescued") or {}).pop(sid, None)

    vendor_locked_map = build_vendor_locked_analysis_map(config)
    live_agents = None
    for item in findings.get("auto_switchable") or []:
        sid = item["session_id"]
        preset = item["to_preset"]
        # Cached findings produced before the Home guard must never be executed.
        if findings.get("home_switch_guard_version") != 1:
            skipped.append({**item, "skip_reason": "home_guard_rescan_required"})
            continue
        locked_vendor = vendor_locked_map.get(sid, (None, None))[1]
        checkpoint = item.get("final_sprint_checkpoint_hours")
        if checkpoint:
            reset_at = parse_reset_time(item.get("sprint_reset_at"))
            if not locked_vendor or (reset_at and reset_at <= utc_now()):
                skipped.append({**item, "skip_reason": "final_sprint_window_closed_or_unregistered"})
                continue
        if locked_vendor and not preset_allowed_for_vendor(preset, locked_vendor):
            skipped.append({**item, "skip_reason": "vendor_locked_cross_switch_blocked", "locked_vendor": locked_vendor})
            extra_owner_items.append({
                "category": "vendor_locked_cross_switch_blocked",
                "bot": item.get("bot"),
                "session_id": sid,
                "title": item.get("title"),
                "locked_vendor": locked_vendor,
                "blocked_to_preset": preset,
                "reason": (
                    f"执行前底座锁二次拦截：主控（vendor={locked_vendor}）严禁跨底座切换至 {preset}。"
                ),
            })
            continue
        if item.get("busy"):
            skipped.append({**item, "skip_reason": "busy_running"})
            extra_owner_items.append({
                "category": "busy_chat_needs_switch",
                "bot": item["bot"],
                "session_id": sid,
                "title": item["title"],
                "reason": f"该聊天正在运行中但命中切换条件（{item['reason']}），未强停，请确认是否停止并切换。",
            })
            continue
        try:
            owner_approved = bool(item.get("owner_approved") is True)
            resolved = (
                switch_chat.resolve_preset(preset, config, owner_approved=owner_approved)
                if preset in ("astra", "carbon")
                else switch_chat.resolve_preset(preset, config)
            )
            same_agent_only = bool(locked_vendor and (item.get("premium_upgrade") or item.get("restore_sprint")))
            if same_agent_only:
                if live_agents is None:
                    payload, error = _worker_orca_json(["agent", "list"])
                    live_agents = {
                        str(row.get("orcaSessionId") or row.get("sessionId") or row.get("id")): row
                        for row in _payload_rows(payload, "agents")
                    } if not error else {}
                live = live_agents.get(sid, {})
                live_state = str(live.get("state") or live.get("status") or "unknown").lower()
                if live_state == "unknown" or live_state in scan_model_chats.BUSY_STATES or live.get("agent") != resolved["agent"]:
                    skipped.append({**item, "skip_reason": "same_vendor_idle_chat_unconfirmed"})
                    continue
            switch_msg = (
                f"Router 定时巡查按顶配升档策略自动原地切换至 {resolved['agent']} / {resolved['model']}（重置后自动回落常规主力）。请承接上下文继续未完成事项，无未完成事项则仅回复「已就绪」。"
                if item.get("premium_upgrade")
                else f"Router 定时巡查检测到当前通道受限，已自动原地切换至 {resolved['agent']} / {resolved['model']}。请承接上下文继续未完成事项，无未完成事项则仅回复「已就绪」。"
            )
            if item.get("restore_sprint"):
                switch_msg = f"Router 定时巡查确认重置落地，已原地恢复至 {resolved['agent']} / {resolved['model']}。"
            res = switch_chat.switch_chat(
                sid,
                target_agent=resolved["agent"],
                target_model=resolved["model"],
                target_effort=resolved.get("effort"),
                text=switch_msg,
                config=config,
                config_path=config_path,
                cli_info=cli_info,
                same_agent_only=same_agent_only,
            )
            if same_agent_only and res.get("switched") is False:
                if item.get("restore_sprint") and res.get("mode") == "already_on_target":
                    (state.get("sprint_switched") or {}).pop(sid, None)
                skipped.append({**item, "skip_reason": res.get("mode")})
                continue
            if not (item.get("sprint") or item.get("premium_upgrade") or item.get("restore_sprint")):
                record_rescue(state, sid, f"switch:{preset}")
            if item.get("sprint"):
                state.setdefault("sprint_switched", {})[sid] = {
                    "bot": item.get("bot"),
                    "from_family": item.get("from_family"),
                    "to_preset": preset,
                    "sprint_provider": item.get("sprint_provider"),
                    "sprint_event_id": item.get("sprint_event_id"),
                    "sprint_reset_at": item.get("sprint_reset_at"),
                    "switched_at": utc_now_iso(),
                }
            elif item.get("restore_sprint"):
                (state.get("sprint_switched") or {}).pop(sid, None)
            switched.append({
                "bot": item["bot"],
                "session_id": sid,
                "title": (res.get("title_sync") or {}).get("title") or item["title"],
                "from": res.get("from"),
                "to": res.get("to"),
                "mode": res.get("mode"),
                "final_sprint_checkpoint_hours": checkpoint,
                "restore_sprint": bool(item.get("restore_sprint")),
            })
        except Exception as exc:
            extra_owner_items.append({
                "category": "switch_execution_failed",
                "bot": item["bot"],
                "session_id": sid,
                "title": item["title"],
                "reason": f"自动切往 {preset} 失败：{str(exc)[:180]}",
            })

    retried: list[dict[str, Any]] = []
    for item in findings.get("auto_retryable") or []:
        sid = item["session_id"]
        try:
            _orca_agent_send(sid, AGY_503_RETRY_PROMPT)
            record_agy_503_retry(state, sid)
            retried.append({
                "bot": item.get("bot"),
                "session_id": sid,
                "title": item.get("title"),
                "mode": item.get("mode") or "in_place_retry",
                "failure_subtype": item.get("failure_subtype") or "agy_transient_model_key",
                "prompt": AGY_503_RETRY_PROMPT,
            })
        except Exception as exc:
            extra_owner_items.append({
                "category": "agy_503_retry_failed",
                "bot": item.get("bot"),
                "session_id": sid,
                "title": item.get("title"),
                "reason": f"AGY 503 原地轻推失败（未切模型，请人工确认）：{str(exc)[:180]}",
            })

    cleared_queues: list[dict[str, Any]] = []
    queue_sids = [q["session_id"] for q in (findings.get("auto_clearable_queues") or [])]
    if queue_sids:
        clr = manage_queues.clear_failed_queues(session_ids=queue_sids, config_path=config_path)
        cleared_queues = clr.get("results") or []

    # 老大规则（item 428）：startFailed 失败排队卡 → 仅单卡且清卡核验成功后原样重发原文；
    # P0-6: 多卡时严禁「只读首卡却清空全部失败卡」，清理失败时严禁重发，均升级人工处理。
    resent: list[dict[str, Any]] = []
    for item in findings.get("auto_resend_queue") or []:
        sid = item["session_id"]
        failed_count = int(item.get("failed_count") or 1)
        try:
            if failed_count > 1:
                raise RuntimeError(f"存在 {failed_count} 张 startFailed 失败卡，为防丢消息已跳过批量清卡")
            text = manage_queues.first_failed_card_text(sid, config_path)
            if not (text or "").strip():
                raise RuntimeError("未取到失败排队卡原文")
            clr_res = manage_queues.clear_failed_queues(session_ids=[sid], config_path=config_path)
            if isinstance(clr_res, dict):
                rows = clr_res.get("results") or []
                summary = clr_res.get("summary") or {}
                if summary.get("failed", 0) or (rows and not all(r.get("ok") for r in rows if isinstance(r, dict))):
                    raise RuntimeError(f"清卡核验未通过：{rows[:1]}")
            _orca_agent_send(sid, text)
            attempt = record_startfail_resend(state, sid)
            resent.append({
                "bot": item.get("bot"),
                "session_id": sid,
                "title": item.get("title"),
                "mode": "clear_and_resend",
                "attempt": attempt,
                "max_attempts": STARTFAIL_RESEND_MAX,
            })
        except Exception as exc:
            extra_owner_items.append({
                "category": "startfail_resend_failed",
                "bot": item.get("bot"),
                "session_id": sid,
                "title": item.get("title"),
                "reason": f"startFailed 自动清卡重发已保护拦截或失败，请人工确认：{str(exc)[:180]}",
            })

    findings["needs_owner_items"].extend(extra_owner_items)
    for item in findings.get("needs_owner_items") or []:
        if item.get("category") == "codex_safety_check" and item.get("fingerprint"):
            state.setdefault("safety_check_alerts", {})[item["session_id"]] = item["fingerprint"]
        elif item.get("category") == "group_session_cross_agent_needs_owner" and item.get("session_id"):
            record_group_cross_agent_alert(
                state,
                str(item["session_id"]),
                str(item.get("to_preset") or ""),
                str(item.get("model") or ""),
            )
        elif item.get("category") == "runs_in_new_automation_stranded" and item.get("session_id"):
            record_runs_in_new_stranded_alert(
                state,
                str(item.get("automation_id") or item["session_id"]),
                str(item.get("to_preset") or ""),
                str(item.get("current_agent") or item.get("model") or ""),
            )
        elif item.get("category") == "same_provider_unknown_failure" and item.get("session_id"):
            record_unknown_failure_alert(
                state,
                str(item["session_id"]),
                str(item.get("error_snippet") or item.get("snippet") or item.get("reason") or ""),
                item.get("last_activity_at"),
                reason=str(item.get("reason") or ""),
            )
    _separate_patrol_alerts(findings)
    internal_faults = findings.get("internal_faults") or []
    internal_handoff = _handoff_internal_faults(internal_faults, state)
    save_state(state)
    return {
        "executed_at": utc_now_iso(),
        "quota_decision": findings.get("quota_decision"),
        "muse_reset_status": findings.get("muse_reset_status"),
        "worker_monitor_summary": findings.get("worker_monitor_summary"),
        "worker_handoffs": handoffs,
        "provisioned_bots": provisioned_bots,
        "stalled_workers": findings.get("stalled_workers") or [],
        "advisories": findings.get("advisories") or [],
        "internal_faults": internal_faults,
        "internal_handoff": internal_handoff,
        "switched": switched,
        "retried": retried,
        "skipped": skipped,
        "cleared_queues": cleared_queues,
        "resent": resent,
        "needs_owner_items": findings["needs_owner_items"],
    }


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="0-token precheck + auto-rescue patrol for all Orca Bots.")
    parser.add_argument("--config", default=str(CONFIG_PATH))
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("precheck", help="Run 0-token scan; exit 0 if issues found, exit 1 if clean.")
    p_exec = sub.add_parser("execute", help="Execute auto-switches & queue clears, return owner items.")
    p_exec.add_argument("--fresh", action="store_true")
    p_ack = sub.add_parser("ack-failed-worker", help="Record a failed worker after its owner item is confirmed created.")
    p_ack.add_argument("--dispatch", required=True)

    args = parser.parse_args()
    if args.command == "ack-failed-worker":
        findings = json.loads(FINDINGS_PATH.read_text(encoding="utf-8"))
        path = _handoff_record_path(args.dispatch)
        record = _read_handoff_record(args.dispatch)
        failed_categories = {"worker_failed_recovery_failed"}
        if record.get("status") != "acknowledged" and not any(
            i.get("category") in failed_categories and i.get("dispatch_id") == args.dispatch
            for i in findings.get("needs_owner_items", [])
        ):
            raise ValueError("dispatch 不在当前巡查结果中")
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_handoff_record(path, {**record, "status": "acknowledged", "acknowledged_at": utc_now_iso()})
        print(json.dumps({"acknowledged": args.dispatch}))
        return 0
    if args.command == "precheck":
        try:
            findings = run_patrol_scan(args.config)
        except Exception as exc:
            # precheck 报错返回 exit 0，由执行阶段向 Router Home 内部交接。
            payload = {
                "status": "error",
                "error": f"{type(exc).__name__}: {exc}",
                "traceback": traceback.format_exc()[-2000:],
                "checked_at": utc_now_iso(),
                "hint": "precheck 自身报错，唤醒巡查向 Router Home 内部交接自修",
            }
            try:
                OUT_DIR.mkdir(parents=True, exist_ok=True)
                PRECHECK_ERROR_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            except OSError:
                pass
            print(json.dumps({"precheck_error": payload["error"], "error_file": str(PRECHECK_ERROR_PATH)}, ensure_ascii=False))
            return 0
        if not findings.get("should_wake", findings.get("has_action", False)):
            try:
                PRECHECK_ERROR_PATH.unlink(missing_ok=True)
            except OSError:
                pass
            print("ALL_CLEAN")
            return 1
        print(json.dumps(findings["summary"], ensure_ascii=False))
        return 0

    def internal_result(category: str, reason: str) -> dict[str, Any]:
        item = {"category": category, "bot": "Router", "reason": reason}
        state = load_state()
        handoff = _handoff_internal_faults([item], state)
        save_state(state)
        return {"internal_faults": [item], "internal_handoff": handoff, "needs_owner_items": []}

    try:
        if PRECHECK_ERROR_PATH.is_file() and not args.fresh:
            failure = json.loads(PRECHECK_ERROR_PATH.read_text(encoding="utf-8"))
            checked = parse_reset_time(failure.get("checked_at"))
            old_findings = not FINDINGS_PATH.is_file() or PRECHECK_ERROR_PATH.stat().st_mtime > FINDINGS_PATH.stat().st_mtime
            if checked and utc_now() - checked < timedelta(minutes=15) and old_findings:
                result = internal_result("patrol_precheck_error", str(failure.get("error") or "预检失败"))
                print(json.dumps(result, ensure_ascii=False, indent=2))
                return 0
        result = execute_patrol(args.config, fresh=args.fresh)
    except Exception as exc:
        reason = f"{type(exc).__name__}: {exc}"
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        EXECUTION_ERROR_PATH.write_text(json.dumps(
            {"error": reason, "checked_at": utc_now_iso(), "traceback": traceback.format_exc()[-2000:]},
            ensure_ascii=False,
        ) + "\n", encoding="utf-8")
        result = internal_result("patrol_execution_error", reason)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
