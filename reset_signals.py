#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Muse 重置信号接入与判定引擎（0 Token 纯判定 + 轻量落盘）。

老大的 5 条判定规则（纯函数 ``classify_reset_signal``，绝不联网、不跑子进程）：

1. ``kind == reset_card``（重置卡 / banked reset / 到期提醒）
   -> ``action = ignore``：什么都不做，不改预期重置时间、不改阈值、不冲刺、不推送、不打搅。
2. ``certainty == possible``（可能重置 / 未确认落地）或 ``kind == unknown``（类型未说明）
   -> ``action = ignore_keep_plan``：只落盘留痕，严禁冲刺、严禁改时间、严禁切模型，按原计划走。
3. ``kind == direct_reset`` + ``certainty == confirmed_scheduled`` + ``time_precision == exact``：
   - ``reset_at > now``  -> ``action = sprint``（有效重置时间提前到该精确 reset_at + 激活该通道冲刺）
   - ``now >= reset_at`` -> ``action = refresh_now``（清冲刺 + 立刻强刷实时额度）
4. ``kind == direct_reset`` + ``certainty == confirmed_scheduled`` + ``time_precision in (estimated, none)``：
   -> ``action = notify_owner``（``needs_owner_push = True``，不自动冲刺、不擅自切模型）
5. ``kind == direct_reset`` + ``certainty == completed``（已重置落地）：
   -> ``action = refresh_now``，并终结该通道此前所有活跃冲刺信号。

事件去重 / 状态升级：按 ``event_id``（如 ``reset-watch-161``）存储；同一事件从
``possible`` / ``estimated`` 升级到 ``exact`` 或 ``completed`` 时覆盖更新（状态等级更高），
同等级或更低等级才被去重忽略。

存储：``out/reset-signals.json``（运行态文件，开源仓不提交 out/）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
DEFAULT_STORE_PATH = HERE / "out" / "reset-signals.json"

SCHEMA_VERSION = 1
BEIJING = timezone(timedelta(hours=8))

KINDS = ("direct_reset", "reset_card", "unknown")
CERTAINTIES = ("confirmed_scheduled", "possible", "completed")
PRECISIONS = ("exact", "estimated", "none")
PROVIDERS = ("gpt-sol", "gemini-neon")

_KIND_RANK = {"unknown": 0, "reset_card": 1, "direct_reset": 2}
_CERTAINTY_RANK = {"possible": 0, "confirmed_scheduled": 1, "completed": 2}
_PRECISION_RANK = {"none": 0, "estimated": 1, "exact": 2}

_ACTIVE_ACTIONS = ("sprint", "notify_owner")


# --------------------------------------------------------------------------- #
# 时间工具
# --------------------------------------------------------------------------- #
def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _norm_iso(value: Any) -> str | None:
    """把零散时间字符串统一成 UTC ``...Z``（支持 +08:00 等偏移）。"""
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return s
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=BEIJING)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _iso_to_epoch(value: Any) -> float | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _beijing_iso(year: str, month: str, day: str, hour: str, minute: str, second: str = "0") -> str | None:
    try:
        dt = datetime(int(year), int(month), int(day), int(hour), int(minute), int(second), tzinfo=BEIJING)
    except ValueError:
        return None
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_time_arg(value: Any) -> str | None:
    """CLI 时间参数：ISO（含偏移/Z）或 ``YYYY-MM-DD HH:MM``（按北京时间解释）。"""
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(:\d{2})?", s):
        parts = re.split(r"[-T: ]", s)
        return _beijing_iso(*parts)
    return _norm_iso(s)


# --------------------------------------------------------------------------- #
# 归一化
# --------------------------------------------------------------------------- #
def _norm_choice(value: Any, allowed: tuple[str, ...], default: str) -> str:
    s = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    aliases = {
        "directreset": "direct_reset",
        "direct": "direct_reset",
        "resetcard": "reset_card",
        "banked_reset": "reset_card",
        "confirmed": "confirmed_scheduled",
        "scheduled": "confirmed_scheduled",
        "confirmedscheduled": "confirmed_scheduled",
        "done": "completed",
        "complete": "completed",
        "maybe": "possible",
        "exact_time": "exact",
        "unknown_time": "none",
    }
    s = aliases.get(s, s)
    return s if s in allowed else default


def _norm_provider(value: Any) -> str | None:
    s = str(value or "").strip().lower()
    if s in ("gpt-sol", "gpt", "codex", "sol", "gpt_sol"):
        return "gpt-sol"
    if s in ("gemini-neon", "gemini", "neon", "gemini_neon", "agy"):
        return "gemini-neon"
    return None


def state_rank(signal: dict[str, Any]) -> tuple[int, int, int]:
    """状态等级：kind -> certainty -> time_precision；越大越新。"""
    kind = _norm_choice(signal.get("kind"), KINDS, "unknown")
    certainty = _norm_choice(signal.get("certainty"), CERTAINTIES, "possible")
    precision = _norm_choice(signal.get("time_precision"), PRECISIONS, "none")
    return (_KIND_RANK.get(kind, 0), _CERTAINTY_RANK.get(certainty, 0), _PRECISION_RANK.get(precision, 0))


def _derive_event_id(signal: dict[str, Any]) -> str:
    seed = "|".join(
        str(signal.get(k) or "")
        for k in ("provider", "kind", "certainty", "time_precision", "reset_at", "summary")
    )
    return "evt-" + hashlib.sha1(seed.encode("utf-8")).hexdigest()[:12]


# --------------------------------------------------------------------------- #
# 规则 1-5：纯判定
# --------------------------------------------------------------------------- #
def classify_reset_signal(signal: dict[str, Any], *, now: str | None = None) -> dict[str, Any]:
    """按老大定死的 5 条规则判定一条重置信号，返回 action 与影响面（纯函数）。"""
    now_iso = _norm_iso(now) or utc_now_iso()
    now_epoch = _iso_to_epoch(now_iso) or 0.0

    kind = _norm_choice(signal.get("kind"), KINDS, "unknown")
    certainty = _norm_choice(signal.get("certainty"), CERTAINTIES, "possible")
    precision = _norm_choice(signal.get("time_precision"), PRECISIONS, "none")
    reset_at = _norm_iso(signal.get("reset_at"))
    provider = _norm_provider(signal.get("provider"))

    def result(action: str, reason: str, **extra: Any) -> dict[str, Any]:
        rec: dict[str, Any] = {
            "event_id": signal.get("event_id"),
            "provider": provider,
            "kind": kind,
            "certainty": certainty,
            "time_precision": precision,
            "reset_at": reset_at,
            "action": action,
            "reason": reason,
            "effective_reset_at": None,
            "sprint_provider": None,
            "needs_owner_push": False,
            "clears_sprints": False,
            "computed_at": now_iso,
        }
        rec.update(extra)
        return rec

    # 规则 1：重置卡 / banked reset / 到期提醒 —— 一个字都不管
    if kind == "reset_card":
        return result("ignore", "reset_card_ignored")

    # 规则 2：可能重置（未确认落地）或类型未说明 —— 只留痕，严格按原计划
    if kind == "unknown":
        return result("ignore_keep_plan", "unknown_kind_keep_plan")
    if certainty == "possible":
        return result("ignore_keep_plan", "possible_reset_keep_plan")

    # 规则 5：直接重置已落地 -> 立刻刷新 + 终结该通道所有活跃冲刺
    if kind == "direct_reset" and certainty == "completed":
        return result("refresh_now", "direct_reset_completed_refresh_now", clears_sprints=True)

    # 规则 3 / 4：已确认预告的直接重置
    if kind == "direct_reset" and certainty == "confirmed_scheduled":
        if precision == "exact":
            reset_epoch = _iso_to_epoch(reset_at) if reset_at else None
            if reset_epoch is not None and reset_epoch > now_epoch:
                return result(
                    "sprint",
                    "exact_direct_reset_sprint",
                    effective_reset_at=reset_at,
                    sprint_provider=provider,
                )
            if reset_epoch is not None:
                return result("refresh_now", "exact_reset_time_reached_refresh_now")
            return result("notify_owner", "exact_precision_without_reset_at_needs_owner", needs_owner_push=True)
        return result(
            "notify_owner",
            "confirmed_direct_reset_without_exact_time_needs_owner",
            needs_owner_push=True,
        )

    return result("ignore_keep_plan", "unclassified_signal_keep_plan")


# --------------------------------------------------------------------------- #
# 存储（out/reset-signals.json）
# --------------------------------------------------------------------------- #
def empty_store() -> dict[str, Any]:
    return {"schema_version": SCHEMA_VERSION, "updated_at": None, "signals": {}}


def load_store(path: str | Path | None = None) -> dict[str, Any]:
    store_path = Path(path) if path else DEFAULT_STORE_PATH
    if not store_path.is_file():
        return empty_store()
    try:
        data = json.loads(store_path.read_text(encoding="utf-8-sig"))
    except Exception:
        return empty_store()
    if not isinstance(data, dict):
        return empty_store()
    data.setdefault("schema_version", SCHEMA_VERSION)
    sigs = data.get("signals")
    if isinstance(sigs, list):
        data["signals"] = {
            str(item.get("event_id")): item for item in sigs if isinstance(item, dict) and item.get("event_id")
        }
    if not isinstance(data.get("signals"), dict):
        data["signals"] = {}
    return data


def save_store(store: dict[str, Any], path: str | Path | None = None) -> Path:
    store_path = Path(path) if path else DEFAULT_STORE_PATH
    store_path.parent.mkdir(parents=True, exist_ok=True)
    store_path.write_text(json.dumps(store, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return store_path


def iter_signals(reset_signals: Any) -> list[dict[str, Any]]:
    """把 store / signals 列表 / 单条信号统一成 list[dict]。"""
    if not reset_signals:
        return []
    if isinstance(reset_signals, dict):
        sigs = reset_signals.get("signals")
        if isinstance(sigs, dict):
            return [v for v in sigs.values() if isinstance(v, dict)]
        if isinstance(sigs, list):
            return [v for v in sigs if isinstance(v, dict)]
        if reset_signals.get("event_id"):
            return [reset_signals]
        return []
    if isinstance(reset_signals, list):
        return [v for v in reset_signals if isinstance(v, dict)]
    return []


def record_signal(
    store: dict[str, Any],
    signal: dict[str, Any],
    *,
    now: str | None = None,
) -> dict[str, Any]:
    """写入/升级一条信号（按 event_id 去重，状态升级时覆盖更新）。"""
    now_iso = _norm_iso(now) or utc_now_iso()
    sig = dict(signal or {})
    sig["event_id"] = str(sig.get("event_id") or _derive_event_id(sig))
    sig["provider"] = _norm_provider(sig.get("provider"))
    cls = classify_reset_signal(sig, now=now_iso)
    signals = store.setdefault("signals", {})
    eid = sig["event_id"]
    existing = signals.get(eid) if isinstance(signals.get(eid), dict) else None
    rank = state_rank(sig)
    if existing is not None:
        prev_rank = tuple(existing.get("state_rank") or state_rank(existing))
        if tuple(rank) <= prev_rank:
            return {
                "accepted": False,
                "event_id": eid,
                "action": cls["action"],
                "reason": "duplicate_or_lower_state",
                "classification": cls,
                "record": existing,
            }

    rec = {
        "event_id": eid,
        "provider": sig.get("provider"),
        "kind": cls["kind"],
        "certainty": cls["certainty"],
        "time_precision": cls["time_precision"],
        "reset_at": cls["reset_at"],
        "summary": str(sig.get("summary") or "")[:240],
        "source": str(sig.get("source") or "unknown")[:80],
        "first_seen_at": (existing or {}).get("first_seen_at") or now_iso,
        "updated_at": now_iso,
        "state_rank": list(rank),
        "action": cls["action"],
        "reason": cls["reason"],
        "needs_owner_push": cls["needs_owner_push"],
        "notify_acked": bool((existing or {}).get("notify_acked", False)),
        "notify_acked_at": (existing or {}).get("notify_acked_at"),
        "status": "active" if cls["action"] in _ACTIVE_ACTIONS else "closed",
        "classification": cls,
    }
    signals[eid] = rec

    cleared: list[str] = []
    if cls["action"] == "refresh_now" and cls.get("clears_sprints"):
        for other_id, other in signals.items():
            if other_id == eid or not isinstance(other, dict):
                continue
            if (
                other.get("provider") == rec["provider"]
                and other.get("action") == "sprint"
                and other.get("status") == "active"
            ):
                other["status"] = "closed"
                other["closed_reason"] = f"superseded_by_completed:{eid}"
                other["updated_at"] = now_iso
                cleared.append(other_id)

    store["updated_at"] = now_iso
    return {
        "accepted": True,
        "event_id": eid,
        "action": cls["action"],
        "reason": cls["reason"],
        "sprint_provider": cls.get("sprint_provider"),
        "effective_reset_at": cls.get("effective_reset_at"),
        "needs_owner_push": cls["needs_owner_push"],
        "cleared_signals": cleared,
        "classification": cls,
        "record": rec,
    }


def active_sprints(store: dict[str, Any], *, now: str | None = None) -> list[dict[str, Any]]:
    """当前仍生效的冲刺信号（按当前时间重新判定一次）。"""
    now_iso = _norm_iso(now) or utc_now_iso()
    out: list[dict[str, Any]] = []
    for rec in iter_signals(store):
        if rec.get("status") != "active":
            continue
        cls = classify_reset_signal(rec, now=now_iso)
        if cls["action"] != "sprint":
            continue
        out.append({**rec, "classification": cls})
    return out


def pending_owner_notifications(store: dict[str, Any], *, now: str | None = None) -> list[dict[str, Any]]:
    """未 ack 的 notify_owner 信号（Router / 30m 巡查据此给老大推 Needs you）。"""
    now_iso = _norm_iso(now) or utc_now_iso()
    out: list[dict[str, Any]] = []
    for rec in iter_signals(store):
        if rec.get("status") != "active" or rec.get("notify_acked"):
            continue
        cls = classify_reset_signal(rec, now=now_iso)
        if cls["action"] != "notify_owner":
            continue
        out.append({**rec, "classification": cls})
    return out


def ack_notify(store: dict[str, Any], event_id: str, *, now: str | None = None) -> dict[str, Any]:
    now_iso = _norm_iso(now) or utc_now_iso()
    rec = (store.get("signals") or {}).get(event_id)
    if not isinstance(rec, dict):
        return {"ok": False, "event_id": event_id, "reason": "event_not_found"}
    rec["notify_acked"] = True
    rec["notify_acked_at"] = now_iso
    rec["updated_at"] = now_iso
    store["updated_at"] = now_iso
    return {"ok": True, "event_id": event_id, "notify_acked": True, "notify_acked_at": now_iso}


def prune_store(store: dict[str, Any], *, now: str | None = None, keep_days: float = 7.0) -> dict[str, Any]:
    """清理过期 / 已完成的旧信号（保留最近 keep_days 内的记录）。"""
    now_iso = _norm_iso(now) or utc_now_iso()
    now_epoch = _iso_to_epoch(now_iso) or 0.0
    signals = store.get("signals") or {}
    removed: list[dict[str, Any]] = []
    kept = 0
    for eid, rec in list(signals.items()):
        if not isinstance(rec, dict):
            removed.append({"event_id": eid, "reason": "malformed"})
            signals.pop(eid, None)
            continue
        updated_epoch = _iso_to_epoch(rec.get("updated_at")) or 0.0
        age_days = (now_epoch - updated_epoch) / 86400.0 if updated_epoch else float("inf")
        reset_epoch = _iso_to_epoch(rec.get("reset_at"))
        expired = reset_epoch is not None and now_epoch - reset_epoch > 86400.0
        if rec.get("status") != "active" and age_days > keep_days:
            removed.append({"event_id": eid, "reason": "closed_and_old"})
            signals.pop(eid, None)
        elif rec.get("status") == "active" and (expired or age_days > keep_days):
            removed.append({"event_id": eid, "reason": "expired"})
            signals.pop(eid, None)
        else:
            kept += 1
    store["updated_at"] = now_iso
    return {"removed": removed, "removed_count": len(removed), "kept": kept}


def summarize(store: dict[str, Any], *, now: str | None = None, limit: int = 10) -> dict[str, Any]:
    now_iso = _norm_iso(now) or utc_now_iso()
    recs = [r for r in iter_signals(store) if isinstance(r, dict)]
    recs_sorted = sorted(recs, key=lambda r: str(r.get("updated_at") or ""), reverse=True)
    return {
        "checked_at": now_iso,
        "schema_version": store.get("schema_version", SCHEMA_VERSION),
        "updated_at": store.get("updated_at"),
        "counts": {
            "total": len(recs),
            "active": sum(1 for r in recs if r.get("status") == "active"),
            "sprint": len(active_sprints(store, now=now_iso)),
            "notify_owner_pending": len(pending_owner_notifications(store, now=now_iso)),
        },
        "active_sprints": [
            {
                "event_id": r.get("event_id"),
                "provider": r.get("provider"),
                "reset_at": r.get("reset_at"),
                "effective_reset_at": r.get("reset_at"),
                "summary": r.get("summary"),
                "reason": (r.get("classification") or {}).get("reason"),
            }
            for r in active_sprints(store, now=now_iso)
        ],
        "pending_notify_owner": [
            {
                "event_id": r.get("event_id"),
                "provider": r.get("provider"),
                "time_precision": r.get("time_precision"),
                "summary": r.get("summary"),
                "reason": r.get("reason"),
            }
            for r in pending_owner_notifications(store, now=now_iso)
        ],
        "recent": [
            {
                "event_id": r.get("event_id"),
                "provider": r.get("provider"),
                "kind": r.get("kind"),
                "certainty": r.get("certainty"),
                "time_precision": r.get("time_precision"),
                "reset_at": r.get("reset_at"),
                "action": r.get("action"),
                "status": r.get("status"),
                "needs_owner_push": r.get("needs_owner_push"),
                "notify_acked": r.get("notify_acked"),
                "updated_at": r.get("updated_at"),
            }
            for r in recs_sorted[:limit]
        ],
    }


# --------------------------------------------------------------------------- #
# Muse 转发正文解析（#161 / #163 风格）
# --------------------------------------------------------------------------- #
_EVENT_RE = re.compile(r"reset-watch-[A-Za-z0-9_-]+")
_TZ_RE = r"(Z|[+-]\d{2}:?\d{2})?"
_EXACT_TIME_RE = re.compile(
    r"精确时间\s*[：:]\s*(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})(?::(\d{2}))?\s*" + _TZ_RE
)
_ANY_TIME_RE = re.compile(
    r"(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})(?::(\d{2}))?\s*" + _TZ_RE
)

_NO_TIME_TOKENS = ("未给具体时间", "未给具体重置时间", "原文未给重置时间", "未给重置时间", "未给时间")
_APPROX_TOKENS = ("约", "估算", "预计", "大概", "大约")


def _time_from_match(match: re.Match[str]) -> str | None:
    year, month, day, hour, minute = match.group(1), match.group(2), match.group(3), match.group(4), match.group(5)
    second = (match.group(6) or "00").zfill(2)
    tz = match.group(7)
    if tz:
        offset = "+00:00" if tz == "Z" else (tz if ":" in tz else tz[:3] + ":" + tz[3:])
        try:
            dt = datetime.fromisoformat(f"{year}-{month}-{day}T{hour}:{minute}:{second}{offset}")
        except ValueError:
            return None
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return _beijing_iso(year, month, day, hour, minute, second)


def parse_muse_text(text: str) -> dict[str, Any]:
    """解析 Muse 转发正文 -> 未判定的 signal dict。

    兼容 ``#161`` + ``#163`` 格式：
    - ``直接重置`` / ``重置卡`` / 类型未说明
    - ``已重置`` / ``已确认预告`` / ``可能重置（未确认落地）``
    - ``Codex/GPT`` vs ``Gemini``
    - ``精确时间：YYYY-MM-DD HH:MM 北京时间``（+08:00 -> UTC ISO）
    - ``约 / 估算`` vs ``未给具体时间`` / ``原文未给重置时间``
    - ``reset-watch-[A-Za-z0-9_-]+``
    """
    raw = str(text or "").strip()
    low = raw.lower()
    event_match = _EVENT_RE.search(raw)

    if "gemini" in low or "neon" in low:
        provider = "gemini-neon"
    elif "codex" in low or "gpt" in low:
        provider = "gpt-sol"
    else:
        provider = None

    if "重置卡" in raw or "banked reset" in low or "到期提醒" in raw:
        kind = "reset_card"
    elif "直接重置" in raw:
        kind = "direct_reset"
    else:
        kind = "unknown"

    if "已重置" in raw:
        certainty = "completed"
    elif "已确认预告" in raw or ("已确认" in raw and "预告" in raw):
        certainty = "confirmed_scheduled"
    elif "可能重置" in raw or "未确认落地" in raw:
        certainty = "possible"
    else:
        certainty = "possible"  # 保守：未明确落地一律按可能重置（绝不冲刺）

    reset_at: str | None = None
    exact_match = _EXACT_TIME_RE.search(raw)
    any_match = _ANY_TIME_RE.search(raw)
    if exact_match:
        precision = "exact"
        reset_at = _time_from_match(exact_match)
        if reset_at is None and any_match:
            reset_at = _time_from_match(any_match)
    elif any(tok in raw for tok in _NO_TIME_TOKENS):
        precision = "none"
    elif any(tok in raw for tok in _APPROX_TOKENS):
        precision = "estimated"
        if any_match:
            reset_at = _time_from_match(any_match)
    elif any_match:
        precision = "estimated"
        reset_at = _time_from_match(any_match)
    else:
        precision = "none"

    summary = " ".join(raw.split())[:200]
    return {
        "event_id": event_match.group(0) if event_match else None,
        "provider": provider,
        "kind": kind,
        "certainty": certainty,
        "time_precision": precision,
        "reset_at": reset_at,
        "summary": summary,
        "source": "muse",
    }


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    ap = argparse.ArgumentParser(description="Muse 重置信号接入与判定引擎（0 Token）")
    ap.add_argument("--store", default=str(DEFAULT_STORE_PATH), help="reset-signals.json 路径")
    ap.add_argument("--now", default=None, help="覆盖当前时间（单测/回放用）")
    sub = ap.add_subparsers(dest="command", required=True)

    p_rec = sub.add_parser("record", help="显式录入一条重置信号")
    p_rec.add_argument("--provider", required=True, choices=PROVIDERS)
    p_rec.add_argument("--kind", required=True, choices=KINDS)
    p_rec.add_argument("--certainty", required=True, choices=CERTAINTIES)
    p_rec.add_argument("--time-precision", required=True, choices=PRECISIONS)
    p_rec.add_argument("--reset-at", default=None, help="ISO（UTC/带偏移）或 YYYY-MM-DD HH:MM（北京时间）")
    p_rec.add_argument("--event-id", default=None)
    p_rec.add_argument("--summary", default="")
    p_rec.add_argument("--source", default="manual")

    p_ing = sub.add_parser("ingest", help="解析 Muse 转发正文并录入")
    p_ing.add_argument("--text", default=None)
    p_ing.add_argument("--text-file", default=None)
    p_ing.add_argument("--source", default="muse")

    sub.add_parser("status", help="输出活跃冲刺、待推送 notify_owner 与最近信号")

    p_prune = sub.add_parser("prune", help="清理过期/已完成旧信号")
    p_prune.add_argument("--keep-days", type=float, default=7.0)

    p_ack = sub.add_parser("ack-notify", help="标记某个 notify_owner 信号已推送（防止重复推）")
    p_ack.add_argument("--event-id", required=True)

    args = ap.parse_args(argv)
    store = load_store(args.store)
    now = args.now

    if args.command == "record":
        signal = {
            "event_id": args.event_id,
            "provider": args.provider,
            "kind": args.kind,
            "certainty": args.certainty,
            "time_precision": args.time_precision,
            "reset_at": _parse_time_arg(args.reset_at),
            "summary": args.summary,
            "source": args.source,
        }
        result = record_signal(store, signal, now=now)
        save_store(store, args.store)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "ingest":
        text = args.text
        if args.text_file:
            text = Path(args.text_file).read_text(encoding="utf-8-sig")
        if not text:
            raise SystemExit("ingest 需要 --text 或 --text-file")
        signal = parse_muse_text(text)
        signal["source"] = args.source
        if not signal.get("provider"):
            print(json.dumps({"accepted": False, "reason": "provider_not_recognized", "signal": signal}, ensure_ascii=False, indent=2))
            return 2
        result = record_signal(store, signal, now=now)
        save_store(store, args.store)
        print(json.dumps({"parsed": signal, **result}, ensure_ascii=False, indent=2))
        return 0

    if args.command == "status":
        payload = summarize(store, now=now)
        payload["store"] = str(args.store)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.command == "prune":
        result = prune_store(store, now=now, keep_days=args.keep_days)
        save_store(store, args.store)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "ack-notify":
        result = ack_notify(store, args.event_id, now=now)
        save_store(store, args.store)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 1

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
