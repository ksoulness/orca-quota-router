#!/usr/bin/env python3
"""v3 Context Watermark & Rollover Engine (Layer 1 Home + Layer 2 Fixed Analysis + all extra chats).

Deterministic execution layer (0 tokens):
- `check`: check one Bot's fixed Layer 2 chat watermark.
- `levels`: scan all (or one) Bots' Layer 1 Home Chat + Layer 2 Analysis Chat + every extra chat
  (`automation_bound` / `branch`) watermarks (`ok`/`warn`/`rollover`). Bots are discovered
  dynamically via `orca bot list --json` (union with config) and measured in parallel.
- `rollover-branch`: summarize a long branch chat into `memory/branch-handover-<slug>-YYYY-MM-DD.md`,
  rename the old chat to `归档·<原标题>（MM-DD）`, auto-close the old chat tab (`orca chat close`, history kept;
  `--keep-old-open` skips), and open a same-name new chat via `continue_branch.py`.
- `rebuild`: rebuild a Bot's fixed Layer 2 chat with Layer 1's distilled summary, archive-rename the old Layer 2
  chat to `归档·分析与规划（MM-DD）`, auto-close the old chat tab (`orca chat close`, history kept;
  `--keep-old-open` skips), persist the summary into the Bot's `memory/` folder, and atomically update
  `config.json -> analysis_chats[bot]`.
- `nudge`: send an Orca handoff waking a Bot's Layer 1 Home Chat to summarize memory & execute rollover
  (`--layer home|analysis|branch`, `--session` for branch).
- `auto`: 0-token scan; nudges idle over-limit chats, never auto-creates chats for automation-bound
  sub-chats (emits `warn_automation_migrate` instead).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any

from dispatch_branch import (
    VENDOR_BASE_TITLES,
    VENDOR_CHOICES,
    branch_spec,
    branch_spec_detail,
    resolve_budget_tier,
    run_collector,
    update_analysis_chat_record,
    update_vendor_analysis_chat_record,
)
from quota_router import CONFIG_PATH, load_config, utc_now_iso, resolve_orca_bin
from switch_chat import (
    DEFAULT_ANALYSIS_BASE_TITLE,
    format_analysis_title,
    resolve_chat_model_cli,
    resolve_preset,
)


BOT_ROOT = Path(os.environ.get("ORCA_BOTS_ROOT", str(Path.home() / ".orca" / "bots")))
DSH_SESSIONS_ROOT = Path(os.environ.get("DSH_SESSIONS_ROOT", str(Path.home() / ".dsh" / "sessions")))
HERE = Path(__file__).resolve().parent
AUTO_STATE_PATH = HERE / "out" / "auto-rollover-state.json"


def load_summary(summary_file: str | None, inline: str) -> str:
    if summary_file:
        return Path(summary_file).read_text(encoding="utf-8").strip()
    return inline.strip()


def classify_level(
    messages: int,
    chars: int,
    *,
    warn_messages: int,
    warn_chars: int,
    max_messages: int,
    max_chars: int,
) -> str:
    if messages >= max_messages or chars >= max_chars:
        return "rollover"
    if messages >= warn_messages or chars >= warn_chars:
        return "warn"
    return "ok"


def measure_session_context(
    session_id: str,
    *,
    warn_messages: int,
    warn_chars: int,
    max_messages: int,
    max_chars: int,
) -> dict[str, Any]:
    """Read messages via `orca agent read` and classify context watermark."""
    read_limit = min(max(max_messages, 60), 100)
    try:
        proc = subprocess.run(
            [resolve_orca_bin(), "agent", "read", session_id, "--limit", str(read_limit), "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        if proc.returncode != 0:
            return {
                "checked": False,
                "level": "unknown",
                "rollover_recommended": False,
                "error": (proc.stderr or proc.stdout).strip()[:160],
            }
        data = json.loads(proc.stdout)
        entries = data.get("result", {}).get("entries", [])
        messages_only = [e for e in entries if e.get("kind") == "message" or e.get("role") in {"user", "assistant"}]
        msg_count = len(messages_only)
        total_chars = sum(len(str(e.get("text") or "")) for e in entries)
        level = classify_level(
            msg_count,
            total_chars,
            warn_messages=warn_messages,
            warn_chars=warn_chars,
            max_messages=max_messages,
            max_chars=max_chars,
        )
        return {
            "checked": True,
            "messages": msg_count,
            "chars": total_chars,
            "warn_messages": warn_messages,
            "warn_chars": warn_chars,
            "max_messages": max_messages,
            "max_chars": max_chars,
            "level": level,
            "rollover_recommended": level == "rollover",
        }
    except Exception as exc:
        return {
            "checked": False,
            "level": "unknown",
            "rollover_recommended": False,
            "error": str(exc)[:160],
        }


_WORKER_JSONL_MARKERS = (
    "You are working inside Orca,",  # dispatched worker preamble (English)
    "你是第三层执行",  # dispatch_execution.build_worker_spec 的角色首句
    "完成后自动回报并关闭归档",
)


def looks_like_worker_session(path: Path) -> bool:
    """Best-effort: is this DSH ``session.v4.jsonl`` a dispatched worker session rather than a Bot chat?

    Workers run inside the Bot's own worktree, so their DSH session files land in the SAME project
    slug folder as the Bot's chats. They must never be counted as the Home Chat's own DSH size.
    """
    try:
        with path.open("rb") as fh:
            head = fh.read(256 * 1024)
    except OSError:
        return False
    text = head.decode("utf-8", errors="ignore")
    return any(marker in text for marker in _WORKER_JSONL_MARKERS)


def measure_recent_dsh_mb(
    bot_name: str,
    *,
    max_age_hours: float = 6.0,
    bot_root: Path = BOT_ROOT,
    dsh_sessions_root: Path = DSH_SESSIONS_ROOT,
    exclude_worker_sessions: bool = True,
) -> float | None:
    """Return size (MB) of the most-recently-updated non-worker DSH session.v4.jsonl for this bot."""
    bot_dir = find_bot_dir(bot_name, bot_root=bot_root)
    if bot_dir is None or not dsh_sessions_root.is_dir():
        return None
    slug = "--" + str(bot_dir).replace(":", "").replace("\\", "-") + "--"
    dsh_dir = dsh_sessions_root / slug
    if not dsh_dir.is_dir():
        return None
    cutoff = datetime.now().timestamp() - max_age_hours * 3600.0
    newest_mtime = 0.0
    newest_bytes = 0
    for f in dsh_dir.glob("*/session.v4.jsonl"):
        try:
            st = f.stat()
        except OSError:
            continue
        if st.st_mtime < cutoff or st.st_mtime <= newest_mtime:
            continue
        if exclude_worker_sessions and looks_like_worker_session(f):
            continue
        newest_mtime = st.st_mtime
        newest_bytes = st.st_size
    return round(newest_bytes / (1024 * 1024), 2) if newest_bytes > 0 else 0.0


def list_chat_agents() -> dict[str, str]:
    """``orcaSessionId -> agent`` from ``orca agent list --json`` ({} on failure)."""
    data = _orca_json(["agent", "list"])
    agents = ((data or {}).get("result") or {}).get("agents") if isinstance(data, dict) else None
    out: dict[str, str] = {}
    for agent in agents if isinstance(agents, list) else []:
        if not isinstance(agent, dict):
            continue
        sid = str(agent.get("orcaSessionId") or "").strip()
        kind = str(agent.get("agent") or "").strip().lower()
        if sid and kind:
            out[sid] = kind
    return out


def chat_agent_for(
    chats: list[dict[str, Any]],
    home_sid: str | None,
    agents_map: dict[str, str] | None = None,
) -> str:
    """Home Chat's own agent: ``chat.agent`` / ``chat.agentId`` first, then the agent-list map."""
    if not home_sid:
        return ""
    for chat in chats or []:
        if isinstance(chat, dict) and str(chat.get("id") or "") == home_sid:
            val = str(chat.get("agent") or chat.get("agentId") or "").strip().lower()
            if val:
                return val
            break
    return str((agents_map or {}).get(home_sid) or "").strip().lower()


def dsh_mb_trigger_allowed(agent: str | None) -> bool:
    """Only a Home Chat whose own agent is dsh may trigger ``dsh_mb_trigger``.

    antigravity / codex chats never write a DSH ``session.v4.jsonl`` of their own, so a huge jsonl
    in their folder belongs to a worker and must not be counted (false-positive guard).
    Unknown agent (CLI unavailable) stays conservative: allowed, with worker jsonl still excluded.
    """
    value = str(agent or "").strip().lower()
    if not value:
        return True
    if value in ("antigravity", "codex"):
        return False
    return value == "dsh"


def find_bot_dir(bot_name: str, bot_root: Path = BOT_ROOT) -> Path | None:
    if not bot_root.is_dir():
        return None
    target = bot_name.strip().lower()
    for child in sorted(bot_root.iterdir()):
        bot_json = child / "bot.json"
        if not bot_json.is_file():
            continue
        try:
            meta = json.loads(bot_json.read_text(encoding="utf-8"))
        except Exception:
            continue
        name = str(meta.get("name") or child.name).strip().lower()
        if name == target or child.name.lower() == target:
            return child
    return None


def archive_summary_to_bot_memory(
    bot_name: str,
    summary: str,
    *,
    old_session: str | None,
    new_session: str | None,
    bot_root: Path = BOT_ROOT,
) -> str | None:
    """Persist distilled Layer 2 handover summary into `<bot_home>/memory/analysis-handover-YYYY-MM-DD.md`."""
    bot_dir = find_bot_dir(bot_name, bot_root=bot_root)
    if bot_dir is None:
        return None
    mem_dir = bot_dir / "memory"
    mem_dir.mkdir(parents=True, exist_ok=True)
    today = datetime.now().strftime("%Y-%m-%d")
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    handover_path = mem_dir / f"analysis-handover-{today}.md"
    block = (
        f"\n## {now_str} · 第二层分析聊换卷交接\n\n"
        f"- 旧会话（已归档）：`{old_session or '无'}`\n"
        f"- 新会话：`{new_session or '待定'}`\n\n"
        f"{summary.strip()}\n"
    )
    if handover_path.exists():
        existing = handover_path.read_text(encoding="utf-8").rstrip()
        handover_path.write_text(existing + "\n" + block, encoding="utf-8")
    else:
        header = f"# {bot_name} · 第二层分析聊换卷交接（{today}）\n"
        handover_path.write_text(header + block, encoding="utf-8")
    return str(handover_path)


def rename_old_analysis_chat(old_session: str | None) -> dict[str, Any] | None:
    """Rename replaced Layer 2 chat to `归档·分析与规划（MM-DD）` so sidebar never shows duplicate `0.🧭主控`."""
    if not old_session:
        return None
    archive_title = f"归档·分析与规划（{datetime.now().strftime('%m-%d')}）"
    try:
        proc = subprocess.run(
            [resolve_orca_bin(), "chat", "rename", "--session", old_session, "--name", archive_title, "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        if proc.returncode != 0:
            return {"ok": False, "title": archive_title, "error": (proc.stderr or proc.stdout).strip()[:160]}
        data = json.loads(proc.stdout)
        return {"ok": True, "title": archive_title, "result": data.get("result", data)}
    except Exception as exc:
        return {"ok": False, "title": archive_title, "error": str(exc)[:160]}


def _official_chat_close_supported() -> bool:
    """Probe whether the official `orca` CLI already ships `chat close` (future upstream merge)."""
    binary = resolve_orca_bin()
    if not binary:
        return False
    try:
        probe = subprocess.run(
            [binary, "chat", "close", "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
    except Exception:
        return False
    return probe.returncode == 0 and "--session" in ((probe.stdout or "") + (probe.stderr or ""))


def close_archived_chat(session_id: str, config: dict[str, Any] | None = None) -> dict[str, Any]:
    """Close the archived old chat tab from the sidebar via `orca chat close` (history is preserved).

    Prefers official `orca chat close` (once upstream ships it); otherwise reuses the PR #67731 sidecar
    CLI resolved by `switch_chat.resolve_chat_model_cli`. Never raises and never blocks a rollover:
    any failure returns ``{"ok": False, "skipped": ..., "error": ...}``.
    """
    sid = str(session_id or "").strip()
    if not sid:
        return {"ok": False, "skipped": "no_session", "error": "missing session_id"}
    if _official_chat_close_supported():
        command = [resolve_orca_bin()]
        source = "official"
    else:
        try:
            info = resolve_chat_model_cli(config)
        except Exception as exc:
            return {"ok": False, "skipped": "cli_unavailable", "error": str(exc)[:160]}
        if not info.get("available"):
            return {
                "ok": False,
                "skipped": "cli_unavailable",
                "error": str(info.get("reason") or "chat close CLI unavailable")[:160],
            }
        command = list(info.get("command") or [])
        source = str(info.get("source") or "unknown")
    try:
        proc = subprocess.run(
            [*command, "chat", "close", "--session", sid, "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        if proc.returncode != 0:
            return {
                "ok": False,
                "skipped": None,
                "source": source,
                "error": (proc.stderr or proc.stdout or "").strip()[:160],
            }
        data = json.loads(proc.stdout)
    except Exception as exc:
        return {"ok": False, "skipped": None, "source": source, "error": str(exc)[:160]}
    if isinstance(data, dict) and data.get("ok") is False:
        return {
            "ok": False,
            "skipped": None,
            "source": source,
            "error": str(data.get("error") or "chat close failed")[:160],
        }
    result = data.get("result", data) if isinstance(data, dict) else data
    return {"ok": True, "source": source, "result": result}


_ANALYSIS_TITLE_PREFIX = "0.🧭主控"
_ANALYSIS_TITLE_PREFIXES = (
    "0.🧭主控",
    "💎agy主控",
    "🧭gpt主控",
)
_ARCHIVE_TITLE_PREFIX = "归档·"
_WORKER_CHAT_MARKER = "[工作者]"


def _is_analysis_title(title: str) -> bool:
    t = str(title or "").strip()
    return any(t.startswith(prefix) for prefix in _ANALYSIS_TITLE_PREFIXES)


def _bot_vendor_analysis_records(config: dict[str, Any], bot_name: str) -> dict[str, dict[str, Any]]:
    """Return {vendor: record_dict} from config.json -> analysis_chats_by_vendor[bot]."""
    by_vendor = config.get("analysis_chats_by_vendor")
    if not isinstance(by_vendor, dict):
        return {}
    bot_map = by_vendor.get(bot_name)
    if not isinstance(bot_map, dict):
        for k, v in by_vendor.items():
            if str(k).strip().lower() == bot_name.strip().lower() and isinstance(v, dict):
                bot_map = v
                break
    if not isinstance(bot_map, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for vendor, rec in bot_map.items():
        if isinstance(rec, dict) and str(rec.get("session_id") or "").strip():
            out[str(vendor).strip().lower()] = rec
    return out


def _bot_all_analysis_sids(config: dict[str, Any], bot_name: str) -> set[str]:
    """Return all registered Layer 2 session IDs (legacy + dual-base vendor chats) for a Bot."""
    sids: set[str] = set()
    analysis_chats = config.get("analysis_chats") if isinstance(config.get("analysis_chats"), dict) else {}
    rec = analysis_chats.get(bot_name)
    if isinstance(rec, dict) and str(rec.get("session_id") or "").strip():
        sids.add(str(rec["session_id"]).strip())
    for vrec in _bot_vendor_analysis_records(config, bot_name).values():
        sids.add(str(vrec["session_id"]).strip())
    return sids


def _orca_json(args: list[str], timeout: float = 30.0) -> Any:
    """Run one read-only orca CLI command and parse JSON (None on any failure)."""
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


def list_bot_chats(bot_name: str) -> list[dict[str, Any]]:
    """All chats of one Bot via `orca bot chats --bot <name> --json` ([] on failure)."""
    data = _orca_json(["bot", "chats", "--bot", bot_name])
    chats = ((data or {}).get("result") or {}).get("chats") if isinstance(data, dict) else None
    return [c for c in chats if isinstance(c, dict)] if isinstance(chats, list) else []


def get_bot_home_chat_id(bot_name: str, chats: list[dict[str, Any]] | None = None) -> str | None:
    rows = chats if chats is not None else list_bot_chats(bot_name)
    home = next(
        (c for c in rows if c.get("home") or str(c.get("title") or "").strip().lower() == "home"),
        None,
    )
    return str(home.get("id")) if home and home.get("id") else None


def list_bot_names(config: dict[str, Any]) -> list[str]:
    """动态枚举全服所有 Bot（`orca bot list --json`），失败时平滑回退到 config 列表。"""
    discovered: list[str] = []
    data = _orca_json(["bot", "list"])
    bots = ((data or {}).get("result") or {}).get("bots") if isinstance(data, dict) else None
    if isinstance(bots, list):
        for bot in bots:
            if isinstance(bot, dict):
                name = str(bot.get("name") or "").strip()
                if name:
                    discovered.append(name)
    configured = {str(k).strip() for k in (config.get("analysis_chats") or {}) if str(k).strip()}
    configured |= {
        str(k).strip() for k in (config.get("analysis_chats_by_vendor") or {}) if str(k).strip()
    }
    configured |= {
        str(x).strip() for x in (config.get("three_layer_exempt_bots") or []) if str(x).strip()
    }
    return sorted(set(discovered) | configured)


def automation_bound_session_ids() -> set[str]:
    """绑定了固定 chat/session 的自动化专用子聊天 id 集合（读 `orca automations list --json`，失败降级空集）。"""
    data = _orca_json(["automations", "list"])
    autos: Any = None
    if isinstance(data, dict):
        res = data.get("result")
        if isinstance(res, dict):
            autos = res.get("automations")
        elif isinstance(res, list):
            autos = res
        if autos is None:
            autos = data.get("automations")
    if isinstance(autos, dict):
        autos = autos.get("automations")
    out: set[str] = set()
    for auto in autos if isinstance(autos, list) else []:
        if not isinstance(auto, dict):
            continue
        bot = auto.get("bot") if isinstance(auto.get("bot"), dict) else {}
        chat = bot.get("chat") if isinstance(bot.get("chat"), dict) else {}
        sid = str(chat.get("sessionId") or "").strip()
        if sid:
            out.add(sid)
    return out


def _role_action(role: str, level: str) -> str:
    if role == "automation_bound":
        return "warn_automation_migrate" if level == "rollover" else ("warn" if level == "warn" else "none")
    return "branch_rollover" if level == "rollover" else ("warn" if level == "warn" else "none")


def select_extra_chats(
    chats: list[dict[str, Any]],
    *,
    analysis_sid: str | None = None,
    analysis_sids: set[str] | None = None,
    bound_sessions: set[str] | None = None,
    exempt_sessions: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Metadata-only selection of monitored extra chats (no measurement).

    Excludes Home, fixed ``0.🧭主控`` / ``💎agy主控`` / ``🧭gpt主控`` analysis chats,
    ``归档·`` archived chats, ``[工作者]`` temp worker chats, closed chats, and
    ``config.json -> rollover_exempt_sessions``.
    """
    bound = set(bound_sessions or set())
    exempt = set(exempt_sessions or set())
    protected_analysis = set(analysis_sids or set())
    if analysis_sid:
        protected_analysis.add(str(analysis_sid).strip())
    rows: list[dict[str, Any]] = []
    for chat in chats or []:
        if not isinstance(chat, dict):
            continue
        sid = str(chat.get("id") or chat.get("session_id") or "").strip()
        title = str(chat.get("title") or "").strip()
        if not sid or chat.get("closed"):
            continue
        if chat.get("home") or title.lower() == "home":
            continue
        if sid in protected_analysis:
            continue
        if _is_analysis_title(title):
            continue
        if title.startswith(_ARCHIVE_TITLE_PREFIX) or _WORKER_CHAT_MARKER in title:
            continue
        if sid in exempt:
            continue
        rows.append(
            {
                "session_id": sid,
                "title": title[:120],
                "role": "automation_bound" if sid in bound else "branch",
            }
        )
    return rows


def build_branch_row(meta: dict[str, Any], health: dict[str, Any]) -> dict[str, Any]:
    """Combine one extra-chat metadata record with its measured watermark."""
    level = str((health or {}).get("level") or "unknown")
    role = str(meta.get("role") or "branch")
    return {
        "session_id": meta.get("session_id"),
        "title": meta.get("title") or "",
        "role": role,
        "level": level,
        "messages": (health or {}).get("messages"),
        "chars": (health or {}).get("chars"),
        "checked": bool((health or {}).get("checked")),
        "rollover_recommended": level == "rollover",
        "action": _role_action(role, level),
    }


def classify_extra_chats(
    chats: list[dict[str, Any]],
    *,
    analysis_sid: str | None = None,
    bound_sessions: set[str] | None = None,
    exempt_sessions: set[str] | None = None,
    branch_thresholds: tuple[int, int, int, int] = (60, 80000, 100, 140000),
    automation_thresholds: tuple[int, int, int, int] = (80, 120000, 120, 180000),
    measure: Any = None,
) -> list[dict[str, Any]]:
    """Serial helper: select + measure one Bot's extra chats (single-bot scans / tests)."""
    runner = measure or measure_session_context
    rows: list[dict[str, Any]] = []
    for meta in select_extra_chats(
        chats,
        analysis_sid=analysis_sid,
        bound_sessions=bound_sessions,
        exempt_sessions=exempt_sessions,
    ):
        w_m, w_c, m_m, m_c = (
            automation_thresholds if meta["role"] == "automation_bound" else branch_thresholds
        )
        health = runner(
            meta["session_id"],
            warn_messages=w_m,
            warn_chars=w_c,
            max_messages=m_m,
            max_chars=m_c,
        )
        rows.append(build_branch_row(meta, health or {}))
    return rows


LEVELS_CACHE_PATH = HERE / "out" / "rollover-levels-cache.json"


def _load_levels_cache(path: Path | None) -> dict[str, dict[str, Any]]:
    if path is None or not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    entries = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(entries, dict):
        return {}
    return {str(k): v for k, v in entries.items() if isinstance(v, dict)}


def _save_levels_cache(path: Path | None, entries: dict[str, dict[str, Any]]) -> None:
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"updated_at": utc_now_iso(), "entries": entries}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    except OSError:
        pass


def _health_from_counts(
    messages: int,
    chars: int,
    *,
    warn_messages: int,
    warn_chars: int,
    max_messages: int,
    max_chars: int,
) -> dict[str, Any]:
    level = classify_level(
        int(messages),
        int(chars),
        warn_messages=warn_messages,
        warn_chars=warn_chars,
        max_messages=max_messages,
        max_chars=max_chars,
    )
    return {
        "checked": True,
        "messages": int(messages),
        "chars": int(chars),
        "warn_messages": warn_messages,
        "warn_chars": warn_chars,
        "max_messages": max_messages,
        "max_chars": max_chars,
        "level": level,
        "rollover_recommended": level == "rollover",
        "cached": True,
    }


def collect_context_levels(
    config: dict[str, Any],
    *,
    bot_filter: str | None = None,
    bot_names: list[str] | None = None,
    bound_sessions: set[str] | None = None,
    max_workers: int = 6,
    chat_workers: int = 16,
    cache_path: Path | str | None = None,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Measure L1 Home Chat + L2 Fixed Analysis Chat + all extra branch/automation chats.

    Bots are discovered dynamically via ``orca bot list --json`` (union with config lists,
    falling back to config lists when the CLI is unavailable). Bot metadata is collected in
    parallel (``max_workers``), then every session watermark is measured on one flat
    ``ThreadPoolExecutor`` (``chat_workers``). Unchanged chats (same ``lastActivityAt``) reuse
    the cached message/char counts from ``out/rollover-levels-cache.json`` so a fleet-wide scan
    of hundreds of chats stays under 30 seconds.
    """
    home_cfg = config.get("home_rollover", {})
    l2_cfg = config.get("analysis_rollover", {})
    analysis_chats = config.get("analysis_chats", {})

    h_wm = int(home_cfg.get("warn_messages", 60))
    h_wc = int(home_cfg.get("warn_chars", 80000))
    h_mm = int(home_cfg.get("max_messages", 100))
    h_mc = int(home_cfg.get("max_chars", 140000))
    h_wmb = float(home_cfg.get("warn_dsh_mb", 3.0))
    h_mmb = float(home_cfg.get("max_dsh_mb", 5.0))

    l2_wm = int(l2_cfg.get("warn_messages", 30))
    l2_wc = int(l2_cfg.get("warn_chars", 45000))
    l2_mm = int(l2_cfg.get("max_messages", 40))
    l2_mc = int(l2_cfg.get("max_chars", 60000))

    branch_cfg = config.get("branch_rollover", {})
    branch_thresholds = (
        int(branch_cfg.get("warn_messages", 60)),
        int(branch_cfg.get("warn_chars", 80000)),
        int(branch_cfg.get("max_messages", 100)),
        int(branch_cfg.get("max_chars", 140000)),
    )
    automation_cfg = config.get("automation_rollover", {})
    automation_thresholds = (
        int(automation_cfg.get("warn_messages", 80)),
        int(automation_cfg.get("warn_chars", 120000)),
        int(automation_cfg.get("max_messages", 120)),
        int(automation_cfg.get("max_chars", 180000)),
    )

    exempt_set = {
        str(x).strip().lower()
        for x in (config.get("three_layer_exempt_bots") or [])
        if str(x).strip()
    }
    exempt_sessions = {
        str(x).strip() for x in (config.get("rollover_exempt_sessions") or []) if str(x).strip()
    }
    if bot_filter:
        names = [bot_filter]
    elif bot_names is not None:
        names = list(bot_names)
    else:
        names = list_bot_names(config)
    bound = automation_bound_session_ids() if bound_sessions is None else set(bound_sessions)
    agents_map = list_chat_agents()

    def _meta(name: str) -> dict[str, Any]:
        rec = analysis_chats.get(name) if isinstance(analysis_chats.get(name), dict) else {}
        l2_sid = str(rec.get("session_id") or "").strip() or None
        vendor_recs = _bot_vendor_analysis_records(config, name)
        all_l2_sids = _bot_all_analysis_sids(config, name)
        chats = list_bot_chats(name)
        home_sid = get_bot_home_chat_id(name, chats)
        home_agent = chat_agent_for(chats, home_sid, agents_map)
        extras = select_extra_chats(
            chats,
            analysis_sid=l2_sid,
            analysis_sids=all_l2_sids,
            bound_sessions=bound,
            exempt_sessions=exempt_sessions,
        )
        activity: dict[str, Any] = {}
        for chat in chats:
            cid = str(chat.get("id") or "").strip()
            if cid:
                activity[cid] = chat.get("lastActivityAt")
        return {
            "bot": name,
            "rec": rec,
            "l2_sid": l2_sid,
            "vendor_recs": vendor_recs,
            "is_exempt": name.lower() in exempt_set and not all_l2_sids,
            "home_sid": home_sid,
            "home_agent": home_agent,
            "extras": extras,
            "activity": activity,
            # 只有 Home Chat 自身 agent 是 dsh（或拿不到 agent 时保守放行）才会种 dsh_mb 触发
            "dsh_mb": measure_recent_dsh_mb(name) if dsh_mb_trigger_allowed(home_agent) else None,
        }

    if len(names) > 1 and max_workers > 1:
        with ThreadPoolExecutor(max_workers=min(max_workers, len(names))) as pool:
            metas = list(pool.map(_meta, names))
    else:
        metas = [_meta(name) for name in names]

    cache_file: Path | None = None
    if use_cache:
        cache_file = Path(cache_path) if cache_path is not None else LEVELS_CACHE_PATH
    cache = _load_levels_cache(cache_file)

    tasks: list[tuple[Any, tuple[str, int, int, int, int, Any]]] = []
    for meta in metas:
        activity = meta["activity"]
        if meta["home_sid"]:
            tasks.append(
                (("home", meta["bot"]), (meta["home_sid"], h_wm, h_wc, h_mm, h_mc, activity.get(meta["home_sid"])))
            )
        if meta["l2_sid"] and not meta["is_exempt"]:
            tasks.append(
                (("analysis", meta["bot"]), (meta["l2_sid"], l2_wm, l2_wc, l2_mm, l2_mc, activity.get(meta["l2_sid"])))
            )
        if not meta["is_exempt"]:
            for v_name, v_rec in (meta.get("vendor_recs") or {}).items():
                v_sid = str(v_rec.get("session_id") or "").strip()
                if v_sid and v_sid != meta["l2_sid"]:
                    tasks.append(
                        (("analysis_vendor", meta["bot"], v_name), (v_sid, l2_wm, l2_wc, l2_mm, l2_mc, activity.get(v_sid)))
                    )
        for idx, extra in enumerate(meta["extras"]):
            w_m, w_c, m_m, m_c = (
                automation_thresholds if extra["role"] == "automation_bound" else branch_thresholds
            )
            sid = extra["session_id"]
            tasks.append(
                (("branch", meta["bot"], idx), (sid, w_m, w_c, m_m, m_c, activity.get(sid)))
            )

    measured: dict[Any, dict[str, Any]] = {}
    pending: list[tuple[Any, tuple[str, int, int, int, int, Any]]] = []
    for key, task in tasks:
        sid, w_m, w_c, m_m, m_c, act = task
        cached = cache.get(sid)
        if (
            isinstance(cached, dict)
            and act is not None
            and cached.get("last_activity_at") == act
            and isinstance(cached.get("messages"), int)
            and isinstance(cached.get("chars"), int)
        ):
            measured[key] = _health_from_counts(
                cached["messages"],
                cached["chars"],
                warn_messages=w_m,
                warn_chars=w_c,
                max_messages=m_m,
                max_chars=m_c,
            )
            measured[key]["cached"] = True
        else:
            pending.append((key, task))

    def _measure(task: tuple[str, int, int, int, int, Any]) -> dict[str, Any]:
        sid, w_m, w_c, m_m, m_c, _act = task
        return (
            measure_session_context(
                sid,
                warn_messages=w_m,
                warn_chars=w_c,
                max_messages=m_m,
                max_chars=m_c,
            )
            or {}
        )

    if pending:
        workers = max(1, min(chat_workers, len(pending)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for (key, _task), health in zip(pending, pool.map(_measure, [t[1] for t in pending])):
                measured[key] = health

    new_cache: dict[str, dict[str, Any]] = {}
    for key, task in tasks:
        sid, _w_m, _w_c, _m_m, _m_c, act = task
        health = measured.get(key) or {}
        if health.get("checked") and isinstance(health.get("messages"), int) and isinstance(health.get("chars"), int):
            new_cache[sid] = {
                "last_activity_at": act,
                "messages": int(health["messages"]),
                "chars": int(health["chars"]),
            }
    _save_levels_cache(cache_file, new_cache)

    missing_health = {"checked": False, "level": "missing", "rollover_recommended": False}
    rows: list[dict[str, Any]] = []
    for meta in metas:
        name = meta["bot"]
        home_health = dict(measured.get(("home", name)) or missing_health)
        dsh_mb = meta["dsh_mb"]
        if dsh_mb is not None and home_health.get("checked"):
            home_health["dsh_recent_max_mb"] = dsh_mb
            if int(home_health.get("messages") or 0) >= 8:
                if h_mmb > 0 and dsh_mb >= h_mmb:
                    home_health["level"] = "rollover"
                    home_health["rollover_recommended"] = True
                    home_health["dsh_mb_trigger"] = True
                elif h_wmb > 0 and dsh_mb >= h_wmb and home_health.get("level") == "ok":
                    home_health["level"] = "warn"
                    home_health["dsh_mb_trigger"] = True
        if meta["is_exempt"]:
            l2_health = {"checked": True, "level": "exempt", "rollover_recommended": False}
        elif meta["l2_sid"]:
            l2_health = dict(measured.get(("analysis", name)) or missing_health)
        else:
            l2_health = dict(missing_health)
        analysis_by_vendor_row: dict[str, dict[str, Any]] = {}
        for v_name, v_rec in (meta.get("vendor_recs") or {}).items():
            v_sid = str(v_rec.get("session_id") or "").strip()
            if meta["is_exempt"]:
                v_health = {"checked": True, "level": "exempt", "rollover_recommended": False}
            elif v_sid == meta["l2_sid"]:
                v_health = dict(l2_health)
            else:
                v_health = dict(measured.get(("analysis_vendor", name, v_name)) or missing_health)
            analysis_by_vendor_row[v_name] = {
                "session_id": v_sid,
                "title": v_rec.get("title"),
                "vendor": v_name,
                **v_health,
            }
        branches = [
            build_branch_row(extra, measured.get(("branch", name, idx)) or {})
            for idx, extra in enumerate(meta["extras"])
        ]
        row_out: dict[str, Any] = {
            "bot": name,
            "home": {"session_id": meta["home_sid"], "agent": meta["home_agent"], **home_health},
            "analysis": {"session_id": meta["l2_sid"], "title": meta["rec"].get("title"), **l2_health},
            "branches": branches,
        }
        if analysis_by_vendor_row:
            row_out["analysis_by_vendor"] = analysis_by_vendor_row
        rows.append(row_out)

    all_branches = [b for r in rows for b in r.get("branches", [])]
    seen_warn_sids: set[str] = set()
    seen_roll_sids: set[str] = set()
    for r in rows:
        a = r.get("analysis") or {}
        if a.get("session_id") and a.get("level") == "warn":
            seen_warn_sids.add(str(a["session_id"]))
        elif a.get("session_id") and a.get("level") == "rollover":
            seen_roll_sids.add(str(a["session_id"]))
        for v in (r.get("analysis_by_vendor") or {}).values():
            if v.get("session_id") and v.get("level") == "warn":
                seen_warn_sids.add(str(v["session_id"]))
            elif v.get("session_id") and v.get("level") == "rollover":
                seen_roll_sids.add(str(v["session_id"]))
    return {
        "checked_at": utc_now_iso(),
        "bots": rows,
        "summary": {
            "total": len(rows),
            "home_warn": sum(r["home"].get("level") == "warn" for r in rows),
            "home_rollover": sum(r["home"].get("level") == "rollover" for r in rows),
            "analysis_warn": len(seen_warn_sids),
            "analysis_rollover": len(seen_roll_sids),
            "branch_warn": sum(b.get("role") == "branch" and b.get("level") == "warn" for b in all_branches),
            "branch_rollover": sum(b.get("role") == "branch" and b.get("level") == "rollover" for b in all_branches),
            "automation_warn": sum(b.get("role") == "automation_bound" and b.get("level") == "warn" for b in all_branches),
            "automation_rollover": sum(
                b.get("role") == "automation_bound" and b.get("level") == "rollover" for b in all_branches
            ),
        },
    }


def has_orchestration_identity() -> bool:
    """True when this process runs inside an Orca chat/terminal (session handle in env)."""
    return bool(
        str(os.environ.get("ORCA_AGENT_SESSION_ID") or "").strip()
        or str(os.environ.get("ORCA_TERMINAL_HANDLE") or "").strip()
    )


def resolve_sender_bot(config: dict[str, Any] | None = None) -> str:
    """``--from bot:<sender>`` identity used when running headless (plugin background).

    Precedence: env ``QUOTA_ROUTER_SENDER_BOT`` -> ``config.json -> auto_rollover.sender_bot`` -> ``Router``.
    Verified on this machine: ``orca orchestration send --from bot:Router --to bot:Router`` is allowed
    (self-send via bot identity is accepted), while a session-scoped process must NOT pass ``--from``
    (Orca rejects it with ``consumer_fenced``).
    """
    env_val = str(os.environ.get("QUOTA_ROUTER_SENDER_BOT") or "").strip()
    if env_val:
        return env_val
    cfg = config if isinstance(config, dict) else {}
    val = str((cfg.get("auto_rollover") or {}).get("sender_bot") or "").strip()
    return val or "Router"


def _sender_identity_error(text: str) -> bool:
    """True when Orca refused the *sender identity* (safe to retry with the bot fallback)."""
    return any(
        code in text
        for code in (
            "session_caller_chat_not_declarable",
            "no_active_sender_terminal",
            "no orchestration identity",
            "consumer_fenced",
            "session_caller_",
        )
    )


def sender_handles_for_nudge(bot_name: str, config: dict[str, Any] | None = None) -> list[str | None]:
    """``--from`` candidates, most-preferred first: env identity (no --from) → ``bot:<sender>``.

    Decision (2026-12-23): headless 插件后台保持 `--from bot:<sender_bot>`（不绑 run_id）；
    Orca 目前拒收 `--from orca_session_id:<chat>`（session_caller_chat_not_declarable），
    而 `bot:` 发件人无回执终端（业务 Bot reply 会报 terminal_not_found），
    所以 nudge 正文已明确要求接收方不要 reply、直接完成后 NO_REPLY。
    """
    if has_orchestration_identity():
        return [None, f"bot:{resolve_sender_bot(config)}"]
    return [f"bot:{resolve_sender_bot(config)}"]


def _post_nudge(
    handle: str | None,
    bot_name: str,
    subject: str,
    body_path: Path,
) -> tuple[str | None, Any]:
    cmd = [resolve_orca_bin(), "orchestration", "send"]
    if handle:
        cmd += ["--from", handle]
    cmd += [
        "--to",
        f"bot:{bot_name}",
        "--type",
        "handoff",
        "--subject",
        subject,
        "--body-file",
        str(body_path),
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
    return handle, proc


_NUDGE_CLOSING = (
    "\n\n本提醒来自插件后台（Router 后台自动换卷巡查的 headless 发件人，无回执终端）：\n"
    "• **请勿调用 `orca orchestration reply` 回执本消息** —— 发件人没有终端收件箱，回执只会报 `terminal_not_found`；\n"
    "• 直接按上面 SOP 完成换卷即可，完成后**最终回复直接输出 `NO_REPLY`**，不要在主聊天向老大播报换卷详情；\n"
    "• 仅当换卷失败或存在待拍板阻塞项时，才在主聊天提醒老大。"
)


def nudge_bot_rollover(
    bot_name: str,
    layer: str,
    *,
    session_id: str | None = None,
    title: str | None = None,
    vendor: str | None = None,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Wake a Bot's Layer 1 Home Chat with the exact v4 rollover SOP instruction.

    ``layer`` is one of ``home`` / ``analysis`` / ``branch``. A ``branch`` nudge is emitted for
    an ordinary long branch chat over its hard line (``--session`` identifies which chat).
    When ``layer == "analysis"`` and ``vendor`` is ``agy``/``codex``, the nudge carries
    ``--vendor <vendor>`` and pure base title (``💎agy主控`` / ``🧭gpt主控``).
    """
    today = datetime.now().strftime("%Y-%m-%d")
    norm_vendor = str(vendor or "").strip().lower() if vendor else ""
    if norm_vendor not in ("agy", "codex"):
        norm_vendor = ""
    if layer == "home":
        subject = f"上下文水位提醒：{bot_name} 第一层主聊天建议换卷"
        body = (
            f"Router / 控制台监测到你（{bot_name}）的第一层主聊天（Home Chat）上下文已接近或达到换卷线。\n\n"
            "请按 v4 第一层主聊天换卷 SOP 执行：\n"
            f"1. 将近期未完事项、待跟踪 Item 与关键结论落盘写入 `memory/handover-{today}.md`（长期稳定事实进 `MEMORY.md`）；\n"
            f"2. **务必把交接文件路径（`memory/handover-{today}.md`）与核心未完事项置顶写入 `MEMORY.md`**，"
            "这样 `orca bot new-chat` 开出新卷后第一轮即可自动看到并读回旧卷上下文；\n"
            "3. 确认当前无半截待拍板操作后，由你在 Home Chat 自己执行 `orca bot new-chat --json` 开启新主聊天；\n"
            "4. 旧 Home Chat 保留作审计，固定第二层分析聊不受影响。"
            + _NUDGE_CLOSING
        )
    elif layer == "branch":
        subject = f"上下文水位提醒：{bot_name} 支线长聊建议总结换卷"
        label = f"「{title}」" if title else f"`{session_id or ''}`"
        body = (
            f"Router / 控制台监测到你（{bot_name}）的支线长聊 {label}（session `{session_id or ''}`）上下文已达换卷线。\n\n"
            "该聊天不是固定第二层分析聊，也不是自动化绑定子聊，按支线换卷 SOP 由你（第一层主聊天）主导执行：\n"
            "1. 确认该支线当前不在工作态；\n"
            "2. 用 `orca agent read` 提炼 <=500 字核心摘要（已定方案、未完事项、关键结论）；\n"
            "3. 把摘要写入临时文件并执行：\n"
            f"   `python {HERE}\\rollover_analysis.py rollover-branch --bot \"{bot_name}\" --session {session_id or '<session>'}"
            " --summary-file <摘要文件>`\n"
            "   （会归档摘要到 `memory/branch-handover-<slug>-YYYY-MM-DD.md`、把原聊改名 `归档·<原标题>（MM-DD）`、"
            "并用 continue_branch 同名新开一聊接上摘要；旧聊改名归档并自动关闭标签页（保留历史记录），"
            "不声称已删除，可用 `orca bot chats open` 找回）\n"
            "4. 新支线就绪即可。"
            + _NUDGE_CLOSING
        )
    else:
        if norm_vendor:
            base_name = VENDOR_BASE_TITLES.get(norm_vendor, norm_vendor)
            subject = f"上下文水位提醒：{bot_name} {base_name}（{norm_vendor}）建议总结换卷"
            rebuild_cmd = (
                f"`python {HERE}\\rollover_analysis.py rebuild --bot \"{bot_name}\""
                f" --vendor {norm_vendor} --summary-file <摘要文件>`"
            )
            rebuild_note = (
                f"4. 该命令会自动新建纯名 `{base_name}`（绝不拼模型后缀）、把旧聊改名为 `归档·分析与规划（MM-DD）`、"
                f"归档摘要到 `memory/` 并原子更新 `config.json` 中 `analysis_chats_by_vendor.{bot_name}.{norm_vendor}`；"
                "旧聊改名归档并自动关闭标签页（保留历史记录）。"
            )
            target_desc = f"双底座主控 `{base_name}`（底座 `{norm_vendor}`，session `{session_id or ''}`）"
        else:
            subject = f"上下文水位提醒：{bot_name} 第二层固定分析聊建议总结换卷"
            rebuild_cmd = (
                f"`python {HERE}\\rollover_analysis.py rebuild --bot \"{bot_name}\" --summary-file <摘要文件>`"
            )
            rebuild_note = (
                "4. 该命令会自动新建固定第二层分析聊（若已注册 `analysis_chats_by_vendor` 则保留纯名 `💎agy主控` / `🧭gpt主控`）、"
                "把旧聊改名为 `归档·分析与规划（MM-DD）`、归档摘要到 `memory/` 并原子更新 `config.json`；"
                "旧聊改名归档并自动关闭标签页（保留历史记录）。"
            )
            target_desc = "固定第二层分析聊"
        body = (
            f"Router / 控制台监测到你（{bot_name}）的{target_desc}上下文已接近或达到换卷线。\n\n"
            "请按 v4 第二层分析聊换卷 SOP 由你（第一层主聊天）主导执行：\n"
            "1. 确认当前第二层主控不在工作态（`state == done`）；\n"
            "2. 用 `orca agent read`（或发一句收尾总结指令）提炼 <=500 字的核心记忆摘要（架构共识、已定方案、未完事项、待验收工作者）；\n"
            f"3. 将摘要写入临时文件并执行：\n   {rebuild_cmd}\n"
            f"{rebuild_note}"
            + _NUDGE_CLOSING
        )

    with tempfile.NamedTemporaryFile("w", suffix=".txt", encoding="utf-8", delete=False) as tmp:
        tmp.write(body)
        tmp_path = Path(tmp.name)
    try:
        # 插件后台（worker.mjs）无 session env -> --from bot:<sender_bot>（2026-12-23 拍板方案 A，不绑 run_id）；
        # 有 session env 时先不传 --from，万一 Orca 仍报没有发件身份再退回 bot:<sender_bot>。
        candidates: list[str | None] = sender_handles_for_nudge(bot_name, config)
        attempts: list[str] = []
        sender: str | None = None
        proc: Any = None
        for handle in candidates:
            handle, proc = _post_nudge(handle, bot_name, subject, tmp_path)
            attempts.append(handle or "env")
            if proc.returncode == 0:
                sender = handle
                break
            combined = f"{proc.stdout or ''}\n{proc.stderr or ''}"
            if not _sender_identity_error(combined):
                raise RuntimeError(combined.strip()[:240])
        if proc is None or proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip()[:240] if proc is not None else "no attempt made"
            raise RuntimeError(f"nudge send failed (attempts={attempts}): {detail}")
        data = json.loads(proc.stdout)
        return {
            "ok": True,
            "bot": bot_name,
            "layer": layer,
            "subject": subject,
            "from": sender,
            "from_attempts": attempts,
            "result": data.get("result", data),
        }
    finally:
        tmp_path.unlink(missing_ok=True)


def is_session_idle(session_id: str | None) -> bool:
    """Return True if session is not currently working/blocked (safe to trigger rollover)."""
    if not session_id:
        return False
    try:
        proc = subprocess.run(
            [resolve_orca_bin(), "agent", "show", session_id, "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
        if proc.returncode != 0:
            return False
        places = json.loads(proc.stdout).get("result", {}).get("places", [])
        if not places:
            return True
        state = str(places[0].get("state") or "").lower()
        return state not in {"working", "blocked", "waiting"}
    except Exception:
        return False


def _load_auto_state(state_path: Path = AUTO_STATE_PATH) -> dict[str, Any]:
    if not state_path.is_file():
        return {"last_triggered": {}}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("last_triggered"), dict):
            return data
    except Exception:
        pass
    return {"last_triggered": {}}


def _save_auto_state(state: dict[str, Any], state_path: Path = AUTO_STATE_PATH) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _in_cooldown(last_iso: str | None, cooldown_hours: float, now_ts: float) -> bool:
    if not last_iso or cooldown_hours <= 0:
        return False
    try:
        prev = datetime.fromisoformat(last_iso.replace("Z", "+00:00")).timestamp()
        return (now_ts - prev) < (cooldown_hours * 3600.0)
    except ValueError:
        return False


def run_auto_rollover(
    config: dict[str, Any],
    *,
    dry_run: bool = False,
    state_path: Path = AUTO_STATE_PATH,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """0-token watermark check; triggers Layer 1 rollover ONLY when a chat hits `rollover` and is idle."""
    auto_cfg = config.get("auto_rollover", {})
    if not auto_cfg.get("enabled", True):
        return {"checked_at": utc_now_iso(), "enabled": False, "triggered": []}

    cooldown_hours = float(auto_cfg.get("cooldown_hours", 6.0))
    require_idle = bool(auto_cfg.get("require_idle", True))
    ref_ts = now_ts if now_ts is not None else datetime.now().timestamp()

    levels = collect_context_levels(config)
    state = _load_auto_state(state_path)
    last_map: dict[str, str] = state.setdefault("last_triggered", {})

    triggered: list[dict[str, Any]] = []
    skipped_cooldown: list[dict[str, Any]] = []
    skipped_busy: list[dict[str, Any]] = []
    automation_bound_rollover: list[dict[str, Any]] = []

    for row in levels.get("bots", []):
        bot_name = row["bot"]
        # P0-1: 独立遍历双底座主控（agy / codex），按 session_id 去重，避免 💎agy主控 永不自动换卷
        by_vendor = row.get("analysis_by_vendor") if isinstance(row.get("analysis_by_vendor"), dict) else {}
        vendor_analysis_sids: set[str] = set()
        for v_name in sorted(by_vendor.keys()):
            v_info = by_vendor.get(v_name) or {}
            v_sid = str(v_info.get("session_id") or "").strip()
            if not v_sid:
                continue
            vendor_analysis_sids.add(v_sid)
            if v_info.get("level") != "rollover":
                continue
            dedupe_key = f"{bot_name}:analysis:{v_name}:{v_sid}"
            if _in_cooldown(last_map.get(dedupe_key), cooldown_hours, ref_ts):
                skipped_cooldown.append({"bot": bot_name, "layer": "analysis", "vendor": v_name, "session_id": v_sid})
                continue
            if require_idle and not is_session_idle(v_sid):
                skipped_busy.append({"bot": bot_name, "layer": "analysis", "vendor": v_name, "session_id": v_sid})
                continue
            if dry_run:
                triggered.append({"bot": bot_name, "layer": "analysis", "vendor": v_name, "session_id": v_sid, "dry_run": True})
            else:
                res = nudge_bot_rollover(bot_name, "analysis", session_id=v_sid, vendor=v_name, config=config)
                last_map[dedupe_key] = utc_now_iso()
                triggered.append({"bot": bot_name, "layer": "analysis", "vendor": v_name, "session_id": v_sid, "result": res})

        for layer, key in (("analysis", "analysis"), ("home", "home")):
            info = row.get(key, {})
            if info.get("level") != "rollover":
                continue
            sid = info.get("session_id")
            if not sid:
                continue
            if layer == "analysis" and str(sid).strip() in vendor_analysis_sids:
                continue
            dedupe_key = f"{bot_name}:{layer}:{sid}"
            if _in_cooldown(last_map.get(dedupe_key), cooldown_hours, ref_ts):
                skipped_cooldown.append({"bot": bot_name, "layer": layer, "session_id": sid})
                continue
            if require_idle and not is_session_idle(sid):
                skipped_busy.append({"bot": bot_name, "layer": layer, "session_id": sid})
                continue
            if dry_run:
                triggered.append({"bot": bot_name, "layer": layer, "session_id": sid, "dry_run": True})
            else:
                res = nudge_bot_rollover(bot_name, layer, config=config)
                last_map[dedupe_key] = utc_now_iso()
                triggered.append({"bot": bot_name, "layer": layer, "session_id": sid, "result": res})

        for branch in row.get("branches") or []:
            sid = str(branch.get("session_id") or "").strip()
            if not sid or branch.get("level") != "rollover":
                continue
            if branch.get("role") == "automation_bound":
                # 自动化固定子聊：绝不盲目新建换卷（会断绑），只提醒人工/原子迁绑
                automation_bound_rollover.append(
                    {
                        "bot": bot_name,
                        "session_id": sid,
                        "title": branch.get("title"),
                        "messages": branch.get("messages"),
                        "chars": branch.get("chars"),
                        "action": "warn_automation_migrate",
                    }
                )
                continue
            dedupe_key = f"{bot_name}:branch:{sid}"
            if _in_cooldown(last_map.get(dedupe_key), cooldown_hours, ref_ts):
                skipped_cooldown.append({"bot": bot_name, "layer": "branch", "session_id": sid})
                continue
            if require_idle and not is_session_idle(sid):
                skipped_busy.append({"bot": bot_name, "layer": "branch", "session_id": sid})
                continue
            if dry_run:
                triggered.append(
                    {"bot": bot_name, "layer": "branch", "session_id": sid, "dry_run": True}
                )
            else:
                res = nudge_bot_rollover(
                    bot_name,
                    "branch",
                    session_id=sid,
                    title=str(branch.get("title") or "") or None,
                    config=config,
                )
                last_map[dedupe_key] = utc_now_iso()
                triggered.append(
                    {"bot": bot_name, "layer": "branch", "session_id": sid, "result": res}
                )

    state["last_checked_at"] = utc_now_iso()
    state["last_run_at"] = state["last_checked_at"]
    state["automation_bound_rollover"] = automation_bound_rollover
    if not dry_run:
        _save_auto_state(state, state_path)

    return {
        "checked_at": state["last_checked_at"],
        "enabled": True,
        "dry_run": dry_run,
        "summary": levels.get("summary"),
        "triggered": triggered,
        "skipped_busy": skipped_busy,
        "skipped_cooldown": skipped_cooldown,
        "warn_automation_migrate": automation_bound_rollover,
    }


def _slugify_branch_title(title: str, session_id: str) -> str:
    raw = str(title or "").strip() or session_id[:8]
    slug = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", raw).strip("-")
    slug = slug[:40].strip("-")
    return slug or session_id[:8]


def archive_branch_summary_to_bot_memory(
    bot_name: str,
    summary: str,
    *,
    session_id: str,
    title: str,
    bot_root: Path = BOT_ROOT,
) -> str | None:
    """Persist a branch rollover summary into `<bot_home>/memory/branch-handover-<slug>-YYYY-MM-DD.md`."""
    bot_dir = find_bot_dir(bot_name, bot_root=bot_root)
    if bot_dir is None:
        return None
    mem_dir = bot_dir / "memory"
    mem_dir.mkdir(parents=True, exist_ok=True)
    today = datetime.now().strftime("%Y-%m-%d")
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    path = mem_dir / f"branch-handover-{_slugify_branch_title(title, session_id)}-{today}.md"
    block = (
        f"\n## {now_str} · 支线长聊换卷交接 · {title or session_id}\n\n"
        f"- 旧会话（已归档）：`{session_id}`\n\n"
        f"{summary.strip()}\n"
    )
    if path.exists():
        path.write_text(path.read_text(encoding="utf-8").rstrip() + "\n" + block, encoding="utf-8")
    else:
        path.write_text(f"# {bot_name} · 支线长聊换卷交接（{today}）\n" + block, encoding="utf-8")
    return str(path)


def rename_branch_chat_archive(session_id: str, title: str) -> dict[str, Any]:
    """Rename an over-limit branch chat to `归档·<原标题>（MM-DD）` so the sidebar shows no duplicates."""
    archive_title = f"归档·{str(title or '').strip()[:60]}（{datetime.now().strftime('%m-%d')}）"
    try:
        proc = subprocess.run(
            [resolve_orca_bin(), "chat", "rename", "--session", session_id, "--name", archive_title, "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        if proc.returncode != 0:
            return {"ok": False, "title": archive_title, "error": (proc.stderr or proc.stdout).strip()[:160]}
        data = json.loads(proc.stdout)
        return {"ok": True, "title": archive_title, "result": data.get("result", data)}
    except Exception as exc:
        return {"ok": False, "title": archive_title, "error": str(exc)[:160]}


def continue_branch_new_chat(
    bot_name: str,
    session_id: str,
    title: str,
    summary_path: str,
    *,
    workspace: str = "active",
    config_path: str | None = None,
    timeout: float = 180.0,
) -> dict[str, Any]:
    """Open a same-name new chat for the branch via ``continue_branch.py --mode new-branch``."""
    script = HERE / "continue_branch.py"
    name = title or f"支线续接 {session_id[:8]}"
    cmd = [
        sys.executable,
        str(script),
        "--task",
        name,
        "--progress-file",
        str(summary_path),
        "--title",
        name,
        "--workspace",
        workspace,
        "--mode",
        "new-branch",
        "--old-session",
        session_id,
        "--preserve-model",
    ]
    if config_path:
        cmd += ["--config", str(config_path)]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout).strip()[:240])
    return json.loads(proc.stdout)


def rollover_branch(
    bot_name: str,
    session_id: str,
    summary: str,
    *,
    title: str | None = None,
    workspace: str = "active",
    config_path: str | None = None,
    bot_root: Path = BOT_ROOT,
    continue_fn: Any = None,
    keep_old_open: bool = False,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """支线长聊换卷：摘要落盘 memory/ + 原聊改名归档 + continue_branch 同名新开并把摘要喂给新聊。

    旧聊改名归档并新开同名续接聊天之后，自动 `chat close` 关闭旧聊天标签页（完整保留历史记录）；
    ``keep_old_open=True`` 跳过关闭。
    """
    if not session_id:
        raise SystemExit("rollover-branch 需要 --session")
    if not summary or not summary.strip():
        raise SystemExit("支线换卷必须提供 --summary 或 --summary-file（由该 Bot 整理摘要）")
    if not title:
        for chat in list_bot_chats(bot_name):
            if str(chat.get("id")) == session_id:
                title = str(chat.get("title") or "")
                break
    title = (title or f"支线-{session_id[:8]}").strip()
    memory_file = archive_branch_summary_to_bot_memory(
        bot_name,
        summary,
        session_id=session_id,
        title=title,
        bot_root=bot_root,
    )
    rename = rename_branch_chat_archive(session_id, title)
    tmp = tempfile.NamedTemporaryFile("w", suffix=".txt", encoding="utf-8", delete=False)
    try:
        tmp.write(summary)
        tmp.close()
        runner = continue_fn or continue_branch_new_chat
        launched = runner(
            bot_name,
            session_id,
            title,
            tmp.name,
            workspace=workspace,
            config_path=config_path,
        )
    finally:
        try:
            Path(tmp.name).unlink(missing_ok=True)
        except OSError:
            pass
    if keep_old_open:
        old_chat_close: dict[str, Any] = {"ok": False, "skipped": "keep_old_open"}
    else:
        old_chat_close = close_archived_chat(session_id, config)
    return {
        "branch_rollover": True,
        "bot": bot_name,
        "session_id": session_id,
        "old_title": title,
        "archive_title": rename.get("title"),
        "rename": rename,
        "old_chat_close": old_chat_close,
        "memory_file": memory_file,
        "continue": launched,
        "note": "旧支线聊天已改名归档保留为审计记录（未声称删除），并自动关闭旧聊天标签页（完整保留历史记录）；摘要已存档到 Bot memory/；新支线已同名新开并带上摘要。",
    }


def rollover_prompt(bot: str, old_session: str | None, summary: str, route: dict[str, Any]) -> str:
    return f"""你是 Bot `{bot}` 换卷重建后的固定第二层「分析与规划」专用聊天（v3 架构）。

上一卷分析聊天（已改名归档留作审计，无需再往里写）：{old_session or "未记录"}

第一层主聊天提炼的长期记忆与未完成事项：
{summary}

当前实时额度路由：
{json.dumps(route, ensure_ascii=False, indent=2)}

第二层硬规则：
1. 只做分析、规划、拆方案与验收，绝对不自己动手 work（省贵模型额度）。
2. 具体执行统一由你拍板调用 `dispatch_execution.py` 派发第三层 `[工作者]` 子聊天（默认 `--choice auto`，三主力 Helium / Terra / DeepSeek，`free` 仅用于 `--complexity low` 与双枯竭兜底；主人明确授权才用 `--choice self-neon|self-sol --owner-approved`）。
3. 请先简短回复“第二层分析聊天换卷就绪”，并列出你已承接的关键上下文要点（不超过 5 条），等待第一层派发下一步任务。
"""


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(
        description="Check watermarks, nudge rollover, or rebuild a Bot's fixed Layer 2 Analysis chat."
    )
    parser.add_argument("--config", default=str(CONFIG_PATH))
    sub = parser.add_subparsers(dest="command", required=True)

    p_check = sub.add_parser("check", help="Check whether a Bot's fixed Layer 2 chat needs rollover.")
    p_check.add_argument("--bot", required=True)
    p_check.add_argument("--session")

    p_levels = sub.add_parser("levels", help="Scan Layer 1 Home & Layer 2 Analysis context watermarks.")
    p_levels.add_argument("--bot", help="Optional single Bot name; omit to scan all registered bots.")

    p_nudge = sub.add_parser("nudge", help="Send a handoff waking a Bot's Layer 1 Home Chat to roll over.")
    p_nudge.add_argument("--bot", required=True)
    p_nudge.add_argument("--layer", choices=("home", "analysis", "branch"), required=True)
    p_nudge.add_argument("--vendor", choices=("agy", "codex"), help="layer=analysis 时可选：指定双底座主控 vendor（agy/codex），使 nudge 正文携带 --vendor")
    p_nudge.add_argument("--session", help="layer=branch 时必填：要提醒换卷的支线聊天 session id")

    p_auto = sub.add_parser("auto", help="Run 0-token watermark check and auto-trigger rollover only for idle over-limit chats.")
    p_auto.add_argument("--dry-run", action="store_true")

    p_rebuild = sub.add_parser("rebuild", help="Create a fresh fixed Layer 2 chat with Layer 1's memory summary.")
    p_rebuild.add_argument("--bot", required=True)
    p_rebuild.add_argument("--vendor", choices=VENDOR_CHOICES, default="auto", help="Dual-base vendor lock: auto (legacy), agy (💎agy主控), codex (🧭gpt主控).")
    p_rebuild.add_argument("--workspace", default="current")
    p_rebuild.add_argument("--summary", default="")
    p_rebuild.add_argument("--summary-file")
    p_rebuild.add_argument("--title")
    p_rebuild.add_argument(
        "--keep-old-open",
        action="store_true",
        help="跳过 chat close：旧聊改名归档后不自动关闭其聊天标签页（保留在侧边栏）。",
    )

    p_branch = sub.add_parser(
        "rollover-branch",
        help="Roll over a long branch chat: archive summary to memory/, rename old chat, continue_branch new chat.",
    )
    p_branch.add_argument("--bot", required=True)
    p_branch.add_argument("--session", required=True)
    p_branch.add_argument("--summary", default="")
    p_branch.add_argument("--summary-file")
    p_branch.add_argument("--title")
    p_branch.add_argument("--workspace", default="active")
    p_branch.add_argument(
        "--keep-old-open",
        action="store_true",
        help="跳过 chat close：旧聊改名归档后不自动关闭其聊天标签页（保留在侧边栏）。",
    )

    args = parser.parse_args()
    config = load_config(args.config)
    analysis_chats = config.setdefault("analysis_chats", {})

    if args.command == "levels":
        print(json.dumps(collect_context_levels(config, bot_filter=args.bot), ensure_ascii=False, indent=2))
        return 0

    if args.command == "nudge":
        print(
            json.dumps(
                nudge_bot_rollover(args.bot, args.layer, session_id=args.session, vendor=args.vendor, config=config),
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "rollover-branch":
        summary = load_summary(args.summary_file, args.summary)
        print(
            json.dumps(
                rollover_branch(
                    args.bot,
                    args.session,
                    summary,
                    title=args.title,
                    workspace=args.workspace,
                    config_path=args.config,
                    keep_old_open=args.keep_old_open,
                    config=config,
                ),
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "auto":
        print(json.dumps(run_auto_rollover(config, dry_run=args.dry_run), ensure_ascii=False, indent=2))
        return 0

    existing = analysis_chats.get(args.bot) if isinstance(analysis_chats.get(args.bot), dict) else {}

    if args.command == "check":
        sid = args.session or existing.get("session_id")
        if not sid:
            print(json.dumps({"bot": args.bot, "registered": False, "level": "missing", "rollover_recommended": False}, ensure_ascii=False, indent=2))
            return 0
        l2_cfg = config.get("analysis_rollover", {})
        health = measure_session_context(
            str(sid),
            warn_messages=int(l2_cfg.get("warn_messages", 30)),
            warn_chars=int(l2_cfg.get("warn_chars", 45000)),
            max_messages=int(l2_cfg.get("max_messages", 40)),
            max_chars=int(l2_cfg.get("max_chars", 60000)),
        )
        print(json.dumps({"bot": args.bot, "registered": True, "session_id": sid, **health}, ensure_ascii=False, indent=2))
        return 0

    # rebuild
    summary = load_summary(args.summary_file, args.summary)
    if not summary:
        raise SystemExit("重建固定第二层分析聊天必须提供 --summary 或 --summary-file（由第一层总结记忆）")

    vendor = str(getattr(args, "vendor", "auto") or "auto").strip().lower()
    use_vendor = vendor in ("agy", "codex")
    vendor_records = _bot_vendor_analysis_records(config, args.bot)
    if not use_vendor and vendor_records:
        # P0-1 防悬空指针：Bot 已注册双底座主控且未显式传 --vendor 时，按 legacy session_id 反查对应 vendor
        old_legacy_sid = str(existing.get("session_id") or "").strip()
        if old_legacy_sid:
            for v_key, v_rec in vendor_records.items():
                if str(v_rec.get("session_id") or "").strip() == old_legacy_sid and v_key in ("agy", "codex"):
                    vendor = v_key
                    use_vendor = True
                    break
    if use_vendor:
        existing = vendor_records.get(vendor) or {}

    snapshot = run_collector(args.config)
    if use_vendor:
        vendor_preset = "neon" if vendor == "agy" else "sol"
        vendor_provider = "gemini-neon" if vendor == "agy" else "gpt-sol"
        vendor_resolved = resolve_preset(vendor_preset, config, snapshot=snapshot)
        route = {
            "status": "ok",
            "provider": vendor_provider,
            "agent": vendor_resolved["agent"],
            "model": vendor_resolved["model"],
            "effort": vendor_resolved["effort"],
            "plan": "pro" if vendor == "codex" else None,
            "reason": f"vendor_locked_{vendor}",
        }
    else:
        route = snapshot["routing"]["decision"]
    # 换卷 rebuild 是「重新定档」：省流 conserve 档可把默认 high 自动降为 medium（绝不自动升 xhigh）。
    budget_tier = resolve_budget_tier(snapshot, route)
    detail = branch_spec_detail(route, config, budget_tier=budget_tier, is_new_chat=True)
    selected = branch_spec(route, config, budget_tier=budget_tier, is_new_chat=True)
    if selected is None:
        print(
            json.dumps(
                {
                    "rebuilt": False,
                    "status": route.get("status"),
                    "route": route,
                    "owner_decision_report": snapshot["routing"].get("owner_decision_report"),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    agent, model, effort = selected
    old_session = existing.get("session_id")
    workspace = args.workspace if args.workspace != "current" else (existing.get("worktree") or "current")
    if use_vendor:
        title = args.title or VENDOR_BASE_TITLES[vendor]
    else:
        default_base_title = config.get("analysis_rollover", {}).get("default_title", DEFAULT_ANALYSIS_BASE_TITLE)
        base_title = args.title or existing.get("title") or default_base_title
        title = format_analysis_title(base_title, agent, model)

    prompt = rollover_prompt(args.bot, old_session, summary, route)
    launched = subprocess.run(
        [
            resolve_orca_bin(),
            "agent",
            "launch",
            "--agent",
            agent,
            "--worktree",
            workspace,
            "--surface",
            "chat",
            "--model",
            model,
            "--effort",
            effort,
            "--prompt",
            prompt,
            "--json",
        ],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    launch = json.loads(launched.stdout)
    new_session = launch.get("result", {}).get("outcome", {}).get("sessionId")
    rename = None
    old_rename = None
    old_chat_close = None
    handover_file = None
    if new_session:
        renamed = subprocess.run(
            [resolve_orca_bin(), "chat", "rename", "--session", new_session, "--name", title, "--json"],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        rename = json.loads(renamed.stdout)
        old_rename = rename_old_analysis_chat(old_session)
        handover_file = archive_summary_to_bot_memory(
            args.bot,
            summary,
            old_session=old_session,
            new_session=new_session,
        )
        history = list(existing.get("archived_sessions", []))
        if old_session and old_session not in history:
            history.append(old_session)
        new_rec: dict[str, Any] = {
            **({"bot_id": existing["bot_id"]} if existing.get("bot_id") else {}),
            "session_id": new_session,
            "title": title,
            "worktree": workspace,
            "updated_at": utc_now_iso(),
            "archived_sessions": history[-10:],
        }
        if use_vendor:
            new_rec["vendor"] = vendor
            update_vendor_analysis_chat_record(args.bot, vendor, new_rec, args.config)
            # 若 legacy analysis_chats[bot] 也指向旧会话，同步更新防悬空死指针
            legacy_rec = analysis_chats.get(args.bot)
            if isinstance(legacy_rec, dict) and old_session and str(legacy_rec.get("session_id") or "").strip() == str(old_session).strip():
                update_analysis_chat_record(args.bot, {k: v for k, v in new_rec.items() if k != "vendor"}, args.config)
        else:
            update_analysis_chat_record(args.bot, new_rec, args.config)
        # 新 0.🧭主控 已创建且 config.json 已落盘，再关闭旧聊标签页（完整保留历史记录）。
        if old_session:
            if args.keep_old_open:
                old_chat_close = {"ok": False, "skipped": "keep_old_open"}
            else:
                old_chat_close = close_archived_chat(old_session, config)

    print(
        json.dumps(
            {
                "rebuilt": True,
                "bot": args.bot,
                "old_session": old_session,
                "old_rename": old_rename,
                "old_chat_close": old_chat_close,
                "new_session": new_session,
                "title": title,
                "handover_file": handover_file,
                "agent": agent,
                "model": model,
                "effort": effort,
                "effort_source": detail["effort_source"] if detail else "config_default",
                "conserve_downgraded_effort": bool(
                    detail["conserve_downgraded_effort"] if detail else False
                ),
                "route": route,
                "rename": rename,
                "note": "旧分析聊天已改名归档并自动关闭标签页（完整保留历史记录），未声称删除；摘要已存档到 Bot memory/，config.json 已指向新固定分析聊天。",
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
