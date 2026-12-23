#!/usr/bin/env python3
"""0-token precheck + automated in-place rescue patrol across all local Orca Bots.

Usage:
  python auto_patrol_rescue.py precheck   # Exit 0 ONLY when actionable/unknown issues exist; exit 1 when clean (0-token skip)
  python auto_patrol_rescue.py execute    # Execute rule-covered auto-switches & queue clears, and list items needing owner
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import subprocess
import sys
import time
import traceback
from pathlib import Path
from typing import Any

from quota_router import CONFIG_PATH, load_config, resolve_orca_bin
import collect_quota
import manage_queues
import reset_signals as reset_signal_engine
import scan_model_chats
import supervise_bots
import switch_chat

HERE = Path(__file__).resolve().parent
OUT_DIR = HERE / "out"
FINDINGS_PATH = OUT_DIR / "patrol-findings-live.json"
STATE_PATH = OUT_DIR / "auto-rescue-state.json"
RESET_SIGNALS_PATH = OUT_DIR / "reset-signals.json"
PRECHECK_ERROR_PATH = OUT_DIR / "patrol-precheck-error.json"
ROLLOVER_STATE_PATH = OUT_DIR / "auto-rollover-state.json"
ROLLOVER_STALL_HOURS = 6.0
COOLDOWN_HOURS = 2.0


# ---- Antigravity Cloud Code 瞬时 503（unknown model key）通用两级轻兜底 --------------------
AGY_503_RETRY_COOLDOWN_HOURS = 2.0
AGY_503_MIN_ACTIVITY_SECONDS = 120.0
AUTOMATION_RETRY_GATE_SECONDS = 1800.0
AGY_503_RETRY_PROMPT = (
    "上一轮因 Antigravity Cloud Code 瞬时 503（unknown model key）中断，现服务已恢复，请承接上一条待办继续执行。"
)

PROVIDER_FAMILY = {"gemini-neon": "gemini", "gpt-sol": "gpt"}
PRESET_FAMILY = {"neon": "gemini", "sol": "gpt"}

PROTECTED_MODELS = ("astra", "carbon", "opus", "claude", "sonnet")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_now_iso() -> str:
    return utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")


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
            if e.get("provider") == "gpt-sol" and e.get("window") == "weekly" and e.get("plan") == "pro"
        ),
        None,
    )
    five_h = next(
        (
            e
            for e in entries
            if e.get("provider") == "gpt-sol"
            and e.get("window") == "5h"
            and e.get("plan") == "pro"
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
    auto_switchable: list[dict[str, Any]] = []
    auto_retryable: list[dict[str, Any]] = []
    skipped_soon_automation_retry: list[dict[str, Any]] = []
    auto_clearable_queues: list[dict[str, Any]] = []
    needs_owner_items: list[dict[str, Any]] = []
    seen_sids: set[str] = set()

    # 0. 周余量突增（>= surge_reset_delta_percent）-> 手动用了重置卡/发生重置，立刻解掉对应 provider 的救援冷却
    quota_surges = _owner_payload(quota.get("quota_surges"))
    cleared_cooldown_sessions: list[str] = []
    if quota_surges:
        surged_families = {PROVIDER_FAMILY.get(str(s.get("provider"))) for s in quota_surges} - {None}
        rescued = state.get("rescued") if isinstance(state.get("rescued"), dict) else {}
        for chat in model_chats.get("chats") or []:
            sid = chat.get("session_id")
            if chat.get("family") in surged_families and sid in rescued:
                rescued.pop(sid, None)
                cleared_cooldown_sessions.append(sid)
        state["last_surge_cleared_at"] = ref_iso

    # 1. Process supervise_bots failures (model/quota failures)
    for issue in supervise.get("issues") or []:
        kind = str(issue.get("kind") or "")
        sid = str(issue.get("chat_id") or issue.get("session_id") or "").strip()
        bot = str(issue.get("bot") or issue.get("workspace") or "")
        title = str(issue.get("title") or sid[:8])
        if kind != "model_or_quota_failure" or not sid:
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
                # 第 2 级：原地轻试已用过仍再败（或 agy.usage 仍失败），GPT Pro 可用 -> 原地切 sol 兜底。
                auto_switchable.append({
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
                needs_owner_items.append({
                    "category": "same_provider_unknown_failure",
                    "bot": bot,
                    "session_id": sid,
                    "title": title,
                    "model": (chat or {}).get("model_short") or agent_l,
                    "reason": f"当前可用主力通道（{target_preset}）自身报错且并非跨通道额度枯竭，需核查：{snippet[:140]}",
                    **issue_extra,
                })
                continue
            auto_switchable.append({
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
    gpt_weekly = next((e for e in entries if e.get("provider") == "gpt-sol" and e.get("window") == "weekly" and e.get("plan") == "pro"), None)
    gpt_5h = next((e for e in entries if e.get("provider") == "gpt-sol" and e.get("window") == "5h" and e.get("plan") == "pro" and e.get("status") == "ok"), None)
    qf = (config.get("diy") or {}).get("quota_fields") or {}
    rp = config.get("routing_policy") or {}
    neon_min = float(qf.get("neon_20x_weekly_min_remaining_percent", 10.0))
    gpt_min = float(qf.get("gpt_pro_weekly_min_remaining_percent", 10.0))
    h5_min = float(rp.get("short_window_min_remaining_percent", 2.0))

    neon_5h_exhausted = neon_5h is not None and neon_5h.get("remaining_percent") is not None and float(neon_5h["remaining_percent"]) <= h5_min
    gpt_5h_exhausted = gpt_5h is not None and gpt_5h.get("remaining_percent") is not None and float(gpt_5h["remaining_percent"]) <= h5_min
    neon_exhausted = (
        (neon_weekly is not None and neon_weekly.get("remaining_percent") is not None and float(neon_weekly["remaining_percent"]) <= neon_min)
        or neon_5h_exhausted
    )
    gpt_exhausted = (
        (gpt_weekly is not None and gpt_weekly.get("remaining_percent") is not None and float(gpt_weekly["remaining_percent"]) < gpt_min)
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
        if sid in seen_sids or in_cooldown(state, sid, ref):
            continue
        if c["bot"] == "Router":
            continue
        fam = c.get("family")
        model_l = str(c.get("model") or "").lower()
        if any(k in model_l for k in PROTECTED_MODELS):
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

    # 2b. 精确时间直接重置冲刺：空闲且不在冲刺目标家族的固定 0.🧭主控 分析聊原地切过去；
    #     冲刺结束（重置落地）后若仍停在冲刺态且常规主力已换回另一通道，则原地切回并清空 sprint_switched。
    sprint_switched = state.get("sprint_switched") if isinstance(state.get("sprint_switched"), dict) else {}
    if sprint_active and sprint_preset and sprint_family:
        for bot_name, rec in (config.get("analysis_chats") or {}).items():
            if not isinstance(rec, dict):
                continue
            sid = str(rec.get("session_id") or "").strip()
            if not sid or sid in seen_sids:
                continue
            chat = by_sid.get(sid)
            if chat is None or chat.get("family") == sprint_family:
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
    elif sprint_switched and target_preset and target_preset != sprint_preset:
        want_family = PRESET_FAMILY.get(target_preset)
        for sid, info in list(sprint_switched.items()):
            chat = by_sid.get(sid)
            if chat is None:
                continue
            if want_family and chat.get("family") == want_family:
                sprint_switched.pop(sid, None)  # 已在常规主力上，清空标记
                continue
            if chat.get("busy") or sid in seen_sids:
                continue
            auto_switchable.append({
                "bot": (info or {}).get("bot") or chat.get("bot"),
                "session_id": sid,
                "title": chat.get("title") or "",
                "from_model": chat.get("model_short") or chat.get("model") or "",
                "to_preset": target_preset,
                "busy": False,
                "restore_sprint": True,
                "from_family": chat.get("family"),
                "reason": f"冲刺结束（重置已落地），常规主力已转为 {target_preset}，原地切回常规主力",
            })
            seen_sids.add(sid)

    # 3. Check stuck failed queued messages
    for row in failed_queues.get("chats") or []:
        sid = row["session_id"]
        cards = row.get("cards") or []
        reasons = [str(c.get("reason") or "") for c in cards]
        kinds = [str(c.get("kind") or "") for c in cards]
        # Known transient auth/network unreachable or usage limit cards -> auto-clearable (and if quota-driven, switch handles it)
        all_known_transient = all(
            any(k in (r.lower() + " " + kd.lower()) for k in ("antigravityauthunreachable", "couldn't reach google", "usage limit", "rate limit", "429", "用量上限"))
            for r, kd in zip(reasons, kinds)
        )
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

    has_action = bool(
        auto_switchable or auto_retryable or auto_clearable_queues or needs_owner_items
    )
    return {
        "checked_at": utc_now_iso(),
        "has_action": has_action,
        "quota_decision": decision,
        "quota_surges": quota_surges,
        "cleared_cooldown_sessions": cleared_cooldown_sessions,
        "sprint_active": sprint_active,
        "sprint_provider": sprint_provider,
        "summary": {
            "auto_switchable": len(auto_switchable),
            "auto_retryable": len(auto_retryable),
            "skipped_soon_automation_retry": len(skipped_soon_automation_retry),
            "auto_clearable_queues": len(auto_clearable_queues),
            "needs_owner_items": len(needs_owner_items),
        },
        "auto_switchable": auto_switchable,
        "auto_retryable": auto_retryable,
        "skipped_soon_automation_retry": skipped_soon_automation_retry,
        "auto_clearable_queues": auto_clearable_queues,
        "needs_owner_items": needs_owner_items,
    }


def _scan_runs_in_new_automations(quota: dict[str, Any], config: dict[str, Any]) -> list[dict[str, Any]]:
    """Find enabled `runsIn: new` automations bound to an exhausted Gemini/GPT provider."""
    entries = quota.get("entries") or []
    qf = (config.get("diy") or {}).get("quota_fields") or {}
    rp = config.get("routing_policy") or {}
    neon_min = float(qf.get("neon_20x_weekly_min_remaining_percent", 10.0))
    gpt_min = float(qf.get("gpt_pro_weekly_min_remaining_percent", 10.0))
    h5_min = float(rp.get("short_window_min_remaining_percent", 2.0))

    neon_w = next((e for e in entries if e.get("provider") == "gemini-neon" and e.get("window") == "weekly"), None)
    neon_5h = next((e for e in entries if e.get("provider") == "gemini-neon" and e.get("window") == "5h" and e.get("status") == "ok"), None)
    gpt_w = next((e for e in entries if e.get("provider") == "gpt-sol" and e.get("window") == "weekly" and e.get("plan") == "pro"), None)
    gpt_5h = next((e for e in entries if e.get("provider") == "gpt-sol" and e.get("window") == "5h" and e.get("plan") == "pro" and e.get("status") == "ok"), None)

    neon_bad = (
        (neon_w is not None and neon_w.get("remaining_percent") is not None and float(neon_w["remaining_percent"]) <= neon_min)
        or (neon_5h is not None and neon_5h.get("remaining_percent") is not None and float(neon_5h["remaining_percent"]) <= h5_min)
    )
    gpt_bad = (
        (gpt_w is not None and gpt_w.get("remaining_percent") is not None and float(gpt_w["remaining_percent"]) < gpt_min)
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
            cmd_hint = ""
            if target:
                res = switch_chat.resolve_preset(target, config)
                cmd_hint = f"orca automations edit {a.get('id')} --agent {res['agent']} --model {res['model']} --effort {res.get('effort') or 'medium'}"
            hits.append({
                "category": "runs_in_new_automation_stranded",
                "bot": str(a.get("name") or a.get("id") or "")[:40],
                "session_id": str(a.get("id") or ""),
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


def run_patrol_scan(config_path: str | Path | None = None) -> dict[str, Any]:
    t0 = time.monotonic()
    config = load_config(config_path)

    # 0-Token 收件箱兜底：先把 Muse 重置反馈同步进 out/reset-signals.json，随后 collect_quota 才能用最新信号定冲刺
    muse_sync = reset_signal_engine.sync_from_orca_inbox(config)

    # Run all 4 independent scans concurrently (cuts wall-clock latency from ~61s down to ~12-18s).
    with ThreadPoolExecutor(max_workers=4) as pool:
        f_quota = pool.submit(collect_quota.collect, config, timeout=60.0, state_dir=str(OUT_DIR))
        f_sup = pool.submit(supervise_bots.scan)
        f_models = pool.submit(scan_model_chats.scan_all_bot_chats, config_path)
        f_queues = pool.submit(manage_queues.scan_failed_queues, config_path)
        quota = f_quota.result()
        supervise = f_sup.result()
        model_chats = f_models.result()
        failed_queues = f_queues.result()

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
    if findings.get("cleared_cooldown_sessions"):
        save_state(state)
    extra_autos = _scan_runs_in_new_automations(quota, config)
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

    findings["should_wake"] = bool(findings.get("has_action"))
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

    state = load_state()
    cli_info = switch_chat.resolve_chat_model_cli(config)
    switched: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    retried: list[dict[str, Any]] = []
    extra_owner_items: list[dict[str, Any]] = []

    # 周余量突增 -> 响应扫描阶段已经记下的解冷却会话，确保本次执行也生效
    for sid in findings.get("cleared_cooldown_sessions") or []:
        (state.get("rescued") or {}).pop(sid, None)

    for item in findings.get("auto_switchable") or []:
        sid = item["session_id"]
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
        preset = item["to_preset"]
        try:
            resolved = switch_chat.resolve_preset(preset, config)
            res = switch_chat.switch_chat(
                sid,
                target_agent=resolved["agent"],
                target_model=resolved["model"],
                target_effort=resolved.get("effort"),
                text=f"Router 定时巡查检测到当前通道受限，已自动原地切换至 {resolved['agent']} / {resolved['model']}。请承接上下文继续未完成事项，无未完成事项则仅回复「已就绪」。",
                config=config,
                config_path=config_path,
                cli_info=cli_info,
            )
            record_rescue(state, sid, f"switch:{preset}")
            if item.get("sprint"):
                state.setdefault("sprint_switched", {})[sid] = {
                    "bot": item.get("bot"),
                    "from_family": item.get("from_family"),
                    "to_preset": preset,
                    "sprint_provider": item.get("sprint_provider"),
                    "sprint_event_id": item.get("sprint_event_id"),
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

    save_state(state)
    all_owner_items = list(findings.get("needs_owner_items") or []) + extra_owner_items
    return {
        "executed_at": utc_now_iso(),
        "quota_decision": findings.get("quota_decision"),
        "switched": switched,
        "retried": retried,
        "skipped": skipped,
        "cleared_queues": cleared_queues,
        "needs_owner_items": all_owner_items,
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

    args = parser.parse_args()
    if args.command == "precheck":
        try:
            findings = run_patrol_scan(args.config)
        except Exception as exc:
            # precheck 自身报错绝不能被当成「全绿 exit 1」吞掉：写错误文件并返回 exit 0 唤醒巡查建 Needs you
            payload = {
                "status": "error",
                "error": f"{type(exc).__name__}: {exc}",
                "traceback": traceback.format_exc()[-2000:],
                "checked_at": utc_now_iso(),
                "hint": "precheck 自身报错（不是扫描全绿），必须唤醒巡查建 Needs you",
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

    result = execute_patrol(args.config, fresh=args.fresh)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
