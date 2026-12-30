#!/usr/bin/env python3
"""Inspect and edit non-secret quota-router DIY settings."""

from __future__ import annotations

import argparse
import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dispatch_execution import AGENT_ALLOWED_EFFORTS, normalize_effort_for_agent
from quota_router import CONFIG_PATH, load_config, resolve_orca_bin, resolve_sol_quota_source


def save_config(config: dict[str, Any], path: Path) -> None:
    """Atomically write JSON config using same-directory temp file + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(config, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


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


def _extract_bot_names(payload: dict[str, Any] | None) -> list[str]:
    if not isinstance(payload, dict):
        return []
    result = payload.get("result", payload)
    bots = result.get("bots") if isinstance(result, dict) else None
    if not isinstance(bots, list):
        return []
    names: list[str] = []
    for b in bots:
        if isinstance(b, dict):
            name = str(b.get("name") or b.get("id") or "").strip()
            if name:
                names.append(name)
        elif isinstance(b, str) and b.strip():
            names.append(b.strip())
    return names


def _extract_bot_count(payload: dict[str, Any] | None) -> int:
    return len(_extract_bot_names(payload))


PLACEHOLDER_NEON_ACCOUNT_ID = "00000000-0000-0000-0000-000000000001"


def _extract_active_neon_account(payload: dict[str, Any] | None) -> tuple[str | None, str | None]:
    """Extract (active_account_id, email_or_label) from `orca account list --json`."""
    if not isinstance(payload, dict):
        return None, None
    res = payload.get("result") if isinstance(payload.get("result"), dict) else payload
    active_id = str(res.get("activeAccountId") or "").strip() or None
    accounts = res.get("accounts") if isinstance(res.get("accounts"), list) else []
    if not active_id:
        for acc in accounts:
            if isinstance(acc, dict) and acc.get("active"):
                active_id = str(acc.get("id") or "").strip() or None
                break
    label: str | None = None
    if active_id:
        for acc in accounts:
            if isinstance(acc, dict) and str(acc.get("id") or "").strip() == active_id:
                label = str(acc.get("email") or acc.get("name") or acc.get("label") or "").strip() or None
                break
    return active_id, label


def _detect_gateway_prefix(model_ids: list[str], config: dict[str, Any] | None = None) -> str:
    """Detect Magpie gateway model prefix ONLY from live probed `orca agent models` output.

    Never treat template strings inside `config.example.json` / `config.json` as proof of Magpie.
    """
    joined = [str(m) for m in (model_ids or []) if isinstance(m, str)]
    if any("nas-magpie/group/" in m for m in joined):
        return "nas-magpie/group/"
    if any("nas/group/" in m for m in joined):
        return "nas/group/"
    return ""


def detect_native_pairing_warnings(config: dict[str, Any]) -> list[str]:
    """Return gentle non-blocking warnings when L2 analysis presets do not use native agent bases."""
    warnings: list[str] = []
    layers = (config.get("diy") or {}).get("layers") or {}
    analysis_choices = (layers.get("analysis") or {}).get("choices") or {}
    if not isinstance(analysis_choices, dict):
        return warnings

    for key, item in analysis_choices.items():
        if not isinstance(item, dict):
            continue
        k = str(key).strip().lower()
        agent = str(item.get("agent") or "").strip().lower()
        model = str(item.get("model") or "").strip().lower()
        if not agent:
            continue

        expected_agent = ""
        family_label = ""
        if k == "sol" or any(tok in model for tok in ("sol", "astra", "gpt")):
            expected_agent = "codex"
            family_label = "GPT Sol/Astra"
        elif k == "neon" or any(tok in model for tok in ("neon", "carbon", "gemini")):
            expected_agent = "antigravity"
            family_label = "Gemini Neon/Carbon"
        elif k == "claude" or any(tok in model for tok in ("claude", "opus", "sonnet", "haiku")):
            expected_agent = "claude"
            family_label = "Claude Opus/Sonnet"

        if expected_agent and agent != expected_agent:
            warnings.append(
                f"第二层 analysis.choices.{key}（{item.get('model') or key}）当前底座为 `{agent}`，"
                f"推荐原生配对：{family_label} ↔ `{expected_agent}`（仅提示，不自动改写）。"
            )
    return warnings


def _build_display_label(layer: str, choice_key: str, agent: str, model: str, *, enabled: bool | None = None) -> str:
    ag = agent.strip() or choice_key
    mod = model.strip()
    if layer == "router":
        return f"{ag}-{mod}" if mod else ag
    if layer == "analysis":
        if choice_key == "claude":
            suffix = "（已启用，仅手动切换/指定，不自动兜底）" if enabled else "（可选，仅手动切换/指定，不自动兜底）"
            return f"Claude Code · {mod or 'claude-opus-5-6'}{suffix}" if ag.lower() == "claude" else f"{ag}-{mod}{suffix}"
        return f"{ag}-{mod}" if mod else ag
    if layer == "execution":
        if choice_key == "free":
            return f"{ag}-free（仅简单任务）"
        if choice_key == "helium":
            return f"{ag}-{mod or 'gemini-helium'}"
        return f"{ag} · {mod}" if mod else ag
    return f"{ag} · {mod}" if mod else ag


def detect_environment(
    config: dict[str, Any],
    *,
    installed_payload: dict[str, Any] | None = None,
    models_payload: dict[str, Any] | None = None,
    bots_payload: dict[str, Any] | None = None,
    accounts_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Read-only host environment probe for multi-host quota-router adaptation."""
    installed_agents = _extract_installed_agents(
        installed_payload if installed_payload is not None else _run_orca_json_safe(["agent", "installed"])
    )
    model_ids = _extract_model_ids(
        models_payload if models_payload is not None else _run_orca_json_safe(["agent", "models"])
    )
    bot_payload_eff = bots_payload if bots_payload is not None else _run_orca_json_safe(["bot", "list"])
    bot_names = _extract_bot_names(bot_payload_eff)
    bot_count = len(bot_names)
    acc_payload_eff = accounts_payload if accounts_payload is not None else (
        _run_orca_json_safe(["account", "list"]) if installed_payload is None else None
    )
    active_neon_account_id, active_neon_account_label = _extract_active_neon_account(acc_payload_eff)

    if "dsh" in installed_agents:
        host_type = "dsh_host"
    elif "codex" in installed_agents:
        host_type = "codex_only_host"
    elif "antigravity" in installed_agents:
        host_type = "antigravity_only_host"
    else:
        host_type = "unknown"

    has_dsh = "dsh" in installed_agents
    has_codex = "codex" in installed_agents
    has_antigravity = "antigravity" in installed_agents
    has_claude = "claude" in installed_agents or (installed_payload is None and bool(shutil.which("claude")))
    has_grok = "grok" in installed_agents
    has_pi = "pi" in installed_agents

    detected_prefix = _detect_gateway_prefix(model_ids, config)
    has_helium = any("gemini-helium" in m.lower() or "helium" in m.lower() for m in model_ids)
    has_helium_ready = has_helium or (has_antigravity and not model_ids)
    has_free_model = any("group/free" in m.lower() for m in model_ids)

    has_dsh_gateway = bool(has_dsh or detected_prefix)
    primary_agent = "dsh" if has_dsh else ("codex" if has_codex else ("antigravity" if has_antigravity else "dsh"))
    flash_model = f"{detected_prefix}deepseek-v4-1-flash" if detected_prefix else ("deepseek-v4-1-flash" if has_dsh else "")
    free_model = f"{detected_prefix}free" if detected_prefix else ("free" if has_dsh else "")
    sol_model = f"{detected_prefix}gpt-6-2-sol" if detected_prefix else "gpt-6.2-sol"
    astra_model = f"{detected_prefix}gpt-6-3-astra" if detected_prefix else "gpt-6.3-astra"
    terra_model = f"{detected_prefix}gpt-6-1-terra" if detected_prefix else "gpt-6.1-terra"
    primary_effort = normalize_effort_for_agent(primary_agent, "low", "low")
    free_effort = normalize_effort_for_agent(primary_agent, "default" if primary_agent == "dsh" else "low", "low")

    # v4 L1 Leader recommendation: AGY Helium first when installed, then dsh, then codex.
    l1_alternatives: list[dict[str, str]] = []
    if has_antigravity and has_helium_ready:
        l1_agent = "antigravity"
        l1_model = "gemini-helium"
        l1_effort = "medium"
        l1_reason = "v4 默认推荐：已探测到 antigravity + gemini-helium，轻量总控体验与速度最优"
        if has_dsh:
            l1_alternatives.append({"agent": "dsh", "model": flash_model, "effort": normalize_effort_for_agent("dsh", "low", "low"), "label": f"dsh / {flash_model} / low（低成本轻量替代）"})
        if has_codex and has_dsh_gateway:
            l1_alternatives.append({"agent": "codex", "model": flash_model, "effort": normalize_effort_for_agent("codex", "low", "low"), "label": f"codex / {flash_model} / low（Codex 轻量替代）"})
    elif has_dsh:
        l1_agent = "dsh"
        l1_model = flash_model
        l1_effort = normalize_effort_for_agent("dsh", "low", "low")
        l1_reason = "未探测到 AGY Helium，由 dsh 底座承接 DeepSeek 轻量总控"
        if has_codex and detected_prefix:
            l1_alternatives.append({"agent": "codex", "model": flash_model, "effort": normalize_effort_for_agent("codex", "low", "low"), "label": f"codex / {flash_model} / low（Codex 轻量替代）"})
    elif has_codex:
        l1_agent = "codex"
        l1_model = flash_model if has_dsh_gateway else terra_model
        l1_effort = normalize_effort_for_agent("codex", "low", "low")
        l1_reason = "无 dsh / AGY，由 codex 底座原生模型承接轻量总控"
    else:
        l1_agent = primary_agent
        l1_model = flash_model or "gemini-helium"
        l1_effort = primary_effort
        l1_reason = "未探测到常用底座，保留默认占位等待手动指定"

    recommended_vendors: list[str] = []
    if has_antigravity:
        recommended_vendors.append("agy")
    if has_codex:
        recommended_vendors.append("codex")

    l3_recommended_mains: list[str] = []
    if has_helium_ready:
        l3_recommended_mains.append("Helium")
    if has_codex:
        l3_recommended_mains.append("Terra")
    if has_dsh_gateway:
        l3_recommended_mains.append("DeepSeek")

    recommended_layer_matrix: dict[str, Any] = {
        "l1": {
            "agent": l1_agent,
            "model": l1_model,
            "effort": l1_effort,
            "reason": l1_reason,
            "alternatives": l1_alternatives,
        },
        "l2": {
            "gemini": {
                "display_name": "💎agy主控",
                "vendor": "agy",
                "agent": "antigravity",
                "model": "gemini-4-neon",
                "effort": "high",
                "upgrade_model": "gemini-4-carbon",
                "manual_opus_model": "claude-opus-5-5",
                "installed": has_antigravity,
                "native_pairing": "Gemini Neon/Carbon + 手动 Opus 5.5 ↔ antigravity",
            },
            "gpt": {
                "display_name": "🧭gpt主控",
                "vendor": "codex",
                "agent": "codex",
                "model": sol_model,
                "effort": "medium",
                "upgrade_model": astra_model,
                "installed": has_codex,
                "native_pairing": "GPT Sol/Astra ↔ codex",
            },
            "claude": {
                "display_name": "Claude Code 手动专属",
                "vendor": "claude",
                "agent": "claude",
                "model": "claude-opus-5-6",
                "fable_model": "claude-fable-5-2",
                "effort": "high",
                "enabled": False,
                "manual_only": True,
                "owner_approved_only": True,
                "installed": has_claude,
                "native_pairing": "Claude Opus 5.6 / Fable ↔ claude",
            },
            "recommended_vendors": recommended_vendors,
        },
        "l3": {
            "default_choice": "auto",
            "recommended_mains": l3_recommended_mains,
            "primary": {
                "agent": primary_agent,
                "model": flash_model or (terra_model if has_codex else "gemini-helium"),
                "effort": primary_effort,
                "installed": has_dsh_gateway,
                "enabled": has_dsh_gateway,
            },
            "helium": {
                "agent": "antigravity",
                "model": "gemini-helium",
                "effort": "medium",
                "installed": has_helium_ready,
                "enabled": has_helium_ready,
            },
            "terra": {
                "agent": "codex",
                "model": terra_model,
                "effort": "medium",
                "installed": has_codex,
                "enabled": has_codex,
                "note": "仓库级可合并修复 / 后端边界（v4 三主力之一）",
            },
            "free": {
                "agent": primary_agent,
                "model": free_model or (terra_model if has_codex else "gemini-helium"),
                "effort": free_effort,
                "installed": has_dsh_gateway or has_free_model,
                "enabled": has_dsh_gateway or has_free_model,
                "note": "仅用于简单任务（low）与非关键任务兜底（无 Magpie/dsh 时自动禁用）",
            },
        },
        "plan_tiers": {
            "recommended_tier": "standard",
            "neon_tier": "standard",
            "sol_allowed_plans": ["plus", "pro"],
            "options": ["standard", "5x", "20x"],
            "note": "默认安全选 standard（$20+$20 保护 5h >= 20%，禁用 Astra/Carbon 自动升配）；请确认两端实际为 20x / 5x / standard。",
        },
    }

    existing_exec_routing = config.get("execution_routing") if isinstance(config.get("execution_routing"), dict) else {}
    recommended_execution_routing = {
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
        "snapshot_cache_max_age_minutes": existing_exec_routing.get("snapshot_cache_max_age_minutes", 2),
        "concurrency_soft_limits": existing_exec_routing.get(
            "concurrency_soft_limits", {"helium": 1, "terra": 1, "dsh": 1}
        ),
    }

    recommended_execution_choices: dict[str, dict[str, Any]] = {
        "dsh": {
            "agent": primary_agent,
            "model": flash_model,
            "effort": primary_effort,
            "enabled": has_dsh_gateway,
            "display": f"{primary_agent} · DeepSeekV4.1flash" if has_dsh_gateway else f"{primary_agent} · DeepSeek（未探测到 dsh/Magpie，已禁用）",
        },
        "free": {
            "agent": primary_agent,
            "model": free_model,
            "effort": free_effort,
            "enabled": has_dsh_gateway or has_free_model,
            "display": f"{primary_agent}-free（仅简单任务）" if (has_dsh_gateway or has_free_model) else f"{primary_agent}-free（未探测到网关免费池，已禁用）",
        },
        "helium": {
            "agent": "antigravity",
            "model": "gemini-helium",
            "effort": "medium",
            "enabled": has_helium_ready,
            "display": "agy-GeminiHelium",
        },
        "terra": {
            "agent": "codex",
            "model": terra_model,
            "effort": "medium",
            "enabled": has_codex,
            "display": f"codex · {terra_model}",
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
                        f"宿主未安装 dsh，但 router.choices.{rkey} 仍为 dsh（detect-env --apply 不会改动 L1 router，请使用 apply-onboarding 或人工确认）"
                    )

    native_pairing_warnings = detect_native_pairing_warnings(config)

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
        "has_dsh": has_dsh,
        "has_codex": has_codex,
        "has_antigravity": has_antigravity,
        "has_claude": has_claude,
        "has_grok": has_grok,
        "has_pi": has_pi,
        "detected_prefix": detected_prefix,
        "has_helium": has_helium,
        "has_free_model": has_free_model,
        "bot_count": bot_count,
        "bot_names": bot_names,
        "active_neon_account_id": active_neon_account_id,
        "active_neon_account_label": active_neon_account_label,
        "sol_quota_source": sol_quota_source,
        "magpie_detected": magpie_detected,
        "magpie_suggestion": magpie_suggestion,
        "recommended_layer_matrix": recommended_layer_matrix,
        "recommended_execution_routing": recommended_execution_routing,
        "recommended_execution_choices": recommended_execution_choices,
        "native_pairing_warnings": native_pairing_warnings,
        "warnings": warnings,
        "applied": False,
        "changes": [],
    }


def build_onboarding_plan(
    config: dict[str, Any],
    *,
    installed_payload: dict[str, Any] | None = None,
    models_payload: dict[str, Any] | None = None,
    bots_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a v4 adaptive consultation plan with confirmation prompt and Needs-You options."""
    env = detect_environment(
        config,
        installed_payload=installed_payload,
        models_payload=models_payload,
        bots_payload=bots_payload,
    )
    matrix = env["recommended_layer_matrix"]
    l1 = matrix["l1"]
    l2 = matrix["l2"]
    l3 = matrix["l3"]
    plan_tiers = matrix["plan_tiers"]
    magpie_detected = bool(env["magpie_detected"])

    installed_list_str = "、".join(env["installed_agents"]) if env["installed_agents"] else "未探测到"
    bot_names = env.get("bot_names") or []
    bots_desc = f"{env['bot_count']} 个" + (f"（{', '.join(bot_names[:10])}{'...' if len(bot_names) > 10 else ''}）" if bot_names else "")

    l1_options = [f"{l1['agent']} / {l1['model']} (effort={l1['effort']})（推荐）"]
    for alt in l1.get("alternatives") or []:
        l1_options.append(alt["label"])

    l2_installed_summary: list[str] = []
    l2_missing_summary: list[str] = []
    if l2["gemini"]["installed"]:
        l2_installed_summary.append(
            f"💎agy主控（antigravity / {l2['gemini']['model']} · 升配 {l2['gemini']['upgrade_model']} + 手动专属 Opus 5.5）"
        )
    else:
        l2_missing_summary.append("💎agy主控（antigravity 未安装）")
    if l2["gpt"]["installed"]:
        l2_installed_summary.append(
            f"🧭gpt主控（codex / {l2['gpt']['model']} · 升配 {l2['gpt']['upgrade_model']}）"
        )
    else:
        l2_missing_summary.append("🧭gpt主控（codex 未安装）")
    if l2["claude"]["installed"]:
        l2_installed_summary.append(
            f"Claude Code 手动专属（claude / {l2['claude']['model']} / Fable，仅手动指定）"
        )
    else:
        l2_missing_summary.append("Claude Code（claude 未安装，可后续补充）")

    l2_options = [
        (
            f"💎agy主控（{'已装' if l2['gemini']['installed'] else '未装'}：推荐 {l2['gemini']['agent']} / {l2['gemini']['model']} + 手动 Opus 5.5，套餐 20x / 5x / standard）"
        ),
        (
            f"🧭gpt主控（{'已装' if l2['gpt']['installed'] else '未装'}：推荐 {l2['gpt']['agent']} / {l2['gpt']['model']}，套餐 20x / 5x / standard）"
        ),
        (
            f"Claude Code（已探测到 claude：可选手动专属 {l2['claude']['agent']} / {l2['claude']['model']} · {l2['claude']['effort']} / Fable，绝不自动兜底，需显式 --enable-claude）"
            if env["has_claude"]
            else f"Claude Code（未探测到 claude：留好扩展入口，安装后可用 --enable-claude 启用）"
        ),
    ]

    l3_mains_text = " + ".join(l3.get("recommended_mains") or []) or "待手动指定"
    l3_options = [
        f"auto（默认推荐：三主力 [{l3_mains_text}] + free 仅简单任务 low / 兜底）",
        f"helium（固定 AGY Helium）" if l3["helium"]["installed"] else "helium（需先安装 antigravity）",
        f"dsh（固定常规主力 {l3['primary']['agent']} / {l3['primary']['model']}）",
    ]
    quota_options = (
        [
            "magpie（已探测到 Magpie 网关/池，可选改接 Magpie 读取/切换池内 GPT 额度）",
            "orca（默认直读 Orca 原生 Codex 额度，零 SSH）",
        ]
        if magpie_detected
        else [
            "orca（默认推荐：直读 Orca 原生 Codex 额度，零 SSH）",
        ]
    )

    steps = [
        {
            "step": 1,
            "id": "l1_router",
            "title": "第一层（Leader 主聊天）：轻量总控底座与模型",
            "question": "请选择第一层主聊天（Home）使用的底座与轻量模型：",
            "default_recommendation": f"{l1['agent']} / {l1['model']} (effort={l1['effort']})",
            "options": l1_options,
            "apply_flags": ["--l1-agent", "--l1-model", "--l1-effort"],
        },
        {
            "step": 2,
            "id": "l2_analysis",
            "title": "第二层（Analyze 双常驻底座 💎agy主控 / 🧭gpt主控）：套餐档位与原生配对",
            "question": "请确认已装底座与两端套餐档位（默认安全 standard = $20+$20，保护 5h >= 20%），以及是否启用手动专属 Claude Code：",
            "default_recommendation": "、".join(l2_installed_summary) if l2_installed_summary else "未探测到第二层底座",
            "options": l2_options,
            "apply_flags": [
                "--l2-neon-agent", "--l2-neon-model", "--l2-neon-effort",
                "--l2-sol-agent", "--l2-sol-model", "--l2-sol-effort",
                "--l2-claude-agent", "--l2-claude-model", "--l2-claude-effort", "--enable-claude",
                "--neon-tier", "--sol-allowed-plans",
            ],
        },
        {
            "step": 3,
            "id": "l3_execution",
            "title": "第三层（Worker 三主力 + Free 简单任务）",
            "question": "请确认第三层执行主力（Helium + Terra + DeepSeek，按已装动态组装）与简单任务（low）free 底座：",
            "default_recommendation": (
                f"auto：主力 [{l3_mains_text}]；"
                f"DeepSeek {l3['primary']['agent']}/{l3['primary']['model']}、"
                f"Terra {l3['terra']['agent']}/{l3['terra']['model']}({'已装' if l3['terra']['installed'] else '未装'})、"
                f"Helium {l3['helium']['agent']}/{l3['helium']['model']}({'已装' if l3['helium']['installed'] else '未装'})；"
                f"简单任务 {l3['free']['agent']}/{l3['free']['model']} (effort={l3['free']['effort']})"
            ),
            "options": l3_options,
            "apply_flags": [
                "--l3-primary-agent", "--l3-primary-model", "--l3-primary-effort",
                "--l3-helium-agent", "--l3-helium-model", "--l3-helium-effort",
                "--l3-terra-agent", "--l3-terra-model", "--l3-terra-effort",
                "--l3-free-agent", "--l3-free-model", "--l3-free-effort",
                "--l3-default-choice", "--exempt-bots", "--add-choice",
            ],
        },
        {
            "step": 4,
            "id": "quota_source",
            "title": "额度源（GPT/Codex 额度读取方式）",
            "question": (
                "检测到本机存在 Magpie 网关/配置，是否将 GPT 额度源改为 magpie？（默认保持 orca 原生零 SSH）"
                if magpie_detected
                else "未检测到 Magpie，默认直读 Orca 原生 Codex 额度（零 SSH）。是否保持默认？"
            ),
            "default_recommendation": env["sol_quota_source"] or "orca",
            "options": quota_options,
            "apply_flags": ["--sol-quota-source"],
        },
    ]

    prompt_lines = [
        f"已探测到你本机安装的底座：{installed_list_str}"
        + (f"（Claude Code: {'已装' if env['has_claude'] else '未装'}）")
        + f"；Magpie：{'已探测到' if magpie_detected else '未探测到'}；当前 Bot：{bots_desc}。",
        "我为你生成的 v4 推荐三层架构如下（未擅自写入配置）：",
        f"- L1 Leader：{l1['agent']} / {l1['model']} (effort={l1['effort']})",
        f"- L2 Analyze（默认只启已装底座）：" + ("；".join(l2_installed_summary) if l2_installed_summary else "无")
        + (f"（未装留空：{', '.join(l2_missing_summary)}）" if l2_missing_summary else ""),
        f"- L3 Worker（策略 auto）：主力 [{l3_mains_text}] + free 仅简单任务 low / 兜底",
        f"- 套餐档位：默认安全 standard（$20+$20 保护 5h >= 20%）；请确认两端实际是 20x / 5x / standard",
        f"- 额度源：{env['sol_quota_source'] or 'orca'}（后续可随时用 --add-choice 新增自定义模型/底座）",
        "请问直接按此推荐一键落地，还是你想自定义各层模型 / 新增其他底座或模型？",
    ]
    confirmation_prompt = "\n".join(prompt_lines)
    needs_you_ask = {
        "question": "已探测本机底座并生成 v4 推荐三层架构，是否按此推荐落地？",
        "options": [
            "按推荐架构一键落地",
            "调整某层底座/模型或套餐档位",
            "新增自定义模型/豁免 Bot 后再落地",
        ],
        "recommended": 1,
    }

    apply_cmd_parts = [
        "python configure_router.py apply-onboarding",
        f"--l1-agent {l1['agent']} --l1-model {l1['model']} --l1-effort {l1['effort']}",
    ]
    if l2["gemini"]["installed"]:
        apply_cmd_parts.append(
            f"--l2-neon-agent {l2['gemini']['agent']} --l2-neon-model {l2['gemini']['model']} --l2-neon-effort {l2['gemini']['effort']}"
        )
    if l2["gpt"]["installed"]:
        apply_cmd_parts.append(
            f"--l2-sol-agent {l2['gpt']['agent']} --l2-sol-model {l2['gpt']['model']} --l2-sol-effort {l2['gpt']['effort']}"
        )
    apply_cmd_parts.append(
        f"--l3-primary-agent {l3['primary']['agent']} --l3-primary-model {l3['primary']['model']} --l3-primary-effort {l3['primary']['effort']}"
    )
    if l3["helium"]["installed"]:
        apply_cmd_parts.append(
            f"--l3-helium-agent {l3['helium']['agent']} --l3-helium-model {l3['helium']['model']} --l3-helium-effort {l3['helium']['effort']}"
        )
    if l3["terra"]["installed"]:
        apply_cmd_parts.append(
            f"--l3-terra-agent {l3['terra']['agent']} --l3-terra-model {l3['terra']['model']} --l3-terra-effort {l3['terra']['effort']}"
        )
    apply_cmd_parts.extend([
        f"--l3-free-agent {l3['free']['agent']} --l3-free-model {l3['free']['model']} --l3-free-effort {l3['free']['effort']}",
        "--l3-default-choice auto",
        f"--neon-tier {plan_tiers['neon_tier']}",
        f"--sol-allowed-plans {','.join(plan_tiers['sol_allowed_plans'])}",
        f"--sol-quota-source {env['sol_quota_source'] or 'orca'}",
    ])

    special_descriptions = {
        "pi": "仅主人显式指定；可通过 special_workers 或 --add-choice 接入专项链路",
        "opencode": "仅主人显式指定；可通过 special_workers 或 --add-choice 接入第三方 CLI 包装底座",
        "grok": "搜索类/X 搜索自动优先，写码仅手动；不进入自动写码主力池",
    }
    optional_special_agents = [
        {"agent": agent, "manual_only": True,
         "owner_specified_only": agent != "grok", "description": description}
        for agent, description in special_descriptions.items()
        if agent in env["installed_agents"]
    ]
    return {
        "schema_version": 4,
        "optional_special_agents": optional_special_agents,
        "environment": {
            "host_type": env["host_type"],
            "installed_agents": env["installed_agents"],
            "has_dsh": env["has_dsh"],
            "has_codex": env["has_codex"],
            "has_antigravity": env["has_antigravity"],
            "has_claude": env["has_claude"],
            "has_grok": env["has_grok"],
            "has_pi": env["has_pi"],
            "has_helium": env["has_helium"],
            "has_free_model": env["has_free_model"],
            "detected_prefix": env["detected_prefix"],
            "magpie_detected": env["magpie_detected"],
            "sol_quota_source": env["sol_quota_source"],
            "bot_count": env["bot_count"],
            "bot_names": bot_names,
        },
        "recommended_layer_matrix": matrix,
        "confirmation_prompt": confirmation_prompt,
        "needs_you_ask": needs_you_ask,
        "native_pairing_warnings": env["native_pairing_warnings"],
        "warnings": env["warnings"],
        "steps": steps,
        "apply_example_command": " ".join(apply_cmd_parts),
    }


def format_onboarding_plan_text(plan: dict[str, Any]) -> str:
    env = plan["environment"]
    lines = [
        "=== Orca Quota Router v4 首次接入自适应引导清单（Onboarding） ===",
        f"宿主类型: {env['host_type']} | 已装底座: {', '.join(env['installed_agents']) or '(未探测到)'} | Claude Code: {'已装' if env['has_claude'] else '未装'}",
        f"网关前缀: {env['detected_prefix'] or '(无前缀)'} | Magpie: {'已探测到' if env['magpie_detected'] else '未探测到'} | 当前额度源: {env['sol_quota_source']} | Bot 数: {env['bot_count']}",
        "",
        "【向用户展示的确认摘要（confirmation_prompt）】",
        plan.get("confirmation_prompt", ""),
        "",
    ]
    if plan.get("optional_special_agents"):
        lines.append("【已安装的可选专项底座】")
        for special in plan["optional_special_agents"]:
            lines.append(f"  - {special['agent']}: {special['description']}")
        lines.append("")
    ask = plan.get("needs_you_ask") or {}
    if ask.get("options"):
        lines.append(f"【Needs you 询问选项】{ask.get('question', '')}")
        for idx, opt in enumerate(ask["options"], 1):
            mark = "（推荐）" if idx == ask.get("recommended") else ""
            lines.append(f"  {idx}. {opt}{mark}")
        lines.append("")
    for s in plan["steps"]:
        lines.append(f"[{s['step']}] {s['title']}")
        lines.append(f"    问题: {s['question']}")
        lines.append(f"    推荐: {s['default_recommendation']}")
        for opt in s["options"]:
            lines.append(f"      - {opt}")
        lines.append(f"    参数: {' '.join(s['apply_flags'])}")
        lines.append("")
    if plan.get("native_pairing_warnings"):
        lines.append("【原生底座配对提示】")
        for w in plan["native_pairing_warnings"]:
            lines.append(f"  - {w}")
        lines.append("")
    lines.append("示例应用命令（等用户确认后再执行）:")
    lines.append(f"  {plan['apply_example_command']}")
    return "\n".join(lines)


def _parse_add_choice(spec: str) -> tuple[str, str, str, str, str]:
    """Parse `<layer>:<key>:<agent>:<model>:<effort>` (preserving colons inside `<model>`)."""
    parts = spec.split(":")
    if len(parts) < 5:
        raise ValueError(f"--add-choice must be <layer>:<key>:<agent>:<model>:<effort>, got: {spec!r}")
    layer = parts[0].strip().lower()
    key = parts[1].strip()
    agent = parts[2].strip()
    effort = parts[-1].strip()
    model = ":".join(parts[3:-1]).strip()
    if layer not in ("router", "analysis", "execution"):
        raise ValueError(f"--add-choice layer must be router|analysis|execution, got: {layer!r}")
    if not (key and agent and model and effort):
        raise ValueError(f"--add-choice fields must be non-empty, got: {spec!r}")
    return layer, key, agent, model, effort


def _parse_csv_list(raw: str, *, lower: bool = False) -> list[str]:
    items: list[str] = []
    seen: set[str] = set()
    for part in raw.split(","):
        val = part.strip()
        if lower:
            val = val.lower()
        if val and val not in seen:
            seen.add(val)
            items.append(val)
    return items


def apply_onboarding_config(
    config: dict[str, Any],
    *,
    l1_agent: str | None = None,
    l1_model: str | None = None,
    l1_effort: str | None = None,
    l2_neon_agent: str | None = None,
    l2_neon_model: str | None = None,
    l2_neon_effort: str | None = None,
    l2_sol_agent: str | None = None,
    l2_sol_model: str | None = None,
    l2_sol_effort: str | None = None,
    l2_claude_agent: str | None = None,
    l2_claude_model: str | None = None,
    l2_claude_effort: str | None = None,
    enable_claude: bool = False,
    l3_primary_agent: str | None = None,
    l3_primary_model: str | None = None,
    l3_primary_effort: str | None = None,
    l3_helium_agent: str | None = None,
    l3_helium_model: str | None = None,
    l3_helium_effort: str | None = None,
    l3_terra_agent: str | None = None,
    l3_terra_model: str | None = None,
    l3_terra_effort: str | None = None,
    l3_free_agent: str | None = None,
    l3_free_model: str | None = None,
    l3_free_effort: str | None = None,
    l3_default_choice: str | None = None,
    neon_tier: str | None = None,
    neon_account_id: str | None = None,
    sol_allowed_plans: str | None = None,
    exempt_bots: str | None = None,
    add_choices: list[str] | None = None,
    sol_quota_source: str | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Apply only explicitly passed onboarding fields without touching analysis_chats or unspecified fields."""
    updated = copy.deepcopy(config)
    changes: list[str] = []

    def _update_choice(
        layer_name: str,
        choice_key: str,
        agent: str | None,
        model: str | None,
        effort: str | None,
        *,
        enable_flag: bool = False,
    ) -> None:
        if agent is None and model is None and effort is None and not enable_flag:
            return
        layers = updated.setdefault("diy", {}).setdefault("layers", {})
        layer = layers.setdefault(layer_name, {})
        choices = layer.setdefault("choices", {})
        cur = choices.get(choice_key)
        if not isinstance(cur, dict):
            cur = {}
            choices[choice_key] = cur
        if agent is not None:
            cur["agent"] = agent
            changes.append(f"diy.layers.{layer_name}.choices.{choice_key}.agent = {agent}")
        if model is not None:
            cur["model"] = model
            changes.append(f"diy.layers.{layer_name}.choices.{choice_key}.model = {model}")
        if effort is not None:
            cur["effort"] = effort
            changes.append(f"diy.layers.{layer_name}.choices.{choice_key}.effort = {effort}")
        if choice_key == "claude" and layer_name == "analysis":
            if enable_flag:
                cur["enabled"] = True
                changes.append("diy.layers.analysis.choices.claude.enabled = True")
            elif "enabled" not in cur:
                cur["enabled"] = False
            cur["manual_only"] = True
            cur.setdefault("owner_approved_only", True)
        cur["display"] = _build_display_label(
            layer_name,
            choice_key,
            str(cur.get("agent") or ""),
            str(cur.get("model") or ""),
            enabled=bool(cur.get("enabled")) if choice_key == "claude" and layer_name == "analysis" else None,
        )

    _update_choice("router", "dsh", l1_agent, l1_model, l1_effort)
    _update_choice("analysis", "neon", l2_neon_agent, l2_neon_model, l2_neon_effort)
    _update_choice("analysis", "sol", l2_sol_agent, l2_sol_model, l2_sol_effort)
    _update_choice(
        "analysis",
        "claude",
        l2_claude_agent,
        l2_claude_model,
        l2_claude_effort,
        enable_flag=enable_claude,
    )
    _update_choice("execution", "dsh", l3_primary_agent, l3_primary_model, l3_primary_effort)
    _update_choice("execution", "helium", l3_helium_agent, l3_helium_model, l3_helium_effort)
    _update_choice("execution", "terra", l3_terra_agent, l3_terra_model, l3_terra_effort)
    _update_choice("execution", "free", l3_free_agent, l3_free_model, l3_free_effort)

    if l3_default_choice is not None:
        exec_layer = updated.setdefault("diy", {}).setdefault("layers", {}).setdefault("execution", {})
        exec_layer["default_choice"] = l3_default_choice
        changes.append(f"diy.layers.execution.default_choice = {l3_default_choice}")

    if neon_tier is not None:
        neon_main = updated.setdefault("neon", {}).setdefault("roles", {}).setdefault("main", {})
        neon_main["tier"] = neon_tier
        meta = updated.setdefault("onboarding_meta", {})
        meta["tier_confirmed_by_owner"] = True
        meta["confirmed_tier"] = neon_tier
        meta["confirmed_at"] = datetime.now(timezone.utc).isoformat()
        changes.append(f"neon.roles.main.tier = {neon_tier}")

    if neon_account_id is not None:
        aid = str(neon_account_id).strip()
        if aid:
            neon_main = updated.setdefault("neon", {}).setdefault("roles", {}).setdefault("main", {})
            neon_main["account_id"] = aid
            changes.append(f"neon.roles.main.account_id = {aid}")

    if sol_allowed_plans is not None:
        plans = _parse_csv_list(sol_allowed_plans, lower=True)
        if not plans:
            raise ValueError("--sol-allowed-plans must contain at least one plan name (e.g. pro or plus,pro)")
        updated.setdefault("routing_policy", {})["sol_allowed_plans"] = plans
        updated.setdefault("sol", {})["enabled_plans"] = list(plans)
        changes.append(f"routing_policy.sol_allowed_plans = {plans}")
        changes.append(f"sol.enabled_plans = {plans}")

    if exempt_bots is not None:
        bots = _parse_csv_list(exempt_bots, lower=False)
        updated["three_layer_exempt_bots"] = bots
        changes.append(f"three_layer_exempt_bots = {bots}")

    if add_choices:
        for spec in add_choices:
            layer_name, choice_key, agent, model, effort = _parse_add_choice(spec)
            _update_choice(layer_name, choice_key, agent, model, effort)

    if sol_quota_source is not None:
        sol_cfg = updated.setdefault("sol", {})
        sol_cfg["quota_source"] = sol_quota_source
        changes.append(f"sol.quota_source = {sol_quota_source}")

    return updated, changes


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
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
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

    onboarding = subparsers.add_parser(
        "onboarding-plan",
        help="Probe host agents and print a 4-step layer-by-layer onboarding consultation checklist.",
    )
    onboarding.add_argument("--json", action="store_true", help="Output structured JSON instead of human-readable text.")

    doctor = subparsers.add_parser("doctor", help="Host integration audit.")
    doctor.add_argument("--json", action="store_true")
    doctor.add_argument("--config", default=argparse.SUPPRESS)
    doctor.add_argument("--strict", action="store_true")
    doctor.add_argument("--fix-safe", action="store_true")
    doctor.add_argument("--skip-memory-audit", action="store_true")

    apply_onb = subparsers.add_parser(
        "apply-onboarding",
        help="Atomically apply explicitly provided onboarding choices without touching unspecified fields or analysis_chats.",
    )
    apply_onb.add_argument("--l1-agent")
    apply_onb.add_argument("--l1-model")
    apply_onb.add_argument("--l1-effort")
    apply_onb.add_argument("--l2-neon-agent")
    apply_onb.add_argument("--l2-neon-model")
    apply_onb.add_argument("--l2-neon-effort")
    apply_onb.add_argument("--l2-sol-agent")
    apply_onb.add_argument("--l2-sol-model")
    apply_onb.add_argument("--l2-sol-effort")
    apply_onb.add_argument("--l2-claude-agent")
    apply_onb.add_argument("--l2-claude-model")
    apply_onb.add_argument("--l2-claude-effort")
    apply_onb.add_argument("--enable-claude", action="store_true")
    apply_onb.add_argument("--l3-primary-agent")
    apply_onb.add_argument("--l3-primary-model")
    apply_onb.add_argument("--l3-primary-effort")
    apply_onb.add_argument("--l3-helium-agent")
    apply_onb.add_argument("--l3-helium-model")
    apply_onb.add_argument("--l3-helium-effort")
    apply_onb.add_argument("--l3-terra-agent")
    apply_onb.add_argument("--l3-terra-model")
    apply_onb.add_argument("--l3-terra-effort")
    apply_onb.add_argument("--l3-free-agent")
    apply_onb.add_argument("--l3-free-model")
    apply_onb.add_argument("--l3-free-effort")
    apply_onb.add_argument("--l3-default-choice", choices=("auto", "helium", "dsh", "terra"))
    apply_onb.add_argument("--neon-tier", choices=("20x", "5x", "standard"))
    apply_onb.add_argument("--neon-account-id", help="Bind real Orca activeAccountId for neon.roles.main.account_id.")
    apply_onb.add_argument("--sol-allowed-plans", help="Comma-separated allowed GPT/Codex plans, e.g. pro or plus,pro.")
    apply_onb.add_argument("--exempt-bots", help="Comma-separated bot names exempt from L2/L3 split, e.g. Router,Hub.")
    apply_onb.add_argument(
        "--add-choice",
        action="append",
        dest="add_choices",
        metavar="LAYER:KEY:AGENT:MODEL:EFFORT",
        help="Repeatable. Register a custom model/backend into diy.layers.<layer>.choices.<key>.",
    )
    apply_onb.add_argument("--sol-quota-source", choices=("orca", "magpie", "auto"))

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
    set_layer.add_argument("--choice", choices=("auto", "sol", "neon", "claude", "dsh", "lite", "free", "helium"))
    set_layer.add_argument(
        "--enabled",
        choices=("true", "false"),
        help="Enable/disable an optional manual-only choice such as analysis.choices.claude.",
    )
    set_layer.add_argument(
        "--set-default-choice",
        choices=("auto", "helium", "dsh"),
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
    if args.command == "doctor":
        from router_doctor import run_doctor, format_doctor
        if args.fix_safe:
            cfg = load_config(path)
            switch = cfg.setdefault("chat_switch", {})
            left, right = cfg.get("three_layer_exempt_bots", []), switch.get("exempt_bots", [])
            if not isinstance(left, list) or not isinstance(right, list) or not all(isinstance(x, str) for x in left + right):
                raise ValueError("exempt bot lists must contain strings")
            merged = list(dict.fromkeys(left + right))
            if left != merged or right != merged:
                cfg["three_layer_exempt_bots"] = merged
                switch["exempt_bots"] = merged
                save_config(cfg, path)
        report = run_doctor(path, skip_memory_audit=args.skip_memory_audit)
        print(json.dumps(report, ensure_ascii=False, indent=2) if args.json else format_doctor(report))
        return 1 if args.strict and report["needs_action_count"] else 0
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

    if args.command == "onboarding-plan":
        plan = build_onboarding_plan(config)
        if args.json:
            print(json.dumps(plan, ensure_ascii=False, indent=2))
        else:
            print(format_onboarding_plan_text(plan))
        return 0

    if args.command == "apply-onboarding":
        eff_neon_account_id = args.neon_account_id
        if not eff_neon_account_id and args.neon_tier is None:
            cur_aid = str((((config.get("neon") or {}).get("roles") or {}).get("main") or {}).get("account_id") or "").strip()
            if not cur_aid or cur_aid == PLACEHOLDER_NEON_ACCOUNT_ID:
                probed_aid, _ = _extract_active_neon_account(_run_orca_json_safe(["account", "list"]))
                if probed_aid:
                    eff_neon_account_id = probed_aid
        updated, changes = apply_onboarding_config(
            config,
            l1_agent=args.l1_agent,
            l1_model=args.l1_model,
            l1_effort=args.l1_effort,
            l2_neon_agent=args.l2_neon_agent,
            l2_neon_model=args.l2_neon_model,
            l2_neon_effort=args.l2_neon_effort,
            l2_sol_agent=args.l2_sol_agent,
            l2_sol_model=args.l2_sol_model,
            l2_sol_effort=args.l2_sol_effort,
            l2_claude_agent=args.l2_claude_agent,
            l2_claude_model=args.l2_claude_model,
            l2_claude_effort=args.l2_claude_effort,
            enable_claude=bool(args.enable_claude),
            l3_primary_agent=args.l3_primary_agent,
            l3_primary_model=args.l3_primary_model,
            l3_primary_effort=args.l3_primary_effort,
            l3_helium_agent=args.l3_helium_agent,
            l3_helium_model=args.l3_helium_model,
            l3_helium_effort=args.l3_helium_effort,
            l3_terra_agent=args.l3_terra_agent,
            l3_terra_model=args.l3_terra_model,
            l3_terra_effort=args.l3_terra_effort,
            l3_free_agent=args.l3_free_agent,
            l3_free_model=args.l3_free_model,
            l3_free_effort=args.l3_free_effort,
            l3_default_choice=args.l3_default_choice,
            neon_tier=args.neon_tier,
            neon_account_id=eff_neon_account_id,
            sol_allowed_plans=args.sol_allowed_plans,
            exempt_bots=args.exempt_bots,
            add_choices=args.add_choices,
            sol_quota_source=args.sol_quota_source,
        )
        if changes:
            save_config(updated, path)
        result = {
            "applied": bool(changes),
            "changes": changes,
            "config_path": str(path),
            "sol_quota_source": resolve_sol_quota_source(updated),
            "native_pairing_warnings": detect_native_pairing_warnings(updated),
            "diy": updated.get("diy", {}),
        }
        print(json.dumps(result, ensure_ascii=False, indent=2))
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
            is_manual_only_claude = args.layer == "analysis" and args.choice == "claude"
            if args.set_default_choice is None and not is_manual_only_claude:
                layer["default_choice"] = args.choice
            choices = layer.get("choices")
            if isinstance(choices, dict) and args.choice in choices:
                layer = choices[args.choice]
            elif args.layer == "analysis" and args.choice in ("sol", "neon", "claude"):
                layer = layer.setdefault("choices", {}).setdefault(args.choice, {})
            if is_manual_only_claude:
                layer.setdefault("agent", "claude")
                layer.setdefault("model", "claude-opus-5-6")
                layer.setdefault("effort", "high")
                layer.setdefault("enabled", False)
                layer["manual_only"] = True
                layer["owner_approved_only"] = True
        for key in ("agent", "model", "display", "effort"):
            value = getattr(args, key)
            if value:
                layer[key] = value
        if args.enabled is not None:
            layer["enabled"] = args.enabled == "true"
        if args.layer == "analysis" and args.choice == "claude" and not args.display:
            layer["display"] = _build_display_label(
                "analysis",
                "claude",
                str(layer.get("agent") or "claude"),
                str(layer.get("model") or "claude-opus-5-6"),
                enabled=bool(layer.get("enabled")),
            )

    save_config(config, path)
    print(json.dumps(config["diy"], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
