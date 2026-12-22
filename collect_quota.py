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
from concurrent.futures import ThreadPoolExecutor
import json
import os
import shutil
import subprocess
import sys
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
    utc_now_iso,
    validate_entry,
)
import reset_signals as reset_signal_engine  # noqa: E402

HERE = Path(__file__).resolve().parent
OUT_DIR = HERE / "out"
RESET_SIGNALS_NAME = "reset-signals.json"
SNAPSHOT_NAME = "last-quota-snapshot.json"

ORCA_FALLBACK = r"D:\Agent-Trials\Orca\resources\bin\orca.exe"
AGY_FALLBACK = os.path.expandvars(r"%LOCALAPPDATA%\agy\bin\agy.exe")
SSH_FALLBACK = r"C:\Program Files\OpenSSH-Win64\OpenSSH-Win64\ssh.exe"


def _first_existing(*candidates: str | None) -> str | None:
    for c in candidates:
        if c and Path(c).exists():
            return c
    return None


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


def _run_json(argv: list[str], timeout: float) -> tuple[Any | None, dict[str, Any]]:
    """Run a read-only command and parse stdout JSON. Never returns raw stderr (PII-safe)."""
    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return None, {"ok": False, "error": "timeout", "duration_ms": int((time.monotonic() - t0) * 1000)}
    except OSError as exc:
        return None, {"ok": False, "error": f"os_error:{type(exc).__name__}", "duration_ms": int((time.monotonic() - t0) * 1000)}
    dur = int((time.monotonic() - t0) * 1000)
    if proc.returncode != 0:
        return None, {"ok": False, "error": f"exit_code={proc.returncode}", "duration_ms": dur}
    try:
        data = _parse_json_output(proc.stdout)
    except ValueError:
        return None, {"ok": False, "error": "invalid_json_stdout", "duration_ms": dur}
    return data, {"ok": True, "duration_ms": dur}


def _fixture_path(offline_dir: str | None, explicit: str | None, name: str) -> str | None:
    if explicit:
        return explicit
    if offline_dir:
        return str(Path(offline_dir) / name)
    return None


def _load_json_object(path: Path) -> dict[str, Any] | None:
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            return data if isinstance(data, dict) else None
    except Exception:
        return None
    return None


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
        and str(e.get("plan") or "").lower() == "pro"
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
    timeout: float = 120.0,
    state_dir: str | None = None,
) -> dict[str, Any]:
    warnings: list[str] = []
    sources: list[dict[str, Any]] = []
    generated_at = utc_now_iso()
    read_at = generated_at

    orca_path = _fixture_path(offline_dir, orca_json, "orca_account_list.json")
    agy_path = _fixture_path(offline_dir, agy_json, "agy_usage.json")
    magpie_path = _fixture_path(offline_dir, magpie_json, "magpie_quota.json")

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
        exe = _first_existing(shutil.which("orca"), ORCA_FALLBACK)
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
        exe = _first_existing(shutil.which("agy"), AGY_FALLBACK)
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
        ssh = _first_existing(shutil.which("ssh"), SSH_FALLBACK)
        if not ssh:
            return None, {"name": "magpie.quota", "ok": False, "error": "ssh_cli_not_found"}
        sol_cfg = config["sol"]
        argv = [
            ssh,
            "-o",
            "BatchMode=yes",
            "-o",
            f"ConnectTimeout={int(sol_cfg.get('ssh_connect_timeout_seconds', 8))}",
            str(sol_cfg["ssh_host"]),
            str(sol_cfg["quota_command"]),
        ]
        data, st = _run_json(argv, timeout)
        return data, {
            "name": "magpie.quota",
            "command": f"ssh {sol_cfg['ssh_host']} \"{sol_cfg['quota_command']}\"",
            **st,
        }

    with ThreadPoolExecutor(max_workers=3) as pool:
        f_orca = pool.submit(_fetch_orca)
        f_agy = pool.submit(_fetch_agy)
        f_magpie = pool.submit(_fetch_magpie)
        orca_payload, orca_src = f_orca.result()
        agy_payload, agy_src = f_agy.result()
        magpie_payload, magpie_src = f_magpie.result()
    sources.extend([orca_src, agy_src, magpie_src])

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
    if isinstance(magpie_payload, list):
        sol_entries = collect_sol_entries(magpie_payload, config, read_at=read_at)
        if not sol_entries:
            warnings.append("magpie quota returned no codex entries")
    else:
        warnings.append("magpie quota unavailable -> sol entries missing")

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
    if state_path is not None:
        try:
            state_path.mkdir(parents=True, exist_ok=True)
            snapshot_payload = {"captured_at": generated_at, "providers": weekly_snapshot}
            (state_path / SNAPSHOT_NAME).write_text(
                json.dumps(snapshot_payload, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        except OSError as exc:  # pragma: no cover - 运行态文件写入失败不阻塞路由
            warnings.append(f"last-quota-snapshot write failed: {type(exc).__name__}")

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
    ap.add_argument("--out", default=None, help="把统一 JSON 写到该路径")
    ap.add_argument("--state-dir", default=str(OUT_DIR), help="运行态目录（reset-signals.json / last-quota-snapshot.json）")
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
        timeout=args.timeout,
        state_dir=args.state_dir,
    )

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(result, ensure_ascii=False, indent=args.indent) + "\n", encoding="utf-8")

    payload = result["routing"]["decision"] if args.decision_only else result
    print(json.dumps(payload, ensure_ascii=False, indent=args.indent))

    ok_sources = [s for s in result["sources"] if s.get("ok")]
    return 0 if ok_sources else 2


if __name__ == "__main__":
    raise SystemExit(main())
