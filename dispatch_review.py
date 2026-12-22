#!/usr/bin/env python3
"""v3 Review Launcher: launch explicit bilateral/trilateral/single reviewers as `[工作者]` child workers."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from typing import Any

from quota_router import CONFIG_PATH, load_config, resolve_orca_bin


def launch_reviewer(
    reviewer: dict[str, Any],
    task: str,
    context: str,
    workspace: str,
    title: str,
    *,
    keep_open: bool = False,
) -> dict[str, Any]:
    spec = f"""你是会审成员 {reviewer['name']}（第三层隔离会审工作者）。

请独立分析下面的问题，只输出审查意见、关键依据、风险和建议，不执行修改。

任务：
{task}

已有上下文：
{context or "无"}

推理强度：
{reviewer['effort']}

请避免调用其他审查模型，不要执行外部操作。完成后把意见交回派发方，结束后自动关闭归档。
"""
    task_title = f"会审[{reviewer['name']}] · {title}"[:100]
    command = [
        resolve_orca_bin(),
        "orchestration",
        "worker-start",
        "--worktree",
        workspace,
        "--agent",
        reviewer["agent"],
        "--model",
        reviewer["model"],
        "--effort",
        reviewer["effort"],
        "--task-title",
        task_title,
        "--spec",
        spec,
        "--json",
    ]
    if keep_open:
        command.append("--keep-open")
    result = subprocess.run(
        command,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=90,
    )
    return {
        "name": reviewer["name"],
        "agent": reviewer["agent"],
        "model": reviewer["model"],
        "effort": reviewer["effort"],
        "task_title": task_title,
        "surface": "supervised_worker",
        "worker": json.loads(result.stdout),
    }


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="Launch an explicit model review panel as supervised workers.")
    parser.add_argument("--mode", choices=("bilateral", "trilateral", "single"), required=True)
    parser.add_argument("--reviewer", choices=("carbon", "astra", "opus"))
    parser.add_argument("--task", required=True)
    parser.add_argument("--context", default="")
    parser.add_argument("--workspace", default="current")
    parser.add_argument("--title")
    parser.add_argument("--config", default=str(CONFIG_PATH))
    parser.add_argument("--keep-open", action="store_true")
    args = parser.parse_args()

    config = load_config(args.config)
    review = config.get("diy", {}).get("layers", {}).get("reviews", {}).get(args.mode)
    if args.mode == "single":
        all_reviewers = config.get("diy", {}).get("layers", {}).get("reviews", {}).get("trilateral", {}).get("reviewers", [])
        names = {"carbon": "Carbon", "astra": "Astra 6.3", "opus": "Opus"}
        reviewer_name = names.get(args.reviewer or "")
        reviewers = [reviewer for reviewer in all_reviewers if reviewer.get("name") == reviewer_name]
        review = {"label": f"单独使用 {reviewer_name}", "reviewers": reviewers}
    if not review or not review.get("reviewers"):
        raise SystemExit(f"未配置会审模式: {args.mode}")

    title = args.title or args.task.splitlines()[0][:100]
    launches = [
        launch_reviewer(
            reviewer,
            args.task,
            args.context,
            args.workspace,
            title,
            keep_open=args.keep_open,
        )
        for reviewer in review.get("reviewers", [])
    ]
    print(
        json.dumps(
            {
                "mode": args.mode,
                "label": review.get("label"),
                "title": title,
                "surface": "supervised_worker",
                "auto_close_after_done": not args.keep_open,
                "reviewers": launches,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
