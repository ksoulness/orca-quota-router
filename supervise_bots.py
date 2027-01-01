#!/usr/bin/env python3
"""Scan local Orca Bots for active routing drift and real model/quota failures."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

from quota_router import load_config, resolve_orca_bin
from rollover_analysis import collect_context_levels
from switch_chat import inspect_chat, resolve_chat_model_cli


HERE = Path(__file__).resolve().parent
LIVE_QUOTA_PATH = HERE / "out" / "unified-quota-live.json"

GENERIC_TITLE_RE = re.compile(r"^你是(?:任务续接分支|第三层执行分支)")

# Real provider/model/quota error patterns — intentionally excludes bare `quota` (which falsely matches `quota-router`).
FAILURE_RE = re.compile(
    r"usage\s*limit|"
    r"quota\s*(?:exceeded|exhausted|limit|depleted|reached)|"
    r"(?<![A-Za-z0-9_-])rate[\s_-]*limit(?:ed|s|_error)?(?![A-Za-z0-9_-])|"
    r"soft[_ -]?rate|"
    r"额度耗尽|配额耗尽|用量上限|超出频率限制|"
    r"gemini-4-neon-high|"
    r"model metadata.*not found|模型.*不可用|"
    r"unknown model option|"
    r"failed to construct executor|"
    r"unknown model key\s+MODEL_PLACEHOLDER_[A-Za-z0-9_]+|"
    r"DeepSeek Harness couldn't start|"
    r"ENOENT:\s*no such file|"
    r"code\\?\"?\s*:\s*6004\b|"
    r"503\s*(?:UNAVAILABLE|Service\s+Unavailable)|"
    r"(?:HTTP|status|error|code)\s*:?\s*(?:403|429|503)\b",
    re.IGNORECASE,
)

# Direct system/runtime error prefixes that ALWAYS indicate a true failure regardless of prose.
HARD_SYSTEM_ERROR_RE = re.compile(
    r"^\s*(?:\[error\]|error:|ENOENT:|DeepSeek Harness couldn't start|Antigravity 无法连接|You'?ve hit your usage limit|"
    # Antigravity Cloud Code 瞬时 503：AGY 把它写成一条普通 assistant 消息，Orca 记为
    # `completed (error: null)` 且不生成 `kind == "error"`，此前 30m 巡查连续漏报。
    r"(?:⚠\s*)?failed to construct executor\b|"
    r"(?:⚠\s*)?unknown model key\s+MODEL_PLACEHOLDER_[A-Za-z0-9_]+|"
    r"Codex stopped this response after a safety check\.)",
    re.IGNORECASE,
)

# Conversational assistant reply addressed to the user (never a raw provider/harness error).
NORMAL_REPLY_PREFIX_RE = re.compile(r"^\s*老大[，,：:\s]")

# Non-error prose references (Markdown links, URLs, doc/code filenames) stripped before FAILURE_RE.
_MARKDOWN_LINK_RE = re.compile(r"\[[^\]]*\]\([^)]+\)")
_URL_RE = re.compile(r"(?:https?|file)://\S+", re.IGNORECASE)
_FILENAME_RE = re.compile(r"[A-Za-z0-9_./\\-]+\.(?:md|py|json|txt|log|csv|ts|tsx|js|jsx|yaml|yml)\b", re.IGNORECASE)


def _strip_prose_references(text: str) -> str:
    cleaned = _MARKDOWN_LINK_RE.sub(" ", text)
    cleaned = _URL_RE.sub(" ", cleaned)
    cleaned = _FILENAME_RE.sub(" ", cleaned)
    return cleaned

# Antigravity Cloud Code 瞬时 503 的固定特征串（AGY 原样写进一条普通 assistant 消息）：
# `⚠ failed to construct executor: unknown model key MODEL_PLACEHOLDER_M532: model not found`
AGY_CONSTRUCT_EXECUTOR_RE = re.compile(r"failed to construct executor", re.IGNORECASE)
AGY_UNKNOWN_MODEL_KEY_RE = re.compile(r"unknown model key|MODEL_PLACEHOLDER_", re.IGNORECASE)


def is_agy_transient_model_key_error(text: str) -> bool:
    """True when ``text`` carries the AGY Cloud Code transient-503 signature."""
    raw = str(text or "")
    if not AGY_CONSTRUCT_EXECUTOR_RE.search(raw):
        return False
    return bool(AGY_UNKNOWN_MODEL_KEY_RE.search(raw))

# Phrases indicating the assistant turn itself finished cleanly and only discussed an incident/quota in prose.
COMPLETED_REPORT_RE = re.compile(
    r"已完结|已完成|已建好并登记|已就绪|已消化|已闭环|不重做、不重发|已恢复|已自愈|已处理完|不用换卷|"
    r"历史失败原因|历史错误|不需要我回执|"
    r"已收悉|已转交|已归位|已修复|已切换|已验收|已同步|实测通过|根因查实|误清事故|降本改造|全部恢复|已全部落地|并验真|补充同步|— 执行端：|"
    r"^已收到|已派发第三层|已派发.*工作者",
)

# System-delivered failure notice in lastAsked when lastSaid is still empty.
ASKED_SYSTEM_FAILURE_RE = re.compile(
    r"turn failed.*(?:usage\s*limit|quota|429|用量上限|ENOENT)|"
    r"DeepSeek Harness couldn't start|"
    r"ENOENT:\s*no such file|"
    r"unknown model option|"
    r"hit its usage limit",
    re.IGNORECASE,
)

DEFAULT_MAX_AGE_HOURS = 6.0

# ---- Trailing `kind == "error"` entry detection (the blind spot of `lastSaid`) ----------
# Orca keeps a red error box as an `orca agent read <sid> --limit N --json` entry of
# `{"kind": "error", "text": "429: ..."}` and it NEVER lands in `orca bot chats --json`
# `lastSaid`: `lastSaid` keeps the previous successful reply (usually ending in
# `— 执行端：`, which even trips COMPLETED_REPORT_RE -> False). Reading the tail of every
# recently active chat is therefore the only way to catch 429 / code:6004 / 503 /
# rate_limit_error / usage limit failures.
TAIL_CACHE_PATH = HERE / "out" / "supervise-tail-cache.json"
TAIL_READ_LIMIT = 4
TAIL_MAX_WORKERS = 8
TAIL_SNIPPET_CHARS = 260


def run_json(command: list[str]) -> dict[str, Any]:
    result = subprocess.run(
        command,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    return json.loads(result.stdout)


def bot_list() -> list[dict[str, Any]]:
    return run_json([resolve_orca_bin(), "bot", "list", "--json"]).get("result", {}).get("bots", [])


def chat_list(name: str, *, include_closed: bool = False) -> list[dict[str, Any]]:
    cmd = [resolve_orca_bin(), "bot", "chats", "--bot", name]
    if include_closed:
        cmd.append("--all")
    cmd.append("--json")
    return run_json(cmd).get("result", {}).get("chats", [])


def active_agents() -> list[dict[str, Any]]:
    return run_json([resolve_orca_bin(), "agent", "list", "--json"]).get("result", {}).get("agents", [])


def neon_currently_allowed() -> bool | None:
    """Read latest live quota snapshot if available; True if Gemini Neon is currently allowed."""
    if not LIVE_QUOTA_PATH.is_file():
        return None
    try:
        data = json.loads(LIVE_QUOTA_PATH.read_text(encoding="utf-8"))
        decision = data.get("routing", {}).get("decision", {})
        if decision.get("status") == "ok" and decision.get("provider") == "gemini-neon":
            return True
        if decision:
            return False
    except Exception:
        return None
    return None


def task_title(chat: dict[str, Any]) -> str:
    asked = chat.get("lastAsked") or ""
    match = re.search(r"原始任务：\s*(.+)", asked)
    if match:
        return match.group(1).strip().splitlines()[0][:100]
    match = re.search(r"Subject:\s*(.+)", asked)
    if match:
        return match.group(1).strip().splitlines()[0][:100]
    return "未识别任务"


def is_real_failure_chat(
    chat: dict[str, Any],
    *,
    now_ms: int | None = None,
    max_age_hours: float = DEFAULT_MAX_AGE_HOURS,
) -> bool:
    if chat.get("closed"):
        return False

    # Ignore stale historical runs older than max_age_hours (when timestamp is present).
    last_at = chat.get("lastActivityAt")
    if isinstance(last_at, (int, float)) and max_age_hours > 0:
        ref_ms = now_ms if now_ms is not None else int(time.time() * 1000)
        if (ref_ms - int(last_at)) > int(max_age_hours * 3600 * 1000):
            return False

    if (
        chat.get("error")
        or str(chat.get("kind") or "").strip().lower() == "error"
        or str(chat.get("outcome") or "").strip().lower() == "error"
    ):
        return True

    asked = (chat.get("lastAsked") or "").strip()
    said = (chat.get("lastSaid") or "").strip()

    if said:
        if HARD_SYSTEM_ERROR_RE.search(said) or is_codex_safety_check(said):
            return True
        if COMPLETED_REPORT_RE.search(said):
            return False
        if AGY_UNKNOWN_MODEL_KEY_RE.search(said):
            # AGY 瞬时 503 特征串只认「正文以硬系统错误开头」（即上面的 HARD_SYSTEM_ERROR_RE）；
            # 汇报/复盘正文里顺带提及 unknown model key / MODEL_PLACEHOLDER_* 时，
            # 即使没带 已修复 / — 执行端： 之类的关键词，也绝不误报。
            return False
        if said.startswith("⚠") and FAILURE_RE.search(said):
            return True
        if NORMAL_REPLY_PREFIX_RE.search(said):
            return False
        return bool(FAILURE_RE.search(_strip_prose_references(said)))

    # Empty lastSaid: only flag when lastAsked is an actual Orca failure notice, never normal instructions.
    return bool(ASKED_SYSTEM_FAILURE_RE.search(asked))


def read_agent_tail(chat_id: str, *, limit: int = TAIL_READ_LIMIT) -> dict[str, Any]:
    """Read the newest ``limit`` entries of one chat via ``orca agent read <sid> --json``."""
    proc = subprocess.run(
        [resolve_orca_bin(), "agent", "read", chat_id, "--limit", str(limit), "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=45,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"orca agent read failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()[:200]}"
        )
    payload = json.loads(proc.stdout)
    result = payload.get("result") if isinstance(payload, dict) else None
    return result if isinstance(result, dict) else {}


def is_codex_safety_check(text: str) -> bool:
    return bool(re.fullmatch(
        r"Codex stopped this response after a safety check\.\s*Review your request and send again\.\s*",
        str(text or ""), re.IGNORECASE,
    ))


def analyze_tail_entries(entries: list[Any] | None, state: str | None = None) -> dict[str, Any]:
    """Walk the newest entries backwards and decide whether the tail is stuck on ``kind == "error"``.

    * ``kind == "error"`` (with text) -> real trailing failure, unless ``state == "working"``
      (the chat is retrying right now, so never interrupt it);
    * ``kind == "message"`` + ``role == "assistant"`` whose text starts with a hard system error
      (``HARD_SYSTEM_ERROR_RE``, e.g. AGY ``⚠ failed to construct executor: unknown model key
      MODEL_PLACEHOLDER_M532``) and does NOT read like a completed report -> also a trailing
      failure (``error_source = "trailing_hard_error_message"``): AGY writes its transient 503
      into a plain assistant message, so Orca marks the turn ``completed (error: null)`` and never
      emits a ``kind == "error"`` entry;
    * ``kind == "message"`` + ``role == "assistant"`` with text -> clean successful reply, stop:
      a user follow-up such as 「继续」 only proves recovery once an assistant reply exists;
    * ``kind == "message"`` + ``role == "user"`` / ``system`` -> keep walking back;
    * ``tool`` entries and empty texts carry no verdict -> skipped.
    """
    state_l = str(state or "").strip().lower()
    for entry in reversed(entries or []):
        if not isinstance(entry, dict):
            continue
        kind = str(entry.get("kind") or "").strip().lower()
        text = str(entry.get("text") or "").strip()
        role = str(entry.get("role") or "").strip().lower()
        if kind == "tool":
            continue
        if kind == "error":
            snippet = text[:TAIL_SNIPPET_CHARS]
            result = {
                "trailing_error": True,
                "retrying": state_l == "working",
                "state": state_l or None,
                "error_text": snippet,
                "snippet": snippet,
                "error_source": "trailing_error_entry",
            }
            if is_codex_safety_check(text):
                result["failure_subtype"] = "codex_safety_check"
            elif is_agy_transient_model_key_error(text):
                result["failure_subtype"] = "agy_transient_model_key"
            return result
        if kind == "message":
            if not text:
                continue
            if role == "assistant":
                # AGY 瞬时 503 会写成一条普通 assistant 消息（Orca 记 completed，不生成 kind=error）。
                # 只有「正文直接以硬系统错误开头」或「以 ⚠ 开头且命中明确错误特征」才算尾部失败；
                # 复盘/汇报/核查笔记正文引用该字符串或文件名（ratelimit/429/quota/限流）绝不误报。
                is_hard_error_msg = bool(HARD_SYSTEM_ERROR_RE.search(text)) or (
                    text.startswith("⚠") and bool(FAILURE_RE.search(text))
                )
                if is_hard_error_msg and not COMPLETED_REPORT_RE.search(text):
                    snippet = text[:TAIL_SNIPPET_CHARS]
                    result = {
                        "trailing_error": True,
                        "retrying": state_l == "working",
                        "state": state_l or None,
                        "error_text": snippet,
                        "snippet": snippet,
                        "error_source": "trailing_hard_error_message",
                    }
                    if is_agy_transient_model_key_error(text):
                        result["failure_subtype"] = "agy_transient_model_key"
                    elif is_codex_safety_check(text):
                        result["failure_subtype"] = "codex_safety_check"
                    return result
                break
            continue
    return {
        "trailing_error": False,
        "retrying": False,
        "state": state_l or None,
        "error_text": None,
        "snippet": None,
        "error_source": None,
        "failure_subtype": None,
    }


def _empty_tail_result(chat_id: str) -> dict[str, Any]:
    return {
        "chat_id": chat_id,
        "checked": False,
        "cached": False,
        "state": None,
        "trailing_error": False,
        "retrying": False,
        "snippet": None,
        "error_text": None,
        "error_source": None,
        "failure_subtype": None,
        "last_activity_at": None,
        "entries_seen": 0,
    }


def check_trailing_error(
    chat_id: str,
    *,
    last_activity_at: Any = None,
    cache: dict[str, dict[str, Any]] | None = None,
    reader: Callable[..., dict[str, Any]] | None = None,
    limit: int = TAIL_READ_LIMIT,
) -> dict[str, Any]:
    """Read one chat tail (cached by ``lastActivityAt``) and report a trailing ``kind == "error"``.

    ``reader`` is injectable for unit tests; a cache hit skips ``orca agent read`` completely.
    """
    sid = str(chat_id or "").strip()
    if not sid:
        return _empty_tail_result(sid)
    cached_entry = (cache or {}).get(sid)
    if (
        isinstance(cached_entry, dict)
        and cached_entry.get("checked")
        and last_activity_at is not None
        and cached_entry.get("last_activity_at") == last_activity_at
    ):
        result = dict(cached_entry)
        result["chat_id"] = sid
        result["cached"] = True
        result.setdefault("entries_seen", 0)
        result.setdefault("error_source", None)
        result.setdefault("failure_subtype", None)
        return result

    read = reader or read_agent_tail
    try:
        payload = read(sid, limit=limit)
    except Exception as exc:
        result = _empty_tail_result(sid)
        result["error"] = f"{type(exc).__name__}: {exc}"[:200]
        return result

    entries = payload.get("entries") if isinstance(payload, dict) else None
    state = payload.get("state") if isinstance(payload, dict) else None
    entries = entries if isinstance(entries, list) else []
    result = {
        "chat_id": sid,
        "checked": True,
        "cached": False,
        "entries_seen": len(entries),
        "last_activity_at": last_activity_at,
        **analyze_tail_entries(entries, state),
    }
    if cache is not None:
        cache[sid] = {
            "last_activity_at": last_activity_at,
            "checked": True,
            "state": result.get("state"),
            "trailing_error": result["trailing_error"],
            "retrying": result["retrying"],
            "snippet": result["snippet"],
            "error_text": result["error_text"],
            "error_source": result.get("error_source"),
            "failure_subtype": result.get("failure_subtype"),
            "entries_seen": result["entries_seen"],
            "checked_at": int(time.time() * 1000),
        }
    return result


def _load_tail_cache(path: Path | None) -> dict[str, dict[str, Any]]:
    if path is None or not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    entries = data.get("entries") if isinstance(data, dict) else None
    return entries if isinstance(entries, dict) else {}


def _save_tail_cache(path: Path | None, entries: dict[str, dict[str, Any]]) -> None:
    """Atomic write (tmp + ``os.replace``) so a concurrent reader never sees half a JSON."""
    if path is None:
        return
    tmp = path.with_name(f"{path.name}.tmp{os.getpid()}")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(
            json.dumps(
                {"updated_at": int(time.time() * 1000), "entries": entries},
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def check_trailing_errors(
    chats: list[dict[str, Any]],
    *,
    now_ms: int | None = None,
    max_age_hours: float = DEFAULT_MAX_AGE_HOURS,
    cache_path: Path | str | None = None,
    use_cache: bool = True,
    workers: int = TAIL_MAX_WORKERS,
    reader: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Trailing-error check for every open chat active within ``max_age_hours`` (parallel + cached)."""
    ref_ms = now_ms if now_ms is not None else int(time.time() * 1000)
    candidates: list[tuple[str, Any]] = []
    for chat in chats or []:
        sid = str(chat.get("id") or chat.get("session_id") or "").strip()
        if not sid or chat.get("closed"):
            continue
        activity = chat.get("lastActivityAt")
        if not isinstance(activity, (int, float)):
            continue
        if max_age_hours > 0 and (ref_ms - int(activity)) > int(max_age_hours * 3600 * 1000):
            continue
        candidates.append((sid, activity))
    if not candidates:
        return {}

    cache_file: Path | None = None
    if use_cache:
        cache_file = Path(cache_path) if cache_path is not None else TAIL_CACHE_PATH
    cache = _load_tail_cache(cache_file)

    def _check(item: tuple[str, Any]) -> tuple[str, dict[str, Any]]:
        sid, activity = item
        return sid, check_trailing_error(sid, last_activity_at=activity, cache=cache, reader=reader)

    results: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(candidates)))) as pool:
        for sid, res in pool.map(_check, candidates):
            results[sid] = res

    if cache_file is not None:
        fresh: dict[str, dict[str, Any]] = {}
        for sid, _activity in candidates:
            entry = cache.get(sid)
            if isinstance(entry, dict) and entry.get("checked"):
                fresh[sid] = entry
        _save_tail_cache(cache_file, fresh)
    return results


def scan(
    *,
    inspect_models: bool = False,
    check_context: bool = False,
    include_closed: bool = False,
    max_age_hours: float = DEFAULT_MAX_AGE_HOURS,
    check_tails: bool = True,
    tail_cache_path: Path | str | None = None,
    tail_workers: int = TAIL_MAX_WORKERS,
    tail_reader: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    issues: list[dict[str, Any]] = []
    chat_counts: dict[str, int] = {}
    flagged_by_chat: dict[str, dict[str, Any]] = {}
    cli_info = resolve_chat_model_cli() if inspect_models else None
    now_ms = int(time.time() * 1000)

    bots = bot_list()
    bot_chats_map: dict[str, list[dict[str, Any]]] = {}
    if bots:
        with ThreadPoolExecutor(max_workers=max(1, min(6, len(bots)))) as pool:
            futs = {pool.submit(chat_list, b["name"], include_closed=include_closed): b["name"] for b in bots}
            for fut, bname in futs.items():
                try:
                    bot_chats_map[bname] = fut.result()
                except Exception:
                    bot_chats_map[bname] = []

    for bot in bots:
        name = bot["name"]
        chats = bot_chats_map.get(name, [])
        chat_counts[name] = len(chats)
        if name == "Router":
            continue
        for chat in chats:
            if chat.get("closed"):
                continue
            title = chat.get("title") or ""
            chat_id = chat.get("id")
            if GENERIC_TITLE_RE.search(title):
                issues.append(
                    {
                        "kind": "generic_title",
                        "bot": name,
                        "chat_id": chat_id,
                        "title": title,
                        "suggested_title": task_title(chat),
                    }
                )
            if is_real_failure_chat(chat, now_ms=now_ms, max_age_hours=max_age_hours):
                snippet = (chat.get("lastSaid") or chat.get("lastAsked") or "").strip()[:220]
                item: dict[str, Any] = {
                    "kind": "model_or_quota_failure",
                    "bot": name,
                    "chat_id": chat_id,
                    "title": title,
                    "is_home": bool(chat.get("home", chat.get("isHome", title == "Home"))),
                    "snippet": snippet,
                    "last_activity_at": chat.get("lastActivityAt"),
                }
                if is_agy_transient_model_key_error(snippet):
                    item["failure_subtype"] = "agy_transient_model_key"
                if chat_id:
                    item["rescue_command"] = (
                        f'python "{HERE / "switch_chat.py"}" rescue --session {chat_id}'
                    )
                    if inspect_models and cli_info and cli_info.get("available"):
                        try:
                            meta = inspect_chat(chat_id, cli_info=cli_info)
                            item["current"] = {
                                "agent": meta.get("agent"),
                                "model": meta.get("model"),
                                "effort": meta.get("effort"),
                            }
                        except Exception as exc:
                            item["current_error"] = str(exc)[:160]
                issues.append(item)
                if chat_id:
                    flagged_by_chat[str(chat_id)] = item

    # Trailing `kind == "error"` entry pass: Orca's red error box never reaches `lastSaid`,
    # so a chat whose last successful reply is still visible (often ending in `— 执行端：`)
    # would otherwise be missed forever.
    tail_check: dict[str, Any] | None = None
    if check_tails:
        tail_chats: list[dict[str, Any]] = []
        chat_bot: dict[str, str] = {}
        chat_by_id: dict[str, dict[str, Any]] = {}
        for bot in bots:
            name = bot["name"]
            if name == "Router":
                continue
            for chat in bot_chats_map.get(name, []):
                sid = str(chat.get("id") or "").strip()
                if not sid or chat.get("closed"):
                    continue
                chat_bot[sid] = name
                chat_by_id[sid] = chat
                tail_chats.append(chat)

        tail_results = check_trailing_errors(
            tail_chats,
            now_ms=now_ms,
            max_age_hours=max_age_hours,
            cache_path=tail_cache_path,
            workers=tail_workers,
            reader=tail_reader,
        )
        retrying_items: list[dict[str, Any]] = []
        trailing_failures = 0
        for sid, res in tail_results.items():
            if not isinstance(res, dict) or not res.get("trailing_error"):
                continue
            name = chat_bot.get(sid, "")
            if res.get("retrying"):
                retrying_items.append(
                    {
                        "bot": name,
                        "chat_id": sid,
                        "state": res.get("state"),
                        "snippet": (res.get("snippet") or "")[:220],
                    }
                )
                continue
            trailing_failures += 1
            existing = flagged_by_chat.get(sid)
            if existing is not None:
                existing["error_source"] = res.get("error_source") or "trailing_error_entry"
                existing["snippet"] = res.get("snippet") or existing.get("snippet") or ""
                existing["tail_state"] = res.get("state")
                if res.get("failure_subtype"):
                    existing["failure_subtype"] = res["failure_subtype"]
                if res.get("last_activity_at") is not None:
                    existing.setdefault("last_activity_at", res.get("last_activity_at"))
                continue
            chat = chat_by_id.get(sid) or {}
            title = chat.get("title") or ""
            item = {
                "kind": "model_or_quota_failure",
                "bot": name,
                "chat_id": sid,
                "title": title,
                "is_home": bool(chat.get("home", chat.get("isHome", title == "Home"))),
                "snippet": res.get("snippet") or "",
                "error_source": res.get("error_source") or "trailing_error_entry",
                "tail_state": res.get("state"),
                "last_activity_at": res.get("last_activity_at"),
            }
            if res.get("failure_subtype"):
                item["failure_subtype"] = res["failure_subtype"]
            item["rescue_command"] = (
                f'python "{HERE / "switch_chat.py"}" rescue --session {sid}'
            )
            if inspect_models and cli_info and cli_info.get("available"):
                try:
                    meta = inspect_chat(sid, cli_info=cli_info)
                    item["current"] = {
                        "agent": meta.get("agent"),
                        "model": meta.get("model"),
                        "effort": meta.get("effort"),
                    }
                except Exception as exc:
                    item["current_error"] = str(exc)[:160]
            issues.append(item)
            flagged_by_chat[sid] = item
        tail_check = {
            "checked": sum(1 for res in tail_results.values() if isinstance(res, dict) and res.get("checked")),
            "cached": sum(1 for res in tail_results.values() if isinstance(res, dict) and res.get("cached")),
            "trailing_errors": trailing_failures,
            "retrying": retrying_items,
        }

    # Only flag active Antigravity agents when Gemini Neon is NOT currently eligible.
    neon_ok = neon_currently_allowed()
    if neon_ok is not True:
        for agent in active_agents():
            if agent.get("workspace") == "Router":
                continue
            if (
                agent.get("agent") == "antigravity"
                and agent.get("state") in {"working", "blocked", "waiting"}
            ):
                sid = agent.get("orcaSessionId")
                item = {
                    "kind": "active_neon_candidate",
                    "session_id": sid,
                    "workspace": agent.get("workspace"),
                    "title": agent.get("title"),
                    "state": agent.get("state"),
                }
                if sid and inspect_models and cli_info and cli_info.get("available"):
                    try:
                        meta = inspect_chat(sid, cli_info=cli_info)
                        item["current"] = {
                            "agent": meta.get("agent"),
                            "model": meta.get("model"),
                            "effort": meta.get("effort"),
                        }
                    except Exception as exc:
                        item["current_error"] = str(exc)[:160]
                issues.append(item)

    context_levels = None
    if check_context:
        context_levels = collect_context_levels(load_config())
        for row in context_levels.get("bots", []):
            bot_name = row["bot"]
            if row["home"].get("level") == "rollover":
                issues.append(
                    {
                        "kind": "home_context_rollover",
                        "bot": bot_name,
                        "chat_id": row["home"].get("session_id"),
                        "title": "Home",
                        "messages": row["home"].get("messages"),
                        "chars": row["home"].get("chars"),
                        "nudge_command": f'python "{HERE / "rollover_analysis.py"}" nudge --bot "{bot_name}" --layer home',
                    }
                )
            if row["analysis"].get("level") == "rollover":
                issues.append(
                    {
                        "kind": "analysis_context_rollover",
                        "bot": bot_name,
                        "chat_id": row["analysis"].get("session_id"),
                        "title": row["analysis"].get("title") or "0.🧭主控：分析与规划",
                        "messages": row["analysis"].get("messages"),
                        "chars": row["analysis"].get("chars"),
                        "nudge_command": f'python "{HERE / "rollover_analysis.py"}" nudge --bot "{bot_name}" --layer analysis',
                    }
                )

    return {
        "read_only": True,
        "bots": len(chat_counts),
        "chat_counts": chat_counts,
        "neon_currently_allowed": neon_ok,
        "max_age_hours": max_age_hours,
        "in_place_switch_cli": cli_info if inspect_models else None,
        "context_levels": context_levels,
        "trailing_error_check": tail_check,
        "issues": issues,
        "summary": {
            "generic_titles": sum(item["kind"] == "generic_title" for item in issues),
            "model_or_quota_failures": sum(
                item["kind"] == "model_or_quota_failure" for item in issues
            ),
            "trailing_error_failures": sum(
                item.get("error_source") in {"trailing_error_entry", "trailing_hard_error_message"}
                for item in issues
            ),
            "trailing_hard_error_message_failures": sum(
                item.get("error_source") == "trailing_hard_error_message" for item in issues
            ),
            "agy_transient_model_key_failures": sum(
                item.get("failure_subtype") == "agy_transient_model_key" for item in issues
            ),
            "trailing_error_retrying": len((tail_check or {}).get("retrying") or []),
            "active_neon_candidates": sum(
                item["kind"] == "active_neon_candidate" for item in issues
            ),
            "context_rollovers": sum(
                item["kind"] in {"home_context_rollover", "analysis_context_rollover"}
                for item in issues
            ),
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Scan Orca Bots for active routing drift and failures.")
    parser.add_argument("--out")
    parser.add_argument(
        "--inspect-models",
        action="store_true",
        help="Enrich flagged chats with live agent/model/effort via `chat model` CLI.",
    )
    parser.add_argument(
        "--check-context",
        action="store_true",
        help="Also measure Layer 1 Home & Layer 2 Analysis context watermarks.",
    )
    parser.add_argument(
        "--include-closed",
        action="store_true",
        help="Include closed/archived chats (off by default).",
    )
    parser.add_argument(
        "--max-age-hours",
        type=float,
        default=DEFAULT_MAX_AGE_HOURS,
        help="Ignore inactive chats older than N hours (default 6; 0 disables age filter).",
    )
    parser.add_argument(
        "--no-tail-check",
        action="store_true",
        help="Skip the trailing `kind == \"error\"` entry read (`orca agent read`) pass.",
    )
    parser.add_argument(
        "--tail-cache",
        help=f"Trailing-error cache path (default {TAIL_CACHE_PATH}).",
    )
    args = parser.parse_args()
    result = scan(
        inspect_models=args.inspect_models,
        check_context=args.check_context,
        include_closed=args.include_closed,
        max_age_hours=args.max_age_hours,
        check_tails=not args.no_tail_check,
        tail_cache_path=args.tail_cache,
    )
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            handle.write(text + "\n")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
