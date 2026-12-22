#!/usr/bin/env python3
"""v3 Context Watermark & Rollover Engine (Layer 1 Home + Layer 2 Fixed Analysis).

Deterministic execution layer (0 tokens):
- `check`: check one Bot's fixed Layer 2 chat watermark.
- `levels`: scan all (or one) Bots' Layer 1 Home Chat + Layer 2 Analysis Chat watermarks (`ok`/`warn`/`rollover`).
- `rebuild`: rebuild a Bot's fixed Layer 2 chat with Layer 1's distilled summary, archive-rename the old Layer 2
  chat to `归档·分析与规划（MM-DD）`, persist the summary into the Bot's `memory/` folder, and atomically update
  `config.json -> analysis_chats[bot]`.
- `nudge`: send an Orca handoff waking a Bot's Layer 1 Home Chat to summarize memory & execute rollover.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from dispatch_branch import (
    branch_spec,
    run_collector,
    update_analysis_chat_record,
)
from quota_router import CONFIG_PATH, load_config, utc_now_iso
from switch_chat import DEFAULT_ANALYSIS_BASE_TITLE, format_analysis_title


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
            ["orca", "agent", "read", session_id, "--limit", str(read_limit), "--json"],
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


def measure_recent_dsh_mb(
    bot_name: str,
    *,
    max_age_hours: float = 6.0,
    bot_root: Path = BOT_ROOT,
    dsh_sessions_root: Path = DSH_SESSIONS_ROOT,
) -> float | None:
    """Return size (MB) of the most-recently-updated DSH session.v4.jsonl for this bot."""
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
            if st.st_mtime >= cutoff and st.st_mtime > newest_mtime:
                newest_mtime = st.st_mtime
                newest_bytes = st.st_size
        except OSError:
            continue
    return round(newest_bytes / (1024 * 1024), 2) if newest_bytes > 0 else 0.0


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
            ["orca", "chat", "rename", "--session", old_session, "--name", archive_title, "--json"],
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


def get_bot_home_chat_id(bot_name: str) -> str | None:
    try:
        proc = subprocess.run(
            ["orca", "bot", "chats", "--bot", bot_name, "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        if proc.returncode != 0:
            return None
        chats = json.loads(proc.stdout).get("result", {}).get("chats", [])
        home = next((c for c in chats if c.get("title") == "Home"), None)
        return str(home.get("id")) if home and home.get("id") else None
    except Exception:
        return None


def collect_context_levels(
    config: dict[str, Any],
    *,
    bot_filter: str | None = None,
) -> dict[str, Any]:
    """Measure both Layer 1 Home Chat and Layer 2 Fixed Analysis Chat context watermarks."""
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

    exempt_set = {
        str(x).strip().lower()
        for x in (config.get("three_layer_exempt_bots") or [])
        if str(x).strip()
    }
    # 三层豁免 Bot（Router / Hub）只免 L2 固定分析聊，L1 Home Chat 一样纳入水位采集与自动换卷。
    home_only_bots = [
        str(x).strip()
        for x in (config.get("three_layer_exempt_bots") or [])
        if str(x).strip()
    ]
    bot_names = (
        [bot_filter]
        if bot_filter
        else sorted(set(analysis_chats.keys()) | set(home_only_bots))
    )
    rows: list[dict[str, Any]] = []
    for name in bot_names:
        rec = analysis_chats.get(name) if isinstance(analysis_chats.get(name), dict) else {}
        l2_sid = str(rec.get("session_id") or "").strip() or None
        is_exempt = name.lower() in exempt_set and not l2_sid
        home_sid = get_bot_home_chat_id(name)
        home_health = (
            measure_session_context(
                home_sid,
                warn_messages=h_wm,
                warn_chars=h_wc,
                max_messages=h_mm,
                max_chars=h_mc,
            )
            if home_sid
            else {"checked": False, "level": "missing", "rollover_recommended": False}
        )
        dsh_mb = measure_recent_dsh_mb(name)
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
        if is_exempt:
            l2_health = {"checked": True, "level": "exempt", "rollover_recommended": False}
        elif l2_sid:
            l2_health = measure_session_context(
                l2_sid,
                warn_messages=l2_wm,
                warn_chars=l2_wc,
                max_messages=l2_mm,
                max_chars=l2_mc,
            )
        else:
            l2_health = {"checked": False, "level": "missing", "rollover_recommended": False}
        rows.append(
            {
                "bot": name,
                "home": {"session_id": home_sid, **home_health},
                "analysis": {"session_id": l2_sid, "title": rec.get("title"), **l2_health},
            }
        )

    return {
        "checked_at": utc_now_iso(),
        "bots": rows,
        "summary": {
            "total": len(rows),
            "home_warn": sum(r["home"].get("level") == "warn" for r in rows),
            "home_rollover": sum(r["home"].get("level") == "rollover" for r in rows),
            "analysis_warn": sum(r["analysis"].get("level") == "warn" for r in rows),
            "analysis_rollover": sum(r["analysis"].get("level") == "rollover" for r in rows),
        },
    }


def nudge_bot_rollover(bot_name: str, layer: str) -> dict[str, Any]:
    """Wake a Bot's Layer 1 Home Chat with the exact v3 rollover SOP instruction."""
    today = datetime.now().strftime("%Y-%m-%d")
    if layer == "home":
        subject = f"上下文水位提醒：{bot_name} 第一层主聊天建议换卷"
        body = (
            f"Router / 控制台监测到你（{bot_name}）的第一层主聊天（Home Chat）上下文已接近或达到换卷线。\n\n"
            "请按 v3 第一层主聊天换卷 SOP 执行：\n"
            f"1. 将近期未完事项、待跟踪 Item 与关键结论落盘写入 `memory/handover-{today}.md`（长期稳定事实进 `MEMORY.md`）；\n"
            "2. 确认当前无半截待拍板操作后，由你在 Home Chat 自己执行 `orca bot new-chat --json` 开启新主聊天；\n"
            "3. 旧 Home Chat 保留作审计，固定第二层分析聊不受影响。完成后无需额外回报。"
        )
    else:
        subject = f"上下文水位提醒：{bot_name} 第二层固定分析聊建议总结换卷"
        body = (
            f"Router / 控制台监测到你（{bot_name}）的固定第二层分析聊上下文已接近或达到换卷线。\n\n"
            "请按 v3 第二层分析聊换卷 SOP 由你（第一层主聊天）主导执行：\n"
            "1. 确认当前固定第二层分析聊不在工作态（`state == done`）；\n"
            "2. 用 `orca agent read`（或发一句收尾总结指令）提炼 <=500 字的核心记忆摘要（架构共识、已定方案、未完事项、待验收工作者）；\n"
            f"3. 将摘要写入临时文件并执行：\n"
            f"   `python {HERE}\\rollover_analysis.py rebuild --bot \"{bot_name}\" --summary-file <摘要文件>`\n"
            "4. 该命令会自动新建 `0.🧭主控：分析与规划，Neon/Sol`、把旧聊改名为 `归档·分析与规划（MM-DD）`、归档摘要到 `memory/` 并原子更新 `config.json`。"
        )

    with tempfile.NamedTemporaryFile("w", suffix=".txt", encoding="utf-8", delete=False) as tmp:
        tmp.write(body)
        tmp_path = Path(tmp.name)
    try:
        proc = subprocess.run(
            [
                "orca",
                "orchestration",
                "send",
                "--to",
                f"bot:{bot_name}",
                "--type",
                "handoff",
                "--subject",
                subject,
                "--body-file",
                str(tmp_path),
                "--json",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or proc.stdout).strip()[:240])
        data = json.loads(proc.stdout)
        return {
            "ok": True,
            "bot": bot_name,
            "layer": layer,
            "subject": subject,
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
            ["orca", "agent", "show", session_id, "--json"],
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

    for row in levels.get("bots", []):
        bot_name = row["bot"]
        for layer, key in (("analysis", "analysis"), ("home", "home")):
            info = row.get(key, {})
            if info.get("level") != "rollover":
                continue
            sid = info.get("session_id")
            if not sid:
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
                res = nudge_bot_rollover(bot_name, layer)
                last_map[dedupe_key] = utc_now_iso()
                triggered.append({"bot": bot_name, "layer": layer, "session_id": sid, "result": res})

    state["last_checked_at"] = utc_now_iso()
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
2. 具体执行统一由你拍板调用 `dispatch_execution.py` 派发第三层 `[工作者]` 子聊天（默认 `dsh`，主人明确授权才用 `--choice self-neon|self-sol --owner-approved`）。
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
    p_nudge.add_argument("--layer", choices=("home", "analysis"), required=True)

    p_auto = sub.add_parser("auto", help="Run 0-token watermark check and auto-trigger rollover only for idle over-limit chats.")
    p_auto.add_argument("--dry-run", action="store_true")

    p_rebuild = sub.add_parser("rebuild", help="Create a fresh fixed Layer 2 chat with Layer 1's memory summary.")
    p_rebuild.add_argument("--bot", required=True)
    p_rebuild.add_argument("--workspace", default="current")
    p_rebuild.add_argument("--summary", default="")
    p_rebuild.add_argument("--summary-file")
    p_rebuild.add_argument("--title")

    args = parser.parse_args()
    config = load_config(args.config)
    analysis_chats = config.setdefault("analysis_chats", {})

    if args.command == "levels":
        print(json.dumps(collect_context_levels(config, bot_filter=args.bot), ensure_ascii=False, indent=2))
        return 0

    if args.command == "nudge":
        print(json.dumps(nudge_bot_rollover(args.bot, args.layer), ensure_ascii=False, indent=2))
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

    snapshot = run_collector(args.config)
    route = snapshot["routing"]["decision"]
    selected = branch_spec(route, config)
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
    base_title = args.title or existing.get("title") or config.get("analysis_rollover", {}).get("default_title", DEFAULT_ANALYSIS_BASE_TITLE)
    title = format_analysis_title(base_title, agent, model)

    prompt = rollover_prompt(args.bot, old_session, summary, route)
    launched = subprocess.run(
        [
            "orca",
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
    handover_file = None
    if new_session:
        renamed = subprocess.run(
            ["orca", "chat", "rename", "--session", new_session, "--name", title, "--json"],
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
        update_analysis_chat_record(
            args.bot,
            {
                "session_id": new_session,
                "title": title,
                "worktree": workspace,
                "updated_at": utc_now_iso(),
                "archived_sessions": history[-10:],
            },
            args.config,
        )

    print(
        json.dumps(
            {
                "rebuilt": True,
                "bot": args.bot,
                "old_session": old_session,
                "old_rename": old_rename,
                "new_session": new_session,
                "title": title,
                "handover_file": handover_file,
                "agent": agent,
                "model": model,
                "effort": effort,
                "route": route,
                "rename": rename,
                "note": "旧分析聊天已改名归档保留为审计记录，未声称删除；摘要已存档到 Bot memory/，config.json 已指向新固定分析聊天。",
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
