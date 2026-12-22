#!/usr/bin/env python3
"""Scan local Orca Bots for active routing drift and real model/quota failures."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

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
    r"rate[\s-]*limit(?:ed|s)?|"
    r"额度耗尽|配额耗尽|用量上限|"
    r"gemini-4-neon-high|"
    r"model metadata.*not found|模型.*不可用|"
    r"unknown model option|"
    r"DeepSeek Harness couldn't start|"
    r"ENOENT:\s*no such file|"
    r"(?:HTTP|status|error|code)\s*:?\s*429\b",
    re.IGNORECASE,
)

# Direct system/runtime error prefixes that ALWAYS indicate a true failure regardless of prose.
HARD_SYSTEM_ERROR_RE = re.compile(
    r"^\s*(?:\[error\]|error:|ENOENT:|DeepSeek Harness couldn't start|Antigravity 无法连接|You'?ve hit your usage limit)",
    re.IGNORECASE,
)

# Phrases indicating the assistant turn itself finished cleanly and only discussed an incident/quota in prose.
COMPLETED_REPORT_RE = re.compile(
    r"已完结|已完成|已建好并登记|已就绪|已消化|已闭环|不重做、不重发|已恢复|历史失败原因|历史错误|不需要我回执|"
    r"已收悉|已转交|已归位|已修复|已切换|已验收|已同步|实测通过|根因查实|误清事故|降本改造|全部恢复|已全部落地|并验真|补充同步|— 执行端：",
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

    asked = (chat.get("lastAsked") or "").strip()
    said = (chat.get("lastSaid") or "").strip()

    if said:
        if HARD_SYSTEM_ERROR_RE.search(said):
            return True
        if COMPLETED_REPORT_RE.search(said):
            return False
        return bool(FAILURE_RE.search(said))

    # Empty lastSaid: only flag when lastAsked is an actual Orca failure notice, never normal instructions.
    return bool(ASKED_SYSTEM_FAILURE_RE.search(asked))


def scan(
    *,
    inspect_models: bool = False,
    check_context: bool = False,
    include_closed: bool = False,
    max_age_hours: float = DEFAULT_MAX_AGE_HOURS,
) -> dict[str, Any]:
    issues: list[dict[str, Any]] = []
    chat_counts: dict[str, int] = {}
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
                    "snippet": snippet,
                }
                if chat_id:
                    item["rescue_command"] = (
                        f"python E:\\Code\\Ops\\tools\\quota-router\\switch_chat.py rescue --session {chat_id}"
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
                        "nudge_command": f'python E:\\Code\\Ops\\tools\\quota-router\\rollover_analysis.py nudge --bot "{bot_name}" --layer home',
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
                        "nudge_command": f'python E:\\Code\\Ops\\tools\\quota-router\\rollover_analysis.py nudge --bot "{bot_name}" --layer analysis',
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
        "issues": issues,
        "summary": {
            "generic_titles": sum(item["kind"] == "generic_title" for item in issues),
            "model_or_quota_failures": sum(
                item["kind"] == "model_or_quota_failure" for item in issues
            ),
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
    args = parser.parse_args()
    result = scan(
        inspect_models=args.inspect_models,
        check_context=args.check_context,
        include_closed=args.include_closed,
        max_age_hours=args.max_age_hours,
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
