#!/usr/bin/env python3
"""v3 Layer 3 Execution Launcher: spawn supervised Orca `[工作者]` child workers (`orca orchestration worker-start`).

- Default choice is `auto` (intelligently routes low->free, medium/high->helium when Neon is abundant to save wb2api credits, fallback dsh low/high; `group/lite` retired).
- `helium` checks Neon AGY quota eligibility before launch.
- `self-neon` / `self-sol` require `--owner-approved` (when owner explicitly authorizes the expensive
  model to execute work itself, it STILL runs as an isolated Layer 3 `[工作者]` child worker that
  auto-closes 2 minutes after finishing, keeping the fixed Layer 2 Analysis chat spotless).
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from quota_router import CONFIG_PATH, load_config, resolve_orca_bin


OWNER_APPROVED_CHOICES = frozenset({"self-neon", "self-sol"})
COMPLEXITY_LEVELS = ("low", "medium", "high")
EXECUTION_CHOICES = ("dsh", "free", "lite", "helium", "auto", "self-neon", "self-sol")
EXECUTION_DEFAULTS = {
    "dsh": ("dsh", "nas/group/deepseek-v4-1-flash", "low"),
    "free": ("dsh", "nas/group/free", "default"),
    "lite": ("dsh", "nas/group/free", "default"),  # retired alias -> free
    "helium": ("antigravity", "gemini-helium", "medium"),
    "self-neon": ("antigravity", "gemini-4-neon", "high"),
    "self-sol": ("codex", "nas/group/gpt-6-2-sol", "medium"),
}

DEFAULT_EXECUTION_ROUTING: dict[str, Any] = {
    "prefer_helium_for_medium": True,
    "redirect_dsh_to_helium": False,
    "prefer_helium_when_neon_weekly_min_percent": 30.0,
    "prefer_helium_when_neon_5h_min_percent": 10.0,
    "prefer_helium_before_reset_hours": 48.0,
    "prefer_helium_before_reset_min_weekly_percent": 15.0,
    "prefer_helium_when_wb2api_below_percent": 30.0,
    "snapshot_cache_max_age_minutes": 20,
}

DSH_ONLY_EFFORTS = frozenset({"max", "default"})
AGENT_ALLOWED_EFFORTS: dict[str, tuple[str, ...]] = {
    "dsh": ("default", "low", "high", "max"),
    "antigravity": ("low", "medium", "high", "xhigh"),
    "codex": ("low", "medium", "high", "xhigh"),
}


def normalize_effort_for_agent(agent: str | None, effort: str | None, fallback: str) -> str:
    """Normalize an effort value so we never pass an unsupported effort to dsh/antigravity/codex."""
    a = (agent or "").strip().lower()
    e = (effort or "").strip().lower()
    fb = (fallback or "").strip().lower()

    allowed = AGENT_ALLOWED_EFFORTS.get(a)
    if not allowed:
        return e or fb or "medium"

    if not e:
        e = fb

    if a == "dsh":
        if e == "medium":
            return "low"
        if e == "xhigh":
            return "high"
        if e in allowed:
            return e
        if fb == "medium":
            return "low"
        if fb == "xhigh":
            return "high"
        return fb if fb in allowed else "low"

    if a == "antigravity":
        if e in ("default", "max"):
            return fb if fb in allowed else "medium"
        if e in allowed:
            return e
        return fb if fb in allowed else "medium"

    if a == "codex":
        if e == "default":
            return "low"
        if e == "max":
            return "high"
        if e in allowed:
            return e
        if fb == "default":
            return "low"
        if fb == "max":
            return "high"
        return fb if fb in allowed else "medium"

    return e if e in allowed else (fb if fb in allowed else allowed[0])


def _get_execution_routing_policy(config: dict[str, Any] | None) -> dict[str, Any]:
    policy_cfg = dict(DEFAULT_EXECUTION_ROUTING)
    raw_cfg = (config or {}).get("execution_routing")
    if isinstance(raw_cfg, dict):
        policy_cfg.update(raw_cfg)
    return policy_cfg


def _extract_neon_hours_to_reset(snapshot: dict[str, Any] | None) -> float | None:
    if not isinstance(snapshot, dict):
        return None
    routing = snapshot.get("routing") or {}
    dynamic_budget = routing.get("dynamic_budget") or {}
    neon_row = dynamic_budget.get("gemini-neon") if isinstance(dynamic_budget, dict) else None
    if isinstance(neon_row, dict):
        return _to_float(neon_row.get("hours_to_reset"))
    return None


def _evaluate_helium_routing(
    snapshot: dict[str, Any] | None,
    policy_cfg: dict[str, Any],
) -> dict[str, Any]:
    """Evaluate regular abundant window and before-reset natural sprint window for Helium."""
    neon_weekly_min = _to_float(policy_cfg.get("prefer_helium_when_neon_weekly_min_percent"))
    if neon_weekly_min is None:
        neon_weekly_min = 30.0
    neon_5h_min = _to_float(policy_cfg.get("prefer_helium_when_neon_5h_min_percent"))
    if neon_5h_min is None:
        neon_5h_min = 10.0
    before_reset_hours = _to_float(policy_cfg.get("prefer_helium_before_reset_hours"))
    if before_reset_hours is None:
        before_reset_hours = 48.0
    before_reset_min_weekly = _to_float(policy_cfg.get("prefer_helium_before_reset_min_weekly_percent"))
    if before_reset_min_weekly is None:
        before_reset_min_weekly = 15.0

    routing = (snapshot or {}).get("routing") or {}
    dynamic_budget = routing.get("dynamic_budget") or {}
    neon_row = dynamic_budget.get("gemini-neon") if isinstance(dynamic_budget, dict) else None
    neon_tier = neon_row.get("budget_tier") if isinstance(neon_row, dict) else None

    helium_ok, _ = execution_choice_allowed("helium", snapshot)
    neon_weekly, neon_5h = _extract_neon_remaining(snapshot)
    hours_to_reset = _extract_neon_hours_to_reset(snapshot)

    h5_ok = neon_5h is None or neon_5h >= neon_5h_min

    if not helium_ok:
        regular_abundant = False
        before_reset_window = False
    elif neon_weekly is None and neon_5h is None:
        regular_abundant = neon_tier not in ("conserve", "exhausted")
        before_reset_window = False
    else:
        weekly_ok = neon_weekly is None or neon_weekly >= neon_weekly_min
        regular_abundant = weekly_ok and h5_ok
        before_reset_window = (
            hours_to_reset is not None
            and hours_to_reset <= before_reset_hours
            and neon_weekly is not None
            and neon_weekly >= before_reset_min_weekly
            and h5_ok
        )

    prefer_helium = helium_ok and (regular_abundant or before_reset_window)
    return {
        "helium_ok": helium_ok,
        "regular_abundant": regular_abundant,
        "before_reset_window": before_reset_window,
        "prefer_helium": prefer_helium,
        "neon_weekly": neon_weekly,
        "neon_5h": neon_5h,
        "neon_hours_to_reset": hours_to_reset,
    }


def _evaluate_helium_abundant(
    snapshot: dict[str, Any] | None,
    policy_cfg: dict[str, Any],
) -> tuple[bool, bool, float | None, float | None]:
    """Return (helium_ok, helium_abundant, neon_weekly, neon_5h)."""
    res = _evaluate_helium_routing(snapshot, policy_cfg)
    return res["helium_ok"], res["prefer_helium"], res["neon_weekly"], res["neon_5h"]


def _to_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _extract_neon_remaining(snapshot: dict[str, Any] | None) -> tuple[float | None, float | None]:
    """Return (weekly_remaining_percent, h5_remaining_percent) for Gemini Neon."""
    if not isinstance(snapshot, dict):
        return None, None
    routing = snapshot.get("routing") or {}
    decision = routing.get("decision") or {}
    dynamic_budget = routing.get("dynamic_budget") or {}
    neon_db = dynamic_budget.get("gemini-neon") if isinstance(dynamic_budget, dict) else None
    weekly = _to_float(neon_db.get("remaining_percent")) if isinstance(neon_db, dict) else None
    h5: float | None = None

    entries = snapshot.get("entries")
    if isinstance(entries, list):
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if entry.get("provider") != "gemini-neon" or entry.get("status") != "ok":
                continue
            win = str(entry.get("window") or "").strip().lower()
            pct = _to_float(entry.get("remaining_percent"))
            if pct is None:
                continue
            if win == "weekly" and weekly is None:
                weekly = pct
            elif win == "5h" and h5 is None:
                h5 = pct

    if decision.get("provider") == "gemini-neon":
        if weekly is None:
            weekly = _to_float(decision.get("weekly_remaining_percent"))
            if weekly is None and str(decision.get("window") or "").lower() == "weekly":
                weekly = _to_float(decision.get("remaining_percent"))
        if h5 is None:
            short = decision.get("short_window")
            if isinstance(short, dict) and str(short.get("window") or "").lower() == "5h":
                h5 = _to_float(short.get("remaining_percent"))
    return weekly, h5


def resolve_auto_choice(
    snapshot: dict[str, Any] | None,
    *,
    complexity: str = "medium",
    config: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any]]:
    """``--choice auto``：按实时额度与 complexity 智能分流（low->free / medium|high 充裕时优先 helium 省 wb2api 积分）。"""
    level = str(complexity or "medium").strip().lower()
    if level not in COMPLEXITY_LEVELS:
        level = "medium"

    policy_cfg = _get_execution_routing_policy(config)
    prefer_helium_for_medium = bool(policy_cfg.get("prefer_helium_for_medium", True))
    wb2api_below_pct = _to_float(policy_cfg.get("prefer_helium_when_wb2api_below_percent"))
    if wb2api_below_pct is None:
        wb2api_below_pct = 30.0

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

    helium_state = _evaluate_helium_routing(snapshot, policy_cfg)
    helium_ok = helium_state["helium_ok"]
    regular_abundant = helium_state["regular_abundant"]
    before_reset_window = helium_state["before_reset_window"]
    helium_abundant = helium_state["prefer_helium"]
    neon_weekly = helium_state["neon_weekly"]
    neon_5h = helium_state["neon_5h"]
    neon_hours_to_reset = helium_state["neon_hours_to_reset"]
    wb2api_pct = _to_float(((snapshot or {}).get("wb2api") or {}).get("remaining_percent"))

    info: dict[str, Any] = {
        "complexity": level,
        "provider": provider,
        "provider_budget_tier": provider_tier,
        "budget_tiers": tiers,
        "neon_weekly_remaining_percent": neon_weekly,
        "neon_5h_remaining_percent": neon_5h,
        "neon_hours_to_reset": neon_hours_to_reset,
        "before_reset_window": before_reset_window,
        "regular_abundant": regular_abundant,
        "wb2api_remaining_percent": wb2api_pct,
        "helium_available": helium_ok,
        "helium_abundant": helium_abundant,
        "recommended_effort": None,
        "hint": None,
    }

    if level == "low":
        choice, reason = "free", "complexity_low_free"
    elif level == "high":
        if before_reset_window:
            choice, reason = "helium", "before_reset_prefer_helium"
        elif regular_abundant:
            choice, reason = "helium", "complexity_high_prefer_helium"
        else:
            choice, reason = "dsh", "complexity_high_default_dsh"
            info["recommended_effort"] = "high"
            if helium_ok:
                info["hint"] = "helium 可用但低于充裕门槛：如需更高质量，可显式 --choice helium"
    else:
        budget_exhausted = provider in (None, "none") or provider_tier == "exhausted"
        wb2api_low = wb2api_pct is not None and wb2api_pct < wb2api_below_pct
        if budget_exhausted:
            choice, reason = "free", "budget_exhausted_fallback_free"
        elif before_reset_window:
            choice, reason = "helium", "before_reset_prefer_helium"
        elif regular_abundant and (prefer_helium_for_medium or wb2api_low):
            choice, reason = "helium", "wb2api_save_prefer_helium"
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
        routing = (snapshot or {}).get("routing") or {}
        decision = routing.get("decision") or {}
        if decision.get("provider") == "gemini-neon":
            return True, "helium_shares_neon_eligible_agy_quota"
        steps = routing.get("steps")
        neon_step_found = False
        if isinstance(steps, list):
            for step in steps:
                if isinstance(step, dict) and step.get("stage") == "neon_main":
                    neon_step_found = True
                    if step.get("eligible") is True:
                        return True, "helium_shares_neon_eligible_agy_quota"
                    if step.get("eligible") is False:
                        return False, "helium_requires_neon_eligible_agy_quota"
        if not neon_step_found:
            dynamic_budget = routing.get("dynamic_budget") or {}
            neon_db = dynamic_budget.get("gemini-neon") if isinstance(dynamic_budget, dict) else None
            if isinstance(neon_db, dict) and neon_db.get("budget_tier") == "exhausted":
                return False, "helium_requires_neon_eligible_agy_quota"
            weekly, h5 = _extract_neon_remaining(snapshot)
            floor = _to_float(neon_db.get("dynamic_floor")) if isinstance(neon_db, dict) else None
            if floor is None:
                raw_thr = _to_float(routing.get("threshold_percent"))
                sprint_flag = bool(
                    decision.get("sprint_active")
                    or (isinstance(dynamic_budget, dict) and dynamic_budget.get("sprint_active"))
                )
                if raw_thr is not None and not (sprint_flag and raw_thr == 1.0):
                    floor = raw_thr
                else:
                    floor = 10.0
            short_floor = 2.0
            if weekly is not None and weekly > floor and (h5 is None or h5 > short_floor):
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


def load_quota_snapshot_cached(
    config_path: str,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Read `out/unified-quota-live.json` if fresh and valid; otherwise fall back to `read_quota_snapshot`."""
    routing_cfg = (config or {}).get("execution_routing") or {}
    max_age_min = _to_float(routing_cfg.get("snapshot_cache_max_age_minutes"))
    if max_age_min is None:
        max_age_min = 20.0
    snapshot_path = Path(config_path).resolve().parent / "out" / "unified-quota-live.json"
    if max_age_min > 0 and snapshot_path.is_file():
        try:
            age_seconds = time.time() - snapshot_path.stat().st_mtime
            if age_seconds <= max_age_min * 60.0:
                data = json.loads(snapshot_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
        except (OSError, ValueError, TypeError):
            pass
    return read_quota_snapshot(config_path)


_DISPATCH_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def normalize_dispatch_target(dispatch_id: str) -> str:
    """Normalize a worker dispatch ID (`ctx_xxx` or `dispatch:ctx_xxx`) to `dispatch:<id>`."""
    raw = str(dispatch_id or "").strip()
    if raw.startswith("dispatch:"):
        raw = raw[len("dispatch:") :].strip()
    if not raw or not _DISPATCH_ID_RE.match(raw):
        raise ValueError(f"invalid dispatch id: {dispatch_id!r}")
    return f"dispatch:{raw}"


def build_continue_body(title: str, task: str, handoff: str) -> str:
    """Build a concise continuation message body for reusing an existing Layer 3 worker dispatch."""
    return f"""任务名称：{title}

这是对同一任务包的续接指令（复用你已有上下文）。

本轮追加/返工/收尾目标：
{task}

补充说明与交接：
{handoff}

执行要求：
- 只完成本轮追加/返工/收尾目标，复用已有上下文，严禁重做已完成部分。
- 若累计步骤过多（如超过 80 步）或本轮任务需升级模型档位（例如原为 `free` 简单工人但需求已升级为正常/复杂任务），立刻停止并汇报派发方改开新任务包，不要硬扛。
- 实测验证本轮改动后，照常把结果（修改文件、验证输出、未完成项）回报派发方。
"""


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
- 单工人尽量精简工具调用与上下文，避免无意义长轮询；超 80 步的大任务应拆分为阶段性子任务汇报。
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
        help="Execution model choice (defaults to config.json -> auto).",
    )
    parser.add_argument(
        "--complexity",
        choices=COMPLEXITY_LEVELS,
        default="medium",
        help="Task complexity for --choice auto: low->free / medium|high->helium when Neon abundant, else dsh(low/high).",
    )
    parser.add_argument("--owner-approved", action="store_true", help="Required for self-neon / self-sol.")
    parser.add_argument(
        "--strict-choice",
        action="store_true",
        help="Disable execution_routing.redirect_dsh_to_helium interception for explicit --choice dsh.",
    )
    parser.add_argument("--model")
    parser.add_argument("--effort")
    parser.add_argument("--title")
    parser.add_argument(
        "--continue-dispatch",
        help="Reuse an existing Layer 3 worker dispatch (`ctx_xxx` or `dispatch:ctx_xxx`) via `orca orchestration send` instead of launching a new worker.",
    )
    parser.add_argument(
        "--subject",
        help="Optional message subject when using --continue-dispatch (defaults to --title or first line of --task).",
    )
    parser.add_argument("--item", help="Optional Orca bot item number to link.")
    parser.add_argument("--keep-open", action="store_true", help="Keep worker open instead of auto-closing 2m after completion.")
    args = parser.parse_args()

    if args.continue_dispatch is not None:
        try:
            target = normalize_dispatch_target(args.continue_dispatch)
        except ValueError as exc:
            raise SystemExit(f"非法 --continue-dispatch: {exc}") from exc
        raw_dispatch_id = target[len("dispatch:") :]
        title = (args.title or args.task.splitlines()[0][:100]).strip() or "任务包续接"
        subject = (args.subject or args.title or args.task.splitlines()[0][:100]).strip() or title
        body = build_continue_body(title, args.task, args.handoff)
        command = [
            resolve_orca_bin(),
            "orchestration",
            "send",
            "--to",
            target,
            "--subject",
            subject,
            "--body",
            body,
            "--json",
        ]
        result = subprocess.run(
            command,
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=90,
        )
        raw_stdout = (result.stdout or "").strip()
        try:
            parsed_result: Any = json.loads(raw_stdout) if raw_stdout else {}
        except (ValueError, TypeError):
            parsed_result = raw_stdout
        print(
            json.dumps(
                {
                    "dispatched": True,
                    "mode": "continue_dispatch",
                    "to": target,
                    "dispatch_id": raw_dispatch_id,
                    "subject": subject,
                    "command": command,
                    "result": parsed_result,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    config = load_config(args.config)
    execution = config.get("diy", {}).get("layers", {}).get("execution", {})
    policy_cfg = _get_execution_routing_policy(config)
    choice = args.choice or execution.get("default_choice") or "auto"

    redirected_from: str | None = None
    redirect_reason: str | None = None
    snapshot: dict[str, Any] | None = None
    auto_info: dict[str, Any] | None = None

    if choice == "lite":
        redirected_from = "lite"
        redirect_reason = "lite_retired_use_free"
        choice = "free"

    should_redirect_dsh = (
        choice == "dsh"
        and not args.strict_choice
        and bool(policy_cfg.get("redirect_dsh_to_helium", False))
    )
    if choice in ("helium", "auto") or should_redirect_dsh:
        snapshot = load_quota_snapshot_cached(args.config, config)

    if choice == "auto":
        choice, auto_info = resolve_auto_choice(snapshot, complexity=args.complexity, config=config)
    elif should_redirect_dsh:
        helium_state = _evaluate_helium_routing(snapshot, policy_cfg)
        if helium_state["prefer_helium"]:
            redirected_from = "dsh"
            if helium_state["before_reset_window"] and not helium_state["regular_abundant"]:
                redirect_reason = "before_reset_redirect_dsh_to_helium"
            else:
                redirect_reason = "redirect_dsh_to_helium"
            choice = "helium"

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
    recommended_effort = (auto_info or {}).get("recommended_effort")
    effective_effort_arg = args.effort
    if redirected_from == "dsh" and effective_effort_arg in DSH_ONLY_EFFORTS:
        effective_effort_arg = None
    raw_effort = effective_effort_arg or recommended_effort or selected.get("effort", defaults[2])
    effort = normalize_effort_for_agent(agent, raw_effort, defaults[2])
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
                "auto_routing": auto_info,
                "redirected_from": redirected_from,
                "redirect_reason": redirect_reason,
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
