#!/usr/bin/env python3
"""v3 Special Worker Launcher: launch owner-requested `pjdsh`/`pjpi` as `[工作者]` child workers."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from typing import Any

from quota_router import CONFIG_PATH, load_config, resolve_orca_bin


def worker_spec(worker: str, config: dict[str, Any]) -> dict[str, Any]:
    workers = (
        config.get("diy", {})
        .get("layers", {})
        .get("special_workers", {})
        .get("choices", {})
    )
    selected = workers.get(worker)
    if not isinstance(selected, dict):
        raise ValueError(f"未配置特殊 Worker: {worker}")
    required = ("prompt_id", "agent", "model", "effort")
    missing = [key for key in required if not selected.get(key)]
    if missing:
        raise ValueError(f"特殊 Worker {worker} 缺少配置: {', '.join(missing)}")
    return selected


def build_prompt(selected: dict[str, Any], task: str, context: str) -> str:
    return f"""你是特殊指定 Worker {selected['prompt_id']}（第三层 `[工作者]`）。

Worker 提示词配置标识：
{selected['prompt_id']}

模型入口：
{selected['display']}

请完成主人明确指定的任务。先核对工作区和已有上下文，再给出分析、计划或执行结果。
只处理本任务范围内的工作，不自动调用 Neon、Sol、Carbon、Astra 6.3 或 Opus，也不自动切换到其他 Worker。

原始任务：
{task}

已有上下文：
{context or "无"}

推理强度：
{selected['effort']}

完成后返回结论、实际改动、验证结果和未完成项，结束后自动关闭归档。
"""


def launch_worker(
    worker: str,
    task: str,
    context: str,
    workspace: str,
    config: dict[str, Any],
    *,
    title: str | None = None,
    keep_open: bool = False,
) -> dict[str, Any]:
    selected = worker_spec(worker, config)
    task_title = title or task.splitlines()[0][:100]
    command = [
        resolve_orca_bin(),
        "orchestration",
        "worker-start",
        "--worktree",
        workspace,
        "--agent",
        selected["agent"],
        "--model",
        selected["model"],
        "--effort",
        selected["effort"],
        "--task-title",
        task_title,
        "--spec",
        build_prompt(selected, task, context),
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
        "worker": worker,
        "prompt_id": selected["prompt_id"],
        "agent": selected["agent"],
        "model": selected["model"],
        "effort": selected["effort"],
        "display": selected.get("display"),
        "title": task_title,
        "surface": "supervised_worker",
        "auto_close_after_done": not keep_open,
        "launch": json.loads(result.stdout),
    }


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(
        description="Create a specially selected DeepSeek Armor `[工作者]` child worker."
    )
    parser.add_argument("--worker", choices=("pjdsh", "pjpi"), required=True)
    parser.add_argument("--task", required=True)
    parser.add_argument("--context", default="")
    parser.add_argument("--workspace", default="current")
    parser.add_argument("--config", default=str(CONFIG_PATH))
    parser.add_argument("--title")
    parser.add_argument("--keep-open", action="store_true")
    args = parser.parse_args()
    config = load_config(args.config)
    result = launch_worker(
        args.worker,
        args.task,
        args.context,
        args.workspace,
        config,
        title=args.title,
        keep_open=args.keep_open,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
