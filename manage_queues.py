#!/usr/bin/env python3
"""Scan and clear failed/returned queued messages across all Orca Bot live chats (0-token)."""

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


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _run_json(cmd: list[str], timeout: int = 30) -> dict[str, Any]:
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"Command failed ({proc.returncode}): {detail[:240]}")
    return json.loads(proc.stdout)


def is_failed_card(card: dict[str, Any]) -> bool:
    return bool(
        card.get("state") == "returned"
        or card.get("paused") is True
        or card.get("pausedReason")
        or card.get("returnedReason")
        or card.get("returnedRejection")
    )


def summarize_card(card: dict[str, Any]) -> dict[str, Any]:
    body = card.get("body") if isinstance(card.get("body"), dict) else {}
    auto_run = body.get("automationRun") if isinstance(body.get("automationRun"), dict) else {}
    auto = auto_run.get("automation") if isinstance(auto_run.get("automation"), dict) else {}
    label = str(auto.get("name") or body.get("memorySource") or "").strip()
    if not label:
        blocks = body.get("blocks") if isinstance(body.get("blocks"), list) else []
        text = next(
            (str(b.get("text") or "").strip() for b in blocks if isinstance(b, dict) and b.get("text")),
            "",
        )
        label = text.splitlines()[0][:80] if text else "(排队消息)"
    rej = card.get("returnedRejection") if isinstance(card.get("returnedRejection"), dict) else {}
    reason = str(card.get("returnedReason") or card.get("pausedReason") or rej.get("kind") or "failed").strip()
    return {
        "message_id": str(card.get("messageId") or ""),
        "origin": str(body.get("origin") or "message"),
        "label": label,
        "reason": reason,
        "kind": str(rej.get("kind") or ""),
        "state": str(card.get("state") or ""),
    }


def resolve_queue_cli(config: dict[str, Any]) -> list[str]:
    info = switch_chat.resolve_chat_model_cli(config, probe_official=False)
    if not info.get("available"):
        raise RuntimeError("旁路 CLI (orca-pr67731.cjs) 不可用，无法读写聊天失败队列")
    return list(info["command"])


def scan_failed_queues(
    config_path: str | Path | None = None,
    *,
    max_workers: int = 6,
) -> dict[str, Any]:
    """Scan every local Orca Bot's live chats for stuck failed/returned queued cards (0-token)."""
    config = load_config(config_path)
    cli_cmd = resolve_queue_cli(config)

    bots = _run_json([resolve_orca_bin(), "bot", "list", "--json"]).get("result", {}).get("bots", [])
    agents = _run_json([resolve_orca_bin(), "agent", "list", "--json"]).get("result", {}).get("agents", [])
    live_sids = {
        str(a.get("orcaSessionId"))
        for a in agents
        if a.get("kind") == "chat" and a.get("orcaSessionId")
    }

    targets: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for bot in sorted(bots, key=lambda b: str(b.get("name") or "").lower()):
        bname = str(bot.get("name") or "")
        if not bname:
            continue
        try:
            chats = _run_json([resolve_orca_bin(), "bot", "chats", "--bot", bname, "--json"]).get("result", {}).get("chats", [])
        except Exception:
            continue
        for c in chats:
            sid = str(c.get("id") or "").strip()
            if not sid or sid not in live_sids or sid in seen:
                continue
            seen.add(sid)
            title = str(c.get("title") or "").strip() or "(无标题)"
            targets.append((bname, sid, title))

    def _probe(item: tuple[str, str, str]) -> dict[str, Any] | None:
        bname, sid, title = item
        try:
            res = _run_json([*cli_cmd, "chat", "queue", "--session", sid, "--json"]).get("result", {})
        except Exception:
            return None
        queued = res.get("queuedMessages") if isinstance(res.get("queuedMessages"), list) else []
        failed_cards = [summarize_card(c) for c in queued if isinstance(c, dict) and is_failed_card(c)]
        if not failed_cards:
            return None
        return {
            "bot": bname,
            "session_id": sid,
            "title": title,
            "total_queued": len(queued),
            "failed_count": len(failed_cards),
            "cards": failed_cards,
        }

    chats_with_failed: list[dict[str, Any]] = []
    if targets:
        with ThreadPoolExecutor(max_workers=max(1, min(max_workers, len(targets)))) as pool:
            futs = [pool.submit(_probe, t) for t in targets]
            for fut in as_completed(futs):
                row = fut.result()
                if row:
                    chats_with_failed.append(row)

    chats_with_failed.sort(key=lambda r: (r["bot"].lower(), r["title"].lower()))
    total_failed_cards = sum(r["failed_count"] for r in chats_with_failed)
    return {
        "scanned_at": utc_now_iso(),
        "scanned_chats": len(targets),
        "summary": {
            "chats_with_failed": len(chats_with_failed),
            "failed_cards": total_failed_cards,
        },
        "chats": chats_with_failed,
    }


def clear_failed_queues(
    *,
    session_ids: list[str] | None = None,
    all_failed: bool = False,
    config_path: str | Path | None = None,
) -> dict[str, Any]:
    """Delete ONLY failed/returned queued cards from selected chats or all scanned chats (0-token)."""
    config = load_config(config_path)
    cli_cmd = resolve_queue_cli(config)

    if session_ids:
        target_sids = [s.strip() for s in session_ids if s and s.strip()]
    elif all_failed:
        scanned = scan_failed_queues(config_path)
        target_sids = [c["session_id"] for c in scanned["chats"]]
    else:
        raise ValueError("必须提供 session_ids 或 all_failed=True")

    results: list[dict[str, Any]] = []
    total_deleted = 0
    failed_ops = 0

    for sid in target_sids:
        try:
            raw = _run_json([*cli_cmd, "chat", "queue", "--session", sid, "--clear-failed", "--json"])
            res = raw.get("result", {})
            deleted_n = int(res.get("deletedCount", 0))
            requested_n = int(res.get("requested", 0))
            total_deleted += deleted_n
            if deleted_n < requested_n:
                failed_ops += requested_n - deleted_n
            results.append(
                {
                    "session_id": sid,
                    "ok": deleted_n == requested_n,
                    "requested": requested_n,
                    "deleted": deleted_n,
                    "details": res.get("deleted", []),
                }
            )
        except Exception as exc:
            failed_ops += 1
            results.append({"session_id": sid, "ok": False, "requested": 0, "deleted": 0, "error": str(exc)[:240]})

    return {
        "completed_at": utc_now_iso(),
        "summary": {
            "chats_processed": len(target_sids),
            "messages_deleted": total_deleted,
            "failed": failed_ops,
        },
        "results": results,
    }


def first_failed_card_text(session_id: str, config_path: str | Path | None = None) -> str:
    """Return the full text of the first failed/returned queued card of one chat (for resend)."""
    config = load_config(config_path)
    cli_cmd = resolve_queue_cli(config)
    res = _run_json([*cli_cmd, "chat", "queue", "--session", session_id, "--json"]).get("result", {})
    queued = res.get("queuedMessages") if isinstance(res.get("queuedMessages"), list) else []
    for card in queued:
        if not (isinstance(card, dict) and is_failed_card(card)):
            continue
        body = card.get("body") if isinstance(card.get("body"), dict) else {}
        blocks = body.get("blocks") if isinstance(body.get("blocks"), list) else []
        text = next(
            (str(b.get("text") or "") for b in blocks if isinstance(b, dict) and b.get("text")),
            "",
        )
        if text.strip():
            return text
    return ""


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="Scan and clear failed queued messages across Orca Bots (0-token).")
    parser.add_argument("--config", default=str(CONFIG_PATH))
    sub = parser.add_subparsers(dest="command", required=True)

    p_scan = sub.add_parser("scan", help="Scan all bots' live chats for failed/returned queued cards.")
    p_scan.add_argument("--out", default="", help="Optional path to save JSON snapshot.")

    p_clear = sub.add_parser("clear", help="Clear failed/returned queued cards (leaves healthy waiting cards alone).")
    p_clear.add_argument("--sessions", default="", help="Comma-separated session IDs.")
    p_clear.add_argument("--all-failed", action="store_true", help="Clear all failed cards found across all bots.")

    args = parser.parse_args()

    if args.command == "scan":
        result = scan_failed_queues(args.config)
        if args.out:
            out_path = Path(args.out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    sids = [s.strip() for s in args.sessions.split(",") if s.strip()] if args.sessions else None
    result = clear_failed_queues(session_ids=sids, all_failed=args.all_failed, config_path=args.config)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
