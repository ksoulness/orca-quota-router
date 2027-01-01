#!/usr/bin/env python3
"""v4 Layer 3 Execution Launcher: spawn supervised Orca `[工作者]` child workers (`orca orchestration worker-start`).

- Default choice is `auto`: low uses free, medium/high balance the active load, sprint, quota and task kind.
- `helium` checks Neon AGY quota eligibility before launch.
- `self-neon` / `self-sol` require `--owner-approved` (when owner explicitly authorizes the expensive
  model to execute work itself, it STILL runs as an isolated Layer 3 `[工作者]` child worker that
  auto-closes 2 minutes after finishing, keeping the fixed Layer 2 Analysis chat spotless).
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from quota_router import CONFIG_PATH, load_config, resolve_orca_bin


OWNER_APPROVED_CHOICES = frozenset({"self-neon", "self-sol", "pi-ultra-neon", "pi-ultra-carbon"})
PROTECTED_MODEL_TOKENS = ("astra", "carbon", "opus", "fable", "gemini-4-neon", "gpt-6-2-sol", "gpt-6.2-sol", "gpt-5.4-pro")
CRITICAL_TASK_KINDS = frozenset({"backend", "fix", "ops", "review"})
MAIN_POOLS = ("helium", "terra", "dsh")
PAID_MAIN_CHOICES = frozenset(MAIN_POOLS)
COMPLEXITY_LEVELS = ("low", "medium", "high")
TASK_KINDS = ("auto", "frontend", "ui", "docs", "backend", "fix", "ops", "bulk", "review")
MERGE_MODES = ("auto", "supervised", "manual")
CRITICAL_TAGS = frozenset({"critical", "prod", "trading", "live"})
DEFAULT_ROUTING_TAGS: dict[str, str] = {
    "frontend": "frontend",
    "ui": "ui",
    "docs": "docs",
    "backend": "backend",
    "fix": "fix",
    "ops": "ops",
    "review": "review",
    "bulk": "bulk",
    "batch": "bulk",
}
MAX_ORDER_ENTRIES = 50
TASK_KIND_PREFERENCES = {
    "frontend": "helium", "ui": "helium", "docs": "helium",
    "backend": "terra", "fix": "terra", "ops": "terra", "review": "terra",
    "bulk": "dsh",
}
EXECUTION_CHOICES = ("freecode", "dsh", "free", "lite", "helium", "terra", "auto", "self-neon", "self-sol", "pi-ultra", "pi-ultra-neon", "pi-ultra-carbon")
EXECUTION_DEFAULTS = {
    "freecode": ("dsh", "freecode/deepseek-flash-1214", "low"),
    "dsh": ("dsh", "nas/group/deepseek-v4-1-flash", "low"),
    "free": ("dsh", "nas/group/free", "xhigh"),
    "lite": ("dsh", "nas/group/free", "xhigh"),  # retired alias -> free
    "helium": ("antigravity", "gemini-helium", "medium"),
    "terra": ("codex", "nas/group/gpt-6-1-terra", "medium"),
    "self-neon": ("antigravity", "gemini-4-neon", "high"),
    "self-sol": ("codex", "nas/group/gpt-6-2-sol", "medium"),
    "pi-ultra": ("pi", "google-ai-ultra/gemini-helium", "medium"),
    "pi-ultra-neon": ("pi", "google-ai-ultra/gemini-4-neon", "high"),
    "pi-ultra-carbon": ("pi", "google-ai-ultra/gemini-4-carbon", "high"),
}

DEFAULT_EXECUTION_ROUTING: dict[str, Any] = {
    "prefer_freecode_first": True,
    "freecode_fallback_chain": ["freecode", "wb2api", "helium", "free"],
    "wb2api_min_remaining_percent": 10.0,
    "redirect_dsh_to_helium": False,
    "prefer_helium_when_neon_weekly_min_percent": 30.0,
    "prefer_helium_when_neon_5h_min_percent": 10.0,
    "prefer_terra_when_gpt_5h_min_percent": 10.0,
    "standard_tier_min_5h_percent": 20.0,
    "prefer_helium_before_reset_hours": 48.0,
    "prefer_helium_before_reset_min_weekly_percent": 15.0,
    "snapshot_cache_max_age_minutes": 2,
    "concurrency_soft_limits": dict.fromkeys(MAIN_POOLS, 1),
}

DEFAULT_FREECODE_CONFIG: dict[str, Any] = {
    "enabled": False,
    "plugin_dir": "",
    "relay_config_path": r"%USERPROFILE%\.freecode\native\desktop\config\opencode\opencode.json",
    "process_name": "freecode.exe",
    "relay_probe_timeout_seconds": 1.5,
    "status_url": None,
    "min_remaining_percent": 10.0,
    "skip_all_on_promotion_exhausted": True,
    "model_priority": {
        "low": ["deepseek-flash-1214", "muse-ember"],
        "medium": ["deepseek-flash-1214", "muse-ember"],
        "high": ["deepseek-flash-1214", "muse-ember"],
    },
}

EXCLUDED_FREECODE_MODELS = frozenset({"gemini-helium", "gemini-neon"})

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

DSH_ONLY_EFFORTS = frozenset({"max", "default"})
AGENT_ALLOWED_EFFORTS: dict[str, tuple[str, ...]] = {
    "dsh": ("default", "low", "high", "max"),
    "antigravity": ("low", "medium", "high", "xhigh"),
    "codex": ("low", "medium", "high", "xhigh"),
}


def resolve_execution_effort(
    choice: str,
    agent: str,
    *,
    complexity: str = "medium",
    explicit_effort: str | None = None,
    recommended_effort: str | None = None,
    config_effort: str | None = None,
    fallback_effort: str = "medium",
) -> tuple[str, str]:
    """Resolve (effort, effort_source) for a Layer 3 execution worker.

    - Explicit `--effort` always wins (`"explicit"`).
    - `free` defaults to `"xhigh"` (`"free_max_effort"`), normalized per agent (falls back to `"high"` if unsupported).
    - Paid mains (`helium`/`terra`/`dsh`) adapt to `--complexity` (`high` -> `"high"`, `medium`/`low` -> `"medium"`),
      never auto-selecting `"xhigh"` (`"complexity_adaptive"`).
    - Other choices fall back to recommended/config default (`"config_default"`).
    """
    if explicit_effort is not None and str(explicit_effort).strip():
        return normalize_effort_for_agent(agent, explicit_effort, fallback_effort), "explicit"

    if choice == "free":
        return normalize_effort_for_agent(agent, "xhigh", "high"), "free_max_effort"

    if choice in PAID_MAIN_CHOICES:
        target = "high" if str(complexity or "").strip().lower() == "high" else "medium"
        return normalize_effort_for_agent(agent, target, fallback_effort), "complexity_adaptive"

    raw = recommended_effort or config_effort or fallback_effort
    return normalize_effort_for_agent(agent, raw, fallback_effort), "config_default"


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


def _get_freecode_config(config: dict[str, Any] | None) -> dict[str, Any]:
    cfg = dict(DEFAULT_FREECODE_CONFIG)
    raw_cfg = (config or {}).get("freecode")
    if isinstance(raw_cfg, dict):
        cfg.update(raw_cfg)
    return cfg


def _is_freecode_process_running(process_name: str = "freecode.exe") -> bool:
    """Check whether the FreeCode desktop process is running without inspecting secrets."""
    target = str(process_name or "freecode.exe").strip()
    if os.name == "nt":
        try:
            proc = subprocess.run(
                ["tasklist", "/FI", f"IMAGENAME eq {target}", "/NH"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
            )
            return target.lower() in (proc.stdout or "").lower()
        except (OSError, subprocess.SubprocessError):
            return False
    try:
        proc = subprocess.run(
            ["pgrep", "-fi", target],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _read_freecode_relay_endpoint(config_path: str | Path | None = None) -> tuple[str | None, int | None, str | None]:
    """Read ONLY the loopback host/port from FreeCode's opencode.json. Never reads/returns apiKey."""
    override = os.environ.get("FREECODE_OPENCODE_CONFIG", "").strip()
    if override:
        path = Path(override)
    elif config_path:
        path = Path(os.path.expandvars(str(config_path)))
    else:
        path = Path.home() / ".freecode" / "native" / "desktop" / "config" / "opencode" / "opencode.json"

    if not path.is_file():
        return None, None, "relay_config_missing"
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None, None, "relay_config_unreadable"

    if not isinstance(data, dict):
        return None, None, "relay_config_invalid"
    provider = None
    for key in ("providers", "provider"):
        section = data.get(key)
        if isinstance(section, dict) and isinstance(section.get("freecode"), dict):
            provider = section["freecode"]
            break
    if not provider:
        return None, None, "freecode_provider_missing"

    settings = provider.get("settings") if isinstance(provider.get("settings"), dict) else {}
    raw_url = settings.get("baseURL") or provider.get("baseURL")
    if not isinstance(raw_url, str) or not raw_url.strip():
        return None, None, "missing_relay_url"
    parsed = urlparse(raw_url.strip())
    host = (parsed.hostname or "").strip().lower()
    if parsed.scheme not in ("http", "https") or host not in _LOOPBACK_HOSTS or not parsed.port:
        return None, None, "relay_not_loopback"
    return host, int(parsed.port), None


def _probe_relay_tcp(host: str | None, port: int | None, timeout_seconds: float = 1.5) -> bool:
    if not host or not port:
        return False
    try:
        with socket.create_connection((host, int(port)), timeout=max(0.2, float(timeout_seconds))):
            return True
    except OSError:
        return False


def _read_freecode_quota_via_plugin(plugin_dir: str | Path) -> dict[str, Any]:
    """Read client-safe quota preview via dsh-freecode-connect lib/quota.js readFreecodeQuota()."""
    quota_js = Path(plugin_dir) / "lib" / "quota.js"
    if not quota_js.is_file():
        return {"ok": False, "code": "quota_plugin_missing"}
    quota_uri = quota_js.resolve().as_uri()
    script = (
        f"import({json.dumps(quota_uri)})"
        ".then(m => console.log(JSON.stringify(m.readFreecodeQuota())))"
        ".catch(e => { console.log(JSON.stringify({ok:false, code:String(e && e.code || 'quota_read_error')})); })"
    )
    try:
        proc = subprocess.run(
            ["node", "-e", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return {"ok": False, "code": "node_exec_failed"}
    raw = (proc.stdout or "").strip()
    if not raw:
        return {"ok": False, "code": "quota_empty_output"}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {"ok": False, "code": "quota_invalid_json"}
    except ValueError:
        return {"ok": False, "code": "quota_invalid_json"}


def _extract_usage_today_shared_daily(payload: Any) -> dict[str, Any] | None:
    """Extract DeepSeek/Muse shared daily allowance (`usage.today`) from a read-only status payload."""
    if not isinstance(payload, dict):
        return None
    today: dict[str, Any] | None = None
    source: str | None = None
    direct = payload.get("direct")
    if isinstance(direct, dict):
        direct_usage = direct.get("usage")
        if isinstance(direct_usage, dict) and isinstance(direct_usage.get("today"), dict):
            today = direct_usage["today"]
            source = "status_url:direct"
    if today is None:
        accounts = payload.get("accounts")
        if isinstance(accounts, list):
            chosen_acc: dict[str, Any] | None = None
            for acc in accounts:
                if not isinstance(acc, dict):
                    continue
                usage = acc.get("usage")
                if not isinstance(usage, dict) or not isinstance(usage.get("today"), dict):
                    continue
                if acc.get("active") is True or acc.get("isActive") is True or acc.get("current") is True:
                    chosen_acc = acc
                    break
                if chosen_acc is None:
                    chosen_acc = acc
            if chosen_acc is not None:
                today = chosen_acc["usage"]["today"]
                source = "status_url:account"
    if not isinstance(today, dict):
        return None

    rem_ratio = _to_float(today.get("remainingRatio"))
    used_ratio = _to_float(today.get("usedRatio"))
    if rem_ratio is None and used_ratio is not None:
        rem_ratio = max(0.0, min(1.0, 1.0 - used_ratio))
    if used_ratio is None and rem_ratio is not None:
        used_ratio = max(0.0, min(1.0, 1.0 - rem_ratio))
    if rem_ratio is None and used_ratio is None:
        return None
    return {
        "usedRatio": round(used_ratio, 6) if used_ratio is not None else None,
        "remainingRatio": round(rem_ratio, 6) if rem_ratio is not None else None,
        "resetsAt": today.get("resetsAt"),
        "source": source or "status_url",
    }


def _read_freecode_shared_daily_from_status_url(
    status_url: str | None,
    timeout_seconds: float = 1.5,
) -> dict[str, Any] | None:
    """Optionally read DeepSeek/Muse shared daily quota from a local read-only HTTP status URL."""
    raw_url = str(status_url or "").strip()
    if not raw_url:
        return None
    parsed = urlparse(raw_url)
    host = (parsed.hostname or "").strip().lower()
    if parsed.scheme not in ("http", "https") or host not in _LOOPBACK_HOSTS:
        return None
    timeout = min(1.5, max(0.2, float(timeout_seconds)))
    req = Request(raw_url, method="GET", headers={"Accept": "application/json"})
    try:
        with urlopen(req, timeout=timeout) as resp:  # noqa: S310 - loopback read-only endpoint only
            body = resp.read(262144)
        payload = json.loads(body.decode("utf-8", errors="replace"))
    except Exception:  # noqa: BLE001 - optional read-only probe must never block routing
        return None
    return _extract_usage_today_shared_daily(payload)


def probe_freecode_status(config: dict[str, Any] | None = None) -> dict[str, Any]:
    """Probe FreeCode desktop process, dynamic relay TCP port, and client-safe quota cache."""
    fc_cfg = _get_freecode_config(config)
    enabled = bool(fc_cfg.get("enabled", False))
    if not enabled:
        return {
            "enabled": False,
            "process_running": False,
            "relay_reachable": False,
            "relay_endpoint": None,
            "relay_error": "freecode_disabled",
            "quota": {"ok": False, "code": "freecode_disabled"},
        }

    process_running = _is_freecode_process_running(str(fc_cfg.get("process_name") or "freecode.exe"))
    host, port, relay_err = _read_freecode_relay_endpoint(fc_cfg.get("relay_config_path"))
    timeout_s = _to_float(fc_cfg.get("relay_probe_timeout_seconds"))
    if timeout_s is None:
        timeout_s = 1.5
    relay_reachable = _probe_relay_tcp(host, port, timeout_s) if (process_running and host and port) else False
    if process_running and host and port and not relay_reachable:
        relay_err = "relay_unreachable"
    quota = _read_freecode_quota_via_plugin(str(fc_cfg.get("plugin_dir") or DEFAULT_FREECODE_CONFIG["plugin_dir"]))
    if isinstance(quota, dict) and not isinstance(quota.get("shared_daily"), dict):
        shared_daily = _read_freecode_shared_daily_from_status_url(fc_cfg.get("status_url"), timeout_s)
        if shared_daily is not None:
            quota = dict(quota)
            quota["shared_daily"] = shared_daily
    return {
        "enabled": True,
        "process_running": process_running,
        "relay_reachable": relay_reachable,
        "relay_endpoint": f"{host}:{port}" if (host and port) else None,
        "relay_error": relay_err,
        "quota": quota,
    }


def _simulate_freecode_status(state: str, config: dict[str, Any] | None = None) -> dict[str, Any]:
    """Build a simulated freecode probe dict for dry-run/--explain verification."""
    if state == "live":
        return probe_freecode_status(config)
    if state == "no-process":
        return {
            "enabled": True,
            "simulated": state,
            "process_running": False,
            "relay_reachable": False,
            "relay_endpoint": "127.0.0.1:7814",
            "relay_error": "process_not_running",
            "quota": {"ok": True, "source": "simulated", "models": [{"id": "deepseek-flash-1214"}]},
        }
    if state == "no-relay":
        return {
            "enabled": True,
            "simulated": state,
            "process_running": True,
            "relay_reachable": False,
            "relay_endpoint": "127.0.0.1:7814",
            "relay_error": "relay_unreachable",
            "quota": {"ok": True, "source": "simulated", "models": [{"id": "deepseek-flash-1214"}]},
        }
    if state == "quota-low":
        return {
            "enabled": True,
            "simulated": state,
            "process_running": True,
            "relay_reachable": True,
            "relay_endpoint": "127.0.0.1:7814",
            "relay_error": None,
            "quota": {
                "ok": True,
                "source": "simulated",
                "models": [
                    {"id": "deepseek-flash-1214", "label": "DeepSeek 4.1 Flash 12-14"},
                    {"id": "muse-ember", "label": "Muse Ember 1.1"},
                ],
                "shared_daily": {
                    "usedRatio": 0.96,
                    "remainingRatio": 0.04,
                    "resetsAt": "2026-12-28T00:00:00Z",
                    "source": "simulated",
                },
            },
        }
    return {
        "enabled": True,
        "simulated": state,
        "process_running": True,
        "relay_reachable": True,
        "relay_endpoint": "127.0.0.1:7814",
        "relay_error": None,
        "quota": {"ok": False, "code": "quota_cache_missing"},
    }


def select_freecode_model(
    status: dict[str, Any] | None,
    *,
    complexity: str = "medium",
    config: dict[str, Any] | None = None,
) -> tuple[str | None, str, dict[str, Any]]:
    """Select the best freecode model (`freecode/<id>`) or return `(None, skip_reason, details)`."""
    fc_cfg = _get_freecode_config(config)
    st = status if isinstance(status, dict) else {}
    level = str(complexity or "medium").strip().lower()
    if level not in COMPLEXITY_LEVELS:
        level = "medium"

    min_rem = _to_float(fc_cfg.get("min_remaining_percent"))
    if min_rem is None:
        min_rem = 10.0

    quota = st.get("quota") if isinstance(st.get("quota"), dict) else {}
    shared_daily = quota.get("shared_daily") if isinstance(quota.get("shared_daily"), dict) else None
    sd_rem_ratio = _to_float(shared_daily.get("remainingRatio")) if shared_daily else None
    sd_used_ratio = _to_float(shared_daily.get("usedRatio")) if shared_daily else None
    if sd_rem_ratio is None and sd_used_ratio is not None:
        sd_rem_ratio = max(0.0, min(1.0, 1.0 - sd_used_ratio))
    sd_rem_pct = round(sd_rem_ratio * 100.0, 2) if sd_rem_ratio is not None else None
    sd_available = (shared_daily.get("available") is not False) if shared_daily else None
    sd_resets_at = shared_daily.get("resetsAt") if shared_daily else None
    sd_source = shared_daily.get("source") if shared_daily else None

    details: dict[str, Any] = {
        "enabled": bool(st.get("enabled", False)),
        "process_running": bool(st.get("process_running", False)),
        "relay_reachable": bool(st.get("relay_reachable", False)),
        "relay_endpoint": st.get("relay_endpoint"),
        "relay_error": st.get("relay_error"),
        "quota_ok": bool(quota.get("ok", False)),
        "quota_code": quota.get("code"),
        "quota_observed_at": quota.get("observedAt"),
        "shared_daily_remaining_percent": sd_rem_pct,
        "shared_daily_resets_at": sd_resets_at,
        "shared_daily_source": sd_source,
        "min_remaining_percent": min_rem,
        "selected_model": None,
        "skip_reason": None,
    }

    if not st.get("enabled"):
        details["skip_reason"] = "freecode_disabled"
        return None, "freecode_disabled", details
    if not st.get("process_running"):
        details["skip_reason"] = "freecode_process_not_running"
        return None, "freecode_process_not_running", details
    if not st.get("relay_reachable"):
        details["skip_reason"] = "freecode_relay_unreachable"
        return None, "freecode_relay_unreachable", details
    if not quota.get("ok"):
        code = str(quota.get("code") or "quota_cache_missing")
        reason = f"freecode_quota_unavailable:{code}"
        details["skip_reason"] = reason
        return None, reason, details

    # 仅以 DeepSeek / Muse 的共享每日额度（shared_daily）判定耗尽；
    # 绝不拿 promotion（Gemini Helium 周活动额度）误门控 DeepSeek / Muse。
    shared_daily_exhausted = False
    if shared_daily:
        if sd_available is False:
            shared_daily_exhausted = True
        elif sd_rem_pct is not None and sd_rem_pct < min_rem:
            shared_daily_exhausted = True

    if shared_daily_exhausted:
        details["skip_reason"] = "freecode_quota_exhausted"
        return None, "freecode_quota_exhausted", details

    available_ids: list[str] = []
    for item in quota.get("models") or []:
        if isinstance(item, dict):
            mid = str(item.get("id") or "").strip()
            if mid and mid not in EXCLUDED_FREECODE_MODELS and mid not in available_ids:
                available_ids.append(mid)
    if not available_ids:
        details["skip_reason"] = "freecode_no_models"
        return None, "freecode_no_models", details

    priority_map = fc_cfg.get("model_priority") if isinstance(fc_cfg.get("model_priority"), dict) else {}
    default_priority = DEFAULT_FREECODE_CONFIG["model_priority"]
    ordered_candidates = priority_map.get(level) or default_priority.get(level) or default_priority["medium"]
    chosen_id: str | None = None
    for candidate in ordered_candidates:
        cid = str(candidate).strip()
        if cid in EXCLUDED_FREECODE_MODELS or cid not in available_ids:
            continue
        chosen_id = cid
        break
    if not chosen_id:
        chosen_id = available_ids[0]

    full_model = f"freecode/{chosen_id}"
    details["selected_model"] = full_model
    return full_model, "freecode_first_selected", details


def _extract_neon_hours_to_reset(snapshot: dict[str, Any] | None) -> float | None:
    if not isinstance(snapshot, dict):
        return None
    routing = snapshot.get("routing") or {}
    dynamic_budget = routing.get("dynamic_budget") or {}
    neon_row = dynamic_budget.get("gemini-neon") if isinstance(dynamic_budget, dict) else None
    if isinstance(neon_row, dict):
        return _to_float(neon_row.get("hours_to_reset"))
    return None


def _extract_pool_tier(
    provider: str,
    snapshot: dict[str, Any] | None,
    config: dict[str, Any] | None = None,
) -> str:
    from auto_patrol_rescue import infer_plan_tier
    from quota_router import sol_plan_allowed

    entries = (snapshot or {}).get("entries")
    weekly_entry = None
    h5_entry = None
    if isinstance(entries, list):
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if str(entry.get("provider") or "").strip().lower() != provider:
                continue
            if str(entry.get("status") or "").strip().lower() != "ok":
                continue
            # P0-4: GPT 套餐档位只从 sol_allowed_plans 允许的可用账号推断，不误读被禁用账号
            if provider == "gpt-sol" and not sol_plan_allowed(entry.get("plan"), config):
                continue
            win = str(entry.get("window") or "").strip().lower()
            if win == "weekly" and weekly_entry is None:
                weekly_entry = entry
            elif win == "5h" and h5_entry is None:
                h5_entry = entry
    return infer_plan_tier(provider, weekly_entry or h5_entry, config)


def _evaluate_5h_soft_gate(
    provider: str,
    h5_remaining: float | None,
    plan_tier: str,
    policy_cfg: dict[str, Any],
) -> tuple[bool, float]:
    """Return (allowed, soft_5h_floor) for Layer 3 pool protection.

    - `standard` tier ($20 plans): defaults to 20.0% 5h reserve for Layer 2.
    - `5x` / `20x` tier: defaults to 10.0% 5h soft protection.
    - If snapshot omits `5h` remaining (`None`), never falsely block.
    """
    if plan_tier == "standard":
        floor = _to_float(policy_cfg.get("standard_tier_min_5h_percent"))
        if floor is None:
            floor = 20.0
    elif provider == "gpt-sol":
        floor = _to_float(policy_cfg.get("prefer_terra_when_gpt_5h_min_percent"))
        if floor is None:
            floor = 10.0
    else:
        floor = _to_float(policy_cfg.get("prefer_helium_when_neon_5h_min_percent"))
        if floor is None:
            floor = 10.0

    if h5_remaining is None:
        return True, floor
    return h5_remaining > 2.0 and h5_remaining >= floor, floor


def _extract_sol_remaining(
    snapshot: dict[str, Any] | None,
    config: dict[str, Any] | None = None,
) -> tuple[float | None, float | None]:
    """Return (weekly_remaining_percent, h5_remaining_percent) for GPT/Codex Sol (filtered by sol_allowed_plans)."""
    from quota_router import sol_plan_allowed

    if not isinstance(snapshot, dict):
        return None, None
    routing = snapshot.get("routing") or {}
    decision = routing.get("decision") or {}
    dynamic_budget = routing.get("dynamic_budget") or {}
    sol_db = dynamic_budget.get("gpt-sol") if isinstance(dynamic_budget, dict) else None
    weekly = _to_float(sol_db.get("remaining_percent")) if isinstance(sol_db, dict) else None
    h5: float | None = None

    if isinstance(sol_db, dict):
        short = sol_db.get("short_window")
        if isinstance(short, dict) and str(short.get("window") or "").lower() == "5h":
            h5 = _to_float(short.get("remaining_percent"))

    entries = snapshot.get("entries")
    if isinstance(entries, list):
        pro_weekly: float | None = None
        pro_h5: float | None = None
        allowed_weekly: float | None = None
        allowed_h5: float | None = None
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if str(entry.get("provider") or "").strip().lower() != "gpt-sol":
                continue
            if str(entry.get("status") or "").strip().lower() != "ok":
                continue
            if not sol_plan_allowed(entry.get("plan"), config):
                continue
            win = str(entry.get("window") or "").strip().lower()
            pct = _to_float(entry.get("remaining_percent"))
            if pct is None:
                continue
            is_pro = str(entry.get("plan") or "").strip().lower() == "pro"
            if win == "weekly":
                if is_pro and pro_weekly is None:
                    pro_weekly = pct
                elif allowed_weekly is None:
                    allowed_weekly = pct
            elif win == "5h":
                if is_pro and pro_h5 is None:
                    pro_h5 = pct
                elif allowed_h5 is None:
                    allowed_h5 = pct
        if weekly is None:
            weekly = pro_weekly if pro_weekly is not None else allowed_weekly
        if h5 is None:
            h5 = pro_h5 if pro_h5 is not None else allowed_h5

    if str(decision.get("provider") or "").strip().lower() == "gpt-sol":
        if weekly is None:
            weekly = _to_float(decision.get("weekly_remaining_percent"))
            if weekly is None and str(decision.get("window") or "").lower() == "weekly":
                weekly = _to_float(decision.get("remaining_percent"))
        if h5 is None:
            short = decision.get("short_window")
            if isinstance(short, dict) and str(short.get("window") or "").lower() == "5h":
                h5 = _to_float(short.get("remaining_percent"))
    return weekly, h5


def _evaluate_terra_routing(
    snapshot: dict[str, Any] | None,
    policy_cfg: dict[str, Any],
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    terra_ok, _ = execution_choice_allowed("terra", snapshot, config=config)
    gpt_weekly, gpt_5h = _extract_sol_remaining(snapshot, config=config)
    gpt_plan_tier = _extract_pool_tier("gpt-sol", snapshot, config)
    gpt_5h_ok, gpt_5h_floor = _evaluate_5h_soft_gate("gpt-sol", gpt_5h, gpt_plan_tier, policy_cfg)
    return {
        "terra_ok": terra_ok,
        "terra_auto_ok": terra_ok and gpt_5h_ok,
        "gpt_weekly": gpt_weekly,
        "gpt_5h": gpt_5h,
        "gpt_plan_tier": gpt_plan_tier,
        "gpt_5h_floor": gpt_5h_floor,
        "gpt_5h_ok": gpt_5h_ok,
    }


def _evaluate_helium_routing(
    snapshot: dict[str, Any] | None,
    policy_cfg: dict[str, Any],
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate regular abundant window and before-reset natural sprint window for Helium."""
    neon_weekly_min = _to_float(policy_cfg.get("prefer_helium_when_neon_weekly_min_percent"))
    if neon_weekly_min is None:
        neon_weekly_min = 30.0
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
    neon_plan_tier = _extract_pool_tier("gemini-neon", snapshot, config)
    h5_ok, neon_5h_floor = _evaluate_5h_soft_gate("gemini-neon", neon_5h, neon_plan_tier, policy_cfg)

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
        "helium_auto_ok": helium_ok and h5_ok,
        "regular_abundant": regular_abundant,
        "before_reset_window": before_reset_window,
        "prefer_helium": prefer_helium,
        "neon_weekly": neon_weekly,
        "neon_5h": neon_5h,
        "neon_hours_to_reset": hours_to_reset,
        "neon_plan_tier": neon_plan_tier,
        "neon_5h_floor": neon_5h_floor,
        "neon_5h_ok": h5_ok,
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
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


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


def _short_window_ok(short_win: Any, short_floor: float = 2.0) -> bool:
    if short_win is None:
        return True
    if not isinstance(short_win, dict):
        return True
    st = str(short_win.get("status") or "").strip().lower()
    if st in ("not_reported", "unknown", "unavailable", ""):
        pct = _to_float(short_win.get("remaining_percent"))
        return pct is None or pct > short_floor
    if st in ("exhausted", "depleted", "over_limit", "blocked"):
        return False
    pct = _to_float(short_win.get("remaining_percent"))
    if pct is None:
        return True
    return pct > short_floor


def _gpt_pro_quota_eligible(
    snapshot: dict[str, Any] | None,
    config: dict[str, Any] | None = None,
) -> bool:
    """Return True when an allowed GPT pool (per sol_allowed_plans) is eligible for Layer 3 `terra`."""
    from quota_router import sol_plan_allowed

    if not isinstance(snapshot, dict):
        return False
    routing = snapshot.get("routing") or {}
    decision = routing.get("decision") or {}
    dynamic_budget = routing.get("dynamic_budget") or {}
    raw_thr = _to_float(routing.get("threshold_percent"))
    default_floor = raw_thr if raw_thr is not None else 10.0

    # Check entries for any allowed GPT 5h window reported exhausted
    entries = snapshot.get("entries")
    pro_5h_ok = True
    if isinstance(entries, list):
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if entry.get("provider") != "gpt-sol":
                continue
            if not sol_plan_allowed(entry.get("plan"), config):
                continue
            if str(entry.get("window") or "").strip().lower() == "5h":
                if not _short_window_ok(entry):
                    pro_5h_ok = False
                    break

    gpt_db = dynamic_budget.get("gpt-sol") if isinstance(dynamic_budget, dict) else None
    if isinstance(gpt_db, dict):
        tier = str(gpt_db.get("budget_tier") or "").strip().lower()
        if tier == "exhausted":
            return False
        if not pro_5h_ok:
            return False
        if gpt_db.get("short_window_exhausted") is True:
            return False
        if "short_window" in gpt_db and not _short_window_ok(gpt_db.get("short_window")):
            return False
        rem = _to_float(gpt_db.get("remaining_percent"))
        floor = _to_float(gpt_db.get("dynamic_floor"))
        if floor is None:
            floor = default_floor
        if rem is not None:
            return rem > floor

    sol_candidates = routing.get("sol_candidates")
    if isinstance(sol_candidates, list):
        for cand in sol_candidates:
            if not isinstance(cand, dict):
                continue
            if not sol_plan_allowed(cand.get("plan"), config):
                continue
            if not _short_window_ok(cand.get("short_window")):
                continue
            if cand.get("eligible") is True:
                return True
            if cand.get("status") not in (None, "ok"):
                continue
            rem = _to_float(cand.get("remaining_percent"))
            floor = _to_float(cand.get("dynamic_floor"))
            if floor is None:
                floor = default_floor
            if rem is not None and rem > floor and pro_5h_ok:
                return True

    if (
        decision.get("provider") == "gpt-sol"
        and sol_plan_allowed(decision.get("plan"), config)
        and decision.get("status") == "ok"
        and pro_5h_ok
        and _short_window_ok(decision.get("short_window"))
    ):
        return True

    return False


def probe_worker_concurrency(config: dict[str, Any] | None = None) -> dict[str, int] | None:
    """Count active supervised workers by exact agent/model on this Orca host."""
    choices = (config or {}).get("diy", {}).get("layers", {}).get("execution", {}).get("choices", {})
    identities = {}
    for pool in MAIN_POOLS:
        agent, model, _ = EXECUTION_DEFAULTS[pool]
        configured = choices.get(pool, {})
        identities[f"{configured.get('agent', agent)}/{configured.get('model', model)}".lower()] = pool

    boost = _get_execution_routing_policy(config).get("temporary_boost_pool", {})
    boost_choice = boost.get("choice") if isinstance(boost, dict) else None
    boost_config = choices.get(boost_choice, {}) if isinstance(boost_choice, str) else {}
    if isinstance(boost_config, dict) and boost_config.get("agent") and boost_config.get("model"):
        identities.setdefault(f"{boost_config['agent']}/{boost_config['model']}".lower(), boost_choice)
    counts = dict.fromkeys((*MAIN_POOLS, *([boost_choice] if boost_choice in identities.values() else [])), 0)
    command = [resolve_orca_bin(), "orchestration", "worker-list", "--environment", "local",
               "--terminal-state", "active", "--limit", "100", "--json"]
    env = os.environ.copy()
    # An unbound caller sees every local Run, rather than only its own Run.
    env.pop("ORCA_TERMINAL_HANDLE", None)
    env.pop("ORCA_AGENT_SESSION_ID", None)
    deadline = time.monotonic() + 5
    seen_dispatches: set[str] = set()
    seen_cursors: set[str] = set()
    cursor_args: list[str] = []
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            proc = subprocess.run(
                command + cursor_args, env=env, check=True, capture_output=True,
                encoding="utf-8", errors="replace", timeout=remaining,
            )
            payload = json.loads(proc.stdout)
        except (OSError, ValueError, subprocess.SubprocessError):
            return None
        if not isinstance(payload, dict) or payload.get("ok") is False:
            return None
        result = payload.get("result", payload)
        if not isinstance(result, dict) or not isinstance(result.get("workers"), list):
            return None
        scope = result.get("scope")
        if isinstance(scope, dict) and scope.get("source") == "bound":
            return None
        for row in result["workers"]:
            if not isinstance(row, dict) or row.get("terminalState") != "active":
                continue
            if row.get("state") in ("succeeded", "failed", "stopped", "abandoned", "cancelled"):
                continue
            if row.get("liveness") == "exited" or row.get("outcome") not in (None, "in_progress"):
                continue
            dispatch_id = row.get("dispatchId")
            pool = identities.get(str(row.get("agent") or "").lower())
            if pool and isinstance(dispatch_id, str) and dispatch_id not in seen_dispatches:
                counts[pool] += 1
                seen_dispatches.add(dispatch_id)
        cursor = result.get("nextCursor")
        if cursor is None or cursor == "":
            return counts
        if not isinstance(cursor, str) or cursor in seen_cursors:
            return None
        seen_cursors.add(cursor)
        cursor_args = ["--cursor", cursor]
    return None


def _score_execution_pools(
    pools: dict[str, tuple[float | None, ...]],
    *,
    concurrency: dict[str, int] | None,
    soft_limits: Any,
    sprint_pool: str | None,
    preferred_pool: str | None,
) -> tuple[str, dict[str, Any]]:
    scores = {}
    for pool, windows in pools.items():
        active = concurrency.get(pool, 0) if concurrency is not None else None
        soft_limit = soft_limits.get(pool) if isinstance(soft_limits, dict) else None
        if type(soft_limit) is not int or soft_limit < 1:
            soft_limit = DEFAULT_EXECUTION_ROUTING["concurrency_soft_limits"][pool]
        quota = min((max(0.0, min(100.0, pct)) for pct in windows if pct is not None), default=40.0)
        affinity = 50 if pool == preferred_pool else 0
        sprint = 200 if pool == sprint_pool and active == 0 else 0
        scores[pool] = {
            "active": active,
            "soft_limit": soft_limit,
            "at_soft_limit": active is not None and active >= soft_limit,
            "quota_score": quota,
            "task_kind_bonus": affinity,
            "sprint_bonus": sprint,
            "score": quota + affinity + sprint - 200 * (active or 0),
        }
    # Prefer a pool below its cap, but keep dispatching when every eligible pool is busy.
    choice = max(scores, key=lambda pool: (not scores[pool]["at_soft_limit"], scores[pool]["score"]))
    return choice, scores


def resolve_auto_choice(
    snapshot: dict[str, Any] | None,
    *,
    complexity: str = "medium",
    task_kind: str = "auto",
    config: dict[str, Any] | None = None,
    freecode_status: dict[str, Any] | None = None,
    concurrency: dict[str, int] | None = None,
    critical_chain: bool = False,
) -> tuple[str, dict[str, Any]]:
    """``--choice auto``：按 task-kind 与实时额度智能分流（Helium / Terra / DeepSeek / free）。"""
    level = str(complexity or "medium").strip().lower()
    if level not in COMPLEXITY_LEVELS:
        level = "medium"
    kind = str(task_kind or "auto").strip().lower()
    if kind not in TASK_KINDS:
        kind = "auto"

    policy_cfg = _get_execution_routing_policy(config)
    fc_cfg = _get_freecode_config(config)
    freecode_first = bool(fc_cfg.get("enabled", False)) and bool(policy_cfg.get("prefer_freecode_first", True))
    wb2api_min_pct = _to_float(policy_cfg.get("wb2api_min_remaining_percent"))
    if wb2api_min_pct is None:
        wb2api_min_pct = 10.0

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

    helium_state = _evaluate_helium_routing(snapshot, policy_cfg, config=config)
    terra_state = _evaluate_terra_routing(snapshot, policy_cfg, config=config)
    helium_ok = helium_state["helium_ok"]
    helium_auto_ok = helium_state["helium_auto_ok"]
    terra_ok = terra_state["terra_ok"]
    terra_auto_ok = terra_state["terra_auto_ok"]
    regular_abundant = helium_state["regular_abundant"]
    before_reset_window = helium_state["before_reset_window"]
    helium_abundant = helium_state["prefer_helium"]
    neon_weekly = helium_state["neon_weekly"]
    neon_5h = helium_state["neon_5h"]
    neon_hours_to_reset = helium_state["neon_hours_to_reset"]
    wb2api_info = (snapshot or {}).get("wb2api") or {}
    wb2api_status = wb2api_info.get("status") if isinstance(wb2api_info, dict) else None
    wb2api_pct = _to_float(wb2api_info.get("remaining_percent")) if isinstance(wb2api_info, dict) else None

    info: dict[str, Any] = {
        "complexity": level,
        "task_kind": kind,
        "provider": provider,
        "provider_budget_tier": provider_tier,
        "budget_tiers": tiers,
        "neon_weekly_remaining_percent": neon_weekly,
        "neon_5h_remaining_percent": neon_5h,
        "neon_plan_tier": helium_state["neon_plan_tier"],
        "neon_5h_floor": helium_state["neon_5h_floor"],
        "neon_5h_ok": helium_state["neon_5h_ok"],
        "neon_hours_to_reset": neon_hours_to_reset,
        "gpt_weekly_remaining_percent": terra_state["gpt_weekly"],
        "gpt_5h_remaining_percent": terra_state["gpt_5h"],
        "gpt_plan_tier": terra_state["gpt_plan_tier"],
        "gpt_5h_floor": terra_state["gpt_5h_floor"],
        "gpt_5h_ok": terra_state["gpt_5h_ok"],
        "before_reset_window": before_reset_window,
        "regular_abundant": regular_abundant,
        "wb2api_status": wb2api_status,
        "wb2api_remaining_percent": wb2api_pct,
        "helium_available": helium_ok,
        "helium_auto_available": helium_auto_ok,
        "terra_available": terra_ok,
        "terra_auto_available": terra_auto_ok,
        "helium_abundant": helium_abundant,
        "freecode_first": freecode_first,
        "freecode": None,
        "fallback_from": None,
        "selected_model": None,
        "recommended_effort": None,
        "hint": None,
    }

    # P1: --complexity low 走 free 免费池；但 --critical-chain 或禁用 free 池时严禁落入 free
    exec_choices_cfg = ((config or {}).get("diy") or {}).get("layers", {}).get("execution", {}).get("choices", {})
    free_cfg = exec_choices_cfg.get("free") if isinstance(exec_choices_cfg.get("free"), dict) else {}
    free_enabled = free_cfg.get("enabled", True) is not False
    is_critical = bool(critical_chain) or (kind in CRITICAL_TASK_KINDS)

    if level == "low" and not is_critical and free_enabled:
        info["choice"] = "free"
        info["reason"] = "complexity_low_free"
        return "free", info

    # Fail closed on invalid expiry, missing identity, unknown concurrency or protected choices.
    boost = policy_cfg.get("temporary_boost_pool")
    if isinstance(boost, dict) and boost.get("enabled") is True:
        boost_choice = boost.get("choice")
        selected = exec_choices_cfg.get(boost_choice) if isinstance(boost_choice, str) else None
        excluded = boost.get("exclude_complexity", ["low"])
        cap = boost.get("max_concurrency", 2)
        expires = boost.get("expires_at")
        try:
            expiry = datetime.fromisoformat(expires.replace("Z", "+00:00")) if isinstance(expires, str) else None
            valid_expiry = expiry is not None and expiry.tzinfo is not None and datetime.now(timezone.utc) < expiry
        except ValueError:
            valid_expiry = False
        sprint_provider = decision.get("sprint_provider") or dynamic_budget.get("sprint_provider")
        sprint_active = decision.get("sprint_active") or dynamic_budget.get("sprint_active")
        simultaneous = decision.get("simultaneous_reset") or dynamic_budget.get("simultaneous_reset")
        yielding = boost.get("yield_to_single_sprint", True) and sprint_active and not simultaneous and sprint_provider in ("gemini-neon", "gpt-sol")
        if (valid_expiry and isinstance(excluded, list) and level not in excluded
                and level != "low" and not yielding and type(cap) is int and cap > 0
                and isinstance(selected, dict) and selected.get("enabled", True) is not False
                and not selected.get("manual_only") and not selected.get("owner_approved_only")
                and selected.get("agent") and selected.get("model")
                and boost_choice not in OWNER_APPROVED_CHOICES
                and not any(token in str(selected.get("model")).lower() for token in PROTECTED_MODEL_TOKENS)
                and isinstance(concurrency, dict) and type(concurrency.get(boost_choice)) is int
                and 0 <= concurrency[boost_choice] < cap):
            info.update(choice=boost_choice, reason="temporary_boost_pool", concurrency=concurrency)
            return boost_choice, info

    if freecode_first and kind == "auto":
        fc_status = freecode_status if freecode_status is not None else probe_freecode_status(config)
        fc_model, fc_reason, fc_details = select_freecode_model(fc_status, complexity=level, config=config)
        info["freecode"] = fc_details
        if fc_model:
            info["choice"] = "freecode"
            info["reason"] = fc_reason
            info["selected_model"] = fc_model
            info["recommended_effort"] = "high" if level == "high" else "low"
            return "freecode", info

        info["fallback_from"] = fc_reason
        wb2api_ok = (wb2api_status in (None, "ok")) and (wb2api_pct is None or wb2api_pct >= wb2api_min_pct)
        if wb2api_ok:
            info["choice"] = "dsh"
            info["reason"] = f"freecode_unavailable_fallback_wb2api:{fc_reason}"
            info["recommended_effort"] = "high" if level == "high" else "low"
            return "dsh", info
        if helium_auto_ok:
            info["choice"] = "helium"
            info["reason"] = f"freecode_wb2api_unavailable_fallback_helium:{fc_reason}"
            return "helium", info
        if terra_auto_ok:
            info["choice"] = "terra"
            info["reason"] = f"freecode_wb2api_unavailable_fallback_terra:{fc_reason}"
            return "terra", info
        if not is_critical and level == "low" and free_enabled:
            info["choice"] = "free"
            info["reason"] = f"all_primary_unavailable_fallback_free:{fc_reason}"
            return "free", info
        info["choice"] = None
        info["action"] = "pause_and_ask_owner"
        info["reason"] = f"all_primary_unavailable_pause_and_ask_owner:{fc_reason}"
        return "pause_and_ask_owner", info

    pools = {}
    helium_cfg = exec_choices_cfg.get("helium") if isinstance(exec_choices_cfg.get("helium"), dict) else {}
    terra_cfg = exec_choices_cfg.get("terra") if isinstance(exec_choices_cfg.get("terra"), dict) else {}
    dsh_cfg = exec_choices_cfg.get("dsh") if isinstance(exec_choices_cfg.get("dsh"), dict) else {}
    if helium_auto_ok and helium_cfg.get("enabled", True) is not False:
        pools["helium"] = (neon_weekly, neon_5h)
    if terra_auto_ok and terra_cfg.get("enabled", True) is not False:
        pools["terra"] = (terra_state["gpt_weekly"], terra_state["gpt_5h"])
    # Native Flash is available without the optional wb2api quota adapter (unless disabled in config).
    if dsh_cfg.get("enabled", True) is not False and wb2api_status in (None, "disabled", "ok") and (wb2api_pct is None or wb2api_pct >= wb2api_min_pct):
        pools["dsh"] = (wb2api_pct,)

    sprint_provider = decision.get("sprint_provider") or dynamic_budget.get("sprint_provider")
    sprint_active = decision.get("sprint_active") or dynamic_budget.get("sprint_active")
    simultaneous = decision.get("simultaneous_reset") or dynamic_budget.get("simultaneous_reset")
    sprint_pool = None
    if sprint_active and not simultaneous:
        sprint_pool = {"gemini-neon": "helium", "gpt-sol": "terra"}.get(sprint_provider)

    if not pools:
        if not is_critical and level == "low" and free_enabled:
            info.update(
                choice="free",
                reason="all_primary_unavailable_fallback_free",
                concurrency=concurrency,
                sprint_pool=sprint_pool,
                pool_scores={},
            )
            return "free", info
        info.update(
            choice=None,
            action="pause_and_ask_owner",
            reason="all_primary_unavailable_pause_and_ask_owner",
            concurrency=concurrency,
            sprint_pool=sprint_pool,
            pool_scores={},
        )
        return "pause_and_ask_owner", info

    choice, scores = _score_execution_pools(
        pools, concurrency=concurrency, soft_limits=policy_cfg.get("concurrency_soft_limits"),
        sprint_pool=sprint_pool, preferred_pool=TASK_KIND_PREFERENCES.get(kind),
    )
    info.update(
        choice=choice,
        reason="worker_pool_score",
        concurrency=concurrency,
        sprint_pool=sprint_pool,
        pool_scores=scores,
    )
    return choice, info


def execution_choice_allowed(
    choice: str,
    snapshot: dict[str, Any] | None,
    *,
    owner_approved: bool = False,
    config: dict[str, Any] | None = None,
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
    if choice == "terra":
        if _gpt_pro_quota_eligible(snapshot, config=config):
            return True, "terra_uses_eligible_gpt_pro_quota"
        return False, "terra_requires_eligible_gpt_quota"
    if choice == "self-neon":
        return True, "owner_approved_self_neon_worker"
    if choice == "self-sol":
        return True, "owner_approved_self_sol_worker"
    return True, "execution_choice_allowed"


def read_quota_snapshot(config_path: str) -> dict[str, Any]:
    collector = Path(__file__).resolve().with_name("collect_quota.py")
    state_dir = Path(config_path).resolve().parent / "out"
    result = subprocess.run(
        [sys.executable, str(collector), "--config", config_path, "--state-dir", str(state_dir), "--read-only"],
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
        max_age_min = DEFAULT_EXECUTION_ROUTING["snapshot_cache_max_age_minutes"]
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


def resolve_routing_tags(
    raw_tags: str | None,
    task_kind: str = "auto",
    critical_chain: bool = False,
    merge_mode: str | None = None,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Parse `--tags`, derive task_kind/critical_chain/merge_mode with optional config overrides."""
    tags: list[str] = []
    if raw_tags:
        for item in str(raw_tags).split(","):
            tok = item.strip().lower()
            if tok and tok not in tags:
                tags.append(tok)

    mapping = dict(DEFAULT_ROUTING_TAGS)
    custom_raw = (config or {}).get("execution_routing", {}).get("routing_tags")
    if isinstance(custom_raw, dict):
        for k, v in custom_raw.items():
            key = str(k or "").strip().lower()
            val = str(v or "").strip().lower()
            if key and val:
                mapping[key] = val

    effective_task_kind = str(task_kind or "auto").strip().lower() or "auto"
    is_critical_tag = False
    for tag in tags:
        mapped = mapping.get(tag, "")
        if tag in CRITICAL_TAGS or mapped == "critical" or mapped in CRITICAL_TAGS:
            is_critical_tag = True
        elif effective_task_kind == "auto" and mapped in TASK_KINDS and mapped != "auto":
            effective_task_kind = mapped

    effective_critical_chain = bool(critical_chain) or is_critical_tag
    if is_critical_tag:
        effective_merge_mode = "manual"
    elif merge_mode is not None:
        effective_merge_mode = str(merge_mode).strip().lower()
    else:
        effective_merge_mode = "supervised"

    return {
        "tags": tags,
        "task_kind": effective_task_kind,
        "critical_chain": effective_critical_chain,
        "merge_mode": effective_merge_mode,
        "critical_from_tags": is_critical_tag,
    }


def _extract_dispatch_id(worker: Any) -> str:
    if isinstance(worker, dict):
        for key in ("dispatch_id", "dispatchId", "id"):
            val = worker.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        for nested_key in ("result", "data", "dispatch", "worker"):
            nested = worker.get(nested_key)
            if isinstance(nested, dict):
                found = _extract_dispatch_id(nested)
                if found:
                    return found
    return ""


def _acquire_ledger_lock(lock_path: Path, timeout: float = 2.0, stale_seconds: float = 10.0) -> int | None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            return os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                if time.time() - lock_path.stat().st_mtime > stale_seconds:
                    lock_path.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.02)
        except OSError:
            return None


def record_order_entry(
    entry: dict[str, Any],
    ledger_path: str | Path,
    *,
    max_entries: int = MAX_ORDER_ENTRIES,
) -> Path:
    """Atomically upsert an order record into `orders-live.json`, keeping the latest `max_entries`."""
    path = Path(ledger_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(path.suffix + ".lock")
    lock_fd = _acquire_ledger_lock(lock_path)
    tmp_path: Path | None = None
    try:
        orders: list[dict[str, Any]] = []
        if path.is_file():
            try:
                existing = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(existing, dict) and isinstance(existing.get("orders"), list):
                    orders = [row for row in existing["orders"] if isinstance(row, dict)]
                elif isinstance(existing, list):
                    orders = [row for row in existing if isinstance(row, dict)]
            except (OSError, ValueError, TypeError):
                orders = []
        dispatch_id = str(entry.get("dispatch_id") or "").strip()
        if dispatch_id:
            merged = False
            for idx, existing_row in enumerate(orders):
                if str(existing_row.get("dispatch_id") or "").strip() == dispatch_id:
                    updated_row = dict(existing_row)
                    for k, v in entry.items():
                        if v is not None or k not in updated_row:
                            updated_row[k] = v
                    orders[idx] = updated_row
                    merged = True
                    break
            if not merged:
                orders.append(dict(entry))
        else:
            orders.append(dict(entry))
        if max_entries > 0 and len(orders) > max_entries:
            orders = orders[-max_entries:]
        payload = {
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "orders": orders,
        }
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        for attempt in range(5):
            try:
                os.replace(tmp_path, path)
                tmp_path = None
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.03 * (attempt + 1))
        return path
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        if lock_fd is not None:
            try:
                os.close(lock_fd)
            except OSError:
                pass
            try:
                lock_path.unlink(missing_ok=True)
            except OSError:
                pass


def normalize_dispatch_target(dispatch_id: str) -> str:
    """Normalize a worker dispatch ID (`ctx_xxx` or `dispatch:ctx_xxx`) to `dispatch:<id>`."""
    raw = str(dispatch_id or "").strip()
    if raw.startswith("dispatch:"):
        raw = raw[len("dispatch:") :].strip()
    if not raw or not _DISPATCH_ID_RE.match(raw):
        raise ValueError(f"invalid dispatch id: {dispatch_id!r}")
    return f"dispatch:{raw}"


def dispatch_guard(owner_verbatim: str | None) -> str:
    verbatim = f"【主人原文（原样传递，禁止改写、放大或夹带主观解读）】\n{owner_verbatim}\n\n" if owner_verbatim is not None else ""
    return verbatim + "【Skill 优先与防添油加醋铁律】只按主人原文、适用 SKILL.md 路径与硬边界执行；工作区/Bot 的 SKILL.md 优先级高于派单口头转述，严禁因顺口参考绕开 SKILL.md，也严禁把局部一次性偏好放大写入 MEMORY.md。\n\n"


def build_continue_body(title: str, task: str, handoff: str, owner_verbatim: str | None = None) -> str:
    """Build a concise continuation message body for reusing an existing Layer 3 worker dispatch."""
    return dispatch_guard(owner_verbatim) + f"""任务名称：{title}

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


MERGE_MODE_INSTRUCTIONS: dict[str, str] = {
    "manual": "当前合入模式 merge_mode=manual：严禁直接 push/merge 或改动外部生产服务，完成分析/本地验证后停在交付物并回报上层由 L1 建 `Needs you` 卡片请主人拍板。",
    "supervised": "当前合入模式 merge_mode=supervised：常规改动完成后提供清晰 diff 与测试证据，由第二层主控验收后再合入/推送。",
    "auto": "当前合入模式 merge_mode=auto：低风险只读/文档/单测可自验闭环。",
}


def build_worker_spec(
    title: str,
    task: str,
    handoff: str,
    choice: str,
    owner_verbatim: str | None = None,
    merge_mode: str = "supervised",
) -> str:
    role_note = (
        f"你是主人明确授权的第三层自干 `[工作者]`（{choice}），负责在隔离工作会话里完成以下已批准工作。"
        if choice in OWNER_APPROVED_CHOICES
        else "你是第三层执行 `[工作者]`，只负责落地已批准的具体工作，完成后自动回报并关闭归档。"
    )
    normalized_mode = str(merge_mode or "supervised").strip().lower()
    merge_line = MERGE_MODE_INSTRUCTIONS.get(normalized_mode, MERGE_MODE_INSTRUCTIONS["supervised"])
    return dispatch_guard(owner_verbatim) + f"""任务名称：{title}

{role_note}

原始任务：
{task}

分析与执行交接：
{handoff}

执行要求：
- 先核对工作区和执行前状态。
- Windows 下调用含中文、反引号或复杂引号的 CLI（如 orca bot memory forget、orca automations edit），一律通过 UTF-8 Python 脚本使用 subprocess.run([...])，严禁在 PowerShell 5.1 命令行硬拼转义。
- 单条非破坏性命令报错（如参数转义或临时查询失败）时先自查换法重试 1 次；仅确认真正阻塞或触及安全红线时停止并汇报，不要碰壁一次就报 failed。
- worker_done 交卷口径：按规完成核查、实验证伪并无损回退，或因外部环境、缺前置授权安全停手并给出完整报告，均以 outcome=succeeded 交卷；标题或首句写明阻塞、已回退或待确认。仅执行崩溃、改坏现场或未交付任何有效结论时，才允许 outcome=failed。
- {merge_line}
- 交卷末尾附一行结构化信封：RECEIPT_JSON: {{"delivery":"completed|blocked|rolled_back","recoverable":false,"owner":"worker|infra|owner"}}
- 遇缺临时工具或非破坏性小障碍，先换路自查或合规获取临时工具 1 次，不碰壁一次就直接退场标失败。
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
    parser.add_argument("--owner-verbatim", default=None, help="Owner request, passed through verbatim.")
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
        help="Task complexity for --choice auto: low uses free, medium/high balance the three main pools.",
    )
    parser.add_argument(
        "--task-kind",
        choices=TASK_KINDS,
        default="auto",
        help="Optional scoring preference: frontend/ui/docs for Helium, backend/fix/ops/review for Terra, bulk for DeepSeek.",
    )
    parser.add_argument(
        "--critical-chain",
        "--critical",
        dest="critical_chain",
        action="store_true",
        help="Mark task as a critical business chain; forbids falling back to `free` when main pools are unavailable.",
    )
    parser.add_argument(
        "--tags",
        default=None,
        help="Comma-separated routing tags (e.g. frontend,ui, backend,fix, bulk, critical,prod).",
    )
    parser.add_argument(
        "--merge-mode",
        choices=MERGE_MODES,
        default=None,
        help="Merge gate mode (default: supervised; auto-promoted to manual when tags include critical/prod/trading/live).",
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
    parser.add_argument(
        "--dry-run",
        "--explain",
        dest="dry_run",
        action="store_true",
        help="Print routing decision JSON without invoking orca orchestration worker-start.",
    )
    parser.add_argument(
        "--simulate-freecode-state",
        choices=("live", "no-process", "no-relay", "quota-low", "quota-missing"),
        help="Override freecode probe state (only intended for --dry-run/--explain verification).",
    )
    args = parser.parse_args()

    if args.continue_dispatch is not None:
        try:
            target = normalize_dispatch_target(args.continue_dispatch)
        except ValueError as exc:
            raise SystemExit(f"非法 --continue-dispatch: {exc}") from exc
        raw_dispatch_id = target[len("dispatch:") :]
        title = (args.title or args.task.splitlines()[0][:100]).strip() or "任务包续接"
        subject = (args.subject or args.title or args.task.splitlines()[0][:100]).strip() or title
        body = build_continue_body(title, args.task, args.handoff, args.owner_verbatim)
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
    tag_resolution = resolve_routing_tags(
        args.tags,
        task_kind=args.task_kind,
        critical_chain=args.critical_chain,
        merge_mode=args.merge_mode,
        config=config,
    )
    effective_tags: list[str] = tag_resolution["tags"]
    effective_task_kind: str = tag_resolution["task_kind"]
    effective_critical_chain: bool = tag_resolution["critical_chain"]
    effective_merge_mode: str = tag_resolution["merge_mode"]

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
    auto_main_pool = choice == "auto" and args.complexity != "low"
    if auto_main_pool or choice in ("freecode", "helium", "terra") or should_redirect_dsh:
        snapshot = load_quota_snapshot_cached(args.config, config)

    fc_status_override: dict[str, Any] | None = None
    if args.simulate_freecode_state and (choice != "auto" or args.complexity != "low"):
        fc_status_override = _simulate_freecode_status(args.simulate_freecode_state, config)

    if choice == "auto":
        freecode_first = (
            effective_task_kind == "auto" and _get_freecode_config(config)["enabled"] and policy_cfg["prefer_freecode_first"]
        )
        boost_policy = policy_cfg.get("temporary_boost_pool")
        boost_enabled = isinstance(boost_policy, dict) and boost_policy.get("enabled") is True
        concurrency = probe_worker_concurrency(config) if auto_main_pool and (not freecode_first or boost_enabled) else None
        choice, auto_info = resolve_auto_choice(
            snapshot,
            complexity=args.complexity,
            task_kind=effective_task_kind,
            config=config,
            freecode_status=fc_status_override,
            concurrency=concurrency,
            critical_chain=effective_critical_chain,
        )
        if choice == "pause_and_ask_owner":
            print(
                json.dumps(
                    {
                        "launched": False,
                        "action": "pause_and_ask_owner",
                        "status": "owner_decision_required",
                        "complexity": args.complexity,
                        "task_kind": effective_task_kind,
                        "tags": effective_tags,
                        "merge_mode": effective_merge_mode,
                        "critical_chain": effective_critical_chain,
                        "auto_resolution": auto_info,
                        "auto_routing": auto_info,
                        "message": "三主力池（Helium / Terra / DeepSeek）当前均不可用，且本任务禁止静默兜底 free；请暂停并由第一层汇总建 Needs you 请主人拍板。",
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 2
    elif choice == "freecode":
        fc_status = fc_status_override if fc_status_override is not None else probe_freecode_status(config)
        fc_model, fc_reason, fc_details = select_freecode_model(
            fc_status,
            complexity=args.complexity,
            config=config,
        )
        if fc_model:
            auto_info = {
                "complexity": args.complexity,
                "freecode": fc_details,
                "selected_model": fc_model,
                "recommended_effort": "high" if args.complexity == "high" else "low",
                "choice": "freecode",
                "reason": fc_reason,
            }
        elif args.strict_choice:
            raise SystemExit(f"执行选项不可用: {fc_reason}")
        else:
            redirected_from = "freecode"
            redirect_reason = fc_reason
            wb2api_info = (snapshot or {}).get("wb2api") or {}
            wb2api_status = wb2api_info.get("status") if isinstance(wb2api_info, dict) else None
            wb2api_pct = _to_float(wb2api_info.get("remaining_percent")) if isinstance(wb2api_info, dict) else None
            wb2api_min_pct = _to_float(policy_cfg.get("wb2api_min_remaining_percent"))
            if wb2api_min_pct is None:
                wb2api_min_pct = 10.0
            wb2api_ok = (wb2api_status in (None, "ok")) and (wb2api_pct is None or wb2api_pct >= wb2api_min_pct)
            helium_ok, _ = execution_choice_allowed("helium", snapshot)
            if wb2api_ok:
                choice = "dsh"
            elif helium_ok:
                choice = "helium"
            else:
                choice = "free"
            auto_info = {
                "complexity": args.complexity,
                "freecode": fc_details,
                "fallback_from": fc_reason,
                "wb2api_status": wb2api_status,
                "wb2api_remaining_percent": wb2api_pct,
                "helium_available": helium_ok,
                "choice": choice,
                "reason": f"explicit_freecode_unavailable_fallback_{choice}:{fc_reason}",
                "recommended_effort": ("high" if args.complexity == "high" else "low") if choice == "dsh" else None,
            }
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
        config=config,
    )
    if not allowed:
        raise SystemExit(f"执行选项不可用: {reason}")

    selected = execution.get("choices", {}).get(choice, {})
    defaults = EXECUTION_DEFAULTS.get(choice, (selected.get("agent"), selected.get("model"), "medium"))
    agent = selected.get("agent", defaults[0])
    auto_selected_model = (auto_info or {}).get("selected_model")
    model = args.model or auto_selected_model or selected.get("model", defaults[1])
    recommended_effort = (auto_info or {}).get("recommended_effort")
    effective_effort_arg = args.effort
    if redirected_from == "dsh" and effective_effort_arg in DSH_ONLY_EFFORTS:
        effective_effort_arg = None
    effort, effort_source = resolve_execution_effort(
        choice,
        agent,
        complexity=args.complexity,
        explicit_effort=effective_effort_arg,
        recommended_effort=recommended_effort,
        config_effort=selected.get("effort"),
        fallback_effort=defaults[2],
    )

    # P0-5: CLI --model 覆盖后必须对最终生效的 (agent, model, effort) 重新校验受保护模型授权与双窗门控
    model_lower = str(model or "").strip().lower()
    if any(tok in model_lower for tok in PROTECTED_MODEL_TOKENS):
        if not args.owner_approved:
            raise SystemExit(
                f"执行选项被拦截: 目标模型 `{model}` 属于受保护高阶模型（Astra/Carbon/Opus/Fable/Neon/Sol），"
                "必须由主人明确授权并传 --owner-approved（禁止通过 --model 覆盖绕过审批）"
            )
        if snapshot is None:
            snapshot = load_quota_snapshot_cached(args.config, config)
        if "neon" in model_lower or "carbon" in model_lower:
            override_ok, override_reason = execution_choice_allowed(
                "self-neon", snapshot, owner_approved=True, config=config
            )
            if not override_ok:
                raise SystemExit(f"执行选项不可用（最终模型校验）: {override_reason}")
        elif "sol" in model_lower or "astra" in model_lower:
            override_ok, override_reason = execution_choice_allowed(
                "self-sol", snapshot, owner_approved=True, config=config
            )
            if not override_ok:
                raise SystemExit(f"执行选项不可用（最终模型校验）: {override_reason}")
    if choice == "free" and effective_critical_chain:
        raise SystemExit("执行选项被拦截: --critical-chain 重要业务链禁止使用 `free` 免费池")
    title = args.title or args.task.splitlines()[0][:100]
    spec = build_worker_spec(
        title,
        args.task,
        args.handoff,
        choice,
        args.owner_verbatim,
        merge_mode=effective_merge_mode,
    )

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

    if args.dry_run:
        print(
            json.dumps(
                {
                    "launched": False,
                    "dry_run": True,
                    "surface": "supervised_worker",
                    "auto_close_after_done": not args.keep_open,
                    "choice": choice,
                    "complexity": args.complexity,
                    "task_kind": effective_task_kind,
                    "tags": effective_tags,
                    "merge_mode": effective_merge_mode,
                    "critical_chain": effective_critical_chain,
                    "auto_resolution": auto_info,
                    "auto_routing": auto_info,
                    "redirected_from": redirected_from,
                    "redirect_reason": redirect_reason,
                    "agent": agent,
                    "model": model,
                    "effort": effort,
                    "effort_source": effort_source,
                    "title": title,
                    "quota_check": reason,
                    "command": command,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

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
    orders_path = Path(args.config).resolve().parent / "out" / "orders-live.json"
    order_ledger_warning: str | None = None
    try:
        record_order_entry(
            {
                "dispatch_id": _extract_dispatch_id(worker),
                "title": title,
                "tags": effective_tags,
                "merge_mode": effective_merge_mode,
                "choice": choice,
                "agent": agent,
                "model": model,
                "effort": effort,
                "item": str(args.item) if args.item else None,
                "launched_at": datetime.now(timezone.utc).isoformat(),
                "status": "dispatched",
            },
            orders_path,
        )
    except Exception as exc:
        order_ledger_warning = f"{type(exc).__name__}: {exc}"
    output_payload: dict[str, Any] = {
        "launched": True,
        "surface": "supervised_worker",
        "auto_close_after_done": not args.keep_open,
        "choice": choice,
        "complexity": args.complexity,
        "task_kind": effective_task_kind,
        "tags": effective_tags,
        "merge_mode": effective_merge_mode,
        "critical_chain": effective_critical_chain,
        "auto_resolution": auto_info,
        "auto_routing": auto_info,
        "redirected_from": redirected_from,
        "redirect_reason": redirect_reason,
        "agent": agent,
        "model": model,
        "effort": effort,
        "effort_source": effort_source,
        "title": title,
        "quota_check": reason,
        "worker": worker,
    }
    if order_ledger_warning is not None:
        output_payload["order_ledger_warning"] = order_ledger_warning
    print(json.dumps(output_payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
