#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""只读统一额度路由器（Orca 三层 Agent 架构）— 解析与纯函数决策库。

把两个来源的额度归一成同一套 JSON schema，并给出**建议**路由：

  1. Orca / AGY 的 Gemini Neon（仅 ksoul 20x 主账号；2x 小号已剔除，不采集不路由不报告）——只看周额度；
  2. Linux Magpie 的 GPT/Codex Sol 账号池 —— 以周额度为主，5 小时窗口保留为短窗口信息。

约束：本模块只做解析和纯函数决策，不跑任何命令、不切换账号、不写 Orca/Magpie 配置、
不创建常驻服务、不发外部消息。真正调用只读子进程的采集在 collect_quota.py。
所有输出都不含邮箱、token、Cookie；Sol 账号只用 magpie 的 pin；holds 历史统计一律丢弃。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "config.json"

SCHEMA_VERSION = 1
DEFAULT_THRESHOLD_PERCENT = 10.0

WINDOW_5H = "5h"
WINDOW_WEEKLY = "weekly"
WINDOW_MONTHLY = "monthly"

REQUIRED_FIELDS = (
    "provider",
    "account",
    "model",
    "remaining_percent",
    "reset_at",
    "window",
    "status",
    "read_at",
)

POLICY = (
    "enabled Neon accounts -> GPT Pro Sol -> all unavailable: owner chooses force or schedule"
)

_WINDOW_MINUTES = {WINDOW_5H: 300, WINDOW_WEEKLY: 10080, WINDOW_MONTHLY: 43200}

_DEFAULT_WINDOW_ALIASES = {
    "5h": WINDOW_5H,
    "5 hour": WINDOW_5H,
    "5 hours": WINDOW_5H,
    "five hour": WINDOW_5H,
    "five hours": WINDOW_5H,
    "5-hour": WINDOW_5H,
    "weekly": WINDOW_WEEKLY,
    "week": WINDOW_WEEKLY,
    "7 day": WINDOW_WEEKLY,
    "7 days": WINDOW_WEEKLY,
    "7-day": WINDOW_WEEKLY,
    "monthly": WINDOW_MONTHLY,
    "month": WINDOW_MONTHLY,
    "30 day": WINDOW_MONTHLY,
    "30 days": WINDOW_MONTHLY,
    "30-day": WINDOW_MONTHLY,
}


# --------------------------------------------------------------------------- #
# 基础工具
# --------------------------------------------------------------------------- #
def utc_now_iso() -> str:
    """当前 UTC 时间，秒级 ISO-8601 + Z。"""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _iso_from_ms(value: Any) -> str | None:
    """毫秒 epoch -> UTC ISO-8601（秒级 + Z）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(float(value) / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, OSError, ValueError):
        return None


def _norm_iso(value: Any) -> str | None:
    """把零散时间字符串统一成 ...Z 形式；None 保持 None。"""
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    if s.endswith("Z"):
        return s
    if s.endswith("+00:00"):
        return s[:-6] + "Z"
    if "T" in s:
        tail = s[10:]
        if "+" not in tail and "-" not in tail:
            return s + "Z"
    return s


def _iso_to_epoch(value: Any) -> float | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def load_config(path: str | Path | None = None) -> dict[str, Any]:
    config_path = Path(path) if path else CONFIG_PATH
    if not config_path.is_file() and config_path.resolve() == CONFIG_PATH.resolve():
        example = HERE / "config.example.json"
        if example.is_file():
            config_path = example
    return json.loads(config_path.read_text(encoding="utf-8-sig"))


def make_entry(
    *,
    provider: str,
    account: str,
    model: str,
    window: str,
    remaining_percent: float | None,
    reset_at: str | None,
    status: str,
    read_at: str,
    **extra: Any,
) -> dict[str, Any]:
    """构造一条统一 schema 记录：8 个必填字段在前，其余追溯字段追加在后。"""
    entry: dict[str, Any] = {
        "provider": provider,
        "account": account,
        "model": model,
        "remaining_percent": remaining_percent,
        "reset_at": reset_at,
        "window": window,
        "status": status,
        "read_at": read_at,
    }
    entry.update(extra)
    return entry


def validate_entry(entry: dict[str, Any]) -> list[str]:
    """返回缺失的必填字段名列表（空列表 = 通过）。"""
    if not isinstance(entry, dict):
        return list(REQUIRED_FIELDS)
    return [field for field in REQUIRED_FIELDS if field not in entry]


def _window_minutes(window: str | None) -> int | None:
    return _WINDOW_MINUTES.get(window or "")


def normalize_window(name: Any, aliases: dict[str, str] | None = None) -> str | None:
    """把窗口名归一到 5h / weekly / monthly；未知返回 None。"""
    if name is None:
        return None
    key = " ".join(str(name).strip().lower().split())
    if not key:
        return None
    table = dict(_DEFAULT_WINDOW_ALIASES)
    if aliases:
        for k, v in aliases.items():
            table[" ".join(str(k).strip().lower().split())] = str(v)
    if key in table:
        return table[key]
    return None


# --------------------------------------------------------------------------- #
# AGY: agy usage --json（只覆盖当前选中的 AGY 账号）
# --------------------------------------------------------------------------- #
_AGY_WINDOW_BY_ID = {"gemini-5h": WINDOW_5H, "gemini-weekly": WINDOW_WEEKLY}


def _extract_agy_groups(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        return []
    cmd = payload.get("command")
    if isinstance(cmd, dict):
        data = cmd.get("data")
        if isinstance(data, dict) and isinstance(data.get("groups"), list):
            return [g for g in data["groups"] if isinstance(g, dict)]
    if isinstance(payload.get("groups"), list):
        return [g for g in payload["groups"] if isinstance(g, dict)]
    return []


def parse_agy_usage(payload: Any) -> list[dict[str, Any]]:
    """只取 "Gemini Models" 组的 gemini-5h / gemini-weekly 两个桶。

    3p-*（Claude and GPT models）桶、以及 Claude/GPT 的周额度一律忽略。
    """
    out: list[dict[str, Any]] = []
    for group in _extract_agy_groups(payload):
        if group.get("name") != "Gemini Models":
            continue
        for bucket in group.get("buckets") or []:
            if not isinstance(bucket, dict):
                continue
            window = _AGY_WINDOW_BY_ID.get(bucket.get("id"))
            if window is None:
                continue
            frac = bucket.get("remaining_fraction")
            if isinstance(frac, bool) or not isinstance(frac, (int, float)):
                pct = None
            else:
                pct = round(max(0.0, min(1.0, float(frac))) * 100.0, 2)
            out.append(
                {
                    "window": window,
                    "remaining_percent": pct,
                    "reset_at": _norm_iso(bucket.get("reset_time")),
                    "window_minutes": _window_minutes(window),
                    "bucket_id": bucket.get("id"),
                    "bucket_name": bucket.get("name"),
                }
            )
    return out


# --------------------------------------------------------------------------- #
# Orca: orca account list --json（账号表 + 缓存 rateLimits）
# --------------------------------------------------------------------------- #
def _bucket_reading(used: Any, resets_at: Any, window_minutes: Any) -> dict[str, Any] | None:
    if isinstance(used, bool) or not isinstance(used, (int, float)):
        return None
    pct = round(max(0.0, min(100.0, 100.0 - float(used))), 2)
    return {
        "remaining_percent": pct,
        "used_percent": float(used),
        "reset_at": _iso_from_ms(resets_at),
        "window_minutes": window_minutes,
    }


def _extract_orca_gemini_buckets(rate_limits: Any) -> dict[str, dict[str, Any]]:
    """从某账号的缓存 rateLimits 里取 Gemini 两个窗口；3p-* 全部忽略。"""
    out: dict[str, dict[str, Any]] = {}
    if not isinstance(rate_limits, dict):
        return out
    for bucket in rate_limits.get("buckets") or []:
        if not isinstance(bucket, dict):
            continue
        bid = bucket.get("id")
        window = None
        if bid == "gemini-5h":
            window = WINDOW_5H
        elif bid == "gemini-weekly":
            window = WINDOW_WEEKLY
        if window is None:
            continue
        reading = _bucket_reading(bucket.get("usedPercent"), bucket.get("resetsAt"), bucket.get("windowMinutes"))
        if reading is not None:
            reading["bucket_id"] = bid
            out[window] = reading
    # 老格式兜底：buckets 缺失时用 session / weekly 对象
    if WINDOW_5H not in out and isinstance(rate_limits.get("session"), dict):
        s = rate_limits["session"]
        reading = _bucket_reading(s.get("usedPercent"), s.get("resetsAt"), s.get("windowMinutes"))
        if reading is not None:
            reading["bucket_id"] = "session"
            out[WINDOW_5H] = reading
    if WINDOW_WEEKLY not in out and isinstance(rate_limits.get("weekly"), dict):
        w = rate_limits["weekly"]
        reading = _bucket_reading(w.get("usedPercent"), w.get("resetsAt"), w.get("windowMinutes"))
        if reading is not None:
            reading["bucket_id"] = "weekly"
            out[WINDOW_WEEKLY] = reading
    return out


def parse_orca_accounts(payload: Any, email_hint: str | None = None) -> dict[str, Any]:
    """解析 orca account list --json。

    注意：邮箱只用于在内存里核对「主账号映射」，绝不出现在返回值里。
    """
    root = payload.get("result", payload) if isinstance(payload, dict) else {}
    if not isinstance(root, dict):
        root = {}
    antigravity = root.get("antigravity") if isinstance(root.get("antigravity"), dict) else {}
    rate_limits = root.get("rateLimits") if isinstance(root.get("rateLimits"), dict) else {}

    raw_accounts = [a for a in (antigravity.get("accounts") or []) if isinstance(a, dict)]
    cached = {
        item.get("accountId"): item
        for item in (rate_limits.get("antigravityAccounts") or [])
        if isinstance(item, dict) and item.get("accountId")
    }
    inactive_reads: dict[str, Any] = {}
    for item in rate_limits.get("inactiveAntigravityReads") or []:
        if isinstance(item, dict) and item.get("accountId"):
            inactive_reads[item["accountId"]] = item.get("status")

    active_id = antigravity.get("activeAccountId") or antigravity.get("selectedAccountId")
    selected_id = antigravity.get("selectedAccountId") or active_id
    hint = str(email_hint or "").strip().lower()

    accounts: list[dict[str, Any]] = []
    for acc in raw_accounts:
        aid = acc.get("id")
        email = str(acc.get("email") or "")
        local_part = email.split("@")[0].lower() if "@" in email else email.lower()
        hint_match: bool | None = None
        if hint:
            hint_match = hint in local_part
        c = cached.get(aid) or {}
        rl = c.get("rateLimits") if isinstance(c.get("rateLimits"), dict) else {}
        accounts.append(
            {
                "id": aid,
                "active": bool(aid) and aid == active_id,
                "selected": bool(aid) and aid == selected_id,
                "email_hint_matches": hint_match,
                "buckets": _extract_orca_gemini_buckets(rl),
                "rate_limit_updated_at": _iso_from_ms(rl.get("updatedAt")),
                "rate_limit_status": rl.get("status"),
                "rate_limit_error": rl.get("error"),
                "inactive_read_status": inactive_reads.get(aid),
            }
        )
    return {
        "accounts": accounts,
        "active_account_id": active_id,
        "selected_account_id": selected_id,
        "inactive_reads": inactive_reads,
    }


def neon_mapping_check(account_list_payload: Any, config: dict[str, Any]) -> dict[str, Any]:
    """核对配置里 main/sub 两个 account_id 是否真的出现在 Orca 账号表里。"""
    neon = config.get("neon", {})
    parsed = parse_orca_accounts(account_list_payload, neon.get("email_hint_for_main"))
    by_id = {a["id"]: a for a in parsed["accounts"]}
    result: dict[str, Any] = {}
    for role, role_cfg in (neon.get("roles") or {}).items():
        aid = role_cfg.get("account_id")
        acc = by_id.get(aid)
        result[role] = {
            "account": role_cfg.get("account"),
            "account_id": aid,
            "found": acc is not None,
            "active": bool(acc and acc["active"]),
            "email_hint_matches": acc["email_hint_matches"] if acc else None,
        }
    return result


# --------------------------------------------------------------------------- #
# Neon 采集：按配置的 main/sub 顺序出条目（每个账号 5h + weekly 各一条）
# --------------------------------------------------------------------------- #
def collect_neon_entries(
    account_list_payload: Any,
    agy_usage_payload: Any,
    config: dict[str, Any],
    read_at: str | None = None,
) -> list[dict[str, Any]]:
    read_at = read_at or utc_now_iso()
    neon = config.get("neon", {})
    provider = neon.get("provider", "gemini-neon")
    model = neon.get("model", "Gemini Neon")

    parsed = parse_orca_accounts(account_list_payload, neon.get("email_hint_for_main"))
    by_id = {a["id"]: a for a in parsed["accounts"]}

    agy_buckets: dict[str, dict[str, Any]] = {}
    for bucket in parse_agy_usage(agy_usage_payload):
        agy_buckets[bucket["window"]] = bucket

    entries: list[dict[str, Any]] = []
    for role, role_cfg in (neon.get("roles") or {}).items():
        aid = role_cfg.get("account_id")
        acc = by_id.get(aid)
        if acc is None:
            continue  # 账号不在 Orca 列表里 -> mapping check 会给 warning，这里不编造
        is_active = bool(acc["active"])
        common = {
            "provider": provider,
            "account": role_cfg.get("account"),
            "model": model,
            "account_role": role,
            "account_id": aid,
            "tier": role_cfg.get("tier"),
            "active": is_active,
        }
        for window in (WINDOW_5H, WINDOW_WEEKLY):
            # 1) 当前选中账号：以 agy usage --json 的实时桶为准
            if is_active and window in agy_buckets:
                live = agy_buckets[window]
                remaining = live.get("remaining_percent")
                entries.append(
                    make_entry(
                        window=window,
                        remaining_percent=remaining,
                        reset_at=live.get("reset_at"),
                        status="ok" if remaining is not None else "unavailable",
                        read_at=read_at,
                        source="agy usage --json",
                        window_minutes=live.get("window_minutes") or _window_minutes(window),
                        bucket_id=live.get("bucket_id"),
                        cached=False,
                        **common,
                    )
                )
                continue
            # 2) 其余情况（或 active 账号 agy 没给的窗口）：只能用 Orca 缓存
            cached_bucket = acc["buckets"].get(window)
            if cached_bucket and cached_bucket.get("remaining_percent") is not None:
                entries.append(
                    make_entry(
                        window=window,
                        remaining_percent=cached_bucket["remaining_percent"],
                        reset_at=cached_bucket.get("reset_at"),
                        status="ok",
                        read_at=acc.get("rate_limit_updated_at") or read_at,
                        source="orca account list --json rateLimits cache",
                        window_minutes=cached_bucket.get("window_minutes") or _window_minutes(window),
                        bucket_id=cached_bucket.get("bucket_id"),
                        used_percent=cached_bucket.get("used_percent"),
                        cached=True,
                        **common,
                    )
                )
                continue
            # 3) 没有读数：active 记 unavailable，inactive 记 not_read（绝不拿周额度冒充 5h）
            if is_active:
                entries.append(
                    make_entry(
                        window=window,
                        remaining_percent=None,
                        reset_at=None,
                        status="unavailable",
                        read_at=read_at,
                        reason=f"active_account_has_no_reading_for_window: agy usage --json returned no gemini-{window} bucket",
                        **common,
                    )
                )
            else:
                entries.append(
                    make_entry(
                        window=window,
                        remaining_percent=None,
                        reset_at=None,
                        status="not_read",
                        read_at=acc.get("rate_limit_updated_at") or read_at,
                        reason=(
                            "inactive_antigravity_account_not_read: Orca inactiveAntigravityReads="
                            f"{acc.get('inactive_read_status') or 'absent'}; cached rateLimits has no "
                            f"gemini-{window} bucket; per-account read would need switching the active "
                            "selection, which is out of scope for this read-only collector"
                        ),
                        inactive_read_status=acc.get("inactive_read_status"),
                        **common,
                    )
                )
    return entries


# --------------------------------------------------------------------------- #
# Sol 采集：magpie quota --json 的 codex 账号池
# --------------------------------------------------------------------------- #
def _stable_account_key(item: dict[str, Any]) -> str:
    seed = str(item.get("user") or item.get("name") or "codex")
    return "codex/" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


def collect_sol_entries(
    magpie_quota_payload: Any,
    config: dict[str, Any],
    read_at: str | None = None,
) -> list[dict[str, Any]]:
    read_at = read_at or utc_now_iso()
    sol = config.get("sol", {})
    provider = sol.get("provider", "gpt-sol")
    model = sol.get("model", "GPT/Codex Sol")
    aliases = sol.get("window_aliases")

    entries: list[dict[str, Any]] = []
    if not isinstance(magpie_quota_payload, list):
        return entries
    for item in magpie_quota_payload:
        if not isinstance(item, dict) or item.get("provider") != "codex":
            continue
        account = item.get("pin") or _stable_account_key(item)
        plan = item.get("plan")
        active = bool(item.get("last"))
        item_read_at = _norm_iso(item.get("readAt")) or read_at
        item_error = item.get("error")
        for raw_window in item.get("windows") or []:
            if not isinstance(raw_window, dict):
                continue
            raw_name = raw_window.get("name")
            window = normalize_window(raw_name, aliases)
            if window is None:
                continue  # 未知窗口名不硬塞
            rem = raw_window.get("remaining")
            if isinstance(rem, bool) or not isinstance(rem, (int, float)):
                remaining_percent = None
            else:
                remaining_percent = round(max(0.0, min(100.0, float(rem))), 2)
            used = raw_window.get("used")
            if isinstance(used, bool) or not isinstance(used, (int, float)):
                used_percent = None
            else:
                used_percent = round(float(used), 2)
            if item_error:
                status = "error"
            elif remaining_percent is None:
                status = "unavailable"
            else:
                status = "ok"
            # 只挑额度字段；holds / tokens / cost / user 一律不复制。
            entries.append(
                make_entry(
                    provider=provider,
                    account=account,
                    model=model,
                    window=window,
                    remaining_percent=remaining_percent,
                    reset_at=_norm_iso(raw_window.get("resetsAt")),
                    status=status,
                    read_at=item_read_at,
                    plan=plan,
                    active=active,
                    window_raw=str(raw_name),
                    window_minutes=_window_minutes(window),
                    used_percent=used_percent,
                    source="magpie quota --json",
                )
            )
    return entries


# --------------------------------------------------------------------------- #
# 路由决策（纯函数）
# --------------------------------------------------------------------------- #
def _find_neon_5h(entries: list[dict[str, Any]], provider: str, role: str) -> dict[str, Any] | None:
    for entry in entries:
        if (
            entry.get("provider") == provider
            and entry.get("window") == WINDOW_5H
            and (entry.get("account_role") == role or entry.get("account") == role)
        ):
            return entry
    return None


def _eligibility(entry: dict[str, Any] | None, threshold: float) -> tuple[bool, str]:
    """可用 = status ok 且有读数且 remaining **严格大于** 阈值（<= 阈值即视为不可用）。"""
    if entry is None:
        return False, "entry_missing"
    status = entry.get("status")
    if status != "ok":
        return False, f"status={status}"
    rem = entry.get("remaining_percent")
    if rem is None:
        return False, "remaining_unknown"
    if float(rem) <= float(threshold):
        return False, f"remaining {rem}% <= {threshold}%"
    return True, "ok"


def _sol_sort_key(row: dict[str, Any]) -> tuple[float, float, float]:
    weekly = row.get("weekly_remaining_percent")
    h5 = row.get("h5_remaining_percent")
    reset_epoch = _iso_to_epoch(row.get("weekly_reset_at"))
    return (
        -(float(weekly) if weekly is not None else -1.0),
        reset_epoch if reset_epoch is not None else float("inf"),
        -(float(h5) if h5 is not None else -1.0),
    )


def _entry_summary(entry: dict[str, Any] | None) -> dict[str, Any]:
    if not entry:
        return {
            "remaining_percent": None,
            "reset_at": None,
            "status": "missing",
        }
    return {
        "remaining_percent": entry.get("remaining_percent"),
        "reset_at": entry.get("reset_at"),
        "status": entry.get("status"),
    }


def _force_score(remaining: float | None, reset_at: str | None, now: str) -> tuple[float, float]:
    if remaining is None:
        return (-1.0, float("inf"))
    reset_epoch = _iso_to_epoch(reset_at)
    now_epoch = _iso_to_epoch(now) or 0.0
    hours_until_reset = max(0.0, (reset_epoch - now_epoch) / 3600.0) if reset_epoch is not None else float("inf")
    return (float(remaining), -hours_until_reset)


def recommend_force_or_schedule(
    entries: list[dict[str, Any]],
    config: dict[str, Any],
    *,
    now: str,
    steps: list[dict[str, Any]],
    sol_candidates: list[dict[str, Any]],
) -> dict[str, Any]:
    """Return owner-facing recommendations without executing either option."""
    candidates: list[dict[str, Any]] = []
    for step in steps:
        stage = step.get("stage")
        if stage == "neon_main":
            remaining = step.get("remaining_percent")
            reason = str(step.get("reason") or "")
            reset_at = step.get("h5_reset_at") if reason.startswith("5h_window_exhausted") and step.get("h5_reset_at") else step.get("reset_at")
            candidates.append(
                {
                    "account": step.get("account"),
                    "label": "Gemini Neon",
                    "remaining_percent": remaining,
                    "reset_at": reset_at,
                    "reason": reason,
                    "bypasses": f"Gemini 周额度必须大于 {step['minimum_remaining_percent']:g}% 且 5h 窗口未耗尽",
                    "score": _force_score(remaining, reset_at, now),
                }
            )
    for candidate in sol_candidates:
        if candidate.get("plan") != "pro":
            continue
        remaining = candidate.get("weekly_remaining_percent")
        reason = str(candidate.get("reason") or "")
        reset_at = candidate.get("h5_reset_at") if reason.startswith("5h_window_exhausted") and candidate.get("h5_reset_at") else candidate.get("weekly_reset_at")
        candidates.append(
            {
                "account": candidate.get("account"),
                "label": "GPT Pro Sol",
                "remaining_percent": remaining,
                "reset_at": reset_at,
                "reason": reason,
                "bypasses": f"GPT Pro 周额度必须达到 {float(config.get('routing_policy', {}).get('sol_weekly_min_remaining_percent', 10)):g}% 且 5h 窗口未耗尽",
                "score": _force_score(remaining, reset_at, now),
            }
        )

    known = [candidate for candidate in candidates if candidate["remaining_percent"] is not None]
    force = max(known, key=lambda candidate: candidate["score"]) if known else None
    reset_candidates = [
        candidate for candidate in candidates
        if candidate.get("reset_at") and _iso_to_epoch(candidate["reset_at"]) is not None
    ]
    schedule = min(
        reset_candidates,
        key=lambda candidate: _iso_to_epoch(candidate["reset_at"]) or float("inf"),
        default=None,
    )

    return {
        "force_recommendation": (
            {
                key: value
                for key, value in force.items()
                if key != "score"
            }
            if force
            else None
        ),
        "schedule_recommendation": (
            {
                "run_at": schedule["reset_at"],
                "account": schedule["account"],
                "label": schedule["label"],
                "reason": "建议在最早已知重置时间重新采集额度并开新任务",
            }
            if schedule
            else None
        ),
        "candidates": [
            {key: value for key, value in candidate.items() if key != "score"}
            for candidate in candidates
        ],
    }


def build_owner_decision_report(routing: dict[str, Any]) -> dict[str, Any]:
    """Create the stable payload that the main chat can render verbatim."""
    steps = routing.get("steps", [])
    main = next((step for step in steps if step.get("stage") == "neon_main"), {})
    sol = next((candidate for candidate in routing.get("sol_candidates", []) if candidate.get("plan") == "pro"), {})
    return {
        "status": routing.get("decision", {}).get("status"),
        "message": "当前没有符合自动路由条件的额度",
        "accounts": {
            "neon_20x": {
                "account": main.get("account"),
                "weekly_remaining_percent": main.get("weekly_remaining_percent"),
                "weekly_reset_at": main.get("weekly_reset_at"),
                "reason_unavailable": main.get("reason"),
            },
            "gpt_pro": {
                "account": sol.get("account"),
                "weekly_remaining_percent": sol.get("weekly_remaining_percent"),
                "weekly_reset_at": sol.get("weekly_reset_at"),
                "reason_unavailable": sol.get("reason", "entry_missing"),
            },
        },
        "options": {
            "force": routing.get("owner_recommendations", {}).get("force_recommendation"),
            "schedule": routing.get("owner_recommendations", {}).get("schedule_recommendation"),
        },
    }


def decide_route(
    entries: list[dict[str, Any]],
    config: dict[str, Any],
    now: str | None = None,
) -> dict[str, Any]:
    """根据统一 entries 给出两账号（Neon 20x / GPT Pro Sol）路由决策，不执行切换或分支创建。"""
    now = now or utc_now_iso()
    policy_cfg = config.get("routing_policy", {})
    main_weekly_min = float(policy_cfg.get("neon_main_weekly_min_remaining_percent", 10.0))
    sol_weekly_min = float(policy_cfg.get("sol_weekly_min_remaining_percent", 10.0))
    short_window_min = float(policy_cfg.get("short_window_min_remaining_percent", 2.0))
    neon_cfg = config.get("neon", {})
    neon_provider = neon_cfg.get("provider", "gemini-neon")
    role_cfg = (neon_cfg.get("roles") or {}).get("main") or {}
    steps: list[dict[str, Any]] = []

    if role_cfg:
        weekly_entry = next(
            (
                row for row in entries
                if row.get("provider") == neon_provider
                and row.get("account_role") == "main"
                and row.get("window") == WINDOW_WEEKLY
            ),
            None,
        )
        h5_entry = _find_neon_5h(entries, neon_provider, "main")
        entry = weekly_entry
        eligible, why = _eligibility(entry, main_weekly_min)
        if eligible and not entry.get("active"):
            eligible, why = False, "configured_neon_account_not_selected"
        if (
            eligible
            and h5_entry is not None
            and h5_entry.get("status") == "ok"
            and h5_entry.get("remaining_percent") is not None
            and float(h5_entry["remaining_percent"]) <= short_window_min
        ):
            eligible = False
            why = f"5h_window_exhausted: {h5_entry['remaining_percent']}% <= {short_window_min:g}%"
        steps.append(
            {
                "stage": "neon_main",
                "account": role_cfg.get("account"),
                "window": WINDOW_WEEKLY,
                "status": entry.get("status") if entry else "missing",
                "remaining_percent": entry.get("remaining_percent") if entry else None,
                "reset_at": entry.get("reset_at") if entry else None,
                "eligible": eligible,
                "reason": why,
                "minimum_remaining_percent": main_weekly_min,
                "weekly_remaining_percent": weekly_entry.get("remaining_percent") if weekly_entry else None,
                "weekly_reset_at": weekly_entry.get("reset_at") if weekly_entry else None,
                "h5_remaining_percent": h5_entry.get("remaining_percent") if h5_entry else None,
                "h5_reset_at": h5_entry.get("reset_at") if h5_entry else None,
            }
        )
        if eligible:
            decision = {
                "provider": neon_provider,
                "account": role_cfg.get("account"),
                "model": neon_cfg.get("model", "Gemini Neon"),
                "window": WINDOW_WEEKLY,
                "remaining_percent": entry.get("remaining_percent"),
                "reset_at": entry.get("reset_at"),
                "status": "ok",
                "read_at": entry.get("read_at"),
                "reason": "neon_main_available",
                "account_role": "main",
                "tier": role_cfg.get("tier"),
                "active": entry.get("active"),
                "source": entry.get("source"),
                "weekly_remaining_percent": weekly_entry.get("remaining_percent") if weekly_entry else None,
                "weekly_reset_at": weekly_entry.get("reset_at") if weekly_entry else None,
                "short_window": (
                    {
                        "window": WINDOW_5H,
                        "remaining_percent": h5_entry.get("remaining_percent"),
                        "reset_at": h5_entry.get("reset_at"),
                        "status": h5_entry.get("status"),
                    }
                    if h5_entry is not None
                    else None
                ),
            }
            result = {
                "decision": decision,
                "steps": steps,
                "sol_candidates": [],
                "threshold_percent": main_weekly_min,
                "policy": POLICY,
                "decided_at": now,
            }
            return result

    sol_cfg = config.get("sol", {})
    sol_provider = sol_cfg.get("provider", "gpt-sol")
    enabled_plans = set(policy_cfg.get("sol_allowed_plans", sol_cfg.get("enabled_plans", ["pro"])))
    pool: dict[str, dict[str, Any]] = {}
    for entry in entries:
        if entry.get("provider") != sol_provider:
            continue
        account = entry.get("account")
        row = pool.setdefault(
            account,
            {"account": account, "plan": entry.get("plan"), "active": entry.get("active"), "windows": {}},
        )
        window = entry.get("window")
        if window and window not in row["windows"]:
            row["windows"][window] = entry

    sol_candidates: list[dict[str, Any]] = []
    for account, row in pool.items():
        weekly = row["windows"].get(WINDOW_WEEKLY)
        h5 = row["windows"].get(WINDOW_5H)
        if row.get("plan") not in enabled_plans:
            ok, why = False, "plan_disabled"
        elif weekly is None:
            ok, why = False, "no_weekly_window"
        else:
            remaining = weekly.get("remaining_percent")
            ok = (
                weekly.get("status") == "ok"
                and remaining is not None
                and float(remaining) >= sol_weekly_min
            )
            why = "ok" if ok else f"weekly:remaining {remaining}% < {sol_weekly_min}%"
            if (
                ok
                and h5 is not None
                and h5.get("status") == "ok"
                and h5.get("remaining_percent") is not None
                and float(h5["remaining_percent"]) <= short_window_min
            ):
                ok = False
                why = f"5h_window_exhausted: {h5['remaining_percent']}% <= {short_window_min:g}%"
        sol_candidates.append(
            {
                "account": account,
                "plan": row.get("plan"),
                "active": row.get("active"),
                "weekly_remaining_percent": weekly.get("remaining_percent") if weekly else None,
                "weekly_reset_at": weekly.get("reset_at") if weekly else None,
                "h5_remaining_percent": h5.get("remaining_percent") if h5 else None,
                "h5_reset_at": h5.get("reset_at") if h5 else None,
                "h5_status": h5.get("status") if h5 else "not_reported",
                "eligible": ok,
                "reason": why,
            }
        )

    eligible_rows = sorted([row for row in sol_candidates if row["eligible"]], key=_sol_sort_key)
    if eligible_rows:
        best = eligible_rows[0]
        best_windows = pool[best["account"]]["windows"]
        weekly_entry = best_windows[WINDOW_WEEKLY]
        h5_entry = best_windows.get(WINDOW_5H)
        decision = {
            "provider": sol_provider,
            "account": best["account"],
            "model": sol_cfg.get("model", "GPT/Codex Sol"),
            "window": WINDOW_WEEKLY,
            "remaining_percent": weekly_entry.get("remaining_percent"),
            "reset_at": weekly_entry.get("reset_at"),
            "status": "ok",
            "read_at": weekly_entry.get("read_at"),
            "reason": "sol_pro_weekly_available",
            "plan": best.get("plan"),
            "active": best.get("active"),
            "short_window": (
                {
                    "window": WINDOW_5H,
                    "remaining_percent": h5_entry.get("remaining_percent"),
                    "reset_at": h5_entry.get("reset_at"),
                    "status": h5_entry.get("status"),
                }
                if h5_entry is not None
                else None
            ),
        }
        steps.append({"stage": "sol_pro", "eligible": [row["account"] for row in eligible_rows], "chosen": best["account"]})
        return {
            "decision": decision,
            "steps": steps,
            "sol_candidates": sol_candidates,
            "threshold_percent": sol_weekly_min,
            "policy": POLICY,
            "decided_at": now,
        }

    steps.append({"stage": "sol_pro", "eligible": [], "chosen": None})
    result = {
        "decision": {
            "provider": "none",
            "account": None,
            "model": None,
            "window": "n/a",
            "remaining_percent": None,
            "reset_at": None,
            "status": "owner_decision_required",
            "read_at": now,
            "reason": "all_enabled_accounts_unavailable_ask_owner_force_or_schedule",
        },
        "steps": steps,
        "sol_candidates": sol_candidates,
        "threshold_percent": sol_weekly_min,
        "policy": POLICY,
        "decided_at": now,
    }
    result["owner_recommendations"] = recommend_force_or_schedule(
        entries,
        config,
        now=now,
        steps=steps,
        sol_candidates=sol_candidates,
    )
    result["owner_decision_report"] = build_owner_decision_report(result)
    return result
