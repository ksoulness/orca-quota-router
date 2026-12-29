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

    # 老大拍板升格冲刺（Item 727）：已确认直接重置经主人批准后，不再受 estimated/none 精度回退影响
    if (
        (signal.get("owner_approved_sprint") is True or bool(signal.get("owner_approved_at")))
        and kind == "direct_reset"
        and certainty != "completed"
        and str(signal.get("status") or "active") not in ("closed", "ignored", "expired")
    ):
        reset_epoch = _iso_to_epoch(reset_at) if reset_at else None
        if reset_epoch is not None and reset_epoch <= now_epoch:
            return result("refresh_now", "owner_approved_reset_time_reached_refresh_now")
        return result(
            "sprint",
            "owner_approved_direct_reset_sprint",
            effective_reset_at=reset_at,
            sprint_provider=provider,
            needs_owner_push=False,
        )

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


def approve_sprint(
    store: dict[str, Any],
    event_id: str,
    *,
    reset_at: str | None = None,
    now: str | None = None,
) -> dict[str, Any]:
    """将已确认但未给精确时刻的 notify_owner 直接重置信号升格为活跃 sprint（落实 Item 727）。"""
    now_iso = _norm_iso(now) or utc_now_iso()
    rec = (store.get("signals") or {}).get(event_id)
    if not isinstance(rec, dict):
        return {"ok": False, "event_id": event_id, "reason": "event_not_found"}
    if rec.get("action") not in ("notify_owner", "sprint"):
        return {
            "ok": False,
            "event_id": event_id,
            "reason": f"cannot_approve_action:{rec.get('action')}",
        }
    provider = rec.get("provider")
    parsed_reset = _parse_time_arg(reset_at) if reset_at else _norm_iso(rec.get("reset_at"))
    if not parsed_reset:
        # 未传精确 reset_at 且原信号无时间时，赋予默认 24h 安全冲刺窗口，确保下游 _sprint_signals 可激活且会自动过期
        base_epoch = _iso_to_epoch(now_iso) or datetime.now(timezone.utc).timestamp()
        parsed_reset = datetime.fromtimestamp(base_epoch + 24 * 3600, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    rec["action"] = "sprint"
    rec["status"] = "active"
    rec["reason"] = "owner_approved_direct_reset_sprint"
    rec["needs_owner_push"] = False
    rec["notify_acked"] = True
    rec["notify_acked_at"] = rec.get("notify_acked_at") or now_iso
    rec["owner_approved_sprint"] = True
    rec["owner_approved_at"] = now_iso
    rec["reset_at"] = parsed_reset
    rec["updated_at"] = now_iso
    cls = dict(rec.get("classification") or {})
    cls["action"] = "sprint"
    cls["reason"] = "owner_approved_direct_reset_sprint"
    cls["sprint_provider"] = provider
    cls["effective_reset_at"] = parsed_reset
    cls["reset_at"] = parsed_reset
    cls["needs_owner_push"] = False
    rec["classification"] = cls
    store["updated_at"] = now_iso
    return {
        "ok": True,
        "event_id": event_id,
        "provider": provider,
        "action": "sprint",
        "status": "active",
        "owner_approved_sprint": True,
        "sprint_provider": provider,
        "effective_reset_at": parsed_reset,
        "owner_approved_at": now_iso,
    }


def prune_store(
    store: dict[str, Any],
    *,
    now: str | None = None,
    keep_days: float = 7.0,
    keep_recent_per_provider: int = 0,
) -> dict[str, Any]:
    """清理过期 / 已完成的旧信号（保留最近 keep_days 内的记录，且可选每通道至少保留最近 N 条用于面板展示）。"""
    now_iso = _norm_iso(now) or utc_now_iso()
    now_epoch = _iso_to_epoch(now_iso) or 0.0
    signals = store.get("signals") or {}
    removed: list[dict[str, Any]] = []
    kept = 0

    protected_ids: set[str] = set()
    if keep_recent_per_provider > 0:
        by_provider: dict[str, list[tuple[str, str]]] = {}
        for eid, rec in signals.items():
            if not isinstance(rec, dict):
                continue
            prov = str(rec.get("provider") or "").strip()
            if not prov:
                continue
            by_provider.setdefault(prov, []).append((str(rec.get("updated_at") or ""), eid))
        for _prov, rows in by_provider.items():
            rows.sort(key=lambda x: x[0], reverse=True)
            for _ts, eid in rows[:keep_recent_per_provider]:
                protected_ids.add(eid)

    for eid, rec in list(signals.items()):
        if not isinstance(rec, dict):
            removed.append({"event_id": eid, "reason": "malformed"})
            signals.pop(eid, None)
            continue
        if eid in protected_ids:
            kept += 1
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
    return {
        "removed": removed,
        "removed_count": len(removed),
        "kept": kept,
        "protected_recent_count": len(protected_ids),
    }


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
_EVT_RE = re.compile(r"\bevt-[A-Za-z0-9._-]+")
_LABELLED_EVENT_ID_RE = re.compile(r"事件唯一ID\s*[：:]\s*([A-Za-z0-9._-]+)")
_NEGATED_RESET_CARD_RE = re.compile(
    r"(?:并非|不是|非)[^。；;！!，,\n]{0,12}(?:重置卡|banked\s*reset)"
    r"|not\s+(?:a\s+)?reset\s*card"
    r"|no\s+manual\s+redeem"
    r"|无需手动兑换"
    r"|不要手动兑换",
    re.IGNORECASE,
)


def _extract_event_id(text: str) -> str | None:
    """提取事件 ID：优先 reset-watch-...（含阶段后缀），其次 evt-...，最后 事件唯一ID：...。"""
    m = _EVENT_RE.search(text)
    if m:
        return m.group(0)
    m = _EVT_RE.search(text)
    if m:
        return m.group(0)
    m = _LABELLED_EVENT_ID_RE.search(text)
    if m:
        return m.group(1)
    return None
_TZ_RE = r"(Z|[+-]\d{2}:?\d{2})?"
_EXACT_TIME_RE = re.compile(
    r"精确时间\s*[：:]\s*(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})(?::(\d{2}))?\s*" + _TZ_RE
)
# #163 口径把「公告时间」和「详细重置时间」分开写：正文没带「精确时间：」前缀时先认目标时间标签，
# 否则 any_match 会把第一行的公告时间抓成 reset_at（首次实弹 #184 踩到的误抓）
_DETAIL_TIME_RE = re.compile(
    r"(?:详细重置时间|预计重置时间|重置时间|到期时间)\s*[：:]\s*"
    r"(?:(?:约|估算|预计|大概|大约)\s*[/／]?\s*)*"
    r"(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})(?::(\d{2}))?\s*" + _TZ_RE
)
_ANY_TIME_RE = re.compile(
    r"(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})(?::(\d{2}))?\s*" + _TZ_RE
)
# 公告 / 发布 / 检测 / 发帖时间不是重置时间：回退扫全文前整行剔除
_ANNOUNCE_LINE_RE = re.compile(r"^\s*[-*·•]?\s*(?:公告时间|发布时间|检测时间|发帖时间)")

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


def _strip_announce_lines(text: str) -> str:
    """剔除「公告时间 / 发布时间 / 检测时间 / 发帖时间」开头的行，避免公告时间被误当重置时间。"""
    return "\n".join(ln for ln in text.splitlines() if not _ANNOUNCE_LINE_RE.match(ln))


def parse_muse_text(text: str) -> dict[str, Any]:
    """解析 Muse 转发正文 -> 未判定的 signal dict。

    兼容 ``#161`` + ``#163`` 格式：
    - ``直接重置`` / ``重置卡`` / 类型未说明
    - ``已重置`` / ``已确认预告`` / ``可能重置（未确认落地）``
    - ``Codex/GPT`` vs ``Gemini``
    - ``精确时间：YYYY-MM-DD HH:MM 北京时间``（+08:00 -> UTC ISO）
    - ``详细重置时间 / 预计重置时间 / 重置时间 / 到期时间：...``（#163 口径，优先级低于「精确时间：」）
    - ``约 / 估算`` vs ``未给具体时间`` / ``原文未给重置时间``
    - ``reset-watch-[A-Za-z0-9_-]+``
    """
    raw = str(text or "").strip()
    low = raw.lower()
    # thread 名 codex-gemini-reset-forward 同时含 codex 与 gemini，判 provider 前先去掉，避免误判 Gemini
    low_no_thread = low.replace("codex-gemini-reset-forward", " ")
    event_id = _extract_event_id(raw)

    if "gemini" in low_no_thread or "neon" in low_no_thread:
        provider = "gemini-neon"
    elif "codex" in low_no_thread or "gpt" in low_no_thread:
        provider = "gpt-sol"
    else:
        provider = None

    raw_for_kind = _NEGATED_RESET_CARD_RE.sub(" ", raw)
    low_for_kind = raw_for_kind.lower()
    if "直接重置" in raw_for_kind or "【直接重置" in raw_for_kind or "direct reset" in low_for_kind:
        kind = "direct_reset"
    elif "重置卡" in raw_for_kind or "banked reset" in low_for_kind or "到期提醒" in raw_for_kind:
        kind = "reset_card"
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
    # 时间提取优先级：① 精确时间： ② 详细重置 / 预计重置 / 重置 / 到期时间： ③ 回退扫全文（先剔公告时间行）
    exact_match = _EXACT_TIME_RE.search(raw)
    detail_match = _DETAIL_TIME_RE.search(raw)
    target_match = exact_match or detail_match
    any_match = _ANY_TIME_RE.search(_strip_announce_lines(raw))
    if exact_match:
        precision = "exact"
        reset_at = _time_from_match(exact_match)
        if reset_at is None and any_match:
            reset_at = _time_from_match(any_match)
    elif any(tok in raw for tok in _NO_TIME_TOKENS):
        precision = "none"
    elif any(tok in raw for tok in _APPROX_TOKENS):
        precision = "estimated"
        if target_match:
            reset_at = _time_from_match(target_match)
        elif any_match:
            reset_at = _time_from_match(any_match)
    elif target_match:
        precision = "estimated"
        reset_at = _time_from_match(target_match)
    elif any_match:
        precision = "estimated"
        reset_at = _time_from_match(any_match)
    else:
        precision = "none"

    summary = " ".join(raw.split())[:200]
    return {
        "event_id": event_id,
        "provider": provider,
        "kind": kind,
        "certainty": certainty,
        "time_precision": precision,
        "reset_at": reset_at,
        "summary": summary,
        "source": "muse",
    }


# --------------------------------------------------------------------------- #
# 30m 巡查 0-Token 收件箱兜底：自动扫 Muse 重置反馈（orca orchestration inbox）
# --------------------------------------------------------------------------- #
DEFAULT_INBOX_THREAD = "codex-gemini-reset-forward"

# 规则对齐 / 格式说明 / 回执确认这类管理帖绝不能被当成真实重置事件入库
_ADMIN_POST_MARKERS = (
    "转发格式",
    "转发规则",
    "对齐补充",
    "规则对齐",
    "纳入本机自动接续口径",
    "纳入生产线模型协调口径",
    "纳入生产线协调口径",
    "回执确认",
)

_EVENT_ID_RE = re.compile(r"reset-watch-[A-Za-z0-9_-]+")


def _resolve_orca_bin() -> str:
    """Local import of quota_router.resolve_orca_bin (quota_router imports this module)."""
    try:
        from quota_router import resolve_orca_bin as _resolve

        return _resolve()
    except Exception:
        return "orca"


def load_orca_inbox(*, limit: int = 50, timeout: float = 30.0) -> dict[str, Any] | None:
    """Run ``orca orchestration inbox --full --json --limit N`` (None on any failure)."""
    try:
        import subprocess

        proc = subprocess.run(
            [
                _resolve_orca_bin(),
                "orchestration",
                "inbox",
                "--full",
                "--json",
                "--limit",
                str(int(limit)),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        if proc.returncode != 0:
            return None
        data = json.loads(proc.stdout)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def inbox_messages(payload: Any) -> list[dict[str, Any]]:
    """Extract ``result.messages`` from an ``orca orchestration inbox`` payload."""
    if not isinstance(payload, dict):
        return []
    result = payload.get("result") if isinstance(payload.get("result"), dict) else payload
    messages = result.get("messages") if isinstance(result, dict) else None
    if isinstance(messages, dict):
        messages = messages.get("messages")
    return [m for m in messages if isinstance(m, dict)] if isinstance(messages, list) else []


def is_real_reset_event_message(message: dict[str, Any], *, thread: str = DEFAULT_INBOX_THREAD) -> bool:
    """True only for a real Muse reset-event forward, never for rule/format alignment posts."""
    subject = str(message.get("subject") or "")
    body = str(message.get("body") or "")
    from_handle = str(message.get("from_handle") or message.get("from") or "")
    text = f"{subject}\n{body}"
    marker = str(thread or "").strip()
    if marker and marker not in text and marker not in from_handle:
        return False
    if any(bad in text for bad in _ADMIN_POST_MARKERS):
        return False
    return bool(_extract_event_id(text))


def ingest_reset_message(
    text: str,
    *,
    store: dict[str, Any] | None = None,
    signal_path: str | Path | None = None,
    now: str | None = None,
    source: str = "orca-inbox",
) -> dict[str, Any]:
    """Parse one Muse forward body (``parse_muse_text``) and record it (idempotent by event_id)."""
    signal = parse_muse_text(text)
    signal["source"] = source
    if not signal.get("provider"):
        return {"accepted": False, "reason": "provider_not_recognized", "signal": signal}
    own_store = store is None
    working = store if store is not None else load_store(signal_path)
    result = record_signal(working, signal, now=now)
    if own_store:
        save_store(working, signal_path)
    return result


def sync_from_orca_inbox(
    config: dict[str, Any] | None = None,
    inbox_payload: Any = None,
    signal_path: str | Path | None = None,
    *,
    now: str | None = None,
    limit: int | None = None,
    thread: str | None = None,
) -> dict[str, Any]:
    """0-Token inbox backstop: find real Muse reset forwards and ingest them in time order.

    Never raises: an unavailable inbox degrades to ``inbox_checked: false`` so the 30m patrol
    keeps working. Rule/format alignment posts (#161/#163/#166) are ignored entirely.
    """
    cfg = config if isinstance(config, dict) else {}
    rs_cfg = cfg.get("reset_signals") if isinstance(cfg.get("reset_signals"), dict) else {}
    marker = str(thread or rs_cfg.get("inbox_thread") or DEFAULT_INBOX_THREAD).strip()
    checked_at = _norm_iso(now) or utc_now_iso()
    result: dict[str, Any] = {
        "checked_at": checked_at,
        "inbox_checked": False,
        "inbox_matched": 0,
        "newly_ingested": [],
        "ignored_admin_posts": 0,
        "messages_seen": 0,
        "thread": marker,
        "errors": [],
    }

    payload = inbox_payload
    if payload is None:
        configured_limit = rs_cfg.get("inbox_limit", 50)
        effective_limit = int(limit if limit is not None else (configured_limit or 50))
        payload = load_orca_inbox(limit=effective_limit)
        if payload is None:
            result["errors"].append("orca_inbox_unavailable")
            return result

    messages = inbox_messages(payload)
    result["messages_seen"] = len(messages)
    result["inbox_checked"] = True

    def _sort_key(msg: dict[str, Any]) -> tuple[float, str]:
        raw = msg.get("created_at") or msg.get("time") or msg.get("ts") or ""
        epoch = 0.0
        if raw:
            try:
                epoch = datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp()
            except Exception:
                try:
                    epoch = float(raw) / (1000.0 if float(raw) > 1e11 else 1.0)
                except Exception:
                    epoch = 0.0
        return (epoch, str(msg.get("id") or ""))

    store = load_store(signal_path)
    changed = False
    for msg in sorted(messages, key=_sort_key):
        subject = str(msg.get("subject") or "")
        body = str(msg.get("body") or "")
        from_handle = str(msg.get("from_handle") or msg.get("from") or "")
        text = f"{subject}\n{body}"
        if marker and marker not in text and marker not in from_handle:
            continue
        if any(bad in text for bad in _ADMIN_POST_MARKERS):
            result["ignored_admin_posts"] += 1
            continue
        if not _extract_event_id(text):
            continue
        result["inbox_matched"] += 1
        out = ingest_reset_message(
            text,
            store=store,
            now=checked_at,
            source=f"orca-inbox:{msg.get('id') or ''}",
        )
        if out.get("accepted"):
            changed = True
            rec = out.get("record") or {}
            result["newly_ingested"].append(
                {
                    "event_id": out.get("event_id"),
                    "action": out.get("action"),
                    "provider": rec.get("provider"),
                    "kind": rec.get("kind"),
                    "certainty": rec.get("certainty"),
                    "time_precision": rec.get("time_precision"),
                    "reset_at": rec.get("reset_at"),
                    "reset_at_beijing": beijing_time_str(rec.get("reset_at")),
                    "summary": rec.get("summary"),
                    "message_id": msg.get("id"),
                }
            )
    if changed:
        save_store(store, signal_path)
    return result


def beijing_time_str(value: Any) -> str | None:
    """UTC ISO -> ``YYYY-MM-DD HH:MM 北京时间`` (None when unparseable/empty)."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(BEIJING).strftime("%Y-%m-%d %H:%M 北京时间")


def _provider_model_label(provider: Any) -> str:
    value = _norm_provider(provider)
    if value == "gpt-sol":
        return "GPT"
    if value == "gemini-neon":
        return "Gemini"
    return str(provider or "未知")


def muse_reset_status(
    store: dict[str, Any] | None,
    sync_result: dict[str, Any] | None = None,
    *,
    now: str | None = None,
) -> dict[str, Any]:
    """Assemble the structured ``muse_reset_status`` block for the 30m patrol findings."""
    now_iso = _norm_iso(now) or utc_now_iso()
    now_epoch = _iso_to_epoch(now_iso) or 0.0
    sync = sync_result if isinstance(sync_result, dict) else {}
    working = store if isinstance(store, dict) else empty_store()
    sprints = active_sprints(working, now=now_iso)
    pending = pending_owner_notifications(working, now=now_iso)

    def _brief(rec: dict[str, Any]) -> dict[str, Any]:
        return {
            "event_id": rec.get("event_id"),
            "provider": rec.get("provider"),
            "kind": rec.get("kind"),
            "certainty": rec.get("certainty"),
            "time_precision": rec.get("time_precision"),
            "action": rec.get("action"),
            "status": rec.get("status"),
            "reset_at": rec.get("reset_at"),
            "reset_at_beijing": beijing_time_str(rec.get("reset_at")),
            "summary": rec.get("summary"),
            "updated_at": rec.get("updated_at"),
        }

    recent: list[dict[str, Any]] = []
    for rec in iter_signals(working):
        updated_epoch = _iso_to_epoch(rec.get("updated_at")) or 0.0
        if updated_epoch and now_epoch and (now_epoch - updated_epoch) <= 86400:
            recent.append(rec)
    recent_sorted = sorted(recent, key=lambda r: str(r.get("updated_at") or ""), reverse=True)

    active = [_brief(r) for r in sprints]
    pend = [_brief(r) for r in pending]
    recent_24h = [_brief(r) for r in recent_sorted]

    if active:
        top = active[0]
        when = top.get("reset_at_beijing") or top.get("reset_at") or "未知时间"
        summary = f"活跃冲刺：{_provider_model_label(top.get('provider'))} 精确重置 {when}（{top.get('event_id')}）"
    elif pend:
        top = pend[0]
        summary = (
            f"待你拍板：{_provider_model_label(top.get('provider'))} 已确认直接重置但未给具体时间"
            f"（{top.get('event_id')}），已进 Needs you"
        )
    elif recent_24h:
        top = recent_24h[0]
        model = _provider_model_label(top.get("provider"))
        if top.get("kind") == "reset_card":
            summary = f"收到 {model} 重置卡（已按规则忽略）"
        elif top.get("action") == "ignore_keep_plan":
            summary = f"收到 {model} 可能重置（未确认落地，按原计划不冲刺）"
        elif top.get("action") == "refresh_now":
            summary = f"收到 {model} 已重置落地反馈（已清冲刺并强刷恢复常规路由）"
        else:
            summary = f"收到 {model} 重置反馈（{top.get('action')}，{top.get('event_id')}）"
    else:
        summary = "无 GPT/Gemini 重置反馈（近 24h 无新事件，无活跃冲刺）"

    return {
        "checked_at": now_iso,
        "inbox_checked": bool(sync.get("inbox_checked")),
        "inbox_matched": int(sync.get("inbox_matched") or 0),
        "newly_ingested": sync.get("newly_ingested") or [],
        "active_sprints": active,
        "pending_owner_notifications": pend,
        "recent_signals_24h": recent_24h,
        "has_reset_feedback": bool(active or pend or recent_24h),
        "summary": summary,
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

    p_prune = sub.add_parser("prune", help="清理过期/已完成旧信号（默认每通道至少保留最近 5 条）")
    p_prune.add_argument("--keep-days", type=float, default=7.0)
    p_prune.add_argument("--keep-recent-per-provider", type=int, default=5)

    p_ack = sub.add_parser("ack-notify", help="标记某个 notify_owner 信号已推送（防止重复推）")
    p_ack.add_argument("--event-id", required=True)

    p_app = sub.add_parser("approve-sprint", help="老大拍板将活跃 notify_owner 直接重置信号升格为 sprint")
    p_app.add_argument("--event-id", required=True)
    p_app.add_argument("--reset-at", default=None, help="可选：补录预计重置时间（ISO 或 YYYY-MM-DD HH:MM 北京时间）")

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
        result = prune_store(
            store,
            now=now,
            keep_days=args.keep_days,
            keep_recent_per_provider=max(0, args.keep_recent_per_provider),
        )
        save_store(store, args.store)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "ack-notify":
        result = ack_notify(store, args.event_id, now=now)
        save_store(store, args.store)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 1

    if args.command == "approve-sprint":
        result = approve_sprint(store, args.event_id, reset_at=args.reset_at, now=now)
        save_store(store, args.store)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 1

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
