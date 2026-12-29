#!/usr/bin/env python3
"""Scan all Orca Bots' live chats for GPT/Gemini usage (0-token) and batch-switch selected chats in-place."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from quota_router import CONFIG_PATH, load_config, resolve_orca_bin
import switch_chat

BUSY_STATES = frozenset({"working", "running", "streaming", "thinking", "in_progress"})
MINIMAL_HANDOFF_TEXT = "已按主人指令原地切换模型，请仅回复「已就绪」三字，不要执行任何任务。"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _run_orca_json(args: list[str], timeout: int = 30) -> dict[str, Any]:
    proc = subprocess.run(
        [resolve_orca_bin(), *args, "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"orca {' '.join(args)} failed ({proc.returncode}): {detail[:240]}")
    return json.loads(proc.stdout)


def classify_family(agent: str | None, model: str | None) -> str:
    """Classify by actual model first (so Codex running DeepSeek/Claude/etc. is never mislabeled GPT)."""
    a = (agent or "").strip().lower()
    m = (model or "").strip().lower()
    if m:
        if "group/lite" in m or m == "lite" or m.endswith("/lite"):
            return "lite"
        if "group/free" in m or m == "free" or m.endswith("/free"):
            return "free"
        if "deepseek" in m:
            return "dsh"
        if any(k in m for k in ("qwen", "glm", "kimi", "minimax", "doubao", "llama", "mistral")):
            return "other"
        if any(k in m for k in ("claude", "opus", "sonnet", "fable", "haiku")):
            return "claude"
        if any(k in m for k in ("gemini", "neon", "helium", "carbon")):
            return "gemini"
        if any(k in m for k in ("gpt", "sol", "astra", "codex", "o1-", "o3-", "o4-")) or m in ("o1", "o3", "o4"):
            return "gpt"
    if a == "codex":
        return "gpt"
    if a == "claude":
        return "claude"
    if a == "antigravity":
        return "gemini"
    if a == "dsh":
        return "dsh"
    return "other"


def format_model_short(agent: str | None, model: str | None, effort: str | None = None) -> str:
    m = (model or "").strip()
    a = (agent or "").strip()
    if m.startswith('["') and m.endswith("]"):
        try:
            parsed = json.loads(m)
            if isinstance(parsed, list) and parsed:
                m = str(parsed[-1])
        except Exception:
            pass
    if "/" in m:
        m = m.split("/")[-1]
    base = m or a or "unknown"
    return f"{base} ({effort})" if effort else base


def scan_all_bot_chats(
    config_path: str | Path | None = None,
    *,
    inspect_models: bool = True,
    max_workers: int = 6,
) -> dict[str, Any]:
    """Scan every local Orca Bot (including Hub and Router) for all live open chats (0-token)."""
    config = load_config(config_path)
    cli_info = switch_chat.resolve_chat_model_cli(config)
    analysis_chats = config.get("analysis_chats") if isinstance(config.get("analysis_chats"), dict) else {}
    analysis_sid_to_bot = {
        str(rec.get("session_id") or "").strip(): bot_name
        for bot_name, rec in analysis_chats.items()
        if isinstance(rec, dict) and str(rec.get("session_id") or "").strip()
    }
    by_vendor = config.get("analysis_chats_by_vendor") if isinstance(config.get("analysis_chats_by_vendor"), dict) else {}
    for bot_name, vmap in by_vendor.items():
        if not isinstance(vmap, dict):
            continue
        for rec in vmap.values():
            if isinstance(rec, dict):
                sid = str(rec.get("session_id") or "").strip()
                if sid:
                    analysis_sid_to_bot.setdefault(sid, bot_name)

    bots = _run_orca_json(["bot", "list"]).get("result", {}).get("bots", [])
    agents = _run_orca_json(["agent", "list"]).get("result", {}).get("agents", [])
    autos = _run_orca_json(["automations", "list"]).get("result", {}).get("automations", [])

    live_by_sid: dict[str, dict[str, Any]] = {
        str(a.get("orcaSessionId")): a
        for a in agents
        if a.get("kind") == "chat" and a.get("orcaSessionId")
    }

    autos_by_sid: dict[str, list[dict[str, Any]]] = {}
    for auto in autos:
        if not auto.get("enabled"):
            continue
        bot_meta = auto.get("bot") or {}
        if bot_meta.get("runsIn") == "new":
            continue
        chat_sid = str((bot_meta.get("chat") or {}).get("sessionId") or "").strip()
        if chat_sid:
            autos_by_sid.setdefault(chat_sid, []).append(
                {
                    "id": str(auto.get("id") or ""),
                    "name": str(auto.get("name") or ""),
                }
            )

    rows: list[dict[str, Any]] = []
    seen_sids: set[str] = set()

    sorted_bots = sorted(bots, key=lambda b: str(b.get("name") or "").lower())
    chats_by_bot: dict[str, list[dict[str, Any]]] = {}
    if sorted_bots:
        def _load_chats(bname: str) -> tuple[str, list[dict[str, Any]]]:
            try:
                return bname, _run_orca_json(["bot", "chats", "--bot", bname]).get("result", {}).get("chats", [])
            except Exception:
                return bname, []

        with ThreadPoolExecutor(max_workers=max(1, min(6, len(sorted_bots)))) as pool:
            for bname, chs in pool.map(lambda b: _load_chats(str(b.get("name") or "")), sorted_bots):
                if bname:
                    chats_by_bot[bname] = chs

    for bot in sorted_bots:
        bname = str(bot.get("name") or "")
        if not bname:
            continue
        chats = chats_by_bot.get(bname, [])
        for c in chats:
            sid = str(c.get("id") or "").strip()
            if not sid or sid not in live_by_sid or sid in seen_sids:
                continue
            seen_sids.add(sid)
            ag = live_by_sid[sid]
            agent_name = str(ag.get("agent") or "").strip()
            state = str(ag.get("state") or ag.get("status") or "unknown").strip().lower()
            title = str(c.get("title") or "").strip() or "(无标题)"
            is_home = bool(c.get("home", c.get("isHome", title == "Home")))
            rows.append(
                {
                    "bot": bname,
                    "session_id": sid,
                    "title": title,
                    "is_home": is_home,
                    "is_analysis": sid in analysis_sid_to_bot,
                    "agent": agent_name,
                    "model": None,
                    "effort": None,
                    "model_short": agent_name or "unknown",
                    "family": classify_family(agent_name, None),
                    "state": state,
                    "busy": state in BUSY_STATES,
                    "automations": autos_by_sid.get(sid, []),
                    "updated_at": ag.get("updatedAt"),
                }
            )

    # Concurrently inspect exact model/effort for all live chats (0-token read).
    if inspect_models and cli_info.get("available"):
        targets = [r for r in rows if r["agent"].lower() in ("codex", "antigravity", "claude", "dsh", "pi")]

        def _probe(row: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
            try:
                info = switch_chat.inspect_chat(row["session_id"], config=config, cli_info=cli_info)
                return row["session_id"], info
            except Exception:
                return row["session_id"], None

        if targets:
            with ThreadPoolExecutor(max_workers=max(1, min(max_workers, len(targets)))) as pool:
                futures = [pool.submit(_probe, r) for r in targets]
                by_sid_row = {r["session_id"]: r for r in targets}
                for fut in as_completed(futures):
                    sid, info = fut.result()
                    if not info:
                        continue
                    row = by_sid_row[sid]
                    row["agent"] = info.get("agent") or row["agent"]
                    row["model"] = info.get("model")
                    row["effort"] = info.get("effort")
                    row["family"] = classify_family(row["agent"], row["model"])
                    row["model_short"] = format_model_short(row["agent"], row["model"], row["effort"])

    # Sort: GPT -> Gemini -> Claude -> DSH -> Lite -> Free -> Other; within family by bot name & title.
    family_rank = {"gpt": 0, "gemini": 1, "claude": 2, "dsh": 3, "lite": 4, "free": 5, "other": 6}
    rows.sort(
        key=lambda r: (
            family_rank.get(r["family"], 9),
            r["bot"].lower(),
            0 if r["is_analysis"] else (1 if r["is_home"] else 2),
            r["title"].lower(),
        )
    )

    counts = {
        "total_bots": len(bots),
        "total_live_chats": len(rows),
        "gpt": sum(1 for r in rows if r["family"] == "gpt"),
        "gemini": sum(1 for r in rows if r["family"] == "gemini"),
        "claude": sum(1 for r in rows if r["family"] == "claude"),
        "dsh": sum(1 for r in rows if r["family"] == "dsh"),
        "lite": sum(1 for r in rows if r["family"] == "lite"),
        "free": sum(1 for r in rows if r["family"] == "free"),
        "other": sum(1 for r in rows if r["family"] == "other"),
        "gpt_idle": sum(1 for r in rows if r["family"] == "gpt" and not r["busy"]),
        "gemini_idle": sum(1 for r in rows if r["family"] == "gemini" and not r["busy"]),
    }

    return {
        "scanned_at": utc_now_iso(),
        "cli_ready": bool(cli_info.get("available")),
        "cli_source": cli_info.get("source"),
        "counts": counts,
        "chats": rows,
    }


def batch_switch_chats(
    target_preset: str,
    *,
    session_ids: list[str] | None = None,
    from_family: str | None = None,
    skip_busy: bool = True,
    owner_approved: bool = False,
    config_path: str | Path | None = None,
) -> dict[str, Any]:
    """Batch-switch selected or family-matched chats in-place to `neon` (Gemini), `sol` (GPT), `claude` (manual only), `lite`, `free`, or `dsh`."""
    preset = target_preset.strip().lower()
    if preset in ("gemini", "neon"):
        preset = "neon"
        target_family = "gemini"
    elif preset in ("gpt", "sol"):
        preset = "sol"
        target_family = "gpt"
    elif preset == "astra":
        if not owner_approved:
            raise ValueError("批量切换到 `astra` 属于顶配升档操作，必须传 --owner-approved")
        target_family = "gpt"
    elif preset == "carbon":
        if not owner_approved:
            raise ValueError("批量切换到 `carbon` 属于顶配升档操作，必须传 --owner-approved")
        target_family = "gemini"
    elif preset == "claude":
        if not owner_approved:
            raise ValueError("切换到 `claude` 属于手动专属操作，必须传 --owner-approved")
        target_family = "claude"
    elif preset in ("lite", "free", "dsh"):
        target_family = preset
    else:
        raise ValueError(f"仅支持切换到 gemini(neon)、gpt(sol)、astra、carbon、claude、lite、free 或 dsh，收到: {target_preset}")

    config = load_config(config_path)
    resolved = switch_chat.resolve_preset(preset, config, owner_approved=owner_approved)
    cli_info = switch_chat.resolve_chat_model_cli(config)
    if not cli_info.get("available"):
        raise RuntimeError("当前无可用的 `orca chat model` CLI，无法执行原地切换")

    scan = scan_all_bot_chats(config_path, inspect_models=True)
    by_sid = {r["session_id"]: r for r in scan["chats"]}

    if session_ids:
        picked_ids = [s.strip() for s in session_ids if s and s.strip()]
    elif from_family:
        if preset == "claude":
            raise ValueError("禁止对 --from-family 全量批量自动切往 claude，请显式勾选 --sessions")
        fam = from_family.strip().lower()
        picked_ids = [r["session_id"] for r in scan["chats"] if r["family"] == fam]
    else:
        raise ValueError("必须提供 session_ids 或 from_family")

    items: list[dict[str, Any]] = []
    switched_count = 0
    skipped_count = 0
    failed_count = 0

    for sid in picked_ids:
        row = by_sid.get(sid)
        bot_name = row["bot"] if row else ""
        title = row["title"] if row else sid[:8]

        if row and skip_busy and row.get("busy"):
            skipped_count += 1
            items.append(
                {
                    "session_id": sid,
                    "bot": bot_name,
                    "title": title,
                    "status": "skipped",
                    "reason": f"聊天当前正在运行（{row.get('state')}），已跳过防打断",
                }
            )
            continue

        if (
            row
            and row.get("agent") == resolved["agent"]
            and row.get("model") == resolved["model"]
            and (not resolved.get("effort") or row.get("effort") == resolved["effort"])
        ):
            skipped_count += 1
            items.append(
                {
                    "session_id": sid,
                    "bot": bot_name,
                    "title": title,
                    "status": "skipped",
                    "reason": f"已经是目标模型 {resolved['model']}",
                }
            )
            continue

        try:
            outcome = switch_chat.switch_chat(
                sid,
                target_agent=resolved["agent"],
                target_model=resolved["model"],
                target_effort=resolved.get("effort"),
                text=MINIMAL_HANDOFF_TEXT,
                send_text_same_agent=False,
                config=config,
                config_path=config_path,
                cli_info=cli_info,
            )
            switched_count += 1
            items.append(
                {
                    "session_id": sid,
                    "bot": bot_name,
                    "title": (outcome.get("title_sync") or {}).get("title") or title,
                    "status": "switched",
                    "mode": outcome.get("mode"),
                    "from": outcome.get("from"),
                    "to": outcome.get("to"),
                }
            )
        except Exception as exc:
            failed_count += 1
            items.append(
                {
                    "session_id": sid,
                    "bot": bot_name,
                    "title": title,
                    "status": "failed",
                    "error": str(exc)[:260],
                }
            )

    return {
        "completed_at": utc_now_iso(),
        "target_preset": preset,
        "target_family": target_family,
        "target": {
            "agent": resolved["agent"],
            "model": resolved["model"],
            "effort": resolved.get("effort"),
        },
        "summary": {
            "requested": len(picked_ids),
            "switched": switched_count,
            "skipped": skipped_count,
            "failed": failed_count,
        },
        "items": items,
    }


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="Scan all Orca Bot live chats for GPT/Gemini and batch-switch.")
    parser.add_argument("--config", default=str(CONFIG_PATH))
    sub = parser.add_subparsers(dest="command", required=True)

    p_scan = sub.add_parser("scan", help="Scan all bots' live chats (0-token).")
    p_scan.add_argument("--no-inspect", action="store_true", help="Skip per-chat model inspection.")
    p_scan.add_argument("--out", default="", help="Optional path to save JSON snapshot.")

    p_sw = sub.add_parser("batch-switch", help="Batch-switch selected or family-matched chats.")
    p_sw.add_argument("--to", required=True, choices=("gemini", "neon", "gpt", "sol", "astra", "carbon", "claude", "lite", "free", "dsh"))
    p_sw.add_argument("--sessions", default="", help="Comma-separated session IDs.")
    p_sw.add_argument("--from-family", choices=("gpt", "gemini", "claude", "dsh", "lite", "free"), default="")
    p_sw.add_argument("--include-busy", action="store_true")
    p_sw.add_argument("--owner-approved", action="store_true", help="Required when switching to astra, carbon, or claude.")

    args = parser.parse_args()

    if args.command == "scan":
        result = scan_all_bot_chats(args.config, inspect_models=not args.no_inspect)
        if args.out:
            out_path = Path(args.out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    sids = [s.strip() for s in args.sessions.split(",") if s.strip()] if args.sessions else None
    result = batch_switch_chats(
        args.to,
        session_ids=sids,
        from_family=args.from_family or None,
        skip_busy=not args.include_busy,
        owner_approved=args.owner_approved,
        config_path=args.config,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
