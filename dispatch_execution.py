#!/usr/bin/env python3
"""v3 Layer 3 Execution Launcher: spawn supervised Orca `[工作者]` child workers (`orca orchestration worker-start`).

- Default choice is `dsh` (DeepSeek V4.1 Flash, high).
- `helium` checks Neon AGY quota eligibility before launch.
- `self-neon` / `self-sol` require `--owner-approved` (when owner explicitly authorizes the expensive
  model to execute work itself, it STILL runs as an isolated Layer 3 `[工作者]` child worker that
  auto-closes 2 minutes after finishing, keeping the fixed Layer 2 Analysis chat spotless).
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from quota_router import CONFIG_PATH, load_config, resolve_orca_bin


OWNER_APPROVED_CHOICES = frozenset({"self-neon", "self-sol"})
COMPLEXITY_LEVELS = ("low", "medium", "high")
EXECUTION_CHOICES = ("dsh", "lite", "free", "helium", "auto", "self-neon", "self-sol")
EXECUTION_DEFAULTS = {
    "dsh": ("dsh", "nas/group/deepseek-v4-1-flash", "high"),
    "lite": ("dsh", "nas/group/lite", "high"),
    "free": ("dsh", "nas/group/free", "default"),
    "helium": ("antigravity", "gemini-helium", "medium"),
    "self-neon": ("antigravity", "gemini-4-neon", "high"),
    "self-sol": ("codex", "nas/group/gpt-6-2-sol", "medium"),
}


def resolve_auto_choice(
    snapshot: dict[str, Any] | None,
    *,
    complexity: str = "medium",
) -> tuple[str, dict[str, Any]]:
    """``--choice auto``：按实时 budget_tier 与 complexity 选执行档位（low->lite / medium->dsh / high->dsh+helium 提示）。"""
    level = str(complexity or "medium").strip().lower()
    if level not in COMPLEXITY_LEVELS:
        level = "medium"
    routing = (snapshot or {}).get("routing") or {}
    decision = routing.get("decision") or {}
    dynamic_budget = routing.get("dynamic_budget") or {}
    provider = decision.get("provider")
    tiers: dict[str, Any] = {}
    for key in ("gemini-neon", "gpt-sol"):
        row = dynamic_budget.get(key)
        if isinstance(row, dict):
            tiers[key] = row.get("budget_tier")
    provider_tier = tiers.get(provider) if provider else None
    info: dict[str, Any] = {
        "complexity": level,
        "provider": provider,
        "provider_budget_tier": provider_tier,
        "budget_tiers": tiers,
        "helium_available": False,
        "hint": None,
    }

    if level == "low":
        choice, reason = "lite", "complexity_low_free_lite"
    elif level == "high":
        choice, reason = "dsh", "complexity_high_default_dsh"
        helium_ok, _ = execution_choice_allowed("helium", snapshot)
        if helium_ok:
            info["helium_available"] = True
            info["hint"] = "helium 可用：如需更高质量，可显式 --choice helium（共享 Neon 可用 AGY 额度）"
    else:
        budget_exhausted = provider in (None, "none") or provider_tier == "exhausted"
        if budget_exhausted:
            choice, reason = "lite", "budget_exhausted_fallback_free_lite"
        else:
            choice, reason = "dsh", "complexity_medium_default_dsh"

    info["choice"] = choice
    info["reason"] = reason
    return choice, info


def execution_choice_allowed(
    choice: str,
    snapshot: dict[str, Any] | None,
    *,
    owner_approved: bool = False,
) -> tuple[bool, str]:
    if choice in OWNER_APPROVED_CHOICES and not owner_approved:
        return False, f"{choice}_requires_explicit_owner_approval"
    if choice == "helium":
        decision = (snapshot or {}).get("routing", {}).get("decision", {})
        if decision.get("provider") == "gemini-neon":
            return True, "helium_shares_neon_eligible_agy_quota"
        return False, "helium_requires_neon_eligible_agy_quota"
    if choice == "self-neon":
        return True, "owner_approved_self_neon_worker"
    if choice == "self-sol":
        return True, "owner_approved_self_sol_worker"
    return True, "execution_choice_allowed"


def read_quota_snapshot(config_path: str) -> dict[str, Any]:
    collector = Path(__file__).resolve().with_name("collect_quota.py")
    result = subprocess.run(
        [sys.executable, str(collector), "--config", config_path],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
    )
    return json.loads(result.stdout)


def build_worker_spec(title: str, task: str, handoff: str, choice: str) -> str:
    role_note = (
        f"你是主人明确授权的第三层自干 `[工作者]`（{choice}），负责在隔离工作会话里完成以下已批准工作。"
        if choice in OWNER_APPROVED_CHOICES
        else "你是第三层执行 `[工作者]`，只负责落地已批准的具体工作，完成后自动回报并关闭归档。"
    )
    return f"""任务名称：{title}

{role_note}

原始任务：
{task}

分析与执行交接：
{handoff}

执行要求：
- 先核对工作区和执行前状态。
- 只完成交接中明确的具体工作，不偏题重做上层分析。
- 实测验证改动，记录修改文件、命令结果、验证结果和未完成项。
- 遇到权限、额度或环境阻塞时停止当前动作并回报，不自行改路由。
- 完成后把结构化结果回报派发方（第二层分析聊天或第一层主聊天）。
"""


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(
        description="Launch a Layer 3 supervised `[工作者]` worker via `orca orchestration worker-start`."
    )
    parser.add_argument("--task", required=True)
    parser.add_argument("--handoff", required=True, help="Concrete execution plan from Layer 2 (or simple task from Layer 1).")
    parser.add_argument("--workspace", default="current", help="Worktree selector (default: current bot/workspace).")
    parser.add_argument("--config", default=str(CONFIG_PATH))
    parser.add_argument(
        "--choice",
        choices=EXECUTION_CHOICES,
        help="Execution model choice (defaults to config.json -> dsh).",
    )
    parser.add_argument(
        "--complexity",
        choices=COMPLEXITY_LEVELS,
        default="medium",
        help="Task complexity for --choice auto: low->lite / medium->dsh / high->dsh(+helium hint).",
    )
    parser.add_argument("--owner-approved", action="store_true", help="Required for self-neon / self-sol.")
    parser.add_argument("--model")
    parser.add_argument("--effort")
    parser.add_argument("--title")
    parser.add_argument("--item", help="Optional Orca bot item number to link.")
    parser.add_argument("--keep-open", action="store_true", help="Keep worker open instead of auto-closing 2m after completion.")
    args = parser.parse_args()

    config = load_config(args.config)
    execution = config.get("diy", {}).get("layers", {}).get("execution", {})
    choice = args.choice or execution.get("default_choice") or "dsh"

    snapshot = read_quota_snapshot(args.config) if choice in ("helium", "auto") else None
    auto_info: dict[str, Any] | None = None
    if choice == "auto":
        choice, auto_info = resolve_auto_choice(snapshot, complexity=args.complexity)

    allowed, reason = execution_choice_allowed(
        choice,
        snapshot,
        owner_approved=args.owner_approved,
    )
    if not allowed:
        raise SystemExit(f"执行选项不可用: {reason}")

    selected = execution.get("choices", {}).get(choice, {})
    defaults = EXECUTION_DEFAULTS[choice]
    agent = selected.get("agent", defaults[0])
    model = args.model or selected.get("model", defaults[1])
    effort = args.effort or selected.get("effort", defaults[2])
    title = args.title or args.task.splitlines()[0][:100]
    spec = build_worker_spec(title, args.task, args.handoff, choice)

    command = [
        resolve_orca_bin(),
        "orchestration",
        "worker-start",
        "--worktree",
        args.workspace,
        "--agent",
        agent,
        "--model",
        model,
        "--effort",
        effort,
        "--task-title",
        title,
        "--spec",
        spec,
        "--json",
    ]
    if args.item:
        command.extend(["--item", str(args.item)])
    if args.keep_open:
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
    worker = json.loads(result.stdout)
    print(
        json.dumps(
            {
                "launched": True,
                "surface": "supervised_worker",
                "auto_close_after_done": not args.keep_open,
                "choice": choice,
                "complexity": args.complexity,
                "auto_resolution": auto_info,
                "agent": agent,
                "model": model,
                "effort": effort,
                "title": title,
                "quota_check": reason,
                "worker": worker,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
