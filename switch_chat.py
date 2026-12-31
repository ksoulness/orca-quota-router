#!/usr/bin/env python3
"""In-place single-chat model and cross-agent switcher for Orca (PR #67731 sidecar or native CLI)."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from dispatch_execution import normalize_effort_for_agent
from quota_router import CONFIG_PATH, load_config, resolve_orca_bin, sol_plan_allowed

HERE = Path(__file__).resolve().parent
COLLECTOR = HERE / "collect_quota.py"
DEFAULT_SIDECAR = Path(os.environ.get("ORCA_SIDECAR_CLI", "__unconfigured_sidecar_cli__"))
DEFAULT_ANALYSIS_BASE_TITLE = "0.🧭主控：分析与规划"

OWNER_ONLY_PRESETS = frozenset({"claude", "carbon", "astra", "opus", "fable", "pjdsh", "pjpi", "pi-ultra-neon", "pi-ultra-carbon"})


def analysis_model_suffix(agent: str | None, model: str | None) -> str:
    m = (model or "").lower()
    a = (agent or "").lower()
    if a == "claude" or any(tok in m for tok in ("claude", "sonnet", "fable", "haiku")):
        if "opus" in m:
            return "Opus"
        if "sonnet" in m:
            return "Sonnet"
        if "fable" in m:
            return "Fable"
        if "haiku" in m:
            return "Haiku"
        return "Claude"
    if "neon" in m or a == "antigravity":
        if "helium" in m:
            return "Helium"
        if "carbon" in m:
            return "Carbon"
        if "opus" in m:
            return "Opus"
        return "Neon"
    if "sol" in m or a == "codex":
        if "astra" in m:
            return "Astra"
        return "Sol"
    if "deepseek" in m or a == "dsh":
        return "DSH"
    return (agent or "Model").strip()


def format_analysis_title(
    base_title: str | None,
    agent: str | None,
    model: str | None,
) -> str:
    raw = (base_title or DEFAULT_ANALYSIS_BASE_TITLE).strip()
    # Strip any existing trailing ",Neon" / "，Sol" / "，Opus" suffix so switching never stacks suffixes.
    cleaned = re.sub(
        r"[，,]\s*(?:Neon|Sol|DSH|Helium|Carbon|Astra|Opus|Sonnet|Fable|Haiku|Claude)\s*$",
        "",
        raw,
        flags=re.IGNORECASE,
    ).strip()
    base = cleaned or DEFAULT_ANALYSIS_BASE_TITLE
    return f"{base}，{analysis_model_suffix(agent, model)}"


def sync_registered_analysis_title(
    session_id: str,
    agent: str | None,
    model: str | None,
    *,
    config_path: str | Path | None = None,
    config: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """If session_id is a registered fixed Layer 2 chat, rename its tab to reflect Neon/Sol and update config.json."""
    cfg = config if config is not None else load_config(config_path)
    if not isinstance(cfg, dict):
        return None
    analysis_chats = cfg.get("analysis_chats") if isinstance(cfg.get("analysis_chats"), dict) else {}
    by_vendor = cfg.get("analysis_chats_by_vendor") if isinstance(cfg.get("analysis_chats_by_vendor"), dict) else {}

    matched_bot: str | None = None
    matched_vendor: str | None = None
    matched_rec: dict[str, Any] | None = None

    for bot_name, vmap in by_vendor.items():
        if not isinstance(vmap, dict):
            continue
        for vendor_name, rec in vmap.items():
            if isinstance(rec, dict) and str(rec.get("session_id") or "").strip() == session_id:
                matched_bot = bot_name
                matched_vendor = str(vendor_name).strip().lower()
                matched_rec = rec
                break
        if matched_bot:
            break

    if not matched_bot:
        for bot_name, rec in analysis_chats.items():
            if isinstance(rec, dict) and str(rec.get("session_id") or "").strip() == session_id:
                matched_bot = bot_name
                matched_rec = rec
                break
    if not matched_bot or not isinstance(matched_rec, dict):
        return None

    if matched_vendor == "agy":
        new_title = "💎agy主控"
    elif matched_vendor == "codex":
        new_title = "🧭gpt主控"
    else:
        base_title = cfg.get("analysis_rollover", {}).get("default_title", DEFAULT_ANALYSIS_BASE_TITLE)
        new_title = format_analysis_title(base_title, agent, model)
    current_registered_title = str(matched_rec.get("title") or "").strip()
    if matched_vendor in ("agy", "codex") and current_registered_title == new_title:
        renamed: dict[str, Any] = {"result": {"skipped": True, "reason": "already_pure_vendor_title"}}
    else:
        renamed = _run_cli_json([resolve_orca_bin(), "chat", "rename", "--session", session_id, "--name", new_title, "--json"], timeout=30)

    # Atomically update title in config.json under lock
    target = Path(config_path) if config_path else CONFIG_PATH
    lock_path = target.with_name(f"{target.name}.lock")
    deadline = time.monotonic() + 15.0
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
                break
            time.sleep(0.05)
    try:
        if fd is not None and target.is_file():
            latest = load_config(target)
            updated = False
            if matched_vendor:
                rec_v = (
                    latest.get("analysis_chats_by_vendor", {})
                    .get(matched_bot, {})
                    .get(matched_vendor)
                )
                if isinstance(rec_v, dict) and rec_v.get("session_id") == session_id:
                    rec_v["title"] = new_title
                    updated = True
            rec_latest = latest.get("analysis_chats", {}).get(matched_bot)
            if isinstance(rec_latest, dict) and rec_latest.get("session_id") == session_id:
                rec_latest["title"] = new_title
                updated = True
            if updated:
                tmp = target.with_name(f"{target.name}.tmp.{os.getpid()}")
                tmp.write_text(json.dumps(latest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                os.replace(tmp, target)
    finally:
        if fd is not None:
            os.close(fd)
            try:
                lock_path.unlink(missing_ok=True)
            except OSError:
                pass

    out: dict[str, Any] = {"bot": matched_bot, "title": new_title, "rename": renamed.get("result", renamed)}
    if matched_vendor:
        out["vendor"] = matched_vendor
    return out


def resolve_chat_model_cli(
    config: dict[str, Any] | None = None,
    *,
    probe_official: bool = True,
) -> dict[str, Any]:
    """Return command prefix and metadata for `orca chat model`.

    Prefers official `orca` once upstream merges PR #67731; otherwise uses the
    configured standalone Node bundle (`orca-pr67731.cjs`).
    """
    cfg = config or load_config()
    switch_cfg = cfg.get("chat_switch", {}) if isinstance(cfg, dict) else {}
    prefer_official = bool(switch_cfg.get("prefer_official_when_supported", True))

    if prefer_official and probe_official and resolve_orca_bin():
        probe = subprocess.run(
            [resolve_orca_bin(), "chat", "model", "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        if probe.returncode == 0 and "--session" in (probe.stdout or ""):
            return {
                "available": True,
                "source": "official",
                "command": [resolve_orca_bin()],
                "sidecar_path": None,
            }

    sidecar_raw = switch_cfg.get("sidecar_cli") or str(DEFAULT_SIDECAR)
    sidecar = Path(sidecar_raw)
    node_bin = shutil.which("node")
    if sidecar.is_file() and node_bin:
        return {
            "available": True,
            "source": "sidecar_pr67731",
            "command": [node_bin, str(sidecar)],
            "sidecar_path": str(sidecar),
        }

    return {
        "available": False,
        "source": "unavailable",
        "command": [],
        "sidecar_path": str(sidecar),
        "reason": "official_cli_lacks_chat_model_and_sidecar_missing",
    }


def run_collector(config_path: str | Path | None = None) -> dict[str, Any]:
    cmd = [sys.executable, str(COLLECTOR)]
    if config_path:
        cmd.extend(["--config", str(config_path)])
    result = subprocess.run(
        cmd,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
    )
    return json.loads(result.stdout)


def resolve_preset(
    preset: str,
    config: dict[str, Any],
    *,
    snapshot: dict[str, Any] | None = None,
    owner_approved: bool = False,
) -> dict[str, Any]:
    """Resolve a named routing preset into {preset, agent, model, effort, reason}."""
    name = preset.strip().lower()
    layers = config.get("diy", {}).get("layers", {})

    if name in OWNER_ONLY_PRESETS and not owner_approved:
        raise ValueError(
            f"预设 `{name}` 属于主人显式指定范围，必须传 --owner-approved 才能切换"
        )

    if name == "auto":
        snap = snapshot if snapshot is not None else run_collector()
        decision = snap.get("routing", {}).get("decision", {})
        if decision.get("status") != "ok":
            return {
                "ok": False,
                "status": decision.get("status", "owner_decision_required"),
                "route": decision,
                "owner_decision_report": snap.get("routing", {}).get("owner_decision_report"),
                "reason": "no_eligible_auto_route",
            }
        provider = decision.get("provider")
        if provider == "gemini-neon":
            resolved = resolve_preset("neon", config, snapshot=snap)
            resolved["route"] = decision
            resolved["reason"] = "auto_selected_neon"
            return resolved
        if provider == "gpt-sol" and sol_plan_allowed(decision.get("plan"), config):
            resolved = resolve_preset("sol", config, snapshot=snap)
            resolved["route"] = decision
            resolved["reason"] = "auto_selected_sol"
            return resolved
        return {
            "ok": False,
            "status": "owner_decision_required",
            "route": decision,
            "reason": f"unsupported_auto_provider:{provider}",
        }

    if name in ("pi-ultra-neon", "pi-ultra-carbon"):
        choice = layers.get("execution", {}).get("choices", {}).get(name)
        if not isinstance(choice, dict) or choice.get("enabled", True) is False or not choice.get("agent") or not choice.get("model"):
            raise ValueError(f"config.json 未启用手动预设: {name}")
        return {"ok": True, "preset": name, "agent": choice["agent"], "model": choice["model"],
                "effort": normalize_effort_for_agent(choice["agent"], choice.get("effort", "high"), "high"),
                "manual_only": True, "reason": f"owner_approved_{name}"}

    if name == "claude":
        choice = layers.get("analysis", {}).get("choices", {}).get("claude")
        if isinstance(choice, dict) and choice.get("enabled") is False:
            raise ValueError(
                "Claude 第二层通道当前未启用（enabled: false），请先在 config.json 或插件面板「DIY 阈值与模型设置」启用后再切换"
            )
        choice = choice if isinstance(choice, dict) else {}
        agent = choice.get("agent", "claude")
        model = choice.get("model", "claude-opus-5-6")
        effort = normalize_effort_for_agent(agent, choice.get("effort", "high"), "high")
        return {
            "ok": True,
            "preset": "claude",
            "agent": agent,
            "model": model,
            "effort": effort,
            "manual_only": True,
            "reason": "owner_approved_claude",
        }

    if name in ("neon", "sol"):
        choice = layers.get("analysis", {}).get("choices", {}).get(name, {})
        defaults = {
            "neon": ("antigravity", "gemini-4-neon", "high"),
            "sol": ("codex", "nas/group/gpt-6-2-sol", "medium"),
        }[name]
        agent = choice.get("agent", defaults[0])
        model = choice.get("model", defaults[1])
        effort = normalize_effort_for_agent(agent, choice.get("effort", defaults[2]), defaults[2])
        return {
            "ok": True,
            "preset": name,
            "agent": agent,
            "model": model,
            "effort": effort,
            "reason": f"preset_{name}",
        }

    if name in ("dsh", "lite", "free", "helium"):
        deprecated_alias: str | None = None
        effective_name = name
        if name == "lite":
            effective_name = "free"
            deprecated_alias = "lite->free"
        if effective_name == "helium":
            snap = snapshot if snapshot is not None else run_collector()
            decision = snap.get("routing", {}).get("decision", {})
            if decision.get("provider") != "gemini-neon":
                return {
                    "ok": False,
                    "status": "quota_blocked",
                    "route": decision,
                    "reason": "helium_requires_neon_eligible_agy_quota",
                }
        exec_choices = layers.get("execution", {}).get("choices", {})
        choice = exec_choices.get(effective_name, {})
        if not choice and effective_name == "free":
            choice = exec_choices.get("lite", {})
        defaults = {
            "dsh": ("dsh", "nas/group/deepseek-v4-1-flash", "low"),
            "free": ("dsh", "nas/group/free", "low"),
            "helium": ("antigravity", "gemini-helium", "medium"),
        }[effective_name]
        agent = choice.get("agent", defaults[0])
        model = choice.get("model", defaults[1])
        effort = normalize_effort_for_agent(agent, choice.get("effort", defaults[2]), defaults[2])
        out: dict[str, Any] = {
            "ok": True,
            "preset": effective_name,
            "agent": agent,
            "model": model,
            "effort": effort,
            "reason": f"preset_{effective_name}",
        }
        if deprecated_alias:
            out["deprecated_alias"] = deprecated_alias
        return out

    if name == "fable":
        return {
            "ok": True,
            "preset": "fable",
            "agent": "claude",
            "model": "claude-fable-5-2",
            "effort": normalize_effort_for_agent("claude", "high", "high"),
            "manual_only": True,
            "reason": "owner_approved_fable",
        }

    if name in ("carbon", "astra", "opus"):
        reviewers = (
            layers.get("reviews", {}).get("trilateral", {}).get("reviewers", [])
        )
        label_map = {"carbon": "Carbon", "astra": "Astra 6.3", "opus": "Opus"}
        found = next(
            (r for r in reviewers if r.get("name") == label_map[name]),
            None,
        )
        if not found:
            raise ValueError(f"config.json 未配置会审模型: {name}")
        return {
            "ok": True,
            "preset": name,
            "agent": found["agent"],
            "model": found["model"],
            "effort": found["effort"],
            "reason": f"owner_approved_{name}",
        }

    if name in ("pjdsh", "pjpi"):
        worker = (
            layers.get("special_workers", {}).get("choices", {}).get(name)
        )
        if not isinstance(worker, dict):
            raise ValueError(f"config.json 未配置特殊 Worker: {name}")
        return {
            "ok": True,
            "preset": name,
            "agent": worker["agent"],
            "model": worker["model"],
            "effort": worker["effort"],
            "reason": f"owner_approved_{name}",
        }

    raise ValueError(f"不支持的预设名称: {preset}")


def _run_cli_json(command: list[str], timeout: int = 90) -> dict[str, Any]:
    proc = subprocess.run(
        command,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"CLI 执行失败 (exit {proc.returncode}): {detail}")
    return json.loads(proc.stdout)


def inspect_chat(
    session_id: str,
    *,
    config: dict[str, Any] | None = None,
    cli_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    info = cli_info or resolve_chat_model_cli(config)
    if not info.get("available"):
        raise RuntimeError(
            "当前无可用的 `orca chat model` CLI（官方未支持且旁路产物不存在）"
        )
    raw = _run_cli_json(
        [*info["command"], "chat", "model", "--session", session_id, "--json"]
    )
    res = raw.get("result", {})
    return {
        "ok": True,
        "cli_source": info["source"],
        "sessionId": res.get("sessionId", session_id),
        "agent": res.get("agent"),
        "model": res.get("model"),
        "effort": res.get("effort"),
        "models": res.get("models", []),
    }


def normalize_cli_model_id(target_agent: str | None, target_model: str) -> str:
    """Convert shorthand gateway model IDs (`nas/group/...` or `nas-magpie/group/...`) for `dsh` chat model RPC.

    For `codex` (and other agents), model IDs are passed through verbatim.
    """
    m = (target_model or "").strip()
    a = (target_agent or "").strip().lower()
    if a == "dsh" and m and not m.startswith("["):
        if m.startswith("nas/group/gpt-") or m.startswith("nas-magpie/group/gpt-") or m.startswith("codex/"):
            return json.dumps(["magpie-responses", m], separators=(",", ":"))
        return json.dumps(["magpie", m], separators=(",", ":"))
    return m


normalize_model_for_agent = normalize_cli_model_id


def switch_chat(
    session_id: str,
    *,
    target_agent: str,
    target_model: str,
    target_effort: str | None = None,
    text: str | None = None,
    send_text_same_agent: bool = False,
    config: dict[str, Any] | None = None,
    config_path: str | Path | None = None,
    cli_info: dict[str, Any] | None = None,
    same_agent_only: bool = False,
) -> dict[str, Any]:
    """Switch one existing Orca chat in-place (same-agent option update or cross-agent handoff)."""
    info = cli_info or resolve_chat_model_cli(config)
    if not info.get("available"):
        raise RuntimeError(
            "当前无可用的 `orca chat model` CLI（官方未支持且旁路产物不存在）"
        )

    before = inspect_chat(session_id, config=config, cli_info=info)
    current_agent = before.get("agent")
    cross_agent = bool(current_agent and target_agent and current_agent != target_agent)
    cli_model = normalize_cli_model_id(target_agent or current_agent, target_model)
    if same_agent_only:
        if current_agent != target_agent:
            return {"switched": False, "mode": "current_agent_changed", "sessionId": session_id}
        if before.get("model") == cli_model and (not target_effort or before.get("effort") == target_effort):
            return {"switched": False, "mode": "already_on_target", "sessionId": session_id}

    cmd = [
        *info["command"],
        "chat",
        "model",
        "--session",
        session_id,
        "--model",
        cli_model,
    ]
    if target_effort:
        cmd.extend(["--effort", target_effort])

    if cross_agent:
        handoff_text = (text or "").strip() or (
            f"已按额度路由原地切换为 {target_agent} / {target_model}"
            f"{f' ({target_effort})' if target_effort else ''}。"
            "请承接本会话已有上下文与进度，先核对工作区状态后继续未完成事项，不重复已完成工作。"
        )
        cmd.extend(["--agent", target_agent, "--text", handoff_text, "--json"])
        raw = _run_cli_json(cmd)
        title_sync = sync_registered_analysis_title(
            session_id,
            target_agent,
            target_model,
            config_path=config_path,
            config=config,
        )
        return {
            "switched": True,
            "mode": "in_place_cross_agent",
            "cli_source": info["source"],
            "sessionId": session_id,
            "from": {
                "agent": current_agent,
                "model": before.get("model"),
                "effort": before.get("effort"),
            },
            "to": {
                "agent": target_agent,
                "model": target_model,
                "effort": target_effort,
            },
            "handoff_text": handoff_text,
            "title_sync": title_sync,
            "raw": raw.get("result", raw),
        }

    cmd.append("--json")
    raw = _run_cli_json(cmd)
    send_receipt = None
    if send_text_same_agent and (text or "").strip():
        send_receipt = _run_cli_json(
            [resolve_orca_bin(), "agent", "send", session_id, text.strip(), "--json"]
        )
    effective_agent = current_agent or target_agent
    title_sync = sync_registered_analysis_title(
        session_id,
        effective_agent,
        target_model,
        config_path=config_path,
        config=config,
    )
    return {
        "switched": True,
        "mode": "in_place_same_agent",
        "cli_source": info["source"],
        "sessionId": session_id,
        "from": {
            "agent": current_agent,
            "model": before.get("model"),
            "effort": before.get("effort"),
        },
        "to": {
            "agent": effective_agent,
            "model": target_model,
            "effort": target_effort,
        },
        "send": send_receipt,
        "title_sync": title_sync,
        "raw": raw.get("result", raw),
    }


def rescue_chat(
    session_id: str,
    *,
    config_path: str | Path | None = None,
    text: str | None = None,
    send_text_same_agent: bool = True,
) -> dict[str, Any]:
    """Run live quota collection and switch a quota-blocked chat in-place to the eligible model."""
    config = load_config(config_path)
    snapshot = run_collector(config_path)
    resolved = resolve_preset("auto", config, snapshot=snapshot)
    if not resolved.get("ok"):
        return {
            "switched": False,
            "status": resolved.get("status", "owner_decision_required"),
            "sessionId": session_id,
            "route": resolved.get("route"),
            "owner_decision_report": resolved.get("owner_decision_report"),
            "reason": resolved.get("reason"),
        }

    handoff = (text or "").strip() or (
        f"上一轮因额度/模型受限中断，现已按实时额度路由原地切至 "
        f"{resolved['agent']} / {resolved['model']}（{resolved['effort']}）。"
        "请承接本会话已有进度，先核对工作区现状再继续未完成事项，不重复已完成部分。"
    )
    outcome = switch_chat(
        session_id,
        target_agent=resolved["agent"],
        target_model=resolved["model"],
        target_effort=resolved["effort"],
        text=handoff,
        send_text_same_agent=send_text_same_agent,
        config=config,
    )
    outcome["route"] = resolved.get("route")
    outcome["preset"] = resolved.get("preset")
    return outcome


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(
        description="Inspect or switch one Orca chat's model/agent in-place."
    )
    parser.add_argument("--config", default=str(CONFIG_PATH))
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="Show whether in-place `chat model` CLI is ready.")

    p_inspect = sub.add_parser("inspect", help="Show one chat's live agent/model/effort.")
    p_inspect.add_argument("--session", required=True)

    p_switch = sub.add_parser("switch", help="Switch one chat in-place to a preset or explicit model.")
    p_switch.add_argument("--session", required=True)
    p_switch.add_argument(
        "--to",
        choices=("auto", "neon", "sol", "claude", "dsh", "lite", "free", "helium", "carbon", "astra", "opus", "fable", "pjdsh", "pjpi", "pi-ultra-neon", "pi-ultra-carbon"),
    )
    p_switch.add_argument("--agent")
    p_switch.add_argument("--model")
    p_switch.add_argument(
        "--effort",
        help=(
            "显式覆盖 effort（low|medium|high|xhigh），可与 --to <预设> 同用（覆盖 neon/sol 预设默认值）。"
            "铁律：xhigh 仅限主人明确手动点名才用，任何自动路径都绝不自动选 xhigh。"
        ),
    )
    p_switch.add_argument("--text", default="")
    p_switch.add_argument("--send-same-agent", action="store_true")
    p_switch.add_argument("--owner-approved", action="store_true")

    p_rescue = sub.add_parser("rescue", help="Collect live quota and switch a limited chat in-place.")
    p_rescue.add_argument("--session", required=True)
    p_rescue.add_argument("--text", default="")
    p_rescue.add_argument("--no-send-same-agent", action="store_true")

    args = parser.parse_args()
    config = load_config(args.config)

    if args.command == "status":
        print(json.dumps(resolve_chat_model_cli(config), ensure_ascii=False, indent=2))
        return 0

    if args.command == "inspect":
        result = inspect_chat(args.session, config=config)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "rescue":
        result = rescue_chat(
            args.session,
            config_path=args.config,
            text=args.text or None,
            send_text_same_agent=not args.no_send_same_agent,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    # switch
    if args.to:
        resolved = resolve_preset(
            args.to,
            config,
            owner_approved=args.owner_approved,
        )
        if not resolved.get("ok"):
            print(json.dumps({"switched": False, **resolved}, ensure_ascii=False, indent=2))
            return 0
        target_agent = args.agent or resolved["agent"]
        target_model = args.model or resolved["model"]
        raw_effort = args.effort or resolved["effort"]
        target_effort = normalize_effort_for_agent(target_agent, raw_effort, resolved["effort"])
    else:
        if not args.model:
            parser.error("必须指定 --to <预设> 或显式指定 --model")
        target_agent = args.agent or ""
        target_model = args.model
        target_effort = (
            normalize_effort_for_agent(target_agent, args.effort, args.effort)
            if args.effort and target_agent
            else args.effort
        )

    result = switch_chat(
        args.session,
        target_agent=target_agent,
        target_model=target_model,
        target_effort=target_effort,
        text=args.text or None,
        send_text_same_agent=args.send_same_agent,
        config=config,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
