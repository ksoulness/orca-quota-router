#!/usr/bin/env python3
"""统一额度路由器 CLI：只读采集 Orca/AGY Neon + Linux Magpie Sol，输出统一 JSON 与路由决策。

用法（默认实时只读采集）：
    python collect_quota.py --out out/unified-quota.json

离线回放（单测/复现，不跑子进程）：
    python collect_quota.py --offline-dir fixtures

约束：本脚本不切换账号、不写 Orca/Magpie 配置、不创建常驻服务、不发任何外部消息；
输出字段已去敏（不含邮箱/token/Cookie；Sol 账号只用 magpie pin 标识）。
"""

from __future__ import annotations

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from quota_router import (  # noqa: E402
    SCHEMA_VERSION,
    collect_neon_entries,
    collect_sol_entries,
    decide_route,
    load_config,
    neon_mapping_check,
    parse_orca_codex_quota,
    resolve_agy_bin,
    resolve_orca_bin,
    resolve_sol_quota_source,
    summarize_wb2api_overview,
    utc_now_iso,
    sol_plan_allowed,
    validate_entry,
)
import reset_signals as reset_signal_engine  # noqa: E402

HERE = Path(__file__).resolve().parent
OUT_DIR = HERE / "out"
RESET_SIGNALS_NAME = "reset-signals.json"
SNAPSHOT_NAME = "last-quota-snapshot.json"

SSH_FALLBACK = r"C:\Program Files\OpenSSH-Win64\OpenSSH-Win64\ssh.exe"

# ssh 传输层失败（连不上/认证失败）固定返回 255；这类错误才值得退避重试一次。
SSH_TRANSPORT_EXIT_CODE = 255
SSH_RETRY_DELAY_SECONDS = 0.8

def _ssh_subprocess_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """子进程环境兜底：Windows OpenSSH 必须有 PROGRAMDATA（系统 ssh_config / known_hosts）
    和 SystemRoot，缺了会 ~12ms 秒退 255 且 stderr 全空（Orca 插件 worker 的 Electron 风格
    环境恰好丢掉了 PROGRAMDATA），所以这里按 SystemDrive / USERPROFILE 补齐。
    """
    env = dict(os.environ if base is None else base)
    if os.name != "nt":
        return env
    lower = {k.lower(): k for k in env}

    def get(name: str) -> str:
        key = lower.get(name.lower())
        return str(env.get(key) or "").strip() if key else ""

    def put(name: str, value: str) -> None:
        if value and not get(name):
            env[name] = value

    try:
        home = get("USERPROFILE") or str(Path.home())
    except Exception:  # noqa: BLE001 - 没有 home 时也要能把 ssh 跑起来
        home = ""
    drive = get("SYSTEMDRIVE") or (home[:2] if len(home) >= 2 and home[1] == ":" else "C:")
    sysroot = get("SYSTEMROOT") or f"{drive}\\Windows"
    put("SystemRoot", sysroot)
    put("WINDIR", sysroot)
    put("SYSTEMDRIVE", drive)
    put("PROGRAMDATA", f"{drive}\\ProgramData")
    put("COMSPEC", f"{sysroot}\\system32\\cmd.exe")
    put("USERPROFILE", home)
    put("HOME", home)
    return env


# ssh stderr -> 白名单短类别。只会输出这里写死的英文串，绝不回显主机名/IP/用户名/密钥。
_SSH_ERROR_CLASSES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("hostname_unresolved", ("could not resolve hostname", "name or service not known", "no such host is known", "nodename nor servname")),
    ("connection_refused", ("connection refused",)),
    ("connection_timed_out", ("connection timed out", "operation timed out")),
    ("host_key_unverified", ("host key verification failed",)),
    ("permission_denied", ("permission denied",)),
    ("network_unreachable", ("network is unreachable", "no route to host")),
)


def _first_existing(*candidates: str | None) -> str | None:
    for c in candidates:
        if c and Path(c).exists():
            return c
    return None


def classify_ssh_failure(stderr: str) -> str:
    """把 ssh 原始 stderr 归一成白名单短类别（脱敏：不含主机名/IP/用户名/密钥）。"""
    text = (stderr or "").lower()
    for name, needles in _SSH_ERROR_CLASSES:
        if any(needle in text for needle in needles):
            return name
    return "ssh_failed"


def resolve_ssh_config(ssh_config: str | Path | None = None) -> Path | None:
    """~/.ssh/config 存在则返回（用于显式 -F）。

    部分 Windows 服务 / Electron 子进程环境的 HOME / USERPROFILE 与交互 shell 不同，
    ssh 找不到 ~/.ssh/config 就会秒退 255，因此这里显式带上。
    """
    try:
        path = Path(ssh_config) if ssh_config else Path.home() / ".ssh" / "config"
    except Exception:  # noqa: BLE001 - 没有 HOME / USERPROFILE 时 Path.home() 会抛错
        return None
    return path if path.is_file() else None


def build_ssh_common_argv(
    ssh: str, connect_timeout: int, *, ssh_config: str | Path | None = None
) -> list[str]:
    """ssh 公共前缀参数：[-F ~/.ssh/config] + BatchMode + ConnectTimeout。"""
    argv = [ssh]
    cfg = resolve_ssh_config(ssh_config)
    if cfg is not None:
        argv.extend(["-F", str(cfg)])
    argv.extend(["-o", "BatchMode=yes", "-o", f"ConnectTimeout={int(connect_timeout)}"])
    return argv


def _ssh_failure_retryable(status: dict[str, Any]) -> bool:
    err = str(status.get("error") or "")
    return err == "timeout" or err.startswith("timeout:") or err.startswith(f"exit_code={SSH_TRANSPORT_EXIT_CODE}")


def _atomic_write_text(path: Path, text: str) -> None:
    """同目录临时文件 + os.replace 的原子写入。

    并发读者（插件 worker / 巡查 / 面板）永远只会看到完整 JSON，不会读到半截文件后
    闪现「暂无快照」。
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _parse_json_output(text: str) -> Any:
    s = (text or "").strip().lstrip("\ufeff")
    try:
        return json.loads(s)
    except Exception:
        pass
    for i, ch in enumerate(s):
        if ch in "{[":
            try:
                return json.loads(s[i:])
            except Exception:
                continue
    raise ValueError("no JSON payload found in command stdout")


def _run_json(
    argv: list[str],
    timeout: float,
    *,
    classify_stderr: bool = False,
    env: dict[str, str] | None = None,
) -> tuple[Any | None, dict[str, Any]]:
    """Run a read-only command and parse stdout JSON. Never returns raw stderr (PII-safe).

    classify_stderr=True 时（只给 ssh 调用用）把传输层失败的 stderr 归一成白名单短类别，
    追加到 error 字段（如 exit_code=255:hostname_unresolved），方便排障又绝不泄密。
    """
    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return None, {"ok": False, "error": "timeout", "duration_ms": int((time.monotonic() - t0) * 1000)}
    except OSError as exc:
        return None, {"ok": False, "error": f"os_error:{type(exc).__name__}", "duration_ms": int((time.monotonic() - t0) * 1000)}
    dur = int((time.monotonic() - t0) * 1000)
    if proc.returncode != 0:
        error = f"exit_code={proc.returncode}"
        if classify_stderr and proc.returncode == SSH_TRANSPORT_EXIT_CODE:
            error = f"{error}:{classify_ssh_failure(proc.stderr)}"
        return None, {"ok": False, "error": error, "duration_ms": dur}
    try:
        data = _parse_json_output(proc.stdout)
    except ValueError:
        return None, {"ok": False, "error": "invalid_json_stdout", "duration_ms": dur}
    return data, {"ok": True, "duration_ms": dur}


def _run_ssh_json(argv: list[str], timeout: float) -> tuple[Any | None, dict[str, Any]]:
    """ssh 版 _run_json：首次 255/超时后退避 0.8s 重试一次，返回结果里带 attempts。

    显式传补齐过的 env：Windows OpenSSH 少了 PROGRAMDATA 会 12ms 秒退 255。
    """
    env = _ssh_subprocess_env()
    data, status = _run_json(argv, timeout, classify_stderr=True, env=env)
    attempts = 1
    if _ssh_failure_retryable(status):
        time.sleep(max(0.0, float(SSH_RETRY_DELAY_SECONDS)))
        data, status = _run_json(argv, timeout, classify_stderr=True, env=env)
        attempts = 2
    return data, {**status, "attempts": attempts}


def _fixture_path(offline_dir: str | None, explicit: str | None, name: str) -> str | None:
    if explicit:
        return explicit
    if offline_dir:
        return str(Path(offline_dir) / name)
    return None


# 远端只读聚合脚本（base64 传给 ssh，避免 shell 引号问题）：只回传脱敏汇总数字，
# 绝不返回 api_key / nickname / uid。
_WB2API_REMOTE_SCRIPT = """\
import json, urllib.request
cfg_path = {config_path!r}
url = {overview_url!r}
with open(cfg_path, "r", encoding="utf-8") as fh:
    cfg = json.load(fh)
key = str(cfg.get("api_key") or "")
headers = {{"Authorization": "Bearer " + key}} if key else {{}}
req = urllib.request.Request(url, headers=headers)
with urllib.request.urlopen(req, timeout=10) as resp:
    data = json.loads(resp.read().decode("utf-8"))
accounts = [a for a in (data.get("accounts") or []) if isinstance(a, dict) and not a.get("disabled")]
rem = round(sum(float(a.get("credits") or 0) for a in accounts), 2)
tot = round(sum(float(a.get("credits_total") or 0) for a in accounts), 2)
print(json.dumps({{
    "credits_remaining": rem,
    "credits_total": tot,
    "remaining_percent": round(rem / tot * 100.0, 1) if tot > 0 else None,
    "total_accounts": data.get("total"),
    "healthy_accounts": data.get("healthy"),
    "cooling_accounts": data.get("cooling"),
    "disabled_accounts": data.get("disabled"),
    "sticky_sessions": data.get("sticky_sessions"),
}}))
"""


def build_wb2api_remote_argv(
    ssh: str,
    wb2api_cfg: dict[str, Any],
    *,
    use_sudo: bool = True,
    ssh_config: str | Path | None = None,
) -> list[str]:
    """ssh argv that runs the base64-encoded read-only wb2api aggregator on the gateway host.

    The whole remote command is ONE argv string quoted for the remote shell
    (``sudo -n python3 -c "import base64;exec(base64.b64decode('...'))"``) — ssh joins argv with
    spaces and the remote shell would otherwise split ``-c`` from its code. ``sudo -n`` is needed
    because the wb2api config file is root-owned (0600). ``-F ~/.ssh/config`` is added when that file
    exists (see ``build_ssh_common_argv``) so a service/Electron child without HOME still resolves it.
    """
    script = _WB2API_REMOTE_SCRIPT.format(
        config_path=str(wb2api_cfg.get("config_path") or ""),
        overview_url=str(wb2api_cfg.get("overview_url") or ""),
    )
    payload = base64.b64encode(script.encode("utf-8")).decode("ascii")
    prefix = "sudo -n " if use_sudo else ""
    remote = f'{prefix}python3 -c "import base64;exec(base64.b64decode(\'{payload}\'))"'
    argv = build_ssh_common_argv(
        ssh,
        int(wb2api_cfg.get("ssh_connect_timeout_seconds", 8)),
        ssh_config=ssh_config,
    )
    return [*argv, str(wb2api_cfg.get("ssh_host") or ""), remote]


def _load_json_object(path: Path) -> dict[str, Any] | None:
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            return data if isinstance(data, dict) else None
    except Exception:
        return None
    return None


_GPT_LAST_KNOWN_KEYS = ("account", "remaining_percent", "reset_at")
_WB2API_LAST_KNOWN_KEYS = (
    "credits_remaining",
    "credits_total",
    "remaining_percent",
    "total_accounts",
    "healthy_accounts",
    "cooling_accounts",
    "disabled_accounts",
    "sticky_sessions",
    "read_at",
)


def merge_last_known(
    previous: dict[str, Any] | None,
    weekly_snapshot: dict[str, dict[str, Any]],
    wb2api_summary: dict[str, Any],
    *,
    captured_at: str,
) -> dict[str, dict[str, Any]]:
    """缓存「最近一次成功」的 gpt-sol 周读数与 wb2api 聚合读数。

    采集失败时保留上一次成功值（含它自己的 captured_at），面板/状态栏据此显示
    「上次 6%（拉取失败）」「上次 28,134 / 116,072（拉取失败）」，绝不留空白。
    """
    prev = previous if isinstance(previous, dict) else {}
    out: dict[str, dict[str, Any]] = {}
    gpt_now = weekly_snapshot.get("gpt-sol") if isinstance(weekly_snapshot, dict) else None
    if isinstance(gpt_now, dict) and gpt_now.get("remaining_percent") is not None:
        out["gpt-sol"] = {**{k: gpt_now.get(k) for k in _GPT_LAST_KNOWN_KEYS}, "captured_at": captured_at}
    elif isinstance(prev.get("gpt-sol"), dict):
        out["gpt-sol"] = prev["gpt-sol"]
    if wb2api_summary.get("status") == "ok":
        out["wb2api"] = {**{k: wb2api_summary.get(k) for k in _WB2API_LAST_KNOWN_KEYS}, "captured_at": captured_at}
    elif isinstance(prev.get("wb2api"), dict):
        out["wb2api"] = prev["wb2api"]
    return out


def build_weekly_snapshot(entries: list[dict[str, Any]], config: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """provider -> 该通道周余量快照（Neon 主账号 / GPT Pro 最佳账号）。"""
    neon_provider = (config.get("neon") or {}).get("provider", "gemini-neon")
    sol_provider = (config.get("sol") or {}).get("provider", "gpt-sol")
    snapshot: dict[str, dict[str, Any]] = {}

    neon_main = next(
        (
            e for e in entries
            if e.get("provider") == neon_provider
            and e.get("window") == "weekly"
            and e.get("account_role") == "main"
        ),
        None,
    )
    if neon_main is None:
        neon_rows = [
            e for e in entries
            if e.get("provider") == neon_provider and e.get("window") == "weekly" and e.get("remaining_percent") is not None
        ]
        neon_main = max(neon_rows, key=lambda e: float(e["remaining_percent"]), default=None)
    if neon_main is not None:
        snapshot[neon_provider] = {
            "account": neon_main.get("account"),
            "remaining_percent": neon_main.get("remaining_percent"),
            "reset_at": neon_main.get("reset_at"),
        }

    sol_rows = [
        e for e in entries
        if e.get("provider") == sol_provider
        and e.get("window") == "weekly"
        and e.get("remaining_percent") is not None
        and sol_plan_allowed(e.get("plan"), config)
    ]
    if sol_rows:
        best = max(sol_rows, key=lambda e: float(e["remaining_percent"]))
        snapshot[sol_provider] = {
            "account": best.get("account"),
            "remaining_percent": best.get("remaining_percent"),
            "reset_at": best.get("reset_at"),
        }
    return snapshot


def detect_quota_surges(
    current_snapshot: dict[str, dict[str, Any]],
    previous_snapshot: dict[str, Any] | None,
    config: dict[str, Any],
    *,
    detected_at: str,
) -> list[dict[str, Any]]:
    """周余量相比上次快照突增 >= surge_reset_delta_percent（默认 15%）-> 手动用了重置卡/发生重置。"""
    threshold = float((config.get("dynamic_budget") or {}).get("surge_reset_delta_percent", 15.0))
    prev_providers = (previous_snapshot or {}).get("providers")
    if not isinstance(prev_providers, dict):
        prev_providers = {}
    surges: list[dict[str, Any]] = []
    for provider, current in (current_snapshot or {}).items():
        cur_pct = current.get("remaining_percent")
        prev = prev_providers.get(provider) if isinstance(prev_providers.get(provider), dict) else {}
        prev_pct = prev.get("remaining_percent")
        if cur_pct is None or prev_pct is None:
            continue
        delta = round(float(cur_pct) - float(prev_pct), 2)
        if delta >= threshold:
            surges.append(
                {
                    "provider": provider,
                    "previous_percent": float(prev_pct),
                    "current_percent": float(cur_pct),
                    "delta_percent": delta,
                    "detected_at": detected_at,
                }
            )
    return surges


def reset_signals_summary(store: dict[str, Any] | None, *, now: str) -> dict[str, Any]:
    if not store:
        return {"loaded": False, "active_sprints": [], "pending_notify_owner": []}
    sprints = reset_signal_engine.active_sprints(store, now=now)
    pending = reset_signal_engine.pending_owner_notifications(store, now=now)
    return {
        "loaded": True,
        "active_sprints": [
            {
                "event_id": r.get("event_id"),
                "provider": r.get("provider"),
                "reset_at": r.get("reset_at"),
                "summary": r.get("summary"),
            }
            for r in sprints
        ],
        "pending_notify_owner": [
            {
                "event_id": r.get("event_id"),
                "provider": r.get("provider"),
                "time_precision": r.get("time_precision"),
                "summary": r.get("summary"),
            }
            for r in pending
        ],
    }


def collect(
    config: dict[str, Any],
    *,
    offline_dir: str | None = None,
    orca_json: str | None = None,
    agy_json: str | None = None,
    magpie_json: str | None = None,
    wb2api_json: str | None = None,
    timeout: float = 120.0,
    state_dir: str | None = None,
    read_only: bool = False,
) -> dict[str, Any]:
    warnings: list[str] = []
    sources: list[dict[str, Any]] = []
    generated_at = utc_now_iso()
    read_at = generated_at

    orca_path = _fixture_path(offline_dir, orca_json, "orca_account_list.json")
    agy_path = _fixture_path(offline_dir, agy_json, "agy_usage.json")
    magpie_path = _fixture_path(offline_dir, magpie_json, "magpie_quota.json")
    wb2api_cfg = config.get("wb2api") if isinstance(config.get("wb2api"), dict) else {}
    wb2api_path = _fixture_path(offline_dir, wb2api_json, "wb2api_overview.json")
    wb2api_fixture = bool(wb2api_path and Path(wb2api_path).is_file())
    wb2api_live = (
        bool(wb2api_cfg.get("enabled"))
        and bool(str(wb2api_cfg.get("ssh_host") or "").strip())
        and not offline_dir
        and not wb2api_fixture
    )
    freecode_cfg = config.get("freecode") if isinstance(config.get("freecode"), dict) else {}
    freecode_live = bool(freecode_cfg.get("enabled")) and not offline_dir

    orca_payload: Any = None
    agy_payload: Any = None
    magpie_payload: Any = None

    # Run all 3 independent quota sources concurrently (saves ~50% wall-clock latency).
    def _fetch_orca() -> tuple[Any, dict[str, Any]]:
        if orca_path:
            try:
                return json.loads(Path(orca_path).read_text(encoding="utf-8-sig")), {
                    "name": "orca.account.list", "ok": True, "mode": "fixture", "input": orca_path
                }
            except Exception as exc:  # noqa: BLE001
                return None, {"name": "orca.account.list", "ok": False, "mode": "fixture", "error": type(exc).__name__}
        exe = resolve_orca_bin()
        if not exe:
            return None, {"name": "orca.account.list", "ok": False, "error": "orca_cli_not_found"}
        data, st = _run_json([exe, "account", "list", "--json"], timeout)
        return data, {"name": "orca.account.list", "command": "orca account list --json", **st}

    def _fetch_agy() -> tuple[Any, dict[str, Any]]:
        if agy_path:
            try:
                return json.loads(Path(agy_path).read_text(encoding="utf-8-sig")), {
                    "name": "agy.usage", "ok": True, "mode": "fixture", "input": agy_path
                }
            except Exception as exc:  # noqa: BLE001
                return None, {"name": "agy.usage", "ok": False, "mode": "fixture", "error": type(exc).__name__}
        exe = resolve_agy_bin()
        if not exe:
            return None, {"name": "agy.usage", "ok": False, "error": "agy_cli_not_found"}
        data, st = _run_json([exe, "usage", "--json"], timeout)
        return data, {"name": "agy.usage", "command": "agy usage --json", **st}

    def _fetch_magpie() -> tuple[Any, dict[str, Any]]:
        if magpie_path:
            try:
                return json.loads(Path(magpie_path).read_text(encoding="utf-8-sig")), {
                    "name": "magpie.quota", "ok": True, "mode": "fixture", "input": magpie_path
                }
            except Exception as exc:  # noqa: BLE001
                return None, {"name": "magpie.quota", "ok": False, "mode": "fixture", "error": type(exc).__name__}
        sol_cfg = config["sol"]
        local_command = sol_cfg.get("local_command")
        if isinstance(local_command, list) and local_command:
            argv = [str(x) for x in local_command]
            data, st = _run_json(argv, timeout)
            return data, {
                "name": "magpie.quota",
                "command": " ".join(argv),
                **st,
            }
        ssh = _first_existing(shutil.which("ssh"), SSH_FALLBACK)
        if not ssh:
            return None, {"name": "magpie.quota", "ok": False, "error": "ssh_cli_not_found"}
        argv = [
            *build_ssh_common_argv(ssh, int(sol_cfg.get("ssh_connect_timeout_seconds", 8))),
            str(sol_cfg["ssh_host"]),
            str(sol_cfg["quota_command"]),
        ]
        data, st = _run_ssh_json(argv, timeout)
        return data, {
            "name": "magpie.quota",
            "command": f"ssh {sol_cfg['ssh_host']} \"{sol_cfg['quota_command']}\"",
            **st,
        }

    def _fetch_wb2api() -> tuple[Any, dict[str, Any]]:
        if wb2api_fixture:
            try:
                return json.loads(Path(wb2api_path).read_text(encoding="utf-8-sig")), {
                    "name": "wb2api.overview", "ok": True, "mode": "fixture", "input": wb2api_path
                }
            except Exception as exc:  # noqa: BLE001
                return None, {"name": "wb2api.overview", "ok": False, "mode": "fixture", "error": type(exc).__name__}
        ssh = _first_existing(shutil.which("ssh"), SSH_FALLBACK)
        if not ssh:
            return None, {"name": "wb2api.overview", "ok": False, "error": "ssh_cli_not_found"}
        argv = build_wb2api_remote_argv(ssh, wb2api_cfg)
        data, st = _run_ssh_json(argv, timeout)
        if not st.get("ok"):
            # sudo -n 不可用时退回无 sudo（配置可读的主机）
            plain = build_wb2api_remote_argv(ssh, wb2api_cfg, use_sudo=False)
            data2, st2 = _run_ssh_json(plain, timeout)
            if st2.get("ok"):
                data, st = data2, st2
        return data, {
            "name": "wb2api.overview",
            "command": f"ssh {wb2api_cfg.get('ssh_host')} python3 -c <wb2api-overview-aggregate>",
            **st,
        }

    def _fetch_freecode() -> tuple[dict[str, Any] | None, dict[str, Any]]:
        t0 = time.monotonic()
        try:
            from dispatch_execution import EXCLUDED_FREECODE_MODELS, probe_freecode_status, select_freecode_model

            status = probe_freecode_status(config)
            fc_model, fc_reason, fc_details = select_freecode_model(status, complexity="medium", config=config)
            quota_obj = status.get("quota") if isinstance(status.get("quota"), dict) else {}
            models_raw = quota_obj.get("models") if isinstance(quota_obj.get("models"), list) else []
            models = [
                {"id": str(m.get("id") or "").strip(), "label": str(m.get("label") or m.get("id") or "").strip()}
                for m in models_raw
                if isinstance(m, dict)
                and str(m.get("id") or "").strip()
                and str(m.get("id") or "").strip() not in EXCLUDED_FREECODE_MODELS
            ]
            sd_raw = quota_obj.get("shared_daily") if isinstance(quota_obj.get("shared_daily"), dict) else None
            shared_daily: dict[str, Any] | None = None
            if sd_raw:
                sd_rem_ratio = sd_raw.get("remainingRatio")
                sd_used_ratio = sd_raw.get("usedRatio")
                if sd_rem_ratio is None and isinstance(sd_used_ratio, (int, float)):
                    sd_rem_ratio = max(0.0, min(1.0, 1.0 - float(sd_used_ratio)))
                if sd_used_ratio is None and isinstance(sd_rem_ratio, (int, float)):
                    sd_used_ratio = max(0.0, min(1.0, 1.0 - float(sd_rem_ratio)))
                sd_rem_pct = round(float(sd_rem_ratio) * 100.0, 2) if isinstance(sd_rem_ratio, (int, float)) else None
                sd_used_pct = round(float(sd_used_ratio) * 100.0, 2) if isinstance(sd_used_ratio, (int, float)) else None
                shared_daily = {
                    "models": ["deepseek-flash-1214", "muse-ember"],
                    "label": "DeepSeek / Muse 共享每日额度",
                    "remaining_percent": sd_rem_pct,
                    "used_percent": sd_used_pct,
                    "resets_at": sd_raw.get("resetsAt"),
                    "source": sd_raw.get("source"),
                }
            available = bool(fc_model)
            summary: dict[str, Any] = {
                "enabled": True,
                "status": "ok" if available else "unavailable",
                "eligible": available,
                "reason": fc_reason,
                "selected_model": fc_model,
                "process_running": bool(status.get("process_running")),
                "relay_reachable": bool(status.get("relay_reachable")),
                "relay_endpoint": status.get("relay_endpoint"),
                "relay_error": status.get("relay_error"),
                "quota_ok": bool(quota_obj.get("ok")),
                "quota_code": quota_obj.get("code"),
                "quota_source": quota_obj.get("source"),
                "observed_at": quota_obj.get("observedAt"),
                "default_model": quota_obj.get("defaultModel"),
                "models": models,
                "min_remaining_percent": fc_details.get("min_remaining_percent"),
                "shared_daily": shared_daily,
                "read_at": generated_at,
                "source": "dsh-freecode-connect lib/quota.js",
            }
            if shared_daily is None:
                summary["shared_daily_unavailable_reason"] = "relay_cache_has_no_daily_quota"
            dur_ms = int((time.monotonic() - t0) * 1000)
            src = {
                "name": "freecode.quota",
                "command": "dsh-freecode-connect lib/quota.js readFreecodeQuota()",
                "ok": bool(summary["process_running"] and summary["relay_reachable"] and summary["quota_ok"]),
                "duration_ms": dur_ms,
            }
            if not src["ok"]:
                src["error"] = str(fc_reason)
            return summary, src
        except Exception as exc:  # noqa: BLE001 - freecode 探测失败绝不阻塞 Gemini/GPT 路由
            dur_ms = int((time.monotonic() - t0) * 1000)
            return None, {
                "name": "freecode.quota",
                "command": "dsh-freecode-connect lib/quota.js readFreecodeQuota()",
                "ok": False,
                "duration_ms": dur_ms,
                "error": type(exc).__name__,
            }

    with ThreadPoolExecutor(max_workers=5) as pool:
        f_orca = pool.submit(_fetch_orca)
        f_agy = pool.submit(_fetch_agy)
        sol_source = resolve_sol_quota_source(config)
        use_magpie = bool(magpie_path) or sol_source == "magpie"
        f_magpie = pool.submit(_fetch_magpie) if use_magpie else None
        f_wb2api = pool.submit(_fetch_wb2api) if (wb2api_fixture or wb2api_live) else None
        f_freecode = pool.submit(_fetch_freecode) if freecode_live else None
        orca_payload, orca_src = f_orca.result()
        agy_payload, agy_src = f_agy.result()
        magpie_payload, magpie_src = f_magpie.result() if f_magpie is not None else (None, None)
    sources.extend([orca_src, agy_src])
    if magpie_src is not None:
        sources.append(magpie_src)

    # wb2api 积分总览（只读、脱敏；未启用 / 失败绝不影响 Gemini·GPT 路由决策）
    wb2api_summary: dict[str, Any] = {"enabled": False, "status": "disabled"}
    if f_wb2api is not None:
        wb2api_payload, wb2api_src = f_wb2api.result()
        sources.append(wb2api_src)
        if wb2api_payload is None:
            wb2api_summary = {
                "enabled": True,
                "status": "error",
                "read_at": generated_at,
                "source": "wb2api overview",
                "error": str(wb2api_src.get("error") or "overview_unavailable"),
            }
            warnings.append("wb2api overview unavailable (routing unaffected)")
        else:
            wb2api_summary = dict(
                summarize_wb2api_overview(wb2api_payload, read_at=generated_at, source="wb2api overview")
            )
            wb2api_summary["enabled"] = True
            if wb2api_summary.get("status") != "ok":
                wb2api_summary["status"] = "error"
                wb2api_summary.setdefault("error", "overview_payload_unrecognized")
                warnings.append("wb2api overview payload unrecognized (routing unaffected)")

    # FreeCode 桌面端额度总览（只读、无密钥/cookie；未启用 / 失败绝不影响 Gemini·GPT 路由决策）
    freecode_summary: dict[str, Any] = {"enabled": False, "status": "disabled"}
    if f_freecode is not None:
        fc_payload, fc_src = f_freecode.result()
        sources.append(fc_src)
        if fc_payload is None:
            freecode_summary = {
                "enabled": True,
                "status": "error",
                "eligible": False,
                "read_at": generated_at,
                "source": "dsh-freecode-connect lib/quota.js",
                "error": str(fc_src.get("error") or "freecode_unavailable"),
            }
            warnings.append("freecode quota unavailable (fallback active)")
        else:
            freecode_summary = fc_payload
            if not freecode_summary.get("eligible"):
                warnings.append(f"freecode unavailable: {freecode_summary.get('reason') or 'unknown'}")

    # ---- normalize ----
    neon_entries: list[dict[str, Any]] = []
    if isinstance(orca_payload, dict):
        neon_entries = collect_neon_entries(orca_payload, agy_payload, config, read_at=read_at)
        mapping = neon_mapping_check(orca_payload, config)
        for role, chk in mapping.items():
            if not chk.get("found"):
                warnings.append(f"neon role '{role}' account_id not present in orca account list")
            # 仅主账号要求命中邮箱提示（小号本来就不含提示词）
            if role == "main" and chk.get("email_hint_matches") is False:
                warnings.append(f"neon role '{role}' email hint does not match the configured main-account hint")
    else:
        mapping = None
        warnings.append("orca account list unavailable -> neon entries missing")
        if isinstance(agy_payload, dict):
            warnings.append("agy usage available but account attribution needs orca account list; not used")

    sol_entries: list[dict[str, Any]] = []
    if use_magpie:
        if isinstance(magpie_payload, list):
            sol_entries = collect_sol_entries(magpie_payload, config, read_at=read_at)
            if not sol_entries:
                warnings.append("magpie quota returned no codex entries")
        else:
            warnings.append("magpie quota unavailable -> sol entries missing")
    else:
        sol_entries = parse_orca_codex_quota(orca_payload, config, read_at=read_at)
        sources.append({
            "name": "orca.codex.quota",
            "ok": bool(sol_entries),
            "mode": "orca_native",
            "command": "orca account list --json (rateLimits.codex)",
        })
        if not sol_entries:
            warnings.append("orca native codex quota unavailable -> sol entries missing")

    entries = neon_entries + sol_entries
    schema_errors = [{"index": i, "missing": missing} for i, e in enumerate(entries) if (missing := validate_entry(e))]
    if schema_errors:
        warnings.append(f"{len(schema_errors)} entries missing required fields")

    state_path = Path(state_dir) if state_dir else None
    reset_store: dict[str, Any] | None = None
    previous_snapshot: dict[str, Any] | None = None
    if state_path is not None:
        reset_store = _load_json_object(state_path / RESET_SIGNALS_NAME)
        previous_snapshot = _load_json_object(state_path / SNAPSHOT_NAME)

    routing = decide_route(entries, config, now=generated_at, reset_signals=reset_store)

    weekly_snapshot = build_weekly_snapshot(entries, config)
    quota_surges = detect_quota_surges(
        weekly_snapshot,
        previous_snapshot,
        config,
        detected_at=generated_at,
    )
    last_known = merge_last_known(
        previous_snapshot.get("last_known") if isinstance(previous_snapshot, dict) else None,
        weekly_snapshot,
        wb2api_summary,
        captured_at=generated_at,
    )
    if state_path is not None and not read_only:
        try:
            state_path.mkdir(parents=True, exist_ok=True)
            snapshot_payload = {
                "captured_at": generated_at,
                "providers": weekly_snapshot,
                "last_known": last_known,
            }
            _atomic_write_text(
                state_path / SNAPSHOT_NAME,
                json.dumps(snapshot_payload, ensure_ascii=False, indent=2) + "\n",
            )
        except OSError as exc:  # pragma: no cover - 运行态文件写入失败不阻塞路由
            warnings.append(f"last-quota-snapshot write failed: {type(exc).__name__}")

    # 采集失败时把「上一次成功读数」挂到 wb2api 汇总上（保持 status=error 与 warnings）
    if wb2api_summary.get("status") == "error" and isinstance(last_known.get("wb2api"), dict):
        wb2api_summary["last_known"] = last_known["wb2api"]

    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": generated_at,
        "read_only": True,
        "threshold_percent": float(config.get("threshold_percent", 10.0)),
        "sources": sources,
        "neon_mapping_check": mapping,
        "entries": entries,
        "routing": routing,
        "quota_surges": quota_surges,
        "reset_signals": reset_signals_summary(reset_store, now=generated_at),
        "wb2api": wb2api_summary,
        "freecode": freecode_summary,
        "last_known": {
            "gpt_sol_weekly": last_known.get("gpt-sol"),
            "wb2api": last_known.get("wb2api"),
        },
        "warnings": warnings,
        "notes": [
            "read-only collector: no account switching, no config change, no daemon, no external message",
            "Gemini routing requires weekly above its dynamic floor and 5h > short_window_min (default 2%)",
            "GPT Pro routing uses only the Pro account and requires weekly >= its dynamic floor and 5h > short_window_min when reported",
            "dynamic_budget lowers the floor as the weekly reset approaches (floor_schedule / sprint floor)",
            "magpie windows[].holds (historical usage stats) is intentionally ignored and not copied into any entry",
            "emails are never emitted: Gemini accounts use logical labels, GPT accounts use magpie pin ids",
        ],
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="只读统一额度路由器采集器")
    ap.add_argument("--config", default=None, help="config.json 路径（默认同目录 config.json）")
    ap.add_argument("--offline-dir", default=None, help="用该目录的三个 fixture 离线回放")
    ap.add_argument("--orca-json", default=None, help="orca account list --json 输出文件")
    ap.add_argument("--agy-json", default=None, help="agy usage --json 输出文件")
    ap.add_argument("--magpie-json", default=None, help="magpie quota --json 输出文件")
    ap.add_argument("--wb2api-json", default=None, help="wb2api overview 汇总 JSON（离线/单测用）")
    ap.add_argument("--out", default=None, help="把统一 JSON 写到该路径")
    ap.add_argument("--state-dir", default=str(OUT_DIR), help="运行态目录（reset-signals.json / last-quota-snapshot.json）")
    ap.add_argument("--read-only", action="store_true", help="读取运行态和实时额度，跳过运行态及输出文件写入")
    ap.add_argument("--indent", type=int, default=2)
    ap.add_argument("--timeout", type=float, default=120.0)
    ap.add_argument("--decision-only", action="store_true", help="只打印路由决策")
    args = ap.parse_args(argv)

    config = load_config(args.config)
    result = collect(
        config,
        offline_dir=args.offline_dir,
        orca_json=args.orca_json,
        agy_json=args.agy_json,
        magpie_json=args.magpie_json,
        wb2api_json=args.wb2api_json,
        timeout=args.timeout,
        state_dir=args.state_dir,
        read_only=args.read_only,
    )

    if args.out and not args.read_only:
        out_path = Path(args.out)
        # 原子写：worker/面板随时在读，绝不能出现半截 JSON（会闪「暂无快照」）
        _atomic_write_text(out_path, json.dumps(result, ensure_ascii=False, indent=args.indent) + "\n")

    payload = result["routing"]["decision"] if args.decision_only else result
    print(json.dumps(payload, ensure_ascii=False, indent=args.indent))

    ok_sources = [s for s in result["sources"] if s.get("ok")]
    return 0 if ok_sources else 2


if __name__ == "__main__":
    raise SystemExit(main())
