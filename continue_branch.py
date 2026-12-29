#!/usr/bin/env python3
"""Continue a quota-limited task: in-place chat switch first, new branch fallback."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from dispatch_branch import branch_spec, run_collector
from quota_router import load_config, resolve_orca_bin
from switch_chat import inspect_chat, resolve_chat_model_cli, switch_chat


def load_progress(path: str | None, inline: str) -> str:
    if path:
        return Path(path).read_text(encoding="utf-8")
    return inline


def _build_in_place_text(task: str, progress: str, route: dict[str, Any]) -> str:
    parts = [
        f"任务名称：{task.splitlines()[0][:100]}",
        "上一轮因额度或模型受限中断，现已按实时额度原地切换继续本会话。",
        f"新路由：{route.get('provider')} / {route.get('account')}（周余量 {route.get('remaining_percent')}%）",
    ]
    if progress.strip():
        parts.append(f"补充进度：\n{progress.strip()}")
    parts.append("请承接本会话已有上下文，先核对工作区现状，只处理未完成部分，不重复已完成项。")
    return "\n\n".join(parts)


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(
        description="Continue a task after quota exhaustion (in-place switch first, new branch fallback)."
    )
    parser.add_argument("--task", required=True)
    parser.add_argument("--progress-file")
    parser.add_argument("--progress", default="")
    parser.add_argument("--workspace", default="active")
    parser.add_argument("--old-session")
    parser.add_argument("--title")
    parser.add_argument("--config")
    parser.add_argument("--preserve-model", action="store_true", help="Keep the old chat's agent, model and effort on rollover.")
    parser.add_argument(
        "--mode",
        choices=("in-place", "new-branch"),
        default="in-place",
        help="Default in-place switches --old-session directly when supported; new-branch always launches a fresh chat.",
    )
    parser.add_argument(
        "--no-fallback",
        action="store_true",
        help="Do not fall back to launching a new branch if in-place switching fails.",
    )
    args = parser.parse_args()

    config = load_config(args.config)
    if args.preserve_model:
        if args.mode != "new-branch" or not args.old_session:
            parser.error("--preserve-model requires --mode new-branch and --old-session")
        current = inspect_chat(args.old_session, config=config)
        selected = (current.get("agent"), current.get("model"), current.get("effort"))
        if not all(selected):
            raise SystemExit("无法核实原会话的底座、模型和 effort，暂缓换卷。")
        route = {"status": "original_model_preserved", "agent": selected[0], "model": selected[1], "effort": selected[2]}
    else:
        snapshot = run_collector(args.config)
        route = snapshot["routing"]["decision"]
        selected = branch_spec(route, config)
    progress = load_progress(args.progress_file, args.progress)
    handoff = {
        "original_task": args.task,
        "previous_session": args.old_session,
        "completed_and_remaining": progress,
        "new_quota_snapshot": route,
        "instruction": "继续未完成部分，先复核工作区，不重复已完成项。",
    }

    if selected is None:
        print(
            json.dumps(
                {
                    "launched": False,
                    "switched": False,
                    "status": route.get("status"),
                    "handoff": handoff,
                    "owner_decision_report": snapshot["routing"].get("owner_decision_report"),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    agent, model, effort = selected
    title = args.title or args.task.splitlines()[0][:100]

    # v2 default: in-place switch on the existing session whenever possible.
    in_place_error: str | None = None
    if args.mode == "in-place" and args.old_session:
        cli_info = resolve_chat_model_cli(config)
        if cli_info.get("available"):
            try:
                switched = switch_chat(
                    args.old_session,
                    target_agent=agent,
                    target_model=model,
                    target_effort=effort,
                    text=_build_in_place_text(args.task, progress, route),
                    send_text_same_agent=True,
                    config=config,
                    cli_info=cli_info,
                )
                print(
                    json.dumps(
                        {
                            "launched": False,
                            "switched": True,
                            "mode": switched["mode"],
                            "sessionId": args.old_session,
                            "agent": agent,
                            "model": model,
                            "effort": effort,
                            "title": title,
                            "handoff": handoff,
                            "switch": switched,
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
                return 0
            except Exception as exc:
                in_place_error = str(exc)
                allow_fallback = (
                    not args.no_fallback
                    and bool(config.get("chat_switch", {}).get("fallback_to_new_branch", True))
                )
                if not allow_fallback:
                    raise
        else:
            in_place_error = cli_info.get("reason") or "chat_model_cli_unavailable"
            if args.no_fallback:
                raise SystemExit(f"原地切换不可用且已禁用新开分支兜底: {in_place_error}")

    prompt = f"""任务名称：{title}

原会话已换卷，继续使用原底座、模型和 effort。请按交接内容续接，保留工作区和已完成事项，遇到模型硬错误时提醒主人。

{json.dumps(handoff, ensure_ascii=False, indent=2)}
""" if args.preserve_model else f"""任务名称：{title}

这是一个额度耗尽后的续接分支（兜底新建）。

请根据以下交接内容继续任务：

{json.dumps(handoff, ensure_ascii=False, indent=2)}

规则：
- 先读取并核对工作区现状，再处理剩余事项。
- 分析完成后，优先在当前会话原地切换执行模型（`dispatch_execution.py --session <当前会话ID> --choice dsh|helium`）；仅需并发隔离时才新开第三层分支。
- 双方会审使用 `dispatch_review.py --mode bilateral`，三方会审使用 `dispatch_review.py --mode trilateral`。
- 单独指定模型时使用 `dispatch_review.py --mode single --reviewer carbon|astra|opus`。
- 如果本分支再次额度耗尽，优先使用 `switch_chat.py rescue --session <当前会话ID>` 原地切换可用模型。
- 不调用 Astra、Carbon、Opus，除非主人明确指定或要求会审。
- 旧聊天保留为审计上下文，不声称已删除。
- 完成后把结果回报原主聊天。
"""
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
    print(
        json.dumps(
            {
                "launched": True,
                "switched": False,
                "mode": "new_branch_fallback" if in_place_error else "new_branch",
                "in_place_fallback_reason": in_place_error,
                "agent": agent,
                "model": model,
                "effort": effort,
                "title": title,
                "handoff": handoff,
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
