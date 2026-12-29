#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""只读统一额度路由器（Orca 三层 Agent 架构）— 解析与纯函数决策库。

把两个来源的额度归一成同一套 JSON schema，并给出**建议**路由：

  1. Orca / AGY 的 Gemini Neon（仅 20x 主账号；2x 小号已剔除，不采集不路由不报告）——只看周额度；
  2. Linux Magpie 的 GPT/Codex Sol 账号池 —— 以周额度为主，5 小时窗口保留为短窗口信息。

约束：本模块只做解析和纯函数决策，不跑任何命令、不切换账号、不写 Orca/Magpie 配置、
不创建常驻服务、不发外部消息。真正调用只读子进程的采集在 collect_quota.py。
所有输出都不含邮箱、token、Cookie；Sol 账号只用 magpie 的 pin；holds 历史统计一律丢弃。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from reset_signals import classify_reset_signal, iter_signals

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
def sol_plan_allowed(plan: Any, config: dict[str, Any] | None = None) -> bool:
    """Whether a magpie plan may represent the GPT Sol channel (config policy).

    Defaults to only "pro" (and strips "plus" when plus_disabled is true).
    A host may widen this in local config.json with
    routing_policy.sol_allowed_plans = ["pro", "plus"] and plus_disabled = false.
    """
    cfg = config or {}
    policy = cfg.get("routing_policy") or {}
    sol_cfg = cfg.get("sol") or {}
    allowed = policy.get("sol_allowed_plans", sol_cfg.get("enabled_plans", ["pro"]))
    if not isinstance(allowed, (list, tuple, set)):
        allowed = ["pro"]
    allowed_set = {str(x).strip().lower() for x in allowed}
    if policy.get("plus_disabled"):
        allowed_set.discard("plus")
    return str(plan or "").strip().lower() in allowed_set


def utc_now_iso() -> str:
    """当前 UTC 时间，秒级 ISO-8601 + Z。"""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------- #
# 外部 CLI 解析（precheck / 插件后台无 PATH orca.exe 时也必须能找到）
# --------------------------------------------------------------------------- #
def _orca_candidate_paths() -> list[Path]:
    """Common install locations for the Orca CLI (no hardcoded usernames)."""
    local = str(os.environ.get("LOCALAPPDATA") or "").strip()
    paths: list[Path] = []
    if local:
        paths.append(Path(local) / "Programs" / "Orca" / "resources" / "bin" / "orca.exe")
    return paths


def _agy_candidate_paths() -> list[Path]:
    """Common install locations for the AGY CLI (no hardcoded usernames)."""
    local = str(os.environ.get("LOCALAPPDATA") or "").strip()
    if not local:
        return []
    base = Path(local)
    return [
        base / "agy" / "bin" / "agy.exe",
        base / "agy" / "bin" / "agy.cmd",
        base / "Programs" / "Antigravity" / "bin" / "agy.cmd",
        base / "Programs" / "Antigravity" / "bin" / "agy.exe",
    ]


def resolve_orca_bin() -> str:
    """解析 Orca CLI 可执行文件：ORCA_BIN -> PATH -> 常见安装路径 -> "orca" 兜底。"""
    env_bin = str(os.environ.get("ORCA_BIN") or "").strip()
    if env_bin:
        try:
            if Path(env_bin).is_file():
                return env_bin
        except OSError:
            pass
    found = shutil.which("orca")
    if found:
        return found
    for cand in _orca_candidate_paths():
        try:
            if cand.is_file():
                return str(cand)
        except OSError:
            continue
    return "orca"


def resolve_agy_bin() -> str:
    """解析 AGY CLI：AGY_BIN -> PATH(agy/agy.cmd/agy.exe) -> 常见安装路径 -> "agy" 兜底。"""
    env_bin = str(os.environ.get("AGY_BIN") or "").strip()
    if env_bin:
        try:
            if Path(env_bin).is_file():
                return env_bin
        except OSError:
            pass
    for name in ("agy", "agy.cmd", "agy.exe"):
        found = shutil.which(name)
        if found:
            return found
    for cand in _agy_candidate_paths():
        try:
            if cand.is_file():
                return str(cand)
        except OSError:
            continue
    return "agy"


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


def resolve_sol_quota_source(config: dict[str, Any] | None) -> str:
    """解析 GPT/Codex 额度源：`orca`（默认开源零 SSH）或 `magpie`（本机/远端网关池）。"""
    sol_cfg = (config or {}).get("sol") if isinstance((config or {}).get("sol"), dict) else {}
    raw = str(sol_cfg.get("quota_source") or "").strip().lower()
    if raw == "orca":
        return "orca"
    if raw == "magpie":
        return "magpie"
    # "auto" 或未显式配置：向后兼容老配置
    local_command = sol_cfg.get("local_command")
    has_local = isinstance(local_command, list) and bool(local_command)
    ssh_host = str(sol_cfg.get("ssh_host") or "").strip()
    has_ssh = bool(ssh_host) and ssh_host.lower() != "your-magpie-host"
    return "magpie" if (has_local or has_ssh) else "orca"


def parse_orca_codex_quota(
    orca_payload: Any,
    config: dict[str, Any] | None = None,
    *,
    read_at: str | None = None,
) -> list[dict[str, Any]]:
    """从 `orca account list --json` 的 `result.rateLimits.codex` 解析脱敏 GPT/Codex 额度条目。

    严禁读取、打印或存储任何 email / Token / Cookie；账号标识固定为 `"orca-codex"`。
    """
    if not isinstance(orca_payload, dict):
        return []
    result = orca_payload.get("result") if isinstance(orca_payload.get("result"), dict) else orca_payload
    rate_limits = result.get("rateLimits") if isinstance(result, dict) else None
    codex_rl = rate_limits.get("codex") if isinstance(rate_limits, dict) else None
    if not isinstance(codex_rl, dict):
        return []
    if str(codex_rl.get("status") or "").strip().lower() != "ok":
        return []

    sol_cfg = (config or {}).get("sol") if isinstance((config or {}).get("sol"), dict) else {}
    provider = str(sol_cfg.get("provider") or "gpt-sol")
    model = str(sol_cfg.get("model") or "GPT/Codex Sol")
    plan = str(codex_rl.get("planType") or "").strip().lower() or "unknown"
    ts = read_at or utc_now_iso()

    out: list[dict[str, Any]] = []
    for raw_key, window_name in (("weekly", WINDOW_WEEKLY), ("session", WINDOW_5H)):
        bucket = codex_rl.get(raw_key)
        if not isinstance(bucket, dict):
            continue
        reading = _bucket_reading(bucket.get("usedPercent"), bucket.get("resetsAt"), bucket.get("windowMinutes"))
        if reading is None:
            continue
        out.append(
            make_entry(
                provider=provider,
                account="orca-codex",
                model=model,
                window=window_name,
                remaining_percent=reading["remaining_percent"],
                reset_at=reading["reset_at"],
                status="ok",
                read_at=ts,
                source="orca account list --json",
                plan=plan,
                active=True,
                window_minutes=reading.get("window_minutes"),
            )
        )
    return out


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
        if not sol_plan_allowed(candidate.get("plan"), config):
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


def build_owner_decision_report(routing: dict[str, Any], config: dict[str, Any] | None = None) -> dict[str, Any]:
    """Create the stable payload that the main chat can render verbatim."""
    steps = routing.get("steps", [])
    main = next((step for step in steps if step.get("stage") == "neon_main"), {})
    sol = next((candidate for candidate in routing.get("sol_candidates", []) if sol_plan_allowed(candidate.get("plan"), config)), {})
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


# --------------------------------------------------------------------------- #
# 二维动态额度预算（剩余% × 距周重置剩余小时）
# --------------------------------------------------------------------------- #
DEFAULT_FLOOR_SCHEDULE: tuple[tuple[float | None, float], ...] = (
    (12.0, 1.0),
    (24.0, 3.0),
    (48.0, 6.0),
    (None, 10.0),
)


def _parse_floor_schedule(raw: Any) -> list[tuple[float | None, float]]:
    """解析 floor_schedule：list[{max_hours, floor_percent}] 或 {"<=12h": 1.0} 字典均可。"""
    out: list[tuple[float | None, float]] = []
    if isinstance(raw, list):
        for row in raw:
            if not isinstance(row, dict):
                continue
            hours = row.get("max_hours", row.get("hours_le"))
            floor = row.get("floor_percent", row.get("floor"))
            if floor is None:
                continue
            out.append((None if hours is None else float(hours), float(floor)))
    elif isinstance(raw, dict):
        for key, value in raw.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            key_l = str(key).strip().lower()
            if key_l.startswith(">") or key_l.startswith("gt"):
                hours: float | None = None
            else:
                match = re.search(r"(\d+(?:\.\d+)?)", key_l)
                hours = float(match.group(1)) if match else None
            out.append((hours, float(value)))
    if not out:
        return list(DEFAULT_FLOOR_SCHEDULE)
    out.sort(key=lambda row: (row[0] is None, row[0] if row[0] is not None else 0.0))
    return out


def _floor_from_schedule(hours: float | None, schedule: list[tuple[float | None, float]]) -> float:
    if hours is None:
        for max_hours, floor in schedule:
            if max_hours is None:
                return float(floor)
        return float(schedule[-1][1])
    for max_hours, floor in schedule:
        if max_hours is None or hours <= max_hours:
            return float(floor)
    return float(schedule[-1][1])


def compute_dynamic_budget(
    remaining_percent: Any,
    reset_at: Any,
    now: Any,
    config: dict[str, Any],
    sprint_signal: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """二维动态额度预算：剩余% × 距周重置剩余小时 -> dynamic_floor / budget_tier。

    - 无 reset_at（旧数据/旧单测）时安全回退到静态 ``threshold_percent``（默认 10.0%）。
    - 精确直接重置冲刺期（<= direct_reset_sprint_max_hours）或临近自然重置
      （<= natural_sprint_hours）时底线降到 ``sprint_floor_percent``。
    - 5h > short_window_min 的硬门控不在这里处理（由 decide_route 保持不变）。
    """
    now_iso = _norm_iso(now) or utc_now_iso()
    now_epoch = _iso_to_epoch(now_iso) or 0.0
    db = config.get("dynamic_budget") or {}
    schedule = _parse_floor_schedule(db.get("floor_schedule"))
    sprint_floor = float(db.get("sprint_floor_percent", 1.0))
    natural_hours = float(db.get("natural_sprint_hours", 18.0))
    max_direct_hours = float(db.get("direct_reset_sprint_max_hours", 48.0))
    static_floor = float(config.get("threshold_percent", DEFAULT_THRESHOLD_PERCENT))

    sprint: dict[str, Any] | None = None
    if isinstance(sprint_signal, dict):
        sprint = sprint_signal if sprint_signal.get("action") else classify_reset_signal(sprint_signal, now=now_iso)
        if sprint.get("action") != "sprint":
            sprint = None

    natural_reset_at = _norm_iso(reset_at) if reset_at else None
    natural_epoch = _iso_to_epoch(natural_reset_at) if natural_reset_at else None

    sprint_reset_at = None
    sprint_epoch = None
    sprint_provider = None
    if sprint:
        sprint_reset_at = _norm_iso(sprint.get("effective_reset_at") or sprint.get("reset_at"))
        sprint_epoch = _iso_to_epoch(sprint_reset_at) if sprint_reset_at else None
        sprint_provider = sprint.get("sprint_provider") or sprint.get("provider")

    sprint_active = (
        sprint_epoch is not None
        and sprint_epoch > now_epoch
        and ((sprint_epoch - now_epoch) / 3600.0) <= max_direct_hours
    )

    effective_epoch: float | None = None
    for candidate in (natural_epoch, sprint_epoch):
        if candidate is not None and (effective_epoch is None or candidate < effective_epoch):
            effective_epoch = candidate
    effective_reset_at = (
        datetime.fromtimestamp(effective_epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if effective_epoch is not None
        else None
    )
    hours_to_reset = (
        round(max(0.0, (effective_epoch - now_epoch) / 3600.0), 2) if effective_epoch is not None else None
    )

    if hours_to_reset is None:
        dynamic_floor = static_floor
        floor_source = "static_fallback"
    elif sprint_active or hours_to_reset <= natural_hours:
        dynamic_floor = min(sprint_floor, _floor_from_schedule(hours_to_reset, schedule))
        floor_source = "sprint"
    else:
        dynamic_floor = _floor_from_schedule(hours_to_reset, schedule)
        floor_source = "floor_schedule"

    remaining = None if remaining_percent is None else float(remaining_percent)
    if remaining is None or remaining <= dynamic_floor:
        tier = "exhausted"
    elif sprint_active or (hours_to_reset is not None and hours_to_reset <= natural_hours):
        tier = "sprint"
    elif remaining >= 50.0:
        tier = "abundant"
    elif remaining <= dynamic_floor + 5.0:
        tier = "conserve"
    else:
        tier = "normal"

    return {
        "remaining_percent": remaining,
        "reset_at": natural_reset_at,
        "effective_reset_at": effective_reset_at,
        "hours_to_reset": hours_to_reset,
        "dynamic_floor": round(dynamic_floor, 2),
        "floor_source": floor_source,
        "budget_tier": tier,
        "sprint_active": bool(sprint_active),
        "sprint_provider": sprint_provider if sprint_active else None,
        "sprint_reset_at": sprint_reset_at if sprint_active else None,
        "computed_at": now_iso,
    }


def _sprint_signals(reset_signals: Any, now: str, config: dict[str, Any]) -> list[dict[str, Any]]:
    """从 reset_signals 里挑出仍有效的 ``action == sprint`` 信号（按最早重置排序）。"""
    db = config.get("dynamic_budget") or {}
    max_hours = float(db.get("direct_reset_sprint_max_hours", 48.0))
    now_epoch = _iso_to_epoch(now) or 0.0
    out: list[dict[str, Any]] = []
    for sig in iter_signals(reset_signals):
        if str(sig.get("status") or "active") in ("closed", "ignored", "expired"):
            continue
        cls = classify_reset_signal(sig, now=now)
        if cls.get("action") != "sprint":
            continue
        reset_at = cls.get("effective_reset_at") or cls.get("reset_at")
        reset_epoch = _iso_to_epoch(reset_at) if reset_at else None
        if reset_epoch is None or reset_epoch <= now_epoch:
            continue
        hours = (reset_epoch - now_epoch) / 3600.0
        out.append(
            {
                "event_id": cls.get("event_id") or sig.get("event_id"),
                "provider": cls.get("sprint_provider") or cls.get("provider"),
                "reset_at": reset_at,
                "hours_to_reset": round(hours, 2),
                "in_window": hours <= max_hours,
                "classification": cls,
            }
        )
    out.sort(key=lambda row: row["hours_to_reset"])
    return out


def _confirmed_estimated_deadline_signals(
    reset_signals: Any, now: str, config: dict[str, Any]
) -> list[dict[str, Any]]:
    """已确认直接重置（direct_reset + confirmed_scheduled）但仅有预估截止时间（estimated + reset_at）的信号。

    仅当存在有效未来 ``reset_at`` 时返回；``possible`` 或无 ``reset_at``（``none``）绝不参与 12h 自动冲刺。
    """
    db = config.get("dynamic_budget") or {}
    countdown_hours = float(db.get("auto_sprint_countdown_hours", 12.0))
    now_epoch = _iso_to_epoch(now) or 0.0
    out: list[dict[str, Any]] = []
    for sig in iter_signals(reset_signals):
        if str(sig.get("status") or "active") in ("closed", "ignored", "expired"):
            continue
        cls = classify_reset_signal(sig, now=now)
        if cls.get("kind") != "direct_reset" or cls.get("certainty") != "confirmed_scheduled":
            continue
        if cls.get("time_precision") != "estimated":
            continue
        reset_at = _norm_iso(cls.get("reset_at") or sig.get("reset_at"))
        reset_epoch = _iso_to_epoch(reset_at) if reset_at else None
        if reset_epoch is None or reset_epoch <= now_epoch:
            continue
        hours = (reset_epoch - now_epoch) / 3600.0
        synthetic_cls = {
            **cls,
            "action": "sprint",
            "sprint_provider": cls.get("provider"),
            "reset_at": reset_at,
            "effective_reset_at": reset_at,
            "time_precision": "estimated",
        }
        out.append(
            {
                "event_id": cls.get("event_id") or sig.get("event_id"),
                "provider": cls.get("provider"),
                "reset_at": reset_at,
                "hours_to_reset": round(hours, 2),
                "in_countdown": 0.0 < hours <= countdown_hours,
                "time_precision": "estimated",
                "classification": synthetic_cls,
            }
        )
    out.sort(key=lambda row: row["hours_to_reset"])
    return out


def decide_route(
    entries: list[dict[str, Any]],
    config: dict[str, Any],
    now: str | None = None,
    reset_signals: Any = None,
) -> dict[str, Any]:
    """根据统一 entries 给出两账号（Neon 20x / GPT Pro Sol）路由决策，不执行切换或分支创建。

    - ``reset_signals`` 默认 None，自动兼容所有旧调用和旧单测。
    - 存在有效 ``action == sprint`` 信号且在 ``direct_reset_sprint_max_hours`` 内时优先冲刺该通道；
    - 常规周重置或已确认直接重置（exact 或带有效截止时间 ``reset_at`` 的 estimated）进入
      ``0 < hours_to_reset <= auto_sprint_countdown_hours``（默认 12h）时自动激活冲刺；
    - 双边同时进入 <=12h 倒数或活跃冲刺重置时间相差 <= ``simultaneous_reset_gap_hours``（默认 6h）时
      标记 ``simultaneous_reset = True`` / ``sprint_provider = "both"``，双边底线降至冲刺底线并恢复正常分配；
    - 否则走常规优先级（Neon -> GPT Pro Sol），每通道可用性判定使用各自 ``dynamic_floor``。
    """
    now = now or utc_now_iso()
    policy_cfg = config.get("routing_policy", {})
    main_weekly_min = float(policy_cfg.get("neon_main_weekly_min_remaining_percent", 10.0))
    sol_weekly_min = float(policy_cfg.get("sol_weekly_min_remaining_percent", 10.0))
    short_window_min = float(policy_cfg.get("short_window_min_remaining_percent", 2.0))
    db_cfg = config.get("dynamic_budget") or {}
    sprint_floor = float(db_cfg.get("sprint_floor_percent", 1.0))
    auto_sprint_countdown_hours = float(db_cfg.get("auto_sprint_countdown_hours", 12.0))
    simultaneous_reset_gap_hours = float(db_cfg.get("simultaneous_reset_gap_hours", 6.0))
    neon_cfg = config.get("neon", {})
    neon_provider = neon_cfg.get("provider", "gemini-neon")
    sol_cfg = config.get("sol", {})
    sol_provider = sol_cfg.get("provider", "gpt-sol")
    enabled_plans = set(policy_cfg.get("sol_allowed_plans", sol_cfg.get("enabled_plans", ["pro"])))
    if policy_cfg.get("plus_disabled"):
        # 配置里显式声明 plus 停用时，名单再宽也不算它，plus 账号永不代表 GPT Sol 通道。
        enabled_plans.discard("plus")
    role_cfg = (neon_cfg.get("roles") or {}).get("main") or {}
    steps: list[dict[str, Any]] = []

    sprints = _sprint_signals(reset_signals, now, config)
    est_deadlines = _confirmed_estimated_deadline_signals(reset_signals, now, config)
    neon_sprint = next((s for s in sprints if s["provider"] == neon_provider), None)
    sol_sprint = next((s for s in sprints if s["provider"] == sol_provider), None)
    neon_est_cd = next((s for s in est_deadlines if s["provider"] == neon_provider and s["in_countdown"]), None)
    sol_est_cd = next((s for s in est_deadlines if s["provider"] == sol_provider and s["in_countdown"]), None)
    neon_effective_sprint_cls = (
        neon_sprint["classification"]
        if neon_sprint
        else (neon_est_cd["classification"] if neon_est_cd else None)
    )
    sol_effective_sprint_cls = (
        sol_sprint["classification"]
        if sol_sprint
        else (sol_est_cd["classification"] if sol_est_cd else None)
    )
    in_window_sprints = [s for s in sprints if s["in_window"]]
    active_sprint = in_window_sprints[0] if in_window_sprints else None
    sprint_active = active_sprint is not None
    sprint_provider = active_sprint["provider"] if active_sprint else None

    # ---- Neon weekly / 5h ----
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
    neon_budget = compute_dynamic_budget(
        weekly_entry.get("remaining_percent") if weekly_entry else None,
        weekly_entry.get("reset_at") if weekly_entry else None,
        now,
        config,
        sprint_signal=neon_effective_sprint_cls,
    )
    neon_floor = neon_budget["dynamic_floor"] if weekly_entry else main_weekly_min

    # ---- Sol pool / candidates ----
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
        budget = compute_dynamic_budget(
            weekly.get("remaining_percent") if weekly else None,
            weekly.get("reset_at") if weekly else None,
            now,
            config,
            sprint_signal=sol_effective_sprint_cls,
        )
        h5_blocked = bool(
            h5 is not None
            and h5.get("status") == "ok"
            and h5.get("remaining_percent") is not None
            and float(h5["remaining_percent"]) <= short_window_min
        )
        remaining = weekly.get("remaining_percent") if weekly else None
        weekly_ok = bool(weekly is not None and weekly.get("status") == "ok" and remaining is not None)

        if row.get("plan") not in enabled_plans:
            ok, why = False, "plan_disabled"
            ok_sprint = False
        elif weekly is None:
            ok, why = False, "no_weekly_window"
            ok_sprint = False
        else:
            ok = bool(weekly_ok and float(remaining) >= budget["dynamic_floor"])
            why = "ok" if ok else f"weekly:remaining {remaining}% < {budget['dynamic_floor']}%"
            if ok and h5_blocked:
                ok, why = False, f"5h_window_exhausted: {h5['remaining_percent']}% <= {short_window_min:g}%"
            ok_sprint = bool(weekly_ok and float(remaining) > sprint_floor)
            if ok_sprint and h5_blocked:
                ok_sprint = False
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
                "eligible_sprint": ok_sprint,
                "reason": why,
                "dynamic_floor": budget["dynamic_floor"],
                "hours_to_reset": budget["hours_to_reset"],
                "budget_tier": budget["budget_tier"],
            }
        )

    def _sol_budget(candidate: dict[str, Any] | None) -> dict[str, Any]:
        if candidate is None:
            return compute_dynamic_budget(None, None, now, config, sprint_signal=None)
        return compute_dynamic_budget(
            candidate.get("weekly_remaining_percent"),
            candidate.get("weekly_reset_at"),
            now,
            config,
            sprint_signal=sol_effective_sprint_cls,
        )

    # ---- 精确/预估截止 <=12h 自动冲刺 & 双边同时/相近重置判定 ----
    neon_h = neon_budget.get("hours_to_reset")
    neon_remaining_val = weekly_entry.get("remaining_percent") if weekly_entry else None
    neon_h5_blocked = bool(
        h5_entry is not None
        and h5_entry.get("status") == "ok"
        and h5_entry.get("remaining_percent") is not None
        and float(h5_entry["remaining_percent"]) <= short_window_min
    )
    neon_sprint_eligible = bool(
        role_cfg
        and weekly_entry is not None
        and weekly_entry.get("status") == "ok"
        and neon_remaining_val is not None
        and float(neon_remaining_val) > sprint_floor
        and weekly_entry.get("active")
        and not neon_h5_blocked
    )
    neon_countdown_hit = bool(
        neon_sprint_eligible
        and neon_h is not None
        and 0.0 < float(neon_h) <= auto_sprint_countdown_hours
    )
    neon_muse_sprint_hit = bool(neon_sprint_eligible and neon_sprint is not None and neon_sprint.get("in_window"))
    neon_any_sprint = neon_muse_sprint_hit or neon_countdown_hit

    sol_sprint_rows = sorted(
        [row for row in sol_candidates if row.get("eligible_sprint")],
        key=_sol_sort_key,
    )
    sol_countdown_rows = sorted(
        [
            row
            for row in sol_sprint_rows
            if row.get("hours_to_reset") is not None
            and 0.0 < float(row["hours_to_reset"]) <= auto_sprint_countdown_hours
        ],
        key=_sol_sort_key,
    )
    sol_countdown_hit = bool(sol_countdown_rows)
    sol_muse_sprint_hit = bool(sol_sprint_rows and sol_sprint is not None and sol_sprint.get("in_window"))
    sol_any_sprint = sol_muse_sprint_hit or sol_countdown_hit
    sol_ref_hours: float | None = None
    if sol_countdown_rows:
        sol_ref_hours = float(sol_countdown_rows[0]["hours_to_reset"])
    elif sol_sprint_rows and sol_sprint_rows[0].get("hours_to_reset") is not None:
        sol_ref_hours = float(sol_sprint_rows[0]["hours_to_reset"])
    elif sol_sprint is not None:
        sol_ref_hours = float(sol_sprint["hours_to_reset"])

    simultaneous_reset = bool(
        (neon_countdown_hit and sol_countdown_hit)
        or (
            neon_any_sprint
            and sol_any_sprint
            and neon_h is not None
            and sol_ref_hours is not None
            and abs(float(neon_h) - float(sol_ref_hours)) <= simultaneous_reset_gap_hours
        )
    )
    if simultaneous_reset:
        neon_floor = min(sprint_floor, neon_floor)
        for row in sol_candidates:
            if row.get("eligible_sprint"):
                row["dynamic_floor"] = min(sprint_floor, float(row["dynamic_floor"]))
                row["budget_tier"] = "sprint"
                row["eligible"] = True
                row["reason"] = "ok"

    # 已知（有读数）的 Sol 候选里最优的一条：即使本次路由走了 Neon 或无人可用，
    # 也用它来填 dynamic_budget 的 gpt-sol 摘要（否则 GPT 的 hours_to_reset/effective_reset_at 会是空）。
    # 必须严格只看 allowed_plans（默认仅 pro）——plus / free 等被禁用账号绝不能被选成 GPT 的代表。
    known_sol_rows = [
        row
        for row in sol_candidates
        if row.get("weekly_remaining_percent") is not None and row.get("plan") in enabled_plans
    ]
    best_known_sol = sorted(known_sol_rows, key=_sol_sort_key)[0] if known_sol_rows else None

    def _dynamic_summary(
        sol_candidate: dict[str, Any] | None,
        *,
        sprint_effective: bool = False,
        override_sprint_provider: str | None = None,
        override_sprint_reset_at: str | None = None,
        override_sprint_event_id: str | None = None,
        countdown_auto_sprint: bool = False,
    ) -> dict[str, Any]:
        sol_budget = _sol_budget(sol_candidate)
        eff_provider = override_sprint_provider if sprint_effective else None
        if sprint_effective and eff_provider is None:
            eff_provider = sprint_provider
        eff_reset_at = override_sprint_reset_at if sprint_effective else None
        if sprint_effective and eff_reset_at is None and active_sprint:
            eff_reset_at = active_sprint["reset_at"]
        eff_event_id = override_sprint_event_id if sprint_effective else None
        if sprint_effective and eff_event_id is None and active_sprint:
            eff_event_id = active_sprint["event_id"]
        neon_dyn_floor = min(sprint_floor, float(neon_budget["dynamic_floor"])) if simultaneous_reset else neon_budget.get("dynamic_floor")
        sol_dyn_floor = min(sprint_floor, float(sol_budget["dynamic_floor"])) if simultaneous_reset else sol_budget.get("dynamic_floor")
        neon_dyn_tier = "sprint" if (simultaneous_reset or neon_countdown_hit) and neon_sprint_eligible else neon_budget.get("budget_tier")
        sol_dyn_tier = "sprint" if (simultaneous_reset or sol_countdown_hit) and bool(sol_sprint_rows) else sol_budget.get("budget_tier")
        return {
            "computed_at": now,
            "sprint_active": bool(sprint_effective),
            "sprint_provider": eff_provider if sprint_effective else None,
            "sprint_reset_at": eff_reset_at,
            "sprint_event_id": eff_event_id,
            "countdown_auto_sprint": bool(countdown_auto_sprint),
            "simultaneous_reset": bool(simultaneous_reset),
            "auto_sprint_countdown_hours": auto_sprint_countdown_hours,
            "simultaneous_reset_gap_hours": simultaneous_reset_gap_hours,
            "sprint_signals": [
                {
                    "event_id": s["event_id"],
                    "provider": s["provider"],
                    "reset_at": s["reset_at"],
                    "hours_to_reset": s["hours_to_reset"],
                    "in_window": s["in_window"],
                }
                for s in sprints
            ],
            neon_provider: {
                "account": role_cfg.get("account") if role_cfg else None,
                "remaining_percent": neon_budget.get("remaining_percent"),
                "reset_at": neon_budget.get("reset_at"),
                "effective_reset_at": neon_budget.get("effective_reset_at"),
                "hours_to_reset": neon_budget.get("hours_to_reset"),
                "dynamic_floor": neon_dyn_floor,
                "floor_source": "sprint" if (simultaneous_reset or neon_countdown_hit) else neon_budget.get("floor_source"),
                "budget_tier": neon_dyn_tier,
                "sprint_active": bool(neon_budget.get("sprint_active") or neon_countdown_hit or (simultaneous_reset and neon_sprint_eligible)),
                "countdown_auto_sprint": bool(neon_countdown_hit),
            },
            sol_provider: {
                "account": sol_candidate.get("account") if sol_candidate else None,
                "remaining_percent": sol_budget.get("remaining_percent"),
                "reset_at": sol_budget.get("reset_at"),
                "effective_reset_at": sol_budget.get("effective_reset_at"),
                "hours_to_reset": sol_budget.get("hours_to_reset"),
                "dynamic_floor": sol_dyn_floor,
                "floor_source": "sprint" if (simultaneous_reset or sol_countdown_hit) else sol_budget.get("floor_source"),
                "budget_tier": sol_dyn_tier,
                "sprint_active": bool(sol_budget.get("sprint_active") or sol_countdown_hit or (simultaneous_reset and bool(sol_sprint_rows))),
                "countdown_auto_sprint": bool(sol_countdown_hit),
            },
        }

    # ---- 单边冲刺路由：精确时间直接重置信号优先（双边 simultaneous_reset 时不偏科锁单边） ----
    if not simultaneous_reset and sprint_active:
        if sprint_provider == sol_provider:
            sprint_rows = sol_sprint_rows
            if sprint_rows:
                best = sprint_rows[0]
                best_windows = pool[best["account"]]["windows"]
                weekly_x = best_windows[WINDOW_WEEKLY]
                h5_x = best_windows.get(WINDOW_5H)
                steps.append(
                    {
                        "stage": "sol_pro",
                        "sprint": True,
                        "eligible": [row["account"] for row in sprint_rows],
                        "chosen": best["account"],
                        "dynamic_floor": sprint_floor,
                        "hours_to_reset": active_sprint["hours_to_reset"],
                    }
                )
                decision = {
                    "provider": sol_provider,
                    "account": best["account"],
                    "model": sol_cfg.get("model", "GPT/Codex Sol"),
                    "window": WINDOW_WEEKLY,
                    "remaining_percent": weekly_x.get("remaining_percent"),
                    "reset_at": weekly_x.get("reset_at"),
                    "status": "ok",
                    "read_at": weekly_x.get("read_at"),
                    "reason": "sol_direct_reset_sprint",
                    "plan": best.get("plan"),
                    "active": best.get("active"),
                    "sprint_active": True,
                    "sprint_provider": sol_provider,
                    "sprint_reset_at": active_sprint["reset_at"],
                    "sprint_event_id": active_sprint["event_id"],
                    "countdown_auto_sprint": bool(sol_countdown_hit),
                    "simultaneous_reset": False,
                    "short_window": (
                        {
                            "window": WINDOW_5H,
                            "remaining_percent": h5_x.get("remaining_percent"),
                            "reset_at": h5_x.get("reset_at"),
                            "status": h5_x.get("status"),
                        }
                        if h5_x is not None
                        else None
                    ),
                }
                return {
                    "decision": decision,
                    "steps": steps,
                    "sol_candidates": sol_candidates,
                    "threshold_percent": sprint_floor,
                    "dynamic_budget": _dynamic_summary(
                        best,
                        sprint_effective=True,
                        countdown_auto_sprint=bool(sol_countdown_hit),
                    ),
                    "policy": POLICY,
                    "decided_at": now,
                }
        elif sprint_provider == neon_provider and role_cfg:
            neon_remaining = weekly_entry.get("remaining_percent") if weekly_entry else None
            neon_ok = neon_sprint_eligible
            if neon_ok:
                steps.append(
                    {
                        "stage": "neon_main",
                        "sprint": True,
                        "account": role_cfg.get("account"),
                        "window": WINDOW_WEEKLY,
                        "status": weekly_entry.get("status"),
                        "remaining_percent": neon_remaining,
                        "reset_at": weekly_entry.get("reset_at"),
                        "eligible": True,
                        "reason": "neon_direct_reset_sprint",
                        "minimum_remaining_percent": sprint_floor,
                        "dynamic_floor": sprint_floor,
                        "hours_to_reset": active_sprint["hours_to_reset"],
                    }
                )
                decision = {
                    "provider": neon_provider,
                    "account": role_cfg.get("account"),
                    "model": neon_cfg.get("model", "Gemini Neon"),
                    "window": WINDOW_WEEKLY,
                    "remaining_percent": neon_remaining,
                    "reset_at": weekly_entry.get("reset_at"),
                    "status": "ok",
                    "read_at": weekly_entry.get("read_at"),
                    "reason": "neon_direct_reset_sprint",
                    "account_role": "main",
                    "tier": role_cfg.get("tier"),
                    "active": weekly_entry.get("active"),
                    "source": weekly_entry.get("source"),
                    "sprint_active": True,
                    "sprint_provider": neon_provider,
                    "sprint_reset_at": active_sprint["reset_at"],
                    "sprint_event_id": active_sprint["event_id"],
                    "countdown_auto_sprint": bool(neon_countdown_hit),
                    "simultaneous_reset": False,
                    "weekly_remaining_percent": neon_remaining,
                    "weekly_reset_at": weekly_entry.get("reset_at"),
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
                return {
                    "decision": decision,
                    "steps": steps,
                    "sol_candidates": sol_candidates,
                    "threshold_percent": sprint_floor,
                    "dynamic_budget": _dynamic_summary(
                        best_known_sol,
                        sprint_effective=True,
                        countdown_auto_sprint=bool(neon_countdown_hit),
                    ),
                    "policy": POLICY,
                    "decided_at": now,
                }

    # ---- 单边倒数 <=12h 自动冲刺（精确或已确认预估截止时间） ----
    if not simultaneous_reset and (sol_countdown_hit != neon_countdown_hit):
        if sol_countdown_hit:
            best = sol_countdown_rows[0]
            best_windows = pool[best["account"]]["windows"]
            weekly_x = best_windows[WINDOW_WEEKLY]
            h5_x = best_windows.get(WINDOW_5H)
            sol_b = _sol_budget(best)
            eff_reset_at = sol_b.get("effective_reset_at") or weekly_x.get("reset_at")
            eff_event_id = sol_est_cd["event_id"] if sol_est_cd else (sol_sprint["event_id"] if sol_sprint else None)
            steps.append(
                {
                    "stage": "sol_pro",
                    "sprint": True,
                    "countdown_auto_sprint": True,
                    "eligible": [row["account"] for row in sol_countdown_rows],
                    "chosen": best["account"],
                    "dynamic_floor": sprint_floor,
                    "hours_to_reset": best.get("hours_to_reset"),
                }
            )
            decision = {
                "provider": sol_provider,
                "account": best["account"],
                "model": sol_cfg.get("model", "GPT/Codex Sol"),
                "window": WINDOW_WEEKLY,
                "remaining_percent": weekly_x.get("remaining_percent"),
                "reset_at": weekly_x.get("reset_at"),
                "status": "ok",
                "read_at": weekly_x.get("read_at"),
                "reason": "sol_countdown_auto_sprint",
                "plan": best.get("plan"),
                "active": best.get("active"),
                "sprint_active": True,
                "sprint_provider": sol_provider,
                "sprint_reset_at": eff_reset_at,
                "sprint_event_id": eff_event_id,
                "countdown_auto_sprint": True,
                "simultaneous_reset": False,
                "short_window": (
                    {
                        "window": WINDOW_5H,
                        "remaining_percent": h5_x.get("remaining_percent"),
                        "reset_at": h5_x.get("reset_at"),
                        "status": h5_x.get("status"),
                    }
                    if h5_x is not None
                    else None
                ),
            }
            return {
                "decision": decision,
                "steps": steps,
                "sol_candidates": sol_candidates,
                "threshold_percent": sprint_floor,
                "dynamic_budget": _dynamic_summary(
                    best,
                    sprint_effective=True,
                    override_sprint_provider=sol_provider,
                    override_sprint_reset_at=eff_reset_at,
                    override_sprint_event_id=eff_event_id,
                    countdown_auto_sprint=True,
                ),
                "policy": POLICY,
                "decided_at": now,
            }
        if neon_countdown_hit and role_cfg:
            neon_remaining = weekly_entry.get("remaining_percent") if weekly_entry else None
            eff_reset_at = neon_budget.get("effective_reset_at") or (weekly_entry.get("reset_at") if weekly_entry else None)
            eff_event_id = neon_est_cd["event_id"] if neon_est_cd else (neon_sprint["event_id"] if neon_sprint else None)
            steps.append(
                {
                    "stage": "neon_main",
                    "sprint": True,
                    "countdown_auto_sprint": True,
                    "account": role_cfg.get("account"),
                    "window": WINDOW_WEEKLY,
                    "status": weekly_entry.get("status"),
                    "remaining_percent": neon_remaining,
                    "reset_at": weekly_entry.get("reset_at"),
                    "eligible": True,
                    "reason": "neon_countdown_auto_sprint",
                    "minimum_remaining_percent": sprint_floor,
                    "dynamic_floor": sprint_floor,
                    "hours_to_reset": neon_h,
                }
            )
            decision = {
                "provider": neon_provider,
                "account": role_cfg.get("account"),
                "model": neon_cfg.get("model", "Gemini Neon"),
                "window": WINDOW_WEEKLY,
                "remaining_percent": neon_remaining,
                "reset_at": weekly_entry.get("reset_at"),
                "status": "ok",
                "read_at": weekly_entry.get("read_at"),
                "reason": "neon_countdown_auto_sprint",
                "account_role": "main",
                "tier": role_cfg.get("tier"),
                "active": weekly_entry.get("active"),
                "source": weekly_entry.get("source"),
                "sprint_active": True,
                "sprint_provider": neon_provider,
                "sprint_reset_at": eff_reset_at,
                "sprint_event_id": eff_event_id,
                "countdown_auto_sprint": True,
                "simultaneous_reset": False,
                "weekly_remaining_percent": neon_remaining,
                "weekly_reset_at": weekly_entry.get("reset_at"),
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
            return {
                "decision": decision,
                "steps": steps,
                "sol_candidates": sol_candidates,
                "threshold_percent": sprint_floor,
                "dynamic_budget": _dynamic_summary(
                    best_known_sol,
                    sprint_effective=True,
                    override_sprint_provider=neon_provider,
                    override_sprint_reset_at=eff_reset_at,
                    override_sprint_event_id=eff_event_id,
                    countdown_auto_sprint=True,
                ),
                "policy": POLICY,
                "decided_at": now,
            }

    # ---- 常规优先级：Neon -> GPT Pro Sol（各用自己 dynamic_floor；双边同时重置时正常分配） ----
    if role_cfg:
        entry = weekly_entry
        eligible, why = _eligibility(entry, neon_floor)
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
                "minimum_remaining_percent": neon_floor,
                "dynamic_floor": neon_floor,
                "hours_to_reset": neon_budget.get("hours_to_reset"),
                "budget_tier": "sprint" if (simultaneous_reset and neon_sprint_eligible) else neon_budget.get("budget_tier"),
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
                "sprint_active": bool(simultaneous_reset),
                "sprint_provider": "both" if simultaneous_reset else None,
                "simultaneous_reset": bool(simultaneous_reset),
                "countdown_auto_sprint": bool(simultaneous_reset and (neon_countdown_hit or sol_countdown_hit)),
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
            return {
                "decision": decision,
                "steps": steps,
                "sol_candidates": sol_candidates,
                "threshold_percent": neon_floor,
                "dynamic_budget": _dynamic_summary(
                    best_known_sol,
                    sprint_effective=bool(simultaneous_reset),
                    override_sprint_provider="both" if simultaneous_reset else None,
                    countdown_auto_sprint=bool(simultaneous_reset and (neon_countdown_hit or sol_countdown_hit)),
                ),
                "policy": POLICY,
                "decided_at": now,
            }

    eligible_rows = sorted([row for row in sol_candidates if row["eligible"]], key=_sol_sort_key)
    if eligible_rows:
        best = eligible_rows[0]
        best_windows = pool[best["account"]]["windows"]
        weekly_x = best_windows[WINDOW_WEEKLY]
        h5_x = best_windows.get(WINDOW_5H)
        steps.append(
            {
                "stage": "sol_pro",
                "eligible": [row["account"] for row in eligible_rows],
                "chosen": best["account"],
                "dynamic_floor": best.get("dynamic_floor"),
                "hours_to_reset": best.get("hours_to_reset"),
            }
        )
        decision = {
            "provider": sol_provider,
            "account": best["account"],
            "model": sol_cfg.get("model", "GPT/Codex Sol"),
            "window": WINDOW_WEEKLY,
            "remaining_percent": weekly_x.get("remaining_percent"),
            "reset_at": weekly_x.get("reset_at"),
            "status": "ok",
            "read_at": weekly_x.get("read_at"),
            "reason": "sol_pro_weekly_available",
            "plan": best.get("plan"),
            "active": best.get("active"),
            "sprint_active": bool(simultaneous_reset),
            "sprint_provider": "both" if simultaneous_reset else None,
            "simultaneous_reset": bool(simultaneous_reset),
            "countdown_auto_sprint": bool(simultaneous_reset and (neon_countdown_hit or sol_countdown_hit)),
            "short_window": (
                {
                    "window": WINDOW_5H,
                    "remaining_percent": h5_x.get("remaining_percent"),
                    "reset_at": h5_x.get("reset_at"),
                    "status": h5_x.get("status"),
                }
                if h5_x is not None
                else None
            ),
        }
        return {
            "decision": decision,
            "steps": steps,
            "sol_candidates": sol_candidates,
            "threshold_percent": best.get("dynamic_floor", sol_weekly_min),
            "dynamic_budget": _dynamic_summary(
                best,
                sprint_effective=bool(simultaneous_reset),
                override_sprint_provider="both" if simultaneous_reset else None,
                countdown_auto_sprint=bool(simultaneous_reset and (neon_countdown_hit or sol_countdown_hit)),
            ),
            "policy": POLICY,
            "decided_at": now,
        }

    steps.append({"stage": "sol_pro", "eligible": [], "chosen": None})
    best_known = best_known_sol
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
            "sprint_active": False,
        },
        "steps": steps,
        "sol_candidates": sol_candidates,
        "threshold_percent": sol_weekly_min,
        "dynamic_budget": _dynamic_summary(best_known),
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
    result["owner_decision_report"] = build_owner_decision_report(result, config)
    return result


# --------------------------------------------------------------------------- #
# wb2api 积分总览（只读纯聚合，绝不含密钥 / 账号昵称 / uid）
# --------------------------------------------------------------------------- #
def summarize_wb2api_overview(
    payload: Any,
    *,
    read_at: str | None = None,
    source: str = "wb2api overview",
) -> dict[str, Any]:
    """Aggregate a wb2api overview payload into de-identified credit numbers.

    Accepts either the raw overview payload (``accounts`` list with ``credits`` /
    ``credits_total`` / ``disabled``) or the pre-aggregated numbers-only payload returned by
    the remote ssh probe. Disabled accounts are always excluded from the credit sums.
    """
    data = payload if isinstance(payload, dict) else {}
    accounts = data.get("accounts")
    remaining: float | None = None
    total: float | None = None
    if isinstance(accounts, list) and accounts:
        active = [row for row in accounts if isinstance(row, dict) and not row.get("disabled")]
        try:
            remaining = round(sum(float(row.get("credits") or 0) for row in active), 2)
            total = round(sum(float(row.get("credits_total") or 0) for row in active), 2)
        except (TypeError, ValueError):
            remaining = total = None
    else:
        try:
            remaining = (
                round(float(data["credits_remaining"]), 2)
                if data.get("credits_remaining") is not None
                else None
            )
            total = (
                round(float(data["credits_total"]), 2) if data.get("credits_total") is not None else None
            )
        except (TypeError, ValueError):
            remaining = total = None

    percent = data.get("remaining_percent")
    if percent is None and remaining is not None and total:
        percent = round(remaining / total * 100.0, 1)
    try:
        percent = round(float(percent), 1) if percent is not None else None
    except (TypeError, ValueError):
        percent = None

    def _int_or_none(value: Any) -> int | None:
        if isinstance(value, bool) or value is None:
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    ok = remaining is not None and total is not None
    return {
        "status": "ok" if ok else "error",
        "credits_remaining": remaining,
        "credits_total": total,
        "remaining_percent": percent,
        "total_accounts": _int_or_none(data.get("total_accounts", data.get("total"))),
        "healthy_accounts": _int_or_none(data.get("healthy_accounts", data.get("healthy"))),
        "cooling_accounts": _int_or_none(data.get("cooling_accounts", data.get("cooling"))),
        "disabled_accounts": _int_or_none(data.get("disabled_accounts", data.get("disabled"))),
        "sticky_sessions": _int_or_none(data.get("sticky_sessions")),
        "read_at": read_at or utc_now_iso(),
        "source": source,
    }
