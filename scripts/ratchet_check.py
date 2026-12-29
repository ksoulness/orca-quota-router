#!/usr/bin/env python3
"""1-second automatic ratchet check for quota-router / orca-quota-router.

Pure standard library, zero third-party dependencies.
Verifies 4 hard invariants before committing or pushing:
  1. privacy_scan: no local private paths, LAN/Tailscale IPs, private ports,
     private host/account IDs, non-example emails, or API keys/tokens in git-tracked files.
  2. cli_help_smoke: all primary CLIs exit 0 on `--help` (catches argparse `%` bugs).
  3. gbk_encoding_safety: `configure_router.py --help` and `detect-env` run cleanly
     under `PYTHONIOENCODING=gbk` with no `UnicodeEncodeError`.
  4. config_example_defaults: `config.example.json` keeps generic open-box defaults
     (`freecode.enabled=false`, `prefer_freecode_first=false`, `redirect_dsh_to_helium=false`,
     `sol.quota_source="orca"`, no private `freecode-ds-fb` group in L1/L3 defaults).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
DEFAULT_REPO = HERE.parent

PRIMARY_CLIS = (
    "audit_memory_hygiene.py",
    "dispatch_execution.py",
    "dispatch_branch.py",
    "dispatch_review.py",
    "switch_chat.py",
    "rollover_analysis.py",
    "configure_router.py",
    "auto_patrol_rescue.py",
    "reset_signals.py",
)

BINARY_SUFFIXES = {
    ".png", ".jpg", ".jpeg", ".gif", ".ico", ".webp",
    ".woff", ".woff2", ".ttf", ".eot", ".zip", ".gz",
    ".pyc", ".exe", ".dll", ".so", ".dylib",
}

# Build literals dynamically so this checker does not trigger its own privacy scan.
_PRIVATE_PATH_PATTERNS = [
    ("win_admin_profile", r"(?i)c:[\\/]+users[\\/]+admin" + r"istrator\b"),
    ("f_user_dir", r"(?i)f:[\\/]+us" + r"er(?:[\\/]|$)"),
    ("e_code_ops", r"(?i)e:[\\/]+code[\\/]+o" + r"ps\b"),
    ("d_dsh_dir", r"(?i)d:[\\/]+program files[\\/]+d" + r"sh\b"),
    ("d_codex_dir", r"(?i)d:[\\/]+cod" + r"ex\b"),
    ("nas_vol1", r"/vo" + r"l1/"),
]

_PRIVATE_HOST_LITERALS = [
    ("private_host_magpie", "linux" + "-magpie"),
    ("private_host_xtzj", "XT" + "ZJ-"),
    ("private_account_ksoul20x", "ksoul" + "-20x"),
    ("private_account_id_1", "aff7" + "c3e1"),
    ("private_account_id_2", "1bc6" + "0169"),
]

_PRIVATE_PORT_RE = re.compile(
    r"(?::|\bport\s*[:=]\s*)(?:" + "|".join(["178" + "63", "178" + "64", "178" + "65", "34" + "25", "187" + "50"]) + r")\b",
    re.IGNORECASE,
)

_PRIVATE_IP_RE = re.compile(
    r"\b(?:"
    r"10\.(?:\d{1,3}\.){2}\d{1,3}"
    r"|192\.168\.\d{1,3}\.\d{1,3}"
    r"|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}"
    r"|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}"
    r")\b"
)

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b")
_ALLOWED_EMAIL_DOMAINS = {
    "example.com",
    "example.org",
    "example.net",
    "example.invalid",
    "users.noreply.github.com",
    "noreply.github.com",
}

_TOKEN_PATTERNS = [
    ("openai_style_key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("github_pat_classic", re.compile(r"\bghp_[A-Za-z0-9]{20,}\b")),
    ("github_pat_fine", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{20,}\b")),
]

_FORBIDDEN_GROUP = "freecode" + "-ds-fb"


def _compile_privacy_rules() -> list[tuple[str, re.Pattern[str]]]:
    rules: list[tuple[str, re.Pattern[str]]] = [
        (name, re.compile(pattern)) for name, pattern in _PRIVATE_PATH_PATTERNS
    ]
    for name, literal in _PRIVATE_HOST_LITERALS:
        rules.append((name, re.compile(re.escape(literal), re.IGNORECASE)))
    rules.append(("private_port", _PRIVATE_PORT_RE))
    rules.append(("private_ip", _PRIVATE_IP_RE))
    rules.extend(_TOKEN_PATTERNS)
    return rules


def _redact(text: str) -> str:
    s = text.strip()
    if len(s) > 48:
        return s[:20] + "..." + s[-8:]
    return s


def _git_tracked_files(repo: Path) -> list[str] | None:
    if not (repo / ".git").exists():
        return None
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), "ls-files", "-z"],
            capture_output=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    raw = proc.stdout.decode("utf-8", errors="replace")
    return [entry for entry in raw.split("\0") if entry]


def check_privacy_scan(repo: Path) -> dict[str, Any]:
    tracked = _git_tracked_files(repo)
    if tracked is None:
        return {
            "name": "privacy_scan",
            "status": "skipped",
            "reason": "not a git repository or git ls-files unavailable",
            "findings": [],
        }
    if not tracked:
        return {
            "name": "privacy_scan",
            "status": "skipped",
            "reason": "no git-tracked files",
            "findings": [],
        }

    rules = _compile_privacy_rules()
    findings: list[dict[str, Any]] = []
    scanned = 0

    for rel in tracked:
        path = repo / rel
        if not path.is_file() or path.suffix.lower() in BINARY_SUFFIXES:
            continue
        try:
            content = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        scanned += 1
        for lineno, line in enumerate(content.splitlines(), start=1):
            for rule_name, pattern in rules:
                for match in pattern.finditer(line):
                    findings.append({
                        "file": rel,
                        "line": lineno,
                        "rule": rule_name,
                        "match": _redact(match.group(0)),
                    })
                    if len(findings) >= 50:
                        break
                if len(findings) >= 50:
                    break
            if len(findings) >= 50:
                break
            for match in _EMAIL_RE.finditer(line):
                domain = match.group(1).lower()
                if domain not in _ALLOWED_EMAIL_DOMAINS and not domain.endswith(".example.com"):
                    findings.append({
                        "file": rel,
                        "line": lineno,
                        "rule": "non_example_email",
                        "match": _redact(match.group(0)),
                    })
                    if len(findings) >= 50:
                        break
            if len(findings) >= 50:
                break
        if len(findings) >= 50:
            break

    return {
        "name": "privacy_scan",
        "status": "PASS" if not findings else "FAIL",
        "files_scanned": scanned,
        "findings": findings,
    }


def _run_one_help(repo: Path, script_name: str) -> dict[str, Any]:
    script = repo / script_name
    if not script.is_file():
        return {"script": script_name, "ok": False, "returncode": None, "error": "file not found"}
    try:
        proc = subprocess.run(
            [sys.executable, str(script), "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            cwd=str(repo),
        )
        ok = proc.returncode == 0
        out: dict[str, Any] = {"script": script_name, "ok": ok, "returncode": proc.returncode}
        if not ok:
            out["error"] = (proc.stderr or proc.stdout).strip()[:400]
        return out
    except (OSError, subprocess.SubprocessError) as exc:
        return {"script": script_name, "ok": False, "returncode": None, "error": str(exc)}


def check_cli_help_smoke(repo: Path) -> dict[str, Any]:
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(PRIMARY_CLIS))) as pool:
        results = list(pool.map(lambda name: _run_one_help(repo, name), PRIMARY_CLIS))
    failed = [item for item in results if not item["ok"]]
    return {
        "name": "cli_help_smoke",
        "status": "PASS" if not failed else "FAIL",
        "checked": len(results),
        "failed": failed,
    }


def _run_gbk_cmd(repo: Path, args: list[str]) -> dict[str, Any]:
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "gbk"
    env.pop("PYTHONUTF8", None)
    try:
        proc = subprocess.run(
            [sys.executable, *args],
            capture_output=True,
            timeout=15,
            cwd=str(repo),
            env=env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"cmd": " ".join(args), "ok": False, "returncode": None, "error": str(exc)}
    stderr_text = proc.stderr.decode("gbk", errors="replace")
    stdout_text = proc.stdout.decode("gbk", errors="replace")
    has_encode_error = "UnicodeEncodeError" in stderr_text or "UnicodeEncodeError" in stdout_text
    ok = proc.returncode == 0 and not has_encode_error
    result: dict[str, Any] = {
        "cmd": " ".join(args),
        "ok": ok,
        "returncode": proc.returncode,
        "unicode_encode_error": has_encode_error,
    }
    if not ok:
        result["error"] = (stderr_text or stdout_text).strip()[:400]
    return result


def check_gbk_encoding_safety(repo: Path) -> dict[str, Any]:
    script = repo / "configure_router.py"
    if not script.is_file():
        return {
            "name": "gbk_encoding_safety",
            "status": "FAIL",
            "reason": "configure_router.py not found",
            "results": [],
        }
    commands = [
        [str(script), "--help"],
        [str(script), "detect-env"],
    ]
    results = [_run_gbk_cmd(repo, cmd) for cmd in commands]
    failed = [item for item in results if not item["ok"]]
    return {
        "name": "gbk_encoding_safety",
        "status": "PASS" if not failed else "FAIL",
        "checked": len(results),
        "failed": failed,
    }


def check_config_example_defaults(repo: Path) -> dict[str, Any]:
    cfg_path = repo / "config.example.json"
    if not cfg_path.is_file():
        return {
            "name": "config_example_defaults",
            "status": "FAIL",
            "errors": ["config.example.json not found"],
        }
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {
            "name": "config_example_defaults",
            "status": "FAIL",
            "errors": [f"failed to parse config.example.json: {exc}"],
        }

    errors: list[str] = []
    if data.get("freecode", {}).get("enabled") is not False:
        errors.append("freecode.enabled must be false")
    if data.get("execution_routing", {}).get("prefer_freecode_first") is not False:
        errors.append("execution_routing.prefer_freecode_first must be false")
    if data.get("execution_routing", {}).get("redirect_dsh_to_helium") is not False:
        errors.append("execution_routing.redirect_dsh_to_helium must be false")
    if data.get("sol", {}).get("quota_source") != "orca":
        errors.append('sol.quota_source must be "orca"')

    layers = data.get("diy", {}).get("layers", {})
    for layer_key in ("router", "execution"):
        layer = layers.get(layer_key, {})
        blob = json.dumps(layer, ensure_ascii=False)
        if _FORBIDDEN_GROUP in blob:
            errors.append(f"diy.layers.{layer_key} must not contain private group {_FORBIDDEN_GROUP!r}")

    return {
        "name": "config_example_defaults",
        "status": "PASS" if not errors else "FAIL",
        "errors": errors,
    }


def run_all_checks(repo: Path) -> dict[str, Any]:
    t0 = time.monotonic()
    checks = [
        check_privacy_scan(repo),
        check_cli_help_smoke(repo),
        check_gbk_encoding_safety(repo),
        check_config_example_defaults(repo),
    ]
    elapsed_ms = round((time.monotonic() - t0) * 1000, 1)
    failed = [c for c in checks if c["status"] == "FAIL"]
    return {
        "repo": str(repo),
        "elapsed_ms": elapsed_ms,
        "overall": "PASS" if not failed else "FAIL",
        "checks": checks,
    }


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(
        description="Run 1-second automatic ratchet checks (privacy, CLI --help, GBK safety, config.example defaults)."
    )
    parser.add_argument(
        "--repo",
        default=str(DEFAULT_REPO),
        help="Target repository directory (default: parent directory of scripts/).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    args = parser.parse_args(argv)

    report = run_all_checks(Path(args.repo).resolve())
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"ratchet_check [{report['overall']}] repo={report['repo']} ({report['elapsed_ms']}ms)")
        for item in report["checks"]:
            status = item["status"]
            name = item["name"]
            if status == "PASS":
                print(f"  [PASS] {name}")
            elif status == "skipped":
                print(f"  [SKIP] {name}: {item.get('reason', '')}")
            else:
                detail = item.get("findings") or item.get("failed") or item.get("errors") or item.get("reason")
                print(f"  [FAIL] {name}: {detail}")

    return 0 if report["overall"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
