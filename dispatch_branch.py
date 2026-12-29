#!/usr/bin/env python3
"""v4 Layer 1 Router: dispatch analysis tasks to each Bot's dual-base fixed Layer 2 Analysis chats.

Layer 1 (main chat) owns quota preflight, vendor-locked routing (`💎agy主控` / `🧭gpt主控`),
idle-only effort smoothing, and rollover size monitoring. Layer 2 only analyzes/plans
and dispatches Layer 3 `[工作者]` workers via `dispatch_execution.py`.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from quota_router import CONFIG_PATH, load_config, utc_now_iso, resolve_orca_bin, sol_plan_allowed
from switch_chat import (
    DEFAULT_ANALYSIS_BASE_TITLE,
    format_analysis_title,
    inspect_chat,
    resolve_chat_model_cli,
    resolve_preset,
    switch_chat,
)


ROOT = Path(__file__).resolve().parent
COLLECTOR = ROOT / "collect_quota.py"

# ---- 老大铁律（Win 事项 433）：凡会耗 Token 的增强功能默认绝不自动触发 ----------------
# - `--effort xhigh` 仅限主人**显式手动点名**时使用，任何自动路径（含 conserve 省流档）都绝不自动选 xhigh；
# - 省流/充裕档在新建/换卷定档时按 `budget_tier` 设定 `effort`，热聊仅在安全空闲白名单状态下
#   同底座平滑调整（防打断运行中的会话）。
EFFORT_CHOICES = ("low", "medium", "high", "xhigh")
SAFE_IDLE_STATES = frozenset({"idle", "done", "completed", "ready", "stopped"})
VENDOR_CHOICES = ("auto", "agy", "codex")
VENDOR_BASE_TITLES = {
    "agy": "💎agy主控",
    "codex": "🧭gpt主控",
}
TASK_KIND_CHOICES = (
    "auto",
    "planning",
    "architecture",
    "security",
    "design",
    "review",
    "backend",
    "debug",
    "fix",
    "coding",
)
TASK_KIND_PREFERRED_VENDOR: dict[str, str] = {
    "planning": "agy",
    "architecture": "agy",
    "security": "agy",
    "design": "agy",
    "review": "codex",
    "backend": "codex",
    "debug": "codex",
    "fix": "codex",
    "coding": "codex",
}
DEFAULT_SOFT_5H_FLOOR_STANDARD = 20.0
DEFAULT_SOFT_5H_FLOOR_HIGH_TIER = 10.0
DEFAULT_REBALANCE_MARGIN_PERCENT = 15.0
CONSERVE_DOWNGRADE_FROM = "high"
CONSERVE_DOWNGRADE_TO = "medium"


def _to_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _extract_provider_entry(
    snapshot: dict[str, Any] | None,
    provider: str,
    window: str,
    config: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    entries = (snapshot or {}).get("entries")
    if not isinstance(entries, list):
        return None
    matches: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("provider") or "").strip().lower() != provider:
            continue
        if str(entry.get("window") or "").strip().lower() != window:
            continue
        if str(entry.get("status") or "").strip().lower() != "ok":
            continue
        if provider == "gpt-sol" and not sol_plan_allowed(entry.get("plan"), config):
            continue
        matches.append(entry)
    if not matches:
        return None
    if provider == "gemini-neon":
        active = [m for m in matches if m.get("active") is True]
        if active:
            return active[0]
    matches.sort(key=lambda m: _to_float(m.get("remaining_percent")) or -1.0, reverse=True)
    return matches[0]


def _get_soft_5h_floor(plan_tier: str, config: dict[str, Any] | None) -> float:
    rp = (config or {}).get("routing_policy") if isinstance((config or {}).get("routing_policy"), dict) else {}
    db = (config or {}).get("dynamic_budget") if isinstance((config or {}).get("dynamic_budget"), dict) else {}
    if plan_tier == "standard":
        for src in (rp, db):
            val = _to_float(src.get("standard_tier_soft_5h_floor_percent"))
            if val is not None:
                return val
            val = _to_float(src.get("standard_tier_min_5h_percent"))
            if val is not None:
                return val
        return DEFAULT_SOFT_5H_FLOOR_STANDARD
    for src in (rp, db):
        val = _to_float(src.get("high_tier_soft_5h_floor_percent"))
        if val is not None:
            return val
        val = _to_float(src.get("soft_5h_floor_percent"))
        if val is not None:
            return val
    return DEFAULT_SOFT_5H_FLOOR_HIGH_TIER


def _pool_available(
    snapshot: dict[str, Any] | None,
    vendor: str,
    config: dict[str, Any] | None,
) -> bool:
    routing = (snapshot or {}).get("routing") or {}
    decision = routing.get("decision") or {}
    dyn = routing.get("dynamic_budget") if isinstance(routing.get("dynamic_budget"), dict) else {}
    rp = (config or {}).get("routing_policy") if isinstance((config or {}).get("routing_policy"), dict) else {}
    h5_hard_floor = _to_float(rp.get("short_window_min_remaining_percent"))
    if h5_hard_floor is None:
        h5_hard_floor = 2.0

    provider = "gemini-neon" if vendor == "agy" else "gpt-sol"
    stage_name = "neon_main" if vendor == "agy" else "sol_pro"

    steps = routing.get("steps")
    if isinstance(steps, list):
        for step in steps:
            if isinstance(step, dict) and step.get("stage") == stage_name:
                if step.get("eligible") is True:
                    return True
                if step.get("eligible") is False:
                    return False

    h5_entry = _extract_provider_entry(snapshot, provider, "5h", config)
    h5_rem = _to_float(h5_entry.get("remaining_percent")) if h5_entry else None
    if h5_rem is not None and h5_rem <= h5_hard_floor:
        return False

    row = dyn.get(provider) if isinstance(dyn.get(provider), dict) else None
    if row is not None:
        tier = str(row.get("budget_tier") or "").strip().lower()
        if tier == "exhausted":
            return False
        if row.get("short_window_exhausted") is True:
            return False
        rem = _to_float(row.get("remaining_percent"))
        floor = _to_float(row.get("dynamic_floor"))
        if rem is not None and floor is not None and rem <= floor:
            return False
        return True

    if vendor == "codex":
        cands = routing.get("sol_candidates")
        if isinstance(cands, list):
            for cand in cands:
                if isinstance(cand, dict) and sol_plan_allowed(cand.get("plan"), config) and cand.get("eligible") is True:
                    return True

    if str(decision.get("provider") or "").strip().lower() == provider and str(decision.get("status") or "").strip().lower() == "ok":
        return True
    return False


def _active_direct_reset_sprint(snapshot: dict[str, Any] | None) -> tuple[bool, str | None, str]:
    routing = (snapshot or {}).get("routing") or {}
    decision = routing.get("decision") or {}
    dyn = routing.get("dynamic_budget") if isinstance(routing.get("dynamic_budget"), dict) else {}
    d_reason = str(decision.get("reason") or "").strip()
    sprint_active = bool(dyn.get("sprint_active") or decision.get("sprint_active"))
    sprint_provider = str(dyn.get("sprint_provider") or decision.get("sprint_provider") or "").strip().lower()
    simultaneous = bool(dyn.get("simultaneous_reset") or decision.get("simultaneous_reset") or sprint_provider == "both")
    if simultaneous:
        return False, "both", "simultaneous_reset_normal_balance"
    if d_reason in ("sol_direct_reset_sprint", "sol_countdown_auto_sprint"):
        return True, "gpt-sol", d_reason
    if d_reason in ("neon_direct_reset_sprint", "neon_countdown_auto_sprint"):
        return True, "gemini-neon", d_reason
    if sprint_active and sprint_provider in ("gpt-sol", "gemini-neon"):
        return True, sprint_provider, d_reason or f"{sprint_provider}_sprint"
    return False, None, d_reason


def resolve_task_kind_vendor(
    task_kind: str,
    snapshot: dict[str, Any] | None,
    config: dict[str, Any] | None,
) -> dict[str, Any]:
    """Resolve dual-base Layer 2 vendor from --task-kind with dual-side 5h soft rebalance."""
    from auto_patrol_rescue import infer_plan_tier

    kind = str(task_kind or "auto").strip().lower()
    agy_weekly = _extract_provider_entry(snapshot, "gemini-neon", "weekly", config)
    agy_5h_entry = _extract_provider_entry(snapshot, "gemini-neon", "5h", config)
    codex_weekly = _extract_provider_entry(snapshot, "gpt-sol", "weekly", config)
    codex_5h_entry = _extract_provider_entry(snapshot, "gpt-sol", "5h", config)

    agy_5h = _to_float(agy_5h_entry.get("remaining_percent")) if agy_5h_entry else None
    codex_5h = _to_float(codex_5h_entry.get("remaining_percent")) if codex_5h_entry else None
    agy_tier = infer_plan_tier("gemini-neon", agy_weekly or agy_5h_entry, config)
    codex_tier = infer_plan_tier("gpt-sol", codex_weekly or codex_5h_entry, config)
    agy_floor = _get_soft_5h_floor(agy_tier, config)
    codex_floor = _get_soft_5h_floor(codex_tier, config)

    preferred = TASK_KIND_PREFERRED_VENDOR.get(kind)
    base: dict[str, Any] = {
        "task_kind": kind,
        "preferred_vendor": preferred,
        "selected_vendor": None,
        "rebalanced_by_5h": False,
        "sprint_override": False,
        "both_available": False,
        "reason": "task_kind_auto",
        "agy_5h_remaining_percent": agy_5h,
        "codex_5h_remaining_percent": codex_5h,
        "agy_plan_tier": agy_tier,
        "codex_plan_tier": codex_tier,
        "agy_soft_5h_floor": agy_floor,
        "codex_soft_5h_floor": codex_floor,
    }
    if not preferred:
        return base

    sprint_active, sprint_provider, sprint_reason = _active_direct_reset_sprint(snapshot)
    if sprint_active and sprint_provider in ("gpt-sol", "gemini-neon"):
        base["sprint_override"] = True
        base["reason"] = f"sprint_priority_over_task_kind:{sprint_reason}"
        return base

    agy_ok = _pool_available(snapshot, "agy", config)
    codex_ok = _pool_available(snapshot, "codex", config)
    base["both_available"] = agy_ok and codex_ok
    if not (agy_ok and codex_ok):
        base["reason"] = "single_pool_quota_routing_priority"
        return base

    other = "codex" if preferred == "agy" else "agy"
    pref_5h = agy_5h if preferred == "agy" else codex_5h
    other_5h = codex_5h if preferred == "agy" else agy_5h
    pref_floor = agy_floor if preferred == "agy" else codex_floor
    other_floor = codex_floor if preferred == "agy" else agy_floor

    rp = (config or {}).get("routing_policy") if isinstance((config or {}).get("routing_policy"), dict) else {}
    margin = _to_float(rp.get("rebalance_5h_margin_percent"))
    if margin is None:
        margin = DEFAULT_REBALANCE_MARGIN_PERCENT

    if pref_5h is not None and pref_5h < pref_floor:
        if other_5h is not None and (other_5h >= other_floor or other_5h >= pref_5h + margin):
            base["selected_vendor"] = other
            base["rebalanced_by_5h"] = True
            base["reason"] = "task_kind_5h_rebalance"
            return base

    base["selected_vendor"] = preferred
    base["reason"] = f"task_kind_preferred_{preferred}"
    return base


def compute_upgrade_hint(
    snapshot: dict[str, Any] | None,
    config: dict[str, Any] | None,
    *,
    selected_provider: str | None = None,
) -> dict[str, Any]:
    """Read-only Leader hint for batch Astra/Carbon sprint upgrades; never mutates model locks."""
    from auto_patrol_rescue import DEFAULT_PLAN_TIERS, infer_plan_tier

    cfg = config or {}
    policy = cfg.get("premium_upgrade_policy") if isinstance(cfg.get("premium_upgrade_policy"), dict) else {}
    configured_tiers = policy.get("plan_tiers") if isinstance(policy.get("plan_tiers"), dict) else {}
    rp = cfg.get("routing_policy") if isinstance(cfg.get("routing_policy"), dict) else {}
    h5_min = _to_float(rp.get("short_window_min_remaining_percent"))
    if h5_min is None:
        h5_min = 2.0

    routing = (snapshot or {}).get("routing") or {}
    dyn = routing.get("dynamic_budget") if isinstance(routing.get("dynamic_budget"), dict) else {}
    sprint_active, sprint_provider, _ = _active_direct_reset_sprint(snapshot)

    def _tier_cfg(tier_name: str) -> dict[str, Any]:
        merged = dict(DEFAULT_PLAN_TIERS.get(tier_name, DEFAULT_PLAN_TIERS["standard"]))
        override = configured_tiers.get(tier_name)
        if isinstance(override, dict):
            merged.update(override)
        return merged

    def _hours_for(provider: str, weekly_entry: dict[str, Any] | None) -> float | None:
        row = dyn.get(provider) if isinstance(dyn.get(provider), dict) else {}
        h = _to_float(row.get("hours_to_reset"))
        if h is not None:
            return h
        reset_at = row.get("effective_reset_at") or (weekly_entry.get("reset_at") if weekly_entry else None)
        if not reset_at:
            return None
        try:
            dt = datetime.fromisoformat(str(reset_at).replace("Z", "+00:00"))
            return max(0.0, (dt - datetime.now(timezone.utc)).total_seconds() / 3600.0)
        except Exception:
            return None

    ordered_providers: list[str] = []
    sel_p = str(selected_provider or "").strip().lower()
    if sel_p in ("gpt-sol", "gemini-neon"):
        ordered_providers.append(sel_p)
    for p in ("gpt-sol", "gemini-neon"):
        if p not in ordered_providers:
            ordered_providers.append(p)

    blocked_standard_hint: dict[str, Any] | None = None
    first_eval: dict[str, Any] | None = None
    for provider in ordered_providers:
        weekly_entry = _extract_provider_entry(snapshot, provider, "weekly", cfg)
        h5_entry = _extract_provider_entry(snapshot, provider, "5h", cfg)
        row = dyn.get(provider) if isinstance(dyn.get(provider), dict) else {}
        tier = infer_plan_tier(provider, weekly_entry or h5_entry, cfg)
        tcfg = _tier_cfg(tier)
        rec_model = "astra" if provider == "gpt-sol" else "carbon"
        rec_label = "Astra" if provider == "gpt-sol" else "Carbon"
        base_label = "Sol" if provider == "gpt-sol" else "Neon"

        weekly_rem = _to_float(weekly_entry.get("remaining_percent")) if weekly_entry else _to_float(row.get("remaining_percent"))
        h5_rem = _to_float(h5_entry.get("remaining_percent")) if h5_entry else None
        hours = _hours_for(provider, weekly_entry)
        sprint_hit = sprint_active and sprint_provider == provider

        if first_eval is None:
            first_eval = {"tier": tier, "provider": provider}

        if tier == "standard" or not bool(tcfg.get("allow_upgrade", False)):
            if sprint_hit and blocked_standard_hint is None:
                blocked_standard_hint = {
                    "should_remind_owner": False,
                    "tier": tier,
                    "provider": provider,
                    "recommended_model": None,
                    "premium_blocked_by_plan_tier": "standard",
                    "reason": "standard_tier_no_premium_upgrade",
                    "message": f"{provider} 为 standard 档：已确认直接重置仅维持常规 {base_label} 冲刺，禁升 {rec_label}。",
                }
            continue

        default_before_h = 36.0
        default_min_w = 40.0
        default_min_5h = 20.0 if provider == "gemini-neon" else h5_min
        before_hours = _to_float(tcfg.get("before_reset_hours"))
        if before_hours is None:
            before_hours = _to_float(policy.get("gpt_before_reset_hours" if provider == "gpt-sol" else "gemini_before_reset_hours")) or default_before_h
        min_weekly = _to_float(tcfg.get("min_weekly_percent"))
        if min_weekly is None:
            min_weekly = _to_float(policy.get("gpt_before_reset_min_weekly_percent" if provider == "gpt-sol" else "gemini_before_reset_min_weekly_percent")) or default_min_w
        min_5h = _to_float(tcfg.get("min_5h_percent"))
        if min_5h is None:
            min_5h = _to_float(policy.get("gemini_before_reset_min_5h_percent")) if provider == "gemini-neon" else default_min_5h
            if min_5h is None:
                min_5h = default_min_5h
        h5_ok = h5_rem is None or (h5_rem > h5_min and h5_rem >= min_5h)

        sprint_allowed = sprint_hit and bool(tcfg.get("allow_direct_reset_sprint", False))
        window_hit = (
            hours is not None
            and hours <= before_hours
            and weekly_rem is not None
            and weekly_rem >= min_weekly
            and h5_ok
        )
        if sprint_allowed or window_hit:
            trigger = "direct_reset_sprint" if sprint_allowed else "before_reset_window"
            return {
                "should_remind_owner": True,
                "tier": tier,
                "provider": provider,
                "recommended_model": rec_model,
                "scope": str(tcfg.get("scope") or "all"),
                "reason": trigger,
                "hours_to_reset": hours,
                "weekly_remaining_percent": weekly_rem,
                "h5_remaining_percent": h5_rem,
                "message": (
                    f"检测到 {provider}（{tier} 档）满足"
                    f"{'已确认直接重置冲刺' if sprint_allowed else f'重置前 <={before_hours:g}h 且周余 {weekly_rem:.1f}%'}，"
                    f"可主动询问老大是否开启批量 {rec_label} 冲刺。"
                ),
            }

    if blocked_standard_hint is not None:
        return blocked_standard_hint

    primary_tier = first_eval["tier"] if first_eval else "standard"
    primary_provider = first_eval["provider"] if first_eval else None
    result: dict[str, Any] = {
        "should_remind_owner": False,
        "tier": primary_tier,
        "provider": primary_provider,
        "recommended_model": None,
        "reason": "not_in_upgrade_window",
        "message": "",
    }
    if primary_tier == "standard":
        result["premium_blocked_by_plan_tier"] = "standard"
    return result


def save_config(config: dict[str, Any], path: str | Path | None = None) -> None:
    target = Path(path) if path else CONFIG_PATH
    tmp = target.with_name(f"{target.name}.tmp.{os.getpid()}")
    tmp.write_text(
        json.dumps(config, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp, target)


def update_analysis_chat_record(
    bot: str,
    record: dict[str, Any],
    path: str | Path | None = None,
    *,
    remove_old_key: str | None = None,
    timeout_seconds: float = 20.0,
) -> dict[str, Any]:
    """Concurrency-safe read-modify-write for config.json -> analysis_chats[bot]."""
    target = Path(path) if path else CONFIG_PATH
    lock_path = target.with_name(f"{target.name}.lock")
    deadline = time.monotonic() + timeout_seconds
    fd: int | None = None
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_RDWR)
            os.write(fd, f"{os.getpid()}".encode("ascii"))
            break
        except FileExistsError:
            try:
                if time.time() - lock_path.stat().st_mtime > 60.0:
                    lock_path.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out waiting for config lock: {lock_path}")
            time.sleep(0.08)
    try:
        latest = load_config(target)
        analysis_chats = latest.setdefault("analysis_chats", {})
        if remove_old_key and remove_old_key != bot:
            analysis_chats.pop(remove_old_key, None)
        analysis_chats[bot] = record
        save_config(latest, target)
        return latest
    finally:
        if fd is not None:
            os.close(fd)
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def update_vendor_analysis_chat_record(
    bot: str,
    vendor: str,
    record: dict[str, Any],
    path: str | Path | None = None,
    *,
    timeout_seconds: float = 20.0,
) -> dict[str, Any]:
    """Concurrency-safe read-modify-write for config.json -> analysis_chats_by_vendor[bot][vendor].

    Never modifies the legacy `analysis_chats[bot]` entry.
    """
    target = Path(path) if path else CONFIG_PATH
    lock_path = target.with_name(f"{target.name}.lock")
    deadline = time.monotonic() + timeout_seconds
    fd: int | None = None
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_RDWR)
            os.write(fd, f"{os.getpid()}".encode("ascii"))
            break
        except FileExistsError:
            try:
                if time.time() - lock_path.stat().st_mtime > 60.0:
                    lock_path.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out waiting for config lock: {lock_path}")
            time.sleep(0.08)
    try:
        latest = load_config(target)
        by_vendor = latest.setdefault("analysis_chats_by_vendor", {})
        bot_map = by_vendor.get(bot)
        if not isinstance(bot_map, dict):
            bot_map = {}
            by_vendor[bot] = bot_map
        bot_map[vendor] = record
        save_config(latest, target)
        return latest
    finally:
        if fd is not None:
            os.close(fd)
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def resolve_existing_vendor_analysis_chat(
    bot_name: str,
    vendor: str,
    config: dict[str, Any],
) -> tuple[str | None, str | None]:
    """Look up a Bot's registered vendor-specific Layer 2 chat in analysis_chats_by_vendor[bot][vendor]."""
    by_vendor = config.get("analysis_chats_by_vendor")
    if not isinstance(by_vendor, dict):
        return None, None
    bot_map = by_vendor.get(bot_name)
    if not isinstance(bot_map, dict):
        for k, v in by_vendor.items():
            if k.strip().lower() == bot_name.strip().lower() and isinstance(v, dict):
                bot_map = v
                break
    if not isinstance(bot_map, dict):
        return None, None
    rec = bot_map.get(vendor)
    if isinstance(rec, dict) and str(rec.get("session_id") or "").strip():
        return str(rec["session_id"]).strip(), str(rec.get("bot_id") or "").strip() or None
    return None, None


def _orca_json_safe(args: list[str], timeout: int = 20) -> dict[str, Any] | None:
    try:
        proc = subprocess.run(
            [resolve_orca_bin(), *args, "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        if proc.returncode != 0:
            return None
        return json.loads(proc.stdout)
    except Exception:
        return None


def resolve_bot_identity(bot_name: str) -> dict[str, Any]:
    """Look up a Bot's permanent bot_id and its live chat session IDs."""
    bots_data = _orca_json_safe(["bot", "list"])
    bots = (bots_data or {}).get("result", {}).get("bots", [])
    bot_id = None
    for b in bots:
        if str(b.get("name") or "").strip().lower() == bot_name.strip().lower():
            bot_id = str(b.get("id") or "").strip() or None
            break

    chats_data = _orca_json_safe(["bot", "chats", "--bot", bot_name])
    chats = (chats_data or {}).get("result", {}).get("chats", [])
    return {"bot_id": bot_id, "chats": chats}


def resolve_budget_tier(snapshot: dict[str, Any] | None, route: dict[str, Any] | None) -> str | None:
    """Read the live `budget_tier` of the routed provider from a collector snapshot."""
    routing = (snapshot or {}).get("routing") or {}
    dynamic_budget = routing.get("dynamic_budget") or {}
    provider = str((route or {}).get("provider") or "").strip()
    if not provider or not isinstance(dynamic_budget, dict):
        return None
    row = dynamic_budget.get(provider)
    if isinstance(row, dict) and row.get("budget_tier"):
        return str(row.get("budget_tier"))
    alias = {"gemini-neon": "neon_provider", "gpt-sol": "sol_provider"}.get(provider)
    if alias:
        row = dynamic_budget.get(alias)
        if isinstance(row, dict) and row.get("budget_tier"):
            return str(row.get("budget_tier"))
    return None


def is_manual_claude_session(current_agent: str | None) -> bool:
    """Return True when a fixed Layer 2 chat was manually switched onto the Claude Code base."""
    return str(current_agent or "").strip().lower() == "claude"


def is_same_family_premium_preserved(
    current_agent: str | None,
    current_model: str | None,
    target_agent: str | None,
    target_model: str | None,
) -> bool:
    """Return True when reusing a session already on a higher same-family model.

    Prevents routine route dispatch (gpt-sol / gemini-neon) from silently downgrading
    Astra / Carbon sessions back to Sol / Neon. Cross-agent switches return False.
    """
    cur_agent = str(current_agent or "").strip().lower()
    tgt_agent = str(target_agent or "").strip().lower()
    if not cur_agent or not tgt_agent or cur_agent != tgt_agent:
        return False

    cur_model = str(current_model or "").strip().lower()
    tgt_model = str(target_model or "").strip().lower()
    if not cur_model or not tgt_model:
        return False

    if (
        "astra" in cur_model
        and "astra" not in tgt_model
        and ("sol" in tgt_model or "gpt-6-2" in tgt_model or "gpt-6.2" in tgt_model)
    ):
        return True

    if "carbon" in cur_model and "carbon" not in tgt_model and "neon" in tgt_model:
        return True

    return False


def resolve_existing_analysis_chat(
    bot_name: str,
    config: dict[str, Any],
    config_path: str | Path | None = None,
) -> tuple[str | None, str | None]:
    """Resolve a Bot's registered fixed Layer 2 chat even if the Bot was renamed in Orca.

    Returns (session_id, bot_id). Automatically migrates stale keys in config.json.
    """
    analysis_chats = config.get("analysis_chats") if isinstance(config.get("analysis_chats"), dict) else {}
    # 1. Exact key match
    rec = analysis_chats.get(bot_name)
    if isinstance(rec, dict) and str(rec.get("session_id") or "").strip():
        return str(rec["session_id"]).strip(), str(rec.get("bot_id") or "").strip() or None

    # 2. Case-insensitive key match
    for k, v in analysis_chats.items():
        if k.strip().lower() == bot_name.strip().lower() and isinstance(v, dict):
            sid = str(v.get("session_id") or "").strip()
            if sid:
                return sid, str(v.get("bot_id") or "").strip() or None

    # 3. Bot may have been renamed -> match by permanent bot_id or by chat membership
    ident = resolve_bot_identity(bot_name)
    bot_id = ident.get("bot_id")
    bot_chats = ident.get("chats") or []
    bot_chat_ids = {str(c.get("id") or "").strip() for c in bot_chats if c.get("id")}

    matched_old_key: str | None = None
    matched_rec: dict[str, Any] | None = None
    for old_key, v in analysis_chats.items():
        if not isinstance(v, dict):
            continue
        sid = str(v.get("session_id") or "").strip()
        if not sid:
            continue
        if (bot_id and str(v.get("bot_id") or "").strip() == bot_id) or (sid in bot_chat_ids):
            matched_old_key = old_key
            matched_rec = dict(v)
            break

    if matched_rec is not None:
        sid = str(matched_rec["session_id"]).strip()
        if bot_id:
            matched_rec["bot_id"] = bot_id
        matched_rec["updated_at"] = utc_now_iso()
        try:
            update_analysis_chat_record(
                bot_name,
                matched_rec,
                config_path,
                remove_old_key=matched_old_key,
            )
        except Exception:
            pass
        return sid, bot_id

    # 4. Last fallback: adopt an already-open `0.🧭主控：分析与规划` chat belonging to this Bot
    base_title = str(
        config.get("analysis_rollover", {}).get("default_title", DEFAULT_ANALYSIS_BASE_TITLE)
    ).strip()
    agents_data = _orca_json_safe(["agent", "list"])
    live_agents = {
        str(a.get("orcaSessionId")): a
        for a in ((agents_data or {}).get("result", {}).get("agents", []))
        if a.get("kind") == "chat" and a.get("orcaSessionId")
    }
    for c in bot_chats:
        sid = str(c.get("id") or "").strip()
        title = str(c.get("title") or "").strip()
        if sid and sid in live_agents and title.startswith(base_title):
            worktree = str(live_agents[sid].get("worktreeId") or "").strip() or "current"
            adopted = {
                **({"bot_id": bot_id} if bot_id else {}),
                "session_id": sid,
                "title": title,
                "worktree": worktree,
                "updated_at": utc_now_iso(),
            }
            try:
                update_analysis_chat_record(bot_name, adopted, config_path)
            except Exception:
                pass
            return sid, bot_id

    return None, bot_id


def run_collector(config_path: str | None = None) -> dict[str, Any]:
    command = [sys.executable, str(COLLECTOR)]
    if config_path:
        command.extend(["--config", config_path])
    result = subprocess.run(
        command,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
    )
    return json.loads(result.stdout)


def _default_branch_spec(route: dict[str, Any], config: dict[str, Any]) -> tuple[str, str, str] | None:
    choices = (
        config.get("diy", {})
        .get("layers", {})
        .get("analysis", {})
        .get("choices", {})
    )
    if route.get("provider") == "gemini-neon":
        choice = choices.get("neon", {})
        return (
            choice.get("agent", "antigravity"),
            choice.get("model", "gemini-4-neon"),
            choice.get("effort", "high"),
        )
    if route.get("provider") == "gpt-sol" and sol_plan_allowed(route.get("plan"), config):
        choice = choices.get("sol", {})
        return (
            choice.get("agent", "codex"),
            choice.get("model", "nas/group/gpt-6-2-sol"),
            choice.get("effort", "medium"),
        )
    return None


def resolve_l2_quota_effort(
    provider_budget_tier: str | None,
    default_effort: str,
    *,
    explicit_effort: str | None = None,
) -> tuple[str, str]:
    """Resolve (target_effort, effort_source) for Layer 2 Analyze from live provider budget_tier.

    - Explicit `--effort` always wins (`"explicit"`).
    - `sprint` / `abundant` -> `"high"` (`"quota_tier_sprint"` / `"quota_tier_abundant"`).
    - `normal` / `conserve` -> `"medium"` (keeps `"low"` if configured default is already `"low"`).
    - Missing / unknown tier -> falls back to `default_effort` (`"config_default"`).
    - Never auto-selects `"xhigh"`.
    """
    default_norm = str(default_effort or "medium").strip().lower() or "medium"
    if explicit_effort is not None and str(explicit_effort).strip():
        requested = str(explicit_effort).strip().lower()
        if requested not in EFFORT_CHOICES:
            raise ValueError(
                f"不支持的 --effort: {explicit_effort}（仅 {' / '.join(EFFORT_CHOICES)}）"
            )
        return requested, "explicit"

    tier = str(provider_budget_tier or "").strip().lower()
    if tier in ("sprint", "abundant"):
        return "high", f"quota_tier_{tier}"
    if tier in ("normal", "conserve"):
        target = "low" if default_norm == "low" else "medium"
        return target, f"quota_tier_{tier}"
    return ("high" if default_norm == "xhigh" else default_norm), "config_default"


def get_session_state(session_id: str) -> str | None:
    """Return live session state (e.g. 'working', 'idle') from `orca agent list`, or None if unavailable."""
    agents_data = _orca_json_safe(["agent", "list"])
    agents = (agents_data or {}).get("result", {}).get("agents", [])
    if not isinstance(agents, list):
        return None
    for item in agents:
        if isinstance(item, dict) and str(item.get("orcaSessionId") or "").strip() == session_id:
            state = item.get("state")
            return str(state).strip().lower() if state is not None else None
    return None


def smooth_update_session_effort(
    session_id: str,
    target_effort: str,
    *,
    cli_info: dict[str, Any],
) -> dict[str, Any]:
    """In-place same-base effort update via chat model CLI without touching title or switching agent."""
    cmd = [
        *cli_info["command"],
        "chat",
        "model",
        "--session",
        session_id,
        "--effort",
        target_effort,
        "--json",
    ]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        return {"ok": False, "error": detail or f"exit_{proc.returncode}"}
    try:
        payload = json.loads(proc.stdout or "{}")
        return {"ok": payload.get("ok", False) is True, "result": payload.get("result", {}), "error": payload.get("error")}
    except (ValueError, TypeError):
        return {"ok": True, "result": (proc.stdout or "").strip()}


def branch_spec_detail(
    route: dict[str, Any],
    config: dict[str, Any],
    *,
    budget_tier: str | None = None,
    effort_override: str | None = None,
    is_new_chat: bool = False,
) -> dict[str, Any] | None:
    """Resolve agent/model/effort with quota-tier adaptive rules (backward-compatible tuple via `branch_spec`).

    1. 显式 `--effort low|medium|high|xhigh` → 按显式值生效（`xhigh` 仅主人手动点名才会出现）；
    2. 否则按该底座实时 `budget_tier` 自动决策（**绝不自动选 xhigh**）：
       - `sprint` / `abundant` → `high`
       - `normal` / `conserve` → `medium`（若配置默认本就是 `low` 则保留 `low`）
       - 档位缺失/未知 → 回退 `default_effort`。
    3. 复用已有固定主控时仅在空闲（非 `working`）下同底座平滑调 `effort`，绝不打断运行中会话。
    """
    base = _default_branch_spec(route, config)
    if base is None:
        return None
    agent, model, default_effort = base
    effort, source = resolve_l2_quota_effort(
        budget_tier,
        default_effort,
        explicit_effort=effort_override,
    )
    tier_norm = str(budget_tier or "").strip().lower()
    downgraded = (
        tier_norm == "conserve"
        and str(default_effort or "").strip().lower() == CONSERVE_DOWNGRADE_FROM
        and effort == CONSERVE_DOWNGRADE_TO
        and source != "explicit"
    )
    return {
        "agent": agent,
        "model": model,
        "effort": effort,
        "provider": route.get("provider"),
        "is_new_chat": bool(is_new_chat),
        "budget_tier": budget_tier,
        "default_effort": default_effort,
        "effort_source": source,
        "conserve_downgraded_effort": downgraded,
        "auto_xhigh": False,  # 铁律：任何自动路径都不选 xhigh
    }


def branch_spec(
    route: dict[str, Any],
    config: dict[str, Any],
    *,
    budget_tier: str | None = None,
    effort_override: str | None = None,
    is_new_chat: bool = False,
) -> tuple[str, str, str] | None:
    """Backward-compatible (agent, model, effort) tuple; see `branch_spec_detail` for the cost rules."""
    detail = branch_spec_detail(
        route,
        config,
        budget_tier=budget_tier,
        effort_override=effort_override,
        is_new_chat=is_new_chat,
    )
    if detail is None:
        return None
    return detail["agent"], detail["model"], detail["effort"]


def handoff_subject(task: str) -> str:
    """Short, single-line subject for the Layer 2 handoff message (Orca shows it in the chat)."""
    first = ""
    for line in str(task or "").splitlines():
        if line.strip():
            first = " ".join(line.split())
            break
    if not first:
        first = "分析与规划任务"
    if len(first) > 48:
        first = first[:48] + "…"
    return f"0.🧭主控任务：{first}"


def _parse_json_stdout(text: str) -> dict[str, Any] | None:
    raw = (text or "").strip()
    if not raw:
        return None
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except Exception:
        pass
    for line in raw.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            data = json.loads(line)
        except Exception:
            continue
        if isinstance(data, dict):
            return data
    return None


def _orca_error_text(stdout: str, stderr: str) -> str:
    payload = _parse_json_stdout(stdout)
    if isinstance(payload, dict):
        err = payload.get("error")
        if isinstance(err, dict):
            code = str(err.get("code") or "").strip()
            msg = str(err.get("message") or "").strip()
            joined = " ".join(part for part in (code, msg) if part)
            if joined:
                return joined[:300]
        elif err:
            return str(err)[:300]
    return ((stderr or "") + " " + (stdout or "")).strip()[:300]


def send_orchestration_handoff(
    bot_name: str,
    session_id: str,
    subject: str,
    prompt: str,
    *,
    timeout: int = 60,
    steer: bool = False,
) -> dict[str, Any]:
    """Deliver the Layer 2 task via Orca's native `orchestration send --type handoff`.

    Orca then natively attaches the `[Reply: orca orchestration reply --id <msg_id> ...]` two-way
    receipt channel, so the fixed Layer 2 chat can always report back to the Layer 1 main chat.
    The prompt is written to a temp UTF-8 file and passed through `--body-file` to dodge Windows
    command-line quoting / newline / length truncation; the temp file is always cleaned up.
    """
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            newline="\n",
            prefix="quota-router-l2-",
            suffix=".md",
            delete=False,
        ) as handle:
            handle.write(prompt)
            tmp_path = Path(handle.name)
        command = [
            resolve_orca_bin(),
            "orchestration",
            "send",
            "--to",
            f"bot:{bot_name}",
            "--chat",
            session_id,
            "--type",
            "handoff",
            "--subject",
            subject,
            "--body-file",
            str(tmp_path),
        ]
        if steer:
            # 急刹车转向：只对正在运行的第二层 `0.🧭主控` 有效（实测对 dsh 第三层工人无效）。
            command.append("--interrupt")
        command.append("--json")
        proc = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        payload = _parse_json_stdout(proc.stdout)
        ok = proc.returncode == 0 and not (isinstance(payload, dict) and payload.get("ok") is False)
        if ok:
            return {"ok": True, "payload": payload, "error": None}
        return {"ok": False, "payload": payload, "error": _orca_error_text(proc.stdout, proc.stderr)}
    except Exception as exc:
        return {"ok": False, "payload": None, "error": f"{type(exc).__name__}: {exc}"[:300]}
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass


def deliver_analysis_prompt(
    prompt: str,
    session_id: str,
    *,
    bot_name: str | None = None,
    subject: str = "",
    timeout: int = 60,
    steer: bool = False,
) -> dict[str, Any]:
    """Send a Layer 2 task: native orchestration handoff first, `orca agent send` as fallback."""
    subject = subject or "0.🧭主控任务"
    handoff_error: str | None = None
    if bot_name:
        handoff = send_orchestration_handoff(
            bot_name, session_id, subject, prompt, timeout=timeout, steer=steer
        )
        if handoff["ok"]:
            return {
                "delivery_mode": "orchestration_handoff",
                "handoff_subject": subject,
                "handoff": handoff["payload"],
                "send": None,
                "handoff_error": None,
                "steered": bool(steer),
            }
        handoff_error = handoff["error"]
    send_command = [resolve_orca_bin(), "agent", "send", session_id, prompt]
    if steer:
        # `--now` 急刹车：同样只对正在运行的第二层 `0.🧭主控` 有效，别指望对 dsh 工人 --interrupt。
        send_command.append("--now")
    send_command.append("--json")
    sent = subprocess.run(
        send_command,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    return {
        "delivery_mode": "agent_send_fallback",
        "handoff_subject": subject if bot_name else None,
        "handoff": None,
        "send": _parse_json_stdout(sent.stdout),
        "handoff_error": handoff_error,
        "steered": bool(steer),
    }


def analysis_prompt(
    task: str,
    snapshot: dict[str, Any],
    context: str,
    *,
    is_new_chat: bool,
    bot_name: str | None = None,
    owner_verbatim: str | None = None,
) -> str:
    route = snapshot["routing"]["decision"]
    target_bot = str(bot_name or "").strip() or "<本Bot名>"
    header = (
        "你是本 Bot 固定的第二层「分析与规划」专用聊天（v4 双常驻底座架构：`💎agy主控` / `🧭gpt主控`）。"
        if is_new_chat
        else "第一层路由层发来新的分析与规划任务："
    )
    verbatim = f"【主人原文（原样传递，禁止改写、放大或夹带主观解读）】\n{owner_verbatim}\n\n" if owner_verbatim is not None else ""
    rule = "【Skill 优先与防添油加醋铁律】只按主人原文、适用 SKILL.md 路径与硬边界执行；工作区/Bot 的 SKILL.md 优先级高于派单口头转述，严禁因顺口参考绕开 SKILL.md，也严禁把局部一次性偏好放大写入 MEMORY.md。"
    return f"""{verbatim}{rule}

{header}

任务：
{task}

实时额度路由（由第一层采集并决定）：
{json.dumps(route, ensure_ascii=False, indent=2)}

已有上下文：
{context or "无。"}

第二层硬规则（严格遵守）：
1. 只做分析、规划、拆解方案与结果验收，**绝对不能自己动手执行具体 work**（改代码/跑长命令/改线上），以节省贵模型额度。
2. 切模型、查额度、撞限救援与防膨胀换卷均由第一层主聊天负责，你无需自己切换模型。
3. 分析规划完成后，由你直接拍板调用 `dispatch_execution.py`（底层 `orca orchestration worker-start`）派发挂在 Bot 下方的第三层 `[工作者]` 子聊天去落地，干完自动 2 分钟关闭归档：
   - 默认走智能三主力路由：`python "{ROOT / 'dispatch_execution.py'}" --choice auto --complexity low|medium|high [--task-kind auto|frontend|ui|docs|backend|fix|ops|bulk|review] [--critical-chain] --task "<任务>" --handoff "<方案>" --owner-verbatim "<主人原话>"`
   - 三主力分工：`--complexity low` 优先走 `free` 免费池（重要业务链加 `--critical-chain` 严禁落 `free`）；`medium|high` 按任务类型在 `Helium`（前端/UI/文档）、`Terra`（后端/修bug/运维）、`DeepSeek`（批量杂活）间分流；三主力均不可用时暂停回传 L1 请主人拍板，绝不静默降级 `free`
   - **唯一例外**：只有主人明确授权“用 Neon/Sol 自己做”时，才用 `--choice self-neon --owner-approved` 或 `--choice self-sol --owner-approved` 新建一个第三层 `[工作者]` 子聊天去执行，绝不在本固定分析聊天里直接动手！
4. 双/三方会审或 `pjdsh`/`pjpi` 仅在主人明确点名时调用 `dispatch_review.py` / `dispatch_worker.py`（同样以 `[工作者]` 子聊天执行）。
5. **完成后必须回传第一层主聊天（铁律，两道硬保险，违反即断链）**：
   - **严禁只在 `💎agy主控` / `🧭gpt主控`（或旧 `0.🧭主控`）聊天窗口里输出完事而不回传第一层**——第一层主聊天收不到结论就等于断链，老大也永远看不到回报。
   - 回传目标：`bot:{target_bot}`（本 Bot 的第一层主聊天）。
   - 若本任务派了第三层 `[工作者]`：必须等全部工作者 `worker_done` 验收汇总后**一次性**回传，半截派发中不要提前静默结案。
   - **第一道（优先，原路回执）**：若本条消息带有 `[Reply: orca orchestration reply --id <msg_id> ...]` 句柄，完成后**必须**调用
     `orca orchestration reply --id <msg_id> --body-file <精炼结论文件>`
     原路回传，唤醒第一层主聊天。
   - **第二道（无句柄时主动推回，自动兼容 Home 换卷）**：若没有 `[Reply: ...]` 句柄（如新建聊天、切模型重发，或 reply 因原 Home 换卷报 `terminal_not_found`），**必须**调用
     `orca orchestration send --to bot:{target_bot} --type handoff --subject '主控结论：<任务简题>' --body-file <精炼结论文件>`
     把结论主动推回该 Bot 当前最新的第一层主聊天。
   - 回传内容保持精炼、结论先行；若有需要老大拍板的选项一并标明，交由第一层主聊天回复老大并挂右侧 `Needs you` 卡片。
   - **防吞结论硬提醒（必填）**：回传第一层时，请在正文末尾加一行提醒：「`【请第一层在主聊天底部用 3-5 句明文向老大总结本结论，勿因卡片折叠只写「下一步」或 NO_REPLY】`」，确保即使第一层上下文很长或遇到 Orca 针对跨 Bot 卡片的 `don't repeat` 提示，也能被回执本身拉回并明文回复老大。
"""


def check_rollover_health(session_id: str, config: dict[str, Any]) -> dict[str, Any]:
    """Read recent messages of the fixed Layer 2 chat and report if Layer 1 should roll it over."""
    limits = config.get("analysis_rollover", {})
    max_messages = int(limits.get("max_messages", 40))
    max_chars = int(limits.get("max_chars", 60000))
    try:
        proc = subprocess.run(
            [resolve_orca_bin(), "agent", "read", session_id, "--limit", str(min(max_messages + 10, 100)), "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        if proc.returncode != 0:
            return {"checked": False, "rollover_recommended": False, "error": (proc.stderr or proc.stdout).strip()[:160]}
        data = json.loads(proc.stdout)
        entries = data.get("result", {}).get("entries", [])
        messages_only = [e for e in entries if e.get("kind") == "message" or e.get("role") in {"user", "assistant"}]
        msg_count = len(messages_only)
        total_chars = sum(len(str(e.get("text") or "")) for e in entries)
        recommended = msg_count >= max_messages or total_chars >= max_chars
        return {
            "checked": True,
            "messages": msg_count,
            "chars": total_chars,
            "max_messages": max_messages,
            "max_chars": max_chars,
            "rollover_recommended": recommended,
        }
    except Exception as exc:
        return {"checked": False, "rollover_recommended": False, "error": str(exc)[:160]}


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(
        description="v3 Layer 1 Router: route analysis task into a Bot's single fixed Layer 2 Analysis chat."
    )
    parser.add_argument("--owner-verbatim", default=None, help="Owner request, passed through verbatim.")
    parser.add_argument("--task", required=True)
    parser.add_argument("--context", default="")
    parser.add_argument("--bot", help="Bot name key in config.json -> analysis_chats (recommended).")
    parser.add_argument("--session", help="Explicit fixed Layer 2 analysis chat sessionId override.")
    parser.add_argument("--workspace", default="current")
    parser.add_argument("--force-account")
    parser.add_argument("--snapshot")
    parser.add_argument("--title")
    parser.add_argument("--config")
    parser.add_argument(
        "--new-chat",
        action="store_true",
        help="Force creating a brand-new fixed analysis chat instead of reusing the registered one.",
    )
    parser.add_argument(
        "--effort",
        choices=EFFORT_CHOICES,
        help=(
            "显式指定第二层 effort（low|medium|high|xhigh）。铁律：xhigh 仅限主人明确手动点名，"
            "任何自动路径（含 conserve 省流档）都绝不自动选 xhigh；不传时新建/换卷定档会按 "
            "budget_tier 自动把 conserve 档的 high 降为 medium，热聊中途绝不横跳。"
        ),
    )
    parser.add_argument(
        "--preset",
        choices=("auto", "claude"),
        default="auto",
        help="Layer 2 routing preset (default: auto = Neon<->Sol; claude requires --owner-approved).",
    )
    parser.add_argument(
        "--vendor",
        choices=VENDOR_CHOICES,
        default="auto",
        help="Dual-base Layer 2 vendor lock: auto (prefer registered analysis_chats_by_vendor, fallback legacy analysis_chats), agy (💎agy主控), codex (🧭gpt主控).",
    )
    parser.add_argument(
        "--task-kind",
        choices=TASK_KIND_CHOICES,
        default="auto",
        help=(
            "Code-level Layer 2 task kind routing (only when --vendor auto and not in active direct reset sprint): "
            "planning|architecture|security|design -> prefer agy (Neon); "
            "review|backend|debug|fix|coding -> prefer codex (Sol). "
            "Automatically rebalances when preferred base 5h falls below plan-tier soft floor (standard 20%%, 5x/20x 10%%)."
        ),
    )
    parser.add_argument(
        "--force-claude",
        action="store_true",
        help="Explicitly dispatch this Layer 2 task to manual-only Claude Code (requires --owner-approved).",
    )
    parser.add_argument(
        "--owner-approved",
        action="store_true",
        help="Confirm explicit owner authorization for manual-only presets such as claude.",
    )
    parser.add_argument(
        "--steer",
        action="store_true",
        help=(
            "急刹车/急补关键条件：仅对正在运行的第二层 0.🧭主控（复用 existing_session 且无需切模型）生效，"
            "handoff 追加 --interrupt / agent send 追加 --now。不要指望对 dsh 第三层工人使用 --interrupt"
            "（实测对 dsh 工人无效）；新建聊天或需要切模型时该参数不生效。"
        ),
    )
    args = parser.parse_args()

    force_claude = bool(args.force_claude or args.preset == "claude")
    vendor = str(args.vendor or "auto").strip().lower()
    task_kind = str(args.task_kind or "auto").strip().lower()
    use_vendor_registry = (vendor in ("agy", "codex")) and not force_claude
    config = load_config(args.config)
    snapshot = run_collector(args.config)
    if args.snapshot:
        Path(args.snapshot).write_text(
            json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    route = snapshot["routing"]["decision"]
    task_kind_info: dict[str, Any] | None = None
    task_kind_selected_vendor: str | None = None
    if force_claude:
        claude_resolved = resolve_preset("claude", config, owner_approved=args.owner_approved)
        detail = {
            "agent": claude_resolved["agent"],
            "model": claude_resolved["model"],
            "effort": args.effort or claude_resolved["effort"],
            "provider": "claude-manual",
            "is_new_chat": False,
            "budget_tier": None,
            "default_effort": claude_resolved["effort"],
            "effort_source": "explicit" if args.effort else "config_default",
            "conserve_downgraded_effort": False,
            "auto_xhigh": False,
        }
        route = {
            "status": "ok",
            "provider": "claude-manual",
            "agent": claude_resolved["agent"],
            "model": claude_resolved["model"],
            "effort": detail["effort"],
            "reason": "owner_forced_claude",
        }
        budget_tier = None
    elif use_vendor_registry:
        vendor_preset = "neon" if vendor == "agy" else "sol"
        vendor_provider = "gemini-neon" if vendor == "agy" else "gpt-sol"
        if not _pool_available(snapshot, vendor, config):
            print(
                json.dumps(
                    {
                        "launched": False,
                        "routed": False,
                        "status": "quota_exhausted",
                        "vendor": vendor,
                        "provider": vendor_provider,
                        "reason": f"vendor_{vendor}_quota_unavailable",
                        "owner_decision_report": (snapshot.get("routing") or {}).get("owner_decision_report"),
                        "message": f"锁定底座 {vendor}（{vendor_provider}）当前不满足双窗可用门控，已拦截派发。",
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0
        vendor_entry = _extract_provider_entry(snapshot, vendor_provider, "weekly", config) or _extract_provider_entry(snapshot, vendor_provider, "5h", config)
        actual_plan = str((vendor_entry or {}).get("plan") or "").strip().lower() or None
        if vendor == "codex" and actual_plan is None:
            allowed_plans = ((config.get("routing_policy") or {}).get("sol_allowed_plans")) or ["pro", "plus"]
            actual_plan = str(allowed_plans[0]).strip().lower() if allowed_plans else "pro"
        vendor_resolved = resolve_preset(vendor_preset, config, snapshot=snapshot)
        route = {
            "status": "ok",
            "provider": vendor_provider,
            "agent": vendor_resolved["agent"],
            "model": vendor_resolved["model"],
            "effort": vendor_resolved["effort"],
            "plan": actual_plan if vendor == "codex" else None,
            "reason": f"vendor_locked_{vendor}",
        }
        budget_tier = resolve_budget_tier(snapshot, route)
        detail = branch_spec_detail(
            route,
            config,
            budget_tier=budget_tier,
            effort_override=args.effort,
            is_new_chat=True,
        )
        if detail is None:
            print(
                json.dumps(
                    {
                        "launched": False,
                        "routed": False,
                        "status": "plan_not_allowed",
                        "vendor": vendor,
                        "route": route,
                        "message": f"锁定底座 {vendor}（plan={route.get('plan')}）不被当前策略允许。",
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0
    else:
        if args.force_account:
            main_account = config["neon"]["roles"]["main"]["account"]
            forced = next((
                entry for entry in snapshot["entries"]
                if entry["account"] == args.force_account
                and entry["window"] == "weekly"
                and entry["status"] == "ok"
                and (
                    (entry["provider"] == "gpt-sol" and sol_plan_allowed(entry.get("plan"), config))
                    or (entry["provider"] == "gemini-neon" and entry["account"] == main_account and entry.get("active"))
                )
            ), None)
            if forced is None:
                parser.error("强制账号必须是已核验的 GPT Pro 或当前选中的 Neon 20x")
            route = {**forced, "reason": "owner_forced_account"}
            snapshot["routing"]["decision"] = route
        elif task_kind != "auto":
            task_kind_info = resolve_task_kind_vendor(task_kind, snapshot, config)
            selected_tk_vendor = task_kind_info.get("selected_vendor")
            if selected_tk_vendor in ("agy", "codex"):
                task_kind_selected_vendor = selected_tk_vendor
                vendor_preset = "neon" if selected_tk_vendor == "agy" else "sol"
                vendor_provider = "gemini-neon" if selected_tk_vendor == "agy" else "gpt-sol"
                vendor_entry = _extract_provider_entry(snapshot, vendor_provider, "weekly", config) or _extract_provider_entry(snapshot, vendor_provider, "5h", config)
                actual_plan = str((vendor_entry or {}).get("plan") or "").strip().lower() or None
                if selected_tk_vendor == "codex" and actual_plan is None:
                    allowed_plans = ((config.get("routing_policy") or {}).get("sol_allowed_plans")) or ["pro", "plus"]
                    actual_plan = str(allowed_plans[0]).strip().lower() if allowed_plans else "pro"
                vendor_resolved = resolve_preset(vendor_preset, config, snapshot=snapshot)
                route = {
                    "status": "ok",
                    "provider": vendor_provider,
                    "agent": vendor_resolved["agent"],
                    "model": vendor_resolved["model"],
                    "effort": vendor_resolved["effort"],
                    "plan": actual_plan if selected_tk_vendor == "codex" else None,
                    "reason": task_kind_info["reason"],
                }

        budget_tier = resolve_budget_tier(snapshot, route)
        if branch_spec(
            route, config, budget_tier=budget_tier, effort_override=args.effort, is_new_chat=True
        ) is None:
            print(
                json.dumps(
                    {
                        "launched": False,
                        "routed": False,
                        "status": route.get("status"),
                        "route": route,
                        "owner_decision_report": snapshot["routing"].get("owner_decision_report"),
                        "message": "没有符合条件的分析账号。第一层主聊天应给出强行使用或定时任务两个选项。",
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0

    # Resolve existing fixed Layer 2 session for this Bot unless --new-chat is explicitly requested.
    existing_session: str | None = None
    resolved_bot_id: str | None = None
    auto_matched_vendor: str | None = None
    auto_inferred_vendor: str | None = None
    if not force_claude and not use_vendor_registry:
        route_provider = str(route.get("provider") or "").strip().lower()
        route_agent = str(route.get("agent") or "").strip().lower()
        if route_provider == "gemini-neon" or route_agent == "antigravity":
            auto_inferred_vendor = "agy"
        elif route_provider == "gpt-sol" or route_agent == "codex":
            auto_inferred_vendor = "codex"
    if not args.new_chat:
        if args.session:
            existing_session = args.session.strip()
        elif args.bot:
            if use_vendor_registry:
                existing_session, resolved_bot_id = resolve_existing_vendor_analysis_chat(
                    args.bot, vendor, config
                )
            elif not force_claude:
                # --vendor auto: prefer registered vendor-locked analysis chat matching the routed family
                if auto_inferred_vendor:
                    v_sid, v_bot_id = resolve_existing_vendor_analysis_chat(
                        args.bot, auto_inferred_vendor, config
                    )
                    if v_sid:
                        existing_session = v_sid
                        resolved_bot_id = v_bot_id
                        auto_matched_vendor = auto_inferred_vendor
                if not existing_session:
                    existing_session, resolved_bot_id = resolve_existing_analysis_chat(
                        args.bot, config, args.config
                    )
            else:
                existing_session, resolved_bot_id = resolve_existing_analysis_chat(
                    args.bot, config, args.config
                )

    new_auto_vendor: str | None = (
        auto_inferred_vendor
        if (not use_vendor_registry and not force_claude and not existing_session and not task_kind_selected_vendor and auto_inferred_vendor in VENDOR_BASE_TITLES)
        else None
    )
    effective_vendor = vendor if use_vendor_registry else (task_kind_selected_vendor or auto_matched_vendor or new_auto_vendor)
    report_vendor_registry = bool(use_vendor_registry or auto_matched_vendor or new_auto_vendor)
    upgrade_hint = compute_upgrade_hint(
        snapshot,
        config,
        selected_provider=str(route.get("provider") or "").strip().lower() or None,
    )
    tk_fields: dict[str, Any] = {}
    if task_kind_info is not None:
        tk_fields = {
            "task_kind": task_kind,
            "preferred_vendor": task_kind_info["preferred_vendor"],
            "selected_vendor": task_kind_info["selected_vendor"] or effective_vendor,
            "rebalanced_by_5h": task_kind_info["rebalanced_by_5h"],
            "task_kind_reason": task_kind_info["reason"],
            "agy_5h_remaining_percent": task_kind_info["agy_5h_remaining_percent"],
            "codex_5h_remaining_percent": task_kind_info["codex_5h_remaining_percent"],
            "agy_plan_tier": task_kind_info["agy_plan_tier"],
            "codex_plan_tier": task_kind_info["codex_plan_tier"],
        }

    # 省流自动降 medium 只在「新建 0.🧭主控 / 换卷 rebuild 定档」时生效；热聊复用绝不横跳。
    if not force_claude:
        detail = branch_spec_detail(
            route,
            config,
            budget_tier=budget_tier,
            effort_override=args.effort,
            is_new_chat=existing_session is None,
        )
    else:
        detail["is_new_chat"] = existing_session is None
    agent, model, effort = detail["agent"], detail["model"], detail["effort"]
    conserve_downgraded = bool(detail["conserve_downgraded_effort"])
    if effective_vendor in VENDOR_BASE_TITLES:
        title = args.title or VENDOR_BASE_TITLES[effective_vendor]
    else:
        default_title = config.get("analysis_rollover", {}).get("default_title", DEFAULT_ANALYSIS_BASE_TITLE)
        title = format_analysis_title(args.title or default_title, agent, model)

    if existing_session:
        health = check_rollover_health(existing_session, config)
        prompt = analysis_prompt(
            args.task, snapshot, args.context, is_new_chat=False, bot_name=args.bot, owner_verbatim=args.owner_verbatim
        )
        cli_info = resolve_chat_model_cli(config)
        current: dict[str, Any] = {}
        manual_model_preserved = False
        preserved_reason: str | None = None
        premium_model_preserved = False
        effective_agent = agent
        effective_model = model
        if cli_info.get("available"):
            current = inspect_chat(existing_session, config=config, cli_info=cli_info)
            # 热聊防横跳硬保护：未显式传 --effort 时只比 agent/model，绝不因 effort 差异中途切模型；
            # 手动 Claude 锁保护：已在 claude 底座上的固定第二层会话绝不静默切回 Neon/Sol；
            # 同族顶配防误降级：Astra/Carbon 会话在常规 sol/neon 路由下保留当前顶配模型。
            effort_explicit = bool(args.effort)
            if not force_claude and is_manual_claude_session(current.get("agent")):
                manual_model_preserved = True
                preserved_reason = "manual_claude_session_preserved"
                effective_agent = str(current.get("agent")).strip()
                effective_model = str(current.get("model") or "").strip() or model
                needs_switch = effort_explicit and current.get("effort") != effort
            else:
                premium_model_preserved = is_same_family_premium_preserved(
                    current.get("agent"),
                    current.get("model"),
                    agent,
                    model,
                )
                if premium_model_preserved:
                    effective_model = str(current.get("model")).strip()
                    needs_switch = effort_explicit and current.get("effort") != effort
                else:
                    needs_switch = (
                        current.get("agent") != agent
                        or current.get("model") != model
                        or (effort_explicit and current.get("effort") != effort)
                    )
            if needs_switch:
                switched = switch_chat(
                    existing_session,
                    target_agent=effective_agent,
                    target_model=effective_model,
                    target_effort=effort,
                    text=prompt,
                    send_text_same_agent=True,
                    config=config,
                    cli_info=cli_info,
                )
                print(
                    json.dumps(
                        {
                            "launched": False,
                            "routed": True,
                            "reused_fixed_analysis_chat": True,
                            "switched": True,
                            "delivery_mode": "switch_chat_in_place",
                            "switch_mode": switched["mode"],
                            "sessionId": existing_session,
                            "bot": args.bot,
                            "vendor": args.vendor,
                            **({"matched_vendor": auto_matched_vendor} if auto_matched_vendor else {}),
                            **({"vendor_registry": True} if report_vendor_registry else {}),
                            **tk_fields,
                            "upgrade_hint": upgrade_hint,
                            "agent": effective_agent,
                            "model": effective_model,
                            "effort": effort,
                            "effort_source": detail["effort_source"],
                            "conserve_downgraded_effort": conserve_downgraded,
                            "manual_model_preserved": manual_model_preserved,
                            "preserved_reason": preserved_reason,
                            "premium_model_preserved": premium_model_preserved,
                            "steered": False,
                            "route": route,
                            "rollover_health": health,
                            "switch": switched,
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
                return 0

        # Already on exact target agent/model -> optionally smooth-adjust effort when idle, never interrupt working.
        effort_auto_adjusted = False
        effort_reason: str | None = None
        session_state: str | None = None
        tier_norm = str(budget_tier or "").strip().lower()
        same_base_effort_diff = bool(
            cli_info.get("available")
            and not args.effort
            and not force_claude
            and not manual_model_preserved
            and not premium_model_preserved
            and current.get("effort")
            and current.get("effort") != effort
            and current.get("agent") == effective_agent
            and current.get("model") == effective_model
        )
        if same_base_effort_diff and tier_norm in ("sprint", "abundant", "normal", "conserve"):
            session_state = get_session_state(existing_session)
            if session_state and session_state.strip().lower() in SAFE_IDLE_STATES:
                upd = smooth_update_session_effort(existing_session, effort, cli_info=cli_info)
                if upd.get("ok"):
                    effort_auto_adjusted = True
                    effort_reason = f"quota_tier_{tier_norm}"

        delivery = deliver_analysis_prompt(
            prompt,
            existing_session,
            bot_name=args.bot,
            subject=handoff_subject(args.task),
            steer=args.steer,
        )
        print(
            json.dumps(
                {
                    "launched": False,
                    "routed": True,
                    "reused_fixed_analysis_chat": True,
                    "switched": False,
                    "sessionId": existing_session,
                    "bot": args.bot,
                    "vendor": args.vendor,
                    **({"matched_vendor": auto_matched_vendor} if auto_matched_vendor else {}),
                    **({"vendor_registry": True} if report_vendor_registry else {}),
                    **tk_fields,
                    "upgrade_hint": upgrade_hint,
                    "agent": effective_agent,
                    "model": effective_model,
                    "effort": effort,
                    "effort_source": detail["effort_source"],
                    "effort_auto_adjusted": effort_auto_adjusted,
                    "effort_reason": effort_reason,
                    "session_state": session_state,
                    "conserve_downgraded_effort": conserve_downgraded,
                    "manual_model_preserved": manual_model_preserved,
                    "preserved_reason": preserved_reason,
                    "premium_model_preserved": premium_model_preserved,
                    "current_effort": (
                        current.get("effort") if cli_info.get("available") else None
                    ),
                    "effort_auto_switch_skipped": bool(
                        same_base_effort_diff and not effort_auto_adjusted
                    ),
                    "steered": bool(delivery.get("steered", args.steer)),
                    "route": route,
                    "rollover_health": health,
                    "delivery_mode": delivery["delivery_mode"],
                    "handoff_subject": delivery["handoff_subject"],
                    "send": delivery["send"],
                    "handoff": delivery["handoff"],
                    "handoff_error": delivery["handoff_error"],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    # First time (or explicit --new-chat): create the single fixed Layer 2 Analysis chat and register it.
    prompt = analysis_prompt(
        args.task, snapshot, args.context, is_new_chat=True, bot_name=args.bot, owner_verbatim=args.owner_verbatim
    )
    command = [
        resolve_orca_bin(),
        "agent",
        "launch",
        "--agent",
        agent,
        "--worktree",
        args.workspace,
        "--surface",
        "chat",
        "--model",
        model,
        "--effort",
        effort,
        "--prompt",
        prompt,
        "--json",
    ]
    launched = subprocess.run(
        command,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    launch = json.loads(launched.stdout)
    session_id = launch.get("result", {}).get("outcome", {}).get("sessionId")
    rename = None
    if session_id:
        renamed = subprocess.run(
            [resolve_orca_bin(), "chat", "rename", "--session", session_id, "--name", title, "--json"],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        rename = json.loads(renamed.stdout)
        if args.bot:
            bot_id = resolved_bot_id
            if not bot_id:
                bot_id = resolve_bot_identity(args.bot).get("bot_id")
            real_worktree = args.workspace
            if real_worktree == "current":
                agents_data = _orca_json_safe(["agent", "list"])
                for a in ((agents_data or {}).get("result", {}).get("agents", [])):
                    if a.get("orcaSessionId") == session_id and a.get("worktreeId"):
                        real_worktree = str(a["worktreeId"])
                        break
            record = {
                **({"bot_id": bot_id} if bot_id else {}),
                "session_id": session_id,
                "title": title,
                "worktree": real_worktree,
                "updated_at": utc_now_iso(),
            }
            if use_vendor_registry or task_kind_selected_vendor in ("agy", "codex") or new_auto_vendor in ("agy", "codex"):
                reg_vendor = vendor if use_vendor_registry else str(task_kind_selected_vendor or new_auto_vendor)
                record["vendor"] = reg_vendor
                update_vendor_analysis_chat_record(
                    args.bot,
                    reg_vendor,
                    record,
                    args.config,
                )
            else:
                update_analysis_chat_record(
                    args.bot,
                    record,
                    args.config,
                )

    print(
        json.dumps(
            {
                "launched": True,
                "routed": True,
                "reused_fixed_analysis_chat": False,
                "registered_bot": args.bot if (args.bot and session_id) else None,
                "vendor": args.vendor,
                **({"vendor_registry": True} if use_vendor_registry else {}),
                **tk_fields,
                "upgrade_hint": upgrade_hint,
                "sessionId": session_id,
                "agent": agent,
                "model": model,
                "effort": effort,
                "effort_source": detail["effort_source"],
                "conserve_downgraded_effort": conserve_downgraded,
                "steered": False,
                "title": title,
                "route": route,
                "rename": rename,
                "launch": launch,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
