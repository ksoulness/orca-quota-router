#!/usr/bin/env python3
"""Inspect and edit non-secret quota-router DIY settings."""

from __future__ import annotations

import argparse
import copy
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

from dispatch_execution import AGENT_ALLOWED_EFFORTS, normalize_effort_for_agent
from quota_router import CONFIG_PATH, load_config, resolve_orca_bin, resolve_sol_quota_source


def save_config(config: dict[str, Any], path: Path) -> None:
    path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _run_orca_json_safe(args: list[str], timeout: int = 20) -> dict[str, Any]:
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
            return {}
        data = json.loads(proc.stdout)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _extract_installed_agents(payload: dict[str, Any] | None) -> list[str]:
    if not isinstance(payload, dict):
        return []
    result = payload.get("result", payload)
    raw = result.get("agents") if isinstance(result, dict) else None
    if raw is None and isinstance(result, list):
        raw = result
    agents: list[str] = []
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, str) and item.strip():
                agents.append(item.strip().lower())
            elif isinstance(item, dict):
                name = str(item.get("id") or item.get("agent") or item.get("name") or "").strip().lower()
                if name and item.get("installed", True) is not False:
                    agents.append(name)
    return sorted(set(agents))


def _extract_model_ids(payload: dict[str, Any] | None) -> list[str]:
    ids: list[str] = []

    def _walk(node: Any) -> None:
        if isinstance(node, str):
            s = node.strip()
            if s:
                ids.append(s)
        elif isinstance(node, list):
            for x in node:
                _walk(x)
        elif isinstance(node, dict):
            for k in ("id", "model", "name", "value"):
                v = node.get(k)
                if isinstance(v, str) and v.strip():
                    ids.append(v.strip())
            for k in ("result", "models", "agents", "providers", "entries", "choices"):
                if k in node:
                    _walk(node[k])

    if isinstance(payload, dict):
        _walk(payload)
    return sorted(set(ids))


def _extract_bot_count(payload: dict[str, Any] | None) -> int:
    if not isinstance(payload, dict):
        return 0
    result = payload.get("result", payload)
    bots = result.get("bots") if isinstance(result, dict) else None
    return len(bots) if isinstance(bots, list) else 0


def _detect_gateway_prefix(model_ids: list[str], config: dict[str, Any]) -> str:
    joined = list(model_ids)
    layers = (config.get("diy") or {}).get("layers") or {}
    for layer_name in ("router", "execution", "analysis"):
        choices = (layers.get(layer_name) or {}).get("choices") or {}
        if isinstance(choices, dict):
            for item in choices.values():
                if isinstance(item, dict) and isinstance(item.get("model"), str):
                    joined.append(item["model"])

    if any("nas-magpie/group/" in m for m in joined):
        return "nas-magpie/group/"
    if any("nas/group/" in m for m in joined):
        return "nas/group/"
    return ""


def detect_environment(
    config: dict[str, Any],
    *,
    installed_payload: dict[str, Any] | None = None,
    models_payload: dict[str, Any] | None = None,
    bots_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Read-only host environment probe for multi-host quota-router adaptation."""
    installed_agents = _extract_installed_agents(
        installed_payload if installed_payload is not None else _run_orca_json_safe(["agent", "installed"])
    )
    model_ids = _extract_model_ids(
        models_payload if models_payload is not None else _run_orca_json_safe(["agent", "models"])
    )
    bot_count = _extract_bot_count(
        bots_payload if bots_payload is not None else _run_orca_json_safe(["bot", "list"])
    )

    if "dsh" in installed_agents:
        host_type = "dsh_host"
    elif "codex" in installed_agents:
        host_type = "codex_only_host"
    else:
        host_type = "unknown"

    detected_prefix = _detect_gateway_prefix(model_ids, config)
    has_helium = any("gemini-helium" in m.lower() or "helium" in m.lower() for m in model_ids)
    has_free_model = any("group/free" in m.lower() for m in model_ids)

    primary_agent = "dsh" if host_type == "dsh_host" else ("codex" if host_type == "codex_only_host" else "dsh")
    flash_model = f"{detected_prefix}deepseek-v4-1-flash" if detected_prefix else "deepseek-v4-1-flash"
    free_model = f"{detected_prefix}free" if detected_prefix else "free"
    primary_effort = normalize_effort_for_agent(primary_agent, "low", "low")
    free_effort = normalize_effort_for_agent(primary_agent, "default" if primary_agent == "dsh" else "low", "low")

    existing_exec_routing = config.get("execution_routing") if isinstance(config.get("execution_routing"), dict) else {}
    recommended_execution_routing = {
        "prefer_helium_for_medium": bool(existing_exec_routing.get("prefer_helium_for_medium", True)),
        "redirect_dsh_to_helium": bool(existing_exec_routing.get("redirect_dsh_to_helium", has_helium)),
        "prefer_helium_when_neon_weekly_min_percent": float(
            existing_exec_routing.get("prefer_helium_when_neon_weekly_min_percent", 30.0)
        ),
        "prefer_helium_when_neon_5h_min_percent": float(
            existing_exec_routing.get("prefer_helium_when_neon_5h_min_percent", 10.0)
        ),
        "prefer_helium_before_reset_hours": float(
            existing_exec_routing.get("prefer_helium_before_reset_hours", 48.0)
        ),
        "prefer_helium_before_reset_min_weekly_percent": float(
            existing_exec_routing.get("prefer_helium_before_reset_min_weekly_percent", 15.0)
        ),
        "prefer_helium_when_wb2api_below_percent": float(
            existing_exec_routing.get("prefer_helium_when_wb2api_below_percent", 30.0)
        ),
        "snapshot_cache_max_age_minutes": int(existing_exec_routing.get("snapshot_cache_max_age_minutes", 20)),
    }

    recommended_execution_choices: dict[str, dict[str, Any]] = {
        "dsh": {
            "agent": primary_agent,
            "model": flash_model,
            "effort": primary_effort,
            "display": f"{primary_agent} · DeepSeekV4.1flash",
        },
        "free": {
            "agent": primary_agent,
            "model": free_model,
            "effort": free_effort,
            "display": f"{primary_agent}-free（免费轮询池）",
        },
        "helium": {
            "agent": "antigravity",
            "model": "gemini-helium",
            "effort": "medium",
            "display": "agy-GeminiHelium",
        },
    }

    warnings: list[str] = []
    layers = (config.get("diy") or {}).get("layers") or {}
    exec_choices = (layers.get("execution") or {}).get("choices") or {}
    if isinstance(exec_choices, dict):
        if "lite" in exec_choices:
            warnings.append("检测到残留 execution.choices.lite（group/lite 已退役，建议改用 free）")
        for key, item in exec_choices.items():
            if not isinstance(item, dict):
                continue
            ag = str(item.get("agent") or "").strip().lower()
            ef = str(item.get("effort") or "").strip().lower()
            allowed = AGENT_ALLOWED_EFFORTS.get(ag)
            if allowed and ef and ef not in allowed:
                norm = normalize_effort_for_agent(ag, ef, allowed[0])
                warnings.append(f"execution.choices.{key} effort `{ef}` 不被 `{ag}` 支持，建议规范为 `{norm}`")
    if not has_helium and model_ids:
        warnings.append("未在 `orca agent models` 中探测到 gemini-helium，请确认 Antigravity 是否已安装/登录")
    if not has_free_model and model_ids:
        warnings.append("未在 `orca agent models` 中探测到 group/free，请确认网关池配置")
    if "dsh" not in installed_agents and "codex" in installed_agents:
        router_choices = (layers.get("router") or {}).get("choices") or {}
        if isinstance(router_choices, dict):
            for rkey, ritem in router_choices.items():
                if isinstance(ritem, dict) and str(ritem.get("agent") or "").lower() == "dsh":
                    warnings.append(
                        f"宿主未安装 dsh，但 router.choices.{rkey} 仍为 dsh（detect-env --apply 不会改动 L1 router，请人工确认）"
                    )

    sol_quota_source = resolve_sol_quota_source(config)
    sol_cfg = config.get("sol") if isinstance(config.get("sol"), dict) else {}
    has_magpie_bin = bool(shutil.which("magpie"))
    has_magpie_model_prefix = bool(detected_prefix) or any("magpie" in m.lower() for m in model_ids)
    sol_local_cmd = sol_cfg.get("local_command")
    sol_ssh_host = str(sol_cfg.get("ssh_host") or "").strip()
    has_magpie_sol_cfg = (isinstance(sol_local_cmd, list) and bool(sol_local_cmd)) or (
        bool(sol_ssh_host) and sol_ssh_host.lower() != "your-magpie-host"
    )
    magpie_detected = bool(has_magpie_bin or has_magpie_model_prefix or has_magpie_sol_cfg)
    if magpie_detected and sol_quota_source == "orca":
        magpie_suggestion: str | None = (
            '检测到本机使用 Magpie 网关，当前 GPT 额度仍读 Orca 原生账号；如需读取并切换 Magpie 池中的 GPT 额度，'
            '可将 config.json -> sol.quota_source 改为 "magpie" 并配置 local_command 或 ssh_host。'
        )
    elif sol_quota_source == "magpie":
        magpie_suggestion = None
    else:
        magpie_suggestion = "默认直读 Orca 原生 Codex 额度，无需配置 Magpie/SSH"

    return {
        "host_type": host_type,
        "installed_agents": installed_agents,
        "detected_prefix": detected_prefix,
        "has_helium": has_helium,
        "has_free_model": has_free_model,
        "bot_count": bot_count,
        "sol_quota_source": sol_quota_source,
        "magpie_detected": magpie_detected,
        "magpie_suggestion": magpie_suggestion,
        "recommended_execution_routing": recommended_execution_routing,
        "recommended_execution_choices": recommended_execution_choices,
        "warnings": warnings,
        "applied": False,
        "changes": [],
    }


def apply_detected_env(config: dict[str, Any], report: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Safely apply ONLY execution_routing and L3 execution choices; NEVER touch L1 router or analysis_chats."""
    updated = copy.deepcopy(config)
    changes: list[str] = []

    exec_routing = updated.setdefault("execution_routing", {})
    for k, v in report["recommended_execution_routing"].items():
        if k not in exec_routing:
            exec_routing[k] = v
            changes.append(f"execution_routing.{k} = {v}")

    diy = updated.setdefault("diy", {})
    layers = diy.setdefault("layers", {})
    execution = layers.setdefault("execution", {})
    choices = execution.setdefault("choices", {})

    for key, rec in report["recommended_execution_choices"].items():
        cur = choices.get(key)
        if not isinstance(cur, dict):
            choices[key] = dict(rec)
            changes.append(f"diy.layers.execution.choices.{key} (added)")
            continue
        ag = str(cur.get("agent") or rec["agent"]).strip().lower()
        ef = str(cur.get("effort") or "").strip().lower()
        allowed = AGENT_ALLOWED_EFFORTS.get(ag)
        if allowed and ef and ef not in allowed:
            norm = normalize_effort_for_agent(ag, ef, rec["effort"])
            cur["effort"] = norm
            changes.append(f"diy.layers.execution.choices.{key}.effort: {ef} -> {norm}")
        if not cur.get("display") and rec.get("display"):
            cur["display"] = rec["display"]
            changes.append(f"diy.layers.execution.choices.{key}.display (added)")

    return updated, changes


def main() -> int:
    parser = argparse.ArgumentParser(description="Configure quota-router DIY thresholds and layer models.")
    parser.add_argument("--config", default=str(CONFIG_PATH))
    subparsers = parser.add_subparsers(dest="command", required=True)

    show = subparsers.add_parser("show")
    show.add_argument("--json", action="store_true")

    detect = subparsers.add_parser("detect-env", help="Probe host agents/prefixes and recommend L3 execution_routing.")
    detect.add_argument(
        "--apply",
        action="store_true",
        help="Safely fill/fix execution_routing and L3 execution choices only (never touches L1 router or analysis_chats).",
    )

    set_quota = subparsers.add_parser("set-quota")
    set_quota.add_argument("--neon-20x-weekly", type=float)
    set_quota.add_argument("--gpt-pro-weekly", type=float)

    set_premium = subparsers.add_parser(
        "set-premium-mode",
        help="Set premium_upgrade_policy.mode (suggest/auto/off) without touching other config.",
    )
    set_premium.add_argument("--mode", choices=("suggest", "auto", "off"), required=True)

    set_layer = subparsers.add_parser("set-layer")
    set_layer.add_argument("layer", choices=("router", "analysis", "execution"))
    set_layer.add_argument("--choice", choices=("auto", "sol", "neon", "dsh", "lite", "free", "helium"))
    set_layer.add_argument(
        "--set-default-choice",
        choices=("auto", "sol", "neon", "dsh", "lite", "free", "helium"),
        help="Explicitly set diy.layers.<layer>.default_choice without tying it to --choice.",
    )
    set_layer.add_argument(
        "--redirect-dsh-to-helium",
        choices=("true", "false"),
        help="Set execution_routing.redirect_dsh_to_helium.",
    )
    set_layer.add_argument("--agent")
    set_layer.add_argument("--model")
    set_layer.add_argument("--display")
    set_layer.add_argument("--effort")

    args = parser.parse_args()
    path = Path(args.config)
    config = load_config(path)

    if args.command == "show":
        payload = config.get("diy", {})
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.command == "detect-env":
        report = detect_environment(config)
        if args.apply:
            updated, changes = apply_detected_env(config, report)
            if changes:
                save_config(updated, path)
            report["applied"] = True
            report["changes"] = changes
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    diy = config.setdefault("diy", {})
    quota = diy.setdefault("quota_fields", {})
    policy = config.setdefault("routing_policy", {})
    quota_updates = {
        "neon_20x_weekly_min_remaining_percent": getattr(args, "neon_20x_weekly", None),
        "gpt_pro_weekly_min_remaining_percent": getattr(args, "gpt_pro_weekly", None),
    }
    policy_keys = {
        "neon_20x_weekly_min_remaining_percent": "neon_main_weekly_min_remaining_percent",
        "gpt_pro_weekly_min_remaining_percent": "sol_weekly_min_remaining_percent",
    }

    if args.command == "set-premium-mode":
        prem = config.setdefault("premium_upgrade_policy", {})
        prem["mode"] = args.mode
        save_config(config, path)
        print(json.dumps(config["premium_upgrade_policy"], ensure_ascii=False, indent=2))
        return 0

    if args.command == "set-quota":
        for key, value in quota_updates.items():
            if value is None:
                continue
            if not 0 <= value <= 100:
                raise SystemExit(f"{key} must be between 0 and 100")
            quota[key] = value
            policy[policy_keys[key]] = value
    else:
        layers = diy.setdefault("layers", {})
        layer = layers.setdefault(args.layer, {})
        if args.set_default_choice is not None:
            layer["default_choice"] = args.set_default_choice
        if args.redirect_dsh_to_helium is not None:
            exec_routing = config.setdefault("execution_routing", {})
            exec_routing["redirect_dsh_to_helium"] = args.redirect_dsh_to_helium == "true"
        if args.choice is not None:
            if args.set_default_choice is None:
                layer["default_choice"] = args.choice
            choices = layer.get("choices")
            if isinstance(choices, dict) and args.choice in choices:
                layer = choices[args.choice]
            elif args.layer == "analysis" and args.choice in ("sol", "neon"):
                layer = layer.setdefault("choices", {}).setdefault(args.choice, {})
        for key in ("agent", "model", "display", "effort"):
            value = getattr(args, key)
            if value:
                layer[key] = value

    save_config(config, path)
    print(json.dumps(config["diy"], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
