#!/usr/bin/env python3
"""v3 Review Launcher.

Two explicit, owner-triggered review surfaces (both run as supervised Layer 3 `[工作者]`):

1. 双/三方会审（Carbon / Astra 6.3 / Opus）: `--mode bilateral|trilateral|single [--reviewer carbon|astra|opus]`
2. 按需轻量只读盲审 `@verifier`: `--reviewer dsh|free --task "<验收目标>" --context "<改动文件、测试与验收清单>"`（旧 `--reviewer lite` 自动兼容映射到 `free`）

铁律（Win 事项 433 · 方案 2）：**凡会耗 Token 的 `@verifier` 盲审默认绝不自动触发** —— 只能由主人
明确手动点名，或在「改线上配置 / 核心代码 / 复杂脚本」等高危交付时由上层**建议**主人触发；
`dispatch_execution.py` 不做任何自动阻塞式会审，本脚本也不会被任何自动路径调用。
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from typing import Any

from quota_router import CONFIG_PATH, load_config, resolve_orca_bin


BLIND_REVIEWER_CHOICES = ("dsh", "free")
BLIND_REVIEWER_ALIASES = {"lite": "free"}
BLIND_REVIEWER_DEFAULTS = {
    "dsh": ("dsh", "nas/group/deepseek-v4-1-flash", "high"),
    "free": ("dsh", "nas/group/free", "high"),
}
BLIND_REVIEW_LABELS = {
    "dsh": "轻量只读盲审（dsh · DeepSeek V4.1 Flash · high）",
    "free": "轻量只读盲审（free · 免费轮询池 · high）",
}
PANEL_REVIEWER_NAMES = {"carbon": "Carbon", "astra": "Astra 6.3", "opus": "Opus"}
OPUS_BACKEND_CHOICES = ("claude", "agy")
CLAUDE_OPUS_DEFAULT = {
    "name": "Opus",
    "agent": "claude",
    "model": "claude-opus-5-6",
    "effort": "high",
}
AGY_OPUS_DEFAULT = {
    "name": "Opus",
    "agent": "antigravity",
    "model": "claude-opus-5-5",
    "effort": "high",
}


def resolve_opus_reviewer(
    config: dict[str, Any] | None,
    opus_backend: str | None,
) -> dict[str, Any]:
    """Resolve the Opus seat for an explicit `--opus-backend claude|agy` override."""
    cfg = config or {}
    if opus_backend == "claude":
        selected = (
            cfg.get("diy", {})
            .get("layers", {})
            .get("analysis", {})
            .get("choices", {})
            .get("claude")
        )
        selected = selected if isinstance(selected, dict) else {}
        return {
            "name": "Opus",
            "agent": selected.get("agent") or CLAUDE_OPUS_DEFAULT["agent"],
            "model": selected.get("model") or CLAUDE_OPUS_DEFAULT["model"],
            "effort": selected.get("effort") or CLAUDE_OPUS_DEFAULT["effort"],
            "opus_backend": "claude",
        }
    if opus_backend == "agy":
        all_reviewers = (
            cfg.get("diy", {})
            .get("layers", {})
            .get("reviews", {})
            .get("trilateral", {})
            .get("reviewers", [])
        )
        for item in all_reviewers:
            if (
                isinstance(item, dict)
                and item.get("name") == "Opus"
                and item.get("agent") == "antigravity"
            ):
                return {
                    "name": "Opus",
                    "agent": item.get("agent") or AGY_OPUS_DEFAULT["agent"],
                    "model": item.get("model") or AGY_OPUS_DEFAULT["model"],
                    "effort": item.get("effort") or AGY_OPUS_DEFAULT["effort"],
                    "opus_backend": "agy",
                }
        return {**AGY_OPUS_DEFAULT, "opus_backend": "agy"}
    raise ValueError(f"未知 Opus 底座: {opus_backend}（仅 {' / '.join(OPUS_BACKEND_CHOICES)}）")


def apply_opus_backend(
    reviewers: list[dict[str, Any]],
    config: dict[str, Any] | None,
    opus_backend: str | None,
) -> list[dict[str, Any]]:
    """Replace Opus seat(s) only when `--opus-backend` is explicitly passed."""
    if not opus_backend:
        return reviewers
    replacement = resolve_opus_reviewer(config, opus_backend)
    return [
        dict(replacement) if item.get("name") == "Opus" else item
        for item in reviewers
    ]


def _worker_start_command(
    *,
    agent: str,
    model: str,
    effort: str,
    task_title: str,
    spec: str,
    workspace: str,
    keep_open: bool = False,
) -> list[str]:
    command = [
        resolve_orca_bin(),
        "orchestration",
        "worker-start",
        "--worktree",
        workspace,
        "--agent",
        agent,
        "--model",
        model,
        "--effort",
        effort,
        "--task-title",
        task_title,
        "--spec",
        spec,
        "--json",
    ]
    if keep_open:
        command.append("--keep-open")
    return command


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
    command = _worker_start_command(
        agent=reviewer["agent"],
        model=reviewer["model"],
        effort=reviewer["effort"],
        task_title=task_title,
        spec=spec,
        workspace=workspace,
        keep_open=keep_open,
    )
    result = subprocess.run(
        command,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=90,
    )
    payload = {
        "name": reviewer["name"],
        "agent": reviewer["agent"],
        "model": reviewer["model"],
        "effort": reviewer["effort"],
        "task_title": task_title,
        "surface": "supervised_worker",
        "worker": json.loads(result.stdout),
    }
    if reviewer.get("opus_backend"):
        payload["opus_backend"] = reviewer["opus_backend"]
    return payload


def blind_reviewer(key: str, config: dict[str, Any] | None = None) -> dict[str, Any]:
    """Resolve the lightweight read-only blind reviewer (`dsh` / `free`; legacy `lite` maps to `free`)."""
    normalized = str(key or "").strip().lower()
    normalized = BLIND_REVIEWER_ALIASES.get(normalized, normalized)
    if normalized not in BLIND_REVIEWER_CHOICES:
        raise ValueError(f"未知盲审档位: {key}（仅 {' / '.join(BLIND_REVIEWER_CHOICES)}）")
    execution_choices = (
        (config or {}).get("diy", {}).get("layers", {}).get("execution", {}).get("choices", {})
    )
    selected = execution_choices.get(normalized) if isinstance(execution_choices, dict) else None
    selected = selected if isinstance(selected, dict) else {}
    agent, model, effort = BLIND_REVIEWER_DEFAULTS[normalized]
    return {
        "key": normalized,
        "name": f"Blind-{normalized.upper()}",
        "agent": selected.get("agent") or agent,
        "model": selected.get("model") or model,
        "effort": effort,
    }


def build_blind_spec(reviewer: dict[str, Any], task: str, context: str) -> str:
    """Strictly read-only blind-review spec (`VERDICT: PASS | FAIL` + defect list, 2m auto-close)."""
    return f"""你是**只读盲审**第三层 `[工作者]`（按需轻量 `@verifier` · {reviewer['key']}）。

【铁律：严格只读盲审，违反即无效】
1. **绝对只读**：不修改、不新建、不删除任何业务代码/配置/文件，不 `git add/commit/push`，不碰线上环境与额度路由；只允许读文件与跑只读验证命令。
2. **不继承作者偏见**：作者/派发方写的说明只是待核对的声明，不是结论；一律以工作区真实 `git diff`、改动文件与你自己复跑的命令输出为准。
3. **并行轻审禁跑全量测试**：与云端 CI / Draft PR 并行执行时，**严禁重跑全量测试套件**（只读 `git diff` / 改动文件 / 关键边界条件与风险检查，必要时仅跑 `<=10s` 单点冒烟或依赖 CI 结果），大幅降低等待时间与 Token 消耗。

验收目标：
{task}

改动范围 / 测试命令 / 验收清单：
{context or "无"}

必做步骤：
- 读出本次改动的真实 diff（`git diff` / `git status`）与相关文件，重点检查边界条件、异常处理、隐私/安全与兼容性风险；
- 若与云端 CI / Draft PR 并行，跳过全仓测试（依赖 CI 结果），仅在必要时执行 `<=10s` 单点冒烟并记录真实输出；非并行且明确要求时再复跑 context 指定的轻量验证命令；
- 逐条对照验收清单核查，每条给 PASS / FAIL + 证据（文件:行号 或 命令输出）。

输出格式（精简结构化，直接交回派发方）：
VERDICT: PASS | FAIL
缺陷清单：
- [严重度 P0/P1/P2] 文件:行 —— 问题描述 —— 复现或证据 —— 建议修法
（没有缺陷就写「无」，并附你检查过的 diff 范围与验证/CI 状态摘要）

完成后把结论交回派发方，结束后 2 分钟自动关闭归档。
"""


def launch_blind_reviewer(
    reviewer: dict[str, Any],
    task: str,
    context: str,
    workspace: str,
    title: str,
    *,
    keep_open: bool = False,
) -> dict[str, Any]:
    spec = build_blind_spec(reviewer, task, context)
    task_title = f"盲审[{reviewer['key']}] · {title}"[:100]
    command = _worker_start_command(
        agent=reviewer["agent"],
        model=reviewer["model"],
        effort=reviewer["effort"],
        task_title=task_title,
        spec=spec,
        workspace=workspace,
        keep_open=keep_open,
    )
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
        "reviewer": reviewer["key"],
        "agent": reviewer["agent"],
        "model": reviewer["model"],
        "effort": reviewer["effort"],
        "task_title": task_title,
        "surface": "supervised_worker",
        "read_only": True,
        "worker": json.loads(result.stdout),
    }


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(
        description=(
            "Launch an explicit model review panel as supervised workers, "
            "or an on-demand lightweight read-only blind review (`--reviewer dsh|free`)."
        )
    )
    parser.add_argument(
        "--mode",
        choices=("bilateral", "trilateral", "single"),
        help="会审模式（Carbon/Astra/Opus）。轻量只读盲审改用 --reviewer dsh|free，不需要 --mode。",
    )
    parser.add_argument(
        "--reviewer",
        choices=("carbon", "astra", "opus", *BLIND_REVIEWER_CHOICES, *BLIND_REVIEWER_ALIASES),
        help=(
            "会审成员（配 --mode single）或轻量只读盲审档位：`dsh`（DeepSeek V4.1 Flash · high）/ "
            "`free`（免费轮询池 · high；旧 `lite` 自动映射 `free`）。铁律：盲审会耗 Token，默认绝不自动触发，"
            "只能主人手动点名或上层在高危交付时建议主人触发。"
        ),
    )
    parser.add_argument(
        "--opus-backend",
        choices=OPUS_BACKEND_CHOICES,
        default=None,
        help=(
            "显式指定本轮会审/单人评审的 Opus 底座：`claude`（Claude Code · claude-opus-5-6 · high，"
            "读 config.json -> diy.layers.analysis.choices.claude）或 `agy`（Antigravity · claude-opus-5-5 · high）。"
            "不传则 100%% 沿用既有配置。"
        ),
    )
    parser.add_argument("--task", required=True)
    parser.add_argument("--context", default="")
    parser.add_argument("--workspace", default="current")
    parser.add_argument("--title")
    parser.add_argument("--config", default=str(CONFIG_PATH))
    parser.add_argument("--keep-open", action="store_true")
    args = parser.parse_args()

    config = load_config(args.config)
    title = args.title or args.task.splitlines()[0][:100]

    if args.reviewer in BLIND_REVIEWER_CHOICES or args.reviewer in BLIND_REVIEWER_ALIASES:
        if args.mode:
            parser.error("--reviewer dsh|free 是轻量只读盲审模式，请勿与 --mode 同时使用")
        reviewer = blind_reviewer(args.reviewer, config)
        launch = launch_blind_reviewer(
            reviewer,
            args.task,
            args.context,
            args.workspace,
            title,
            keep_open=args.keep_open,
        )
        print(
            json.dumps(
                {
                    "mode": "blind",
                    "reviewer": reviewer["key"],
                    "label": BLIND_REVIEW_LABELS[reviewer["key"]],
                    "title": title,
                    "surface": "supervised_worker",
                    "read_only": True,
                    "token_cost": "low",
                    "auto_close_after_done": not args.keep_open,
                    "auto_close_after_minutes": 2,
                    "trigger": "explicit_manual",
                    "note": (
                        "铁律：@verifier 盲审会耗 Token，默认绝不自动触发 —— 仅由主人手动点名，"
                        "或在改线上配置/核心代码/复杂脚本等高危交付时由上层建议主人触发。"
                    ),
                    "reviewers": [launch],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if not args.mode:
        parser.error("必须指定 --mode bilateral|trilateral|single，或使用 --reviewer dsh|free 轻量只读盲审")

    review = config.get("diy", {}).get("layers", {}).get("reviews", {}).get(args.mode)
    if args.mode == "single":
        all_reviewers = config.get("diy", {}).get("layers", {}).get("reviews", {}).get("trilateral", {}).get("reviewers", [])
        reviewer_name = PANEL_REVIEWER_NAMES.get(args.reviewer or "")
        reviewers = [reviewer for reviewer in all_reviewers if reviewer.get("name") == reviewer_name]
        if args.reviewer == "opus" and args.opus_backend:
            reviewers = [resolve_opus_reviewer(config, args.opus_backend)]
        review = {"label": f"单独使用 {reviewer_name}", "reviewers": reviewers}
    if not review or not review.get("reviewers"):
        raise SystemExit(f"未配置会审模式: {args.mode}")

    selected_reviewers = apply_opus_backend(
        list(review.get("reviewers", [])),
        config,
        args.opus_backend,
    )
    launches = [
        launch_reviewer(
            reviewer,
            args.task,
            args.context,
            args.workspace,
            title,
            keep_open=args.keep_open,
        )
        for reviewer in selected_reviewers
    ]
    output = {
        "mode": args.mode,
        "label": review.get("label"),
        "title": title,
        "surface": "supervised_worker",
        "auto_close_after_done": not args.keep_open,
        "reviewers": launches,
    }
    if args.opus_backend:
        output["opus_backend"] = args.opus_backend
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
