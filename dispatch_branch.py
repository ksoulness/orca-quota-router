#!/usr/bin/env python3
"""v3 Layer 1 Router: dispatch analysis tasks to each Bot's single fixed Layer 2 Analysis chat.

Layer 1 (main chat) owns quota preflight, in-place switching of the fixed Layer 2 chat
(Neon 20x <-> GPT Pro Sol 6.2), and rollover size monitoring. Layer 2 only analyzes/plans
and dispatches Layer 3 `[工作者]` workers via `dispatch_execution.py`.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from quota_router import CONFIG_PATH, load_config, utc_now_iso, resolve_orca_bin
from switch_chat import (
    DEFAULT_ANALYSIS_BASE_TITLE,
    format_analysis_title,
    inspect_chat,
    resolve_chat_model_cli,
    switch_chat,
)


ROOT = Path(__file__).resolve().parent
COLLECTOR = ROOT / "collect_quota.py"


def save_config(config: dict[str, Any], path: str | Path | None = None) -> None:
    target = Path(path) if path else CONFIG_PATH
    tmp = target.with_name(f"{target.name}.tmp.{os.getpid()}")
    tmp.write_text(
        json.dumps(config, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp, target)


def update_analysis_chat_record(
    bot: str,
    record: dict[str, Any],
    path: str | Path | None = None,
    *,
    remove_old_key: str | None = None,
    timeout_seconds: float = 20.0,
) -> dict[str, Any]:
    """Concurrency-safe read-modify-write for config.json -> analysis_chats[bot]."""
    target = Path(path) if path else CONFIG_PATH
    lock_path = target.with_name(f"{target.name}.lock")
    deadline = time.monotonic() + timeout_seconds
    fd: int | None = None
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_RDWR)
            os.write(fd, f"{os.getpid()}".encode("ascii"))
            break
        except FileExistsError:
            try:
                if time.time() - lock_path.stat().st_mtime > 60.0:
                    lock_path.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out waiting for config lock: {lock_path}")
            time.sleep(0.08)
    try:
        latest = load_config(target)
        analysis_chats = latest.setdefault("analysis_chats", {})
        if remove_old_key and remove_old_key != bot:
            analysis_chats.pop(remove_old_key, None)
        analysis_chats[bot] = record
        save_config(latest, target)
        return latest
    finally:
        if fd is not None:
            os.close(fd)
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def _orca_json_safe(args: list[str], timeout: int = 20) -> dict[str, Any] | None:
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


def resolve_bot_identity(bot_name: str) -> dict[str, Any]:
    """Look up a Bot's permanent bot_id and its live chat session IDs."""
    bots_data = _orca_json_safe(["bot", "list"])
    bots = (bots_data or {}).get("result", {}).get("bots", [])
    bot_id = None
    for b in bots:
        if str(b.get("name") or "").strip().lower() == bot_name.strip().lower():
            bot_id = str(b.get("id") or "").strip() or None
            break

    chats_data = _orca_json_safe(["bot", "chats", "--bot", bot_name])
    chats = (chats_data or {}).get("result", {}).get("chats", [])
    return {"bot_id": bot_id, "chats": chats}


def resolve_existing_analysis_chat(
    bot_name: str,
    config: dict[str, Any],
    config_path: str | Path | None = None,
) -> tuple[str | None, str | None]:
    """Resolve a Bot's registered fixed Layer 2 chat even if the Bot was renamed in Orca.

    Returns (session_id, bot_id). Automatically migrates stale keys in config.json.
    """
    analysis_chats = config.get("analysis_chats") if isinstance(config.get("analysis_chats"), dict) else {}
    # 1. Exact key match
    rec = analysis_chats.get(bot_name)
    if isinstance(rec, dict) and str(rec.get("session_id") or "").strip():
        return str(rec["session_id"]).strip(), str(rec.get("bot_id") or "").strip() or None

    # 2. Case-insensitive key match
    for k, v in analysis_chats.items():
        if k.strip().lower() == bot_name.strip().lower() and isinstance(v, dict):
            sid = str(v.get("session_id") or "").strip()
            if sid:
                return sid, str(v.get("bot_id") or "").strip() or None

    # 3. Bot may have been renamed -> match by permanent bot_id or by chat membership
    ident = resolve_bot_identity(bot_name)
    bot_id = ident.get("bot_id")
    bot_chats = ident.get("chats") or []
    bot_chat_ids = {str(c.get("id") or "").strip() for c in bot_chats if c.get("id")}

    matched_old_key: str | None = None
    matched_rec: dict[str, Any] | None = None
    for old_key, v in analysis_chats.items():
        if not isinstance(v, dict):
            continue
        sid = str(v.get("session_id") or "").strip()
        if not sid:
            continue
        if (bot_id and str(v.get("bot_id") or "").strip() == bot_id) or (sid in bot_chat_ids):
            matched_old_key = old_key
            matched_rec = dict(v)
            break

    if matched_rec is not None:
        sid = str(matched_rec["session_id"]).strip()
        if bot_id:
            matched_rec["bot_id"] = bot_id
        matched_rec["updated_at"] = utc_now_iso()
        try:
            update_analysis_chat_record(
                bot_name,
                matched_rec,
                config_path,
                remove_old_key=matched_old_key,
            )
        except Exception:
            pass
        return sid, bot_id

    # 4. Last fallback: adopt an already-open `0.🧭主控：分析与规划` chat belonging to this Bot
    base_title = str(
        config.get("analysis_rollover", {}).get("default_title", DEFAULT_ANALYSIS_BASE_TITLE)
    ).strip()
    agents_data = _orca_json_safe(["agent", "list"])
    live_agents = {
        str(a.get("orcaSessionId")): a
        for a in ((agents_data or {}).get("result", {}).get("agents", []))
        if a.get("kind") == "chat" and a.get("orcaSessionId")
    }
    for c in bot_chats:
        sid = str(c.get("id") or "").strip()
        title = str(c.get("title") or "").strip()
        if sid and sid in live_agents and title.startswith(base_title):
            worktree = str(live_agents[sid].get("worktreeId") or "").strip() or "current"
            adopted = {
                **({"bot_id": bot_id} if bot_id else {}),
                "session_id": sid,
                "title": title,
                "worktree": worktree,
                "updated_at": utc_now_iso(),
            }
            try:
                update_analysis_chat_record(bot_name, adopted, config_path)
            except Exception:
                pass
            return sid, bot_id

    return None, bot_id


def run_collector(config_path: str | None = None) -> dict[str, Any]:
    command = [sys.executable, str(COLLECTOR)]
    if config_path:
        command.extend(["--config", config_path])
    result = subprocess.run(
        command,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
    )
    return json.loads(result.stdout)


def branch_spec(route: dict[str, Any], config: dict[str, Any]) -> tuple[str, str, str] | None:
    choices = (
        config.get("diy", {})
        .get("layers", {})
        .get("analysis", {})
        .get("choices", {})
    )
    if route.get("provider") == "gemini-neon":
        choice = choices.get("neon", {})
        return (
            choice.get("agent", "antigravity"),
            choice.get("model", "gemini-4-neon"),
            choice.get("effort", "high"),
        )
    if route.get("provider") == "gpt-sol" and route.get("plan") == "pro":
        choice = choices.get("sol", {})
        return (
            choice.get("agent", "codex"),
            choice.get("model", "nas/group/gpt-6-2-sol"),
            choice.get("effort", "medium"),
        )
    return None


def handoff_subject(task: str) -> str:
    """Short, single-line subject for the Layer 2 handoff message (Orca shows it in the chat)."""
    first = ""
    for line in str(task or "").splitlines():
        if line.strip():
            first = " ".join(line.split())
            break
    if not first:
        first = "分析与规划任务"
    if len(first) > 48:
        first = first[:48] + "…"
    return f"0.🧭主控任务：{first}"


def _parse_json_stdout(text: str) -> dict[str, Any] | None:
    raw = (text or "").strip()
    if not raw:
        return None
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except Exception:
        pass
    for line in raw.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            data = json.loads(line)
        except Exception:
            continue
        if isinstance(data, dict):
            return data
    return None


def _orca_error_text(stdout: str, stderr: str) -> str:
    payload = _parse_json_stdout(stdout)
    if isinstance(payload, dict):
        err = payload.get("error")
        if isinstance(err, dict):
            code = str(err.get("code") or "").strip()
            msg = str(err.get("message") or "").strip()
            joined = " ".join(part for part in (code, msg) if part)
            if joined:
                return joined[:300]
        elif err:
            return str(err)[:300]
    return ((stderr or "") + " " + (stdout or "")).strip()[:300]


def send_orchestration_handoff(
    bot_name: str,
    session_id: str,
    subject: str,
    prompt: str,
    *,
    timeout: int = 60,
) -> dict[str, Any]:
    """Deliver the Layer 2 task via Orca's native `orchestration send --type handoff`.

    Orca then natively attaches the `[Reply: orca orchestration reply --id <msg_id> ...]` two-way
    receipt channel, so the fixed Layer 2 chat can always report back to the Layer 1 main chat.
    The prompt is written to a temp UTF-8 file and passed through `--body-file` to dodge Windows
    command-line quoting / newline / length truncation; the temp file is always cleaned up.
    """
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            newline="\n",
            prefix="quota-router-l2-",
            suffix=".md",
            delete=False,
        ) as handle:
            handle.write(prompt)
            tmp_path = Path(handle.name)
        proc = subprocess.run(
            [
                resolve_orca_bin(),
                "orchestration",
                "send",
                "--to",
                f"bot:{bot_name}",
                "--chat",
                session_id,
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
            timeout=timeout,
        )
        payload = _parse_json_stdout(proc.stdout)
        ok = proc.returncode == 0 and not (isinstance(payload, dict) and payload.get("ok") is False)
        if ok:
            return {"ok": True, "payload": payload, "error": None}
        return {"ok": False, "payload": payload, "error": _orca_error_text(proc.stdout, proc.stderr)}
    except Exception as exc:
        return {"ok": False, "payload": None, "error": f"{type(exc).__name__}: {exc}"[:300]}
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass


def deliver_analysis_prompt(
    prompt: str,
    session_id: str,
    *,
    bot_name: str | None = None,
    subject: str = "",
    timeout: int = 60,
) -> dict[str, Any]:
    """Send a Layer 2 task: native orchestration handoff first, `orca agent send` as fallback."""
    subject = subject or "0.🧭主控任务"
    handoff_error: str | None = None
    if bot_name:
        handoff = send_orchestration_handoff(bot_name, session_id, subject, prompt, timeout=timeout)
        if handoff["ok"]:
            return {
                "delivery_mode": "orchestration_handoff",
                "handoff_subject": subject,
                "handoff": handoff["payload"],
                "send": None,
                "handoff_error": None,
            }
        handoff_error = handoff["error"]
    sent = subprocess.run(
        [resolve_orca_bin(), "agent", "send", session_id, prompt, "--json"],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    return {
        "delivery_mode": "agent_send_fallback",
        "handoff_subject": subject if bot_name else None,
        "handoff": None,
        "send": _parse_json_stdout(sent.stdout),
        "handoff_error": handoff_error,
    }


def analysis_prompt(
    task: str,
    snapshot: dict[str, Any],
    context: str,
    *,
    is_new_chat: bool,
    bot_name: str | None = None,
) -> str:
    route = snapshot["routing"]["decision"]
    target_bot = str(bot_name or "").strip() or "<本Bot名>"
    header = (
        "你是本 Bot 固定的第二层「分析与规划」专用聊天（v3 架构）。"
        if is_new_chat
        else "第一层路由层发来新的分析与规划任务："
    )
    return f"""{header}

任务：
{task}

实时额度路由（由第一层采集并决定）：
{json.dumps(route, ensure_ascii=False, indent=2)}

已有上下文：
{context or "无。"}

第二层硬规则（严格遵守）：
1. 只做分析、规划、拆解方案与结果验收，**绝对不能自己动手执行具体 work**（改代码/跑长命令/改线上），以节省贵模型额度。
2. 切模型、查额度、撞限救援与防膨胀换卷均由第一层主聊天负责，你无需自己切换模型。
3. 分析规划完成后，由你直接拍板调用 `dispatch_execution.py`（底层 `orca orchestration worker-start`）派发挂在 Bot 下方的第三层 `[工作者]` 子聊天去落地，干完自动 2 分钟关闭归档：
   - 默认用 DSH DeepSeek Flash：`python E:\\Code\\Ops\\tools\\quota-router\\dispatch_execution.py --choice dsh --task "<任务>" --handoff "<方案>"`
   - 需要轻量 AGY 执行且 Neon 可用时可选 `--choice helium`
   - **唯一例外**：只有主人明确授权“用 Neon/Sol 自己做”时，才用 `--choice self-neon --owner-approved` 或 `--choice self-sol --owner-approved` 新建一个第三层 `[工作者]` 子聊天去执行，绝不在本固定分析聊天里直接动手！
4. 双/三方会审或 `pjdsh`/`pjpi` 仅在主人明确点名时调用 `dispatch_review.py` / `dispatch_worker.py`（同样以 `[工作者]` 子聊天执行）。
5. **完成后必须回传第一层主聊天（铁律，两道硬保险，违反即断链）**：
   - **严禁只在 `0.🧭主控` 聊天窗口里输出完事而不回传第一层**——第一层主聊天收不到结论就等于断链，老大也永远看不到回报。
   - 回传目标：`bot:{target_bot}`（本 Bot 的第一层主聊天）。
   - 若本任务派了第三层 `[工作者]`：必须等全部工作者 `worker_done` 验收汇总后**一次性**回传，半截派发中不要提前静默结案。
   - **第一道（优先，原路回执）**：若本条消息带有 `[Reply: orca orchestration reply --id <msg_id> ...]` 句柄，完成后**必须**调用
     `orca orchestration reply --id <msg_id> --body-file <精炼结论文件>`
     原路回传，唤醒第一层主聊天。
   - **第二道（无句柄时主动推回，自动兼容 Home 换卷）**：若没有 `[Reply: ...]` 句柄（如新建聊天、切模型重发，或 reply 因原 Home 换卷报 `terminal_not_found`），**必须**调用
     `orca orchestration send --to bot:{target_bot} --type handoff --subject '0.🧭主控结论：<任务简题>' --body-file <精炼结论文件>`
     把结论主动推回该 Bot 当前最新的第一层主聊天。
   - 回传内容保持精炼、结论先行；若有需要老大拍板的选项一并标明，交由第一层主聊天回复老大并挂右侧 `Needs you` 卡片。
"""


def check_rollover_health(session_id: str, config: dict[str, Any]) -> dict[str, Any]:
    """Read recent messages of the fixed Layer 2 chat and report if Layer 1 should roll it over."""
    limits = config.get("analysis_rollover", {})
    max_messages = int(limits.get("max_messages", 40))
    max_chars = int(limits.get("max_chars", 60000))
    try:
        proc = subprocess.run(
            [resolve_orca_bin(), "agent", "read", session_id, "--limit", str(min(max_messages + 10, 100)), "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        if proc.returncode != 0:
            return {"checked": False, "rollover_recommended": False, "error": (proc.stderr or proc.stdout).strip()[:160]}
        data = json.loads(proc.stdout)
        entries = data.get("result", {}).get("entries", [])
        messages_only = [e for e in entries if e.get("kind") == "message" or e.get("role") in {"user", "assistant"}]
        msg_count = len(messages_only)
        total_chars = sum(len(str(e.get("text") or "")) for e in entries)
        recommended = msg_count >= max_messages or total_chars >= max_chars
        return {
            "checked": True,
            "messages": msg_count,
            "chars": total_chars,
            "max_messages": max_messages,
            "max_chars": max_chars,
            "rollover_recommended": recommended,
        }
    except Exception as exc:
        return {"checked": False, "rollover_recommended": False, "error": str(exc)[:160]}


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(
        description="v3 Layer 1 Router: route analysis task into a Bot's single fixed Layer 2 Analysis chat."
    )
    parser.add_argument("--task", required=True)
    parser.add_argument("--context", default="")
    parser.add_argument("--bot", help="Bot name key in config.json -> analysis_chats (recommended).")
    parser.add_argument("--session", help="Explicit fixed Layer 2 analysis chat sessionId override.")
    parser.add_argument("--workspace", default="current")
    parser.add_argument("--force-account")
    parser.add_argument("--snapshot")
    parser.add_argument("--title")
    parser.add_argument("--config")
    parser.add_argument(
        "--new-chat",
        action="store_true",
        help="Force creating a brand-new fixed analysis chat instead of reusing the registered one.",
    )
    args = parser.parse_args()

    config = load_config(args.config)
    snapshot = run_collector(args.config)
    if args.snapshot:
        Path(args.snapshot).write_text(
            json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    route = snapshot["routing"]["decision"]
    selected = branch_spec(route, config)
    if args.force_account:
        main_account = config["neon"]["roles"]["main"]["account"]
        forced = next((
            entry for entry in snapshot["entries"]
            if entry["account"] == args.force_account
            and entry["window"] == "weekly"
            and entry["status"] == "ok"
            and (
                (entry["provider"] == "gpt-sol" and entry.get("plan") == "pro")
                or (entry["provider"] == "gemini-neon" and entry["account"] == main_account and entry.get("active"))
            )
        ), None)
        if forced is None:
            parser.error("强制账号必须是已核验的 GPT Pro 或当前选中的 Neon 20x")
        route = {**forced, "reason": "owner_forced_account"}
        snapshot["routing"]["decision"] = route
        selected = branch_spec(route, config)

    if selected is None:
        print(
            json.dumps(
                {
                    "launched": False,
                    "routed": False,
                    "status": route.get("status"),
                    "route": route,
                    "owner_decision_report": snapshot["routing"].get("owner_decision_report"),
                    "message": "没有符合条件的分析账号。第一层主聊天应给出强行使用或定时任务两个选项。",
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    agent, model, effort = selected
    default_title = config.get("analysis_rollover", {}).get("default_title", DEFAULT_ANALYSIS_BASE_TITLE)
    title = format_analysis_title(args.title or default_title, agent, model)

    # Resolve existing fixed Layer 2 session for this Bot unless --new-chat is explicitly requested.
    existing_session: str | None = None
    resolved_bot_id: str | None = None
    if not args.new_chat:
        if args.session:
            existing_session = args.session.strip()
        elif args.bot:
            existing_session, resolved_bot_id = resolve_existing_analysis_chat(
                args.bot, config, args.config
            )

    if existing_session:
        health = check_rollover_health(existing_session, config)
        prompt = analysis_prompt(
            args.task, snapshot, args.context, is_new_chat=False, bot_name=args.bot
        )
        cli_info = resolve_chat_model_cli(config)
        if cli_info.get("available"):
            current = inspect_chat(existing_session, config=config, cli_info=cli_info)
            needs_switch = (
                current.get("agent") != agent
                or current.get("model") != model
                or current.get("effort") != effort
            )
            if needs_switch:
                switched = switch_chat(
                    existing_session,
                    target_agent=agent,
                    target_model=model,
                    target_effort=effort,
                    text=prompt,
                    send_text_same_agent=True,
                    config=config,
                    cli_info=cli_info,
                )
                print(
                    json.dumps(
                        {
                            "launched": False,
                            "routed": True,
                            "reused_fixed_analysis_chat": True,
                            "switched": True,
                            "delivery_mode": "switch_chat_in_place",
                            "switch_mode": switched["mode"],
                            "sessionId": existing_session,
                            "bot": args.bot,
                            "agent": agent,
                            "model": model,
                            "effort": effort,
                            "route": route,
                            "rollover_health": health,
                            "switch": switched,
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
                return 0

        # Already on exact target agent/model/effort -> send task directly to fixed Layer 2 chat.
        delivery = deliver_analysis_prompt(
            prompt,
            existing_session,
            bot_name=args.bot,
            subject=handoff_subject(args.task),
        )
        print(
            json.dumps(
                {
                    "launched": False,
                    "routed": True,
                    "reused_fixed_analysis_chat": True,
                    "switched": False,
                    "sessionId": existing_session,
                    "bot": args.bot,
                    "agent": agent,
                    "model": model,
                    "effort": effort,
                    "route": route,
                    "rollover_health": health,
                    "delivery_mode": delivery["delivery_mode"],
                    "handoff_subject": delivery["handoff_subject"],
                    "send": delivery["send"],
                    "handoff": delivery["handoff"],
                    "handoff_error": delivery["handoff_error"],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    # First time (or explicit --new-chat): create the single fixed Layer 2 Analysis chat and register it.
    prompt = analysis_prompt(
        args.task, snapshot, args.context, is_new_chat=True, bot_name=args.bot
    )
    command = [
        resolve_orca_bin(),
        "agent",
        "launch",
        "--agent",
        agent,
        "--worktree",
        args.workspace,
        "--surface",
        "chat",
        "--model",
        model,
        "--effort",
        effort,
        "--prompt",
        prompt,
        "--json",
    ]
    launched = subprocess.run(
        command,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    launch = json.loads(launched.stdout)
    session_id = launch.get("result", {}).get("outcome", {}).get("sessionId")
    rename = None
    if session_id:
        renamed = subprocess.run(
            [resolve_orca_bin(), "chat", "rename", "--session", session_id, "--name", title, "--json"],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        rename = json.loads(renamed.stdout)
        if args.bot:
            bot_id = resolved_bot_id
            if not bot_id:
                bot_id = resolve_bot_identity(args.bot).get("bot_id")
            real_worktree = args.workspace
            if real_worktree == "current":
                agents_data = _orca_json_safe(["agent", "list"])
                for a in ((agents_data or {}).get("result", {}).get("agents", [])):
                    if a.get("orcaSessionId") == session_id and a.get("worktreeId"):
                        real_worktree = str(a["worktreeId"])
                        break
            update_analysis_chat_record(
                args.bot,
                {
                    **({"bot_id": bot_id} if bot_id else {}),
                    "session_id": session_id,
                    "title": title,
                    "worktree": real_worktree,
                    "updated_at": utc_now_iso(),
                },
                args.config,
            )

    print(
        json.dumps(
            {
                "launched": True,
                "routed": True,
                "reused_fixed_analysis_chat": False,
                "registered_bot": args.bot if (args.bot and session_id) else None,
                "sessionId": session_id,
                "agent": agent,
                "model": model,
                "effort": effort,
                "title": title,
                "route": route,
                "rename": rename,
                "launch": launch,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
