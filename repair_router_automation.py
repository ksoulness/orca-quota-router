#!/usr/bin/env python3
"""Create a missing Router automation using its local prompt template."""
from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

from quota_router import resolve_orca_bin

ROOT = Path(__file__).resolve().parent
JOBS = {
    "patrol": ("1.🛡️ 全服额度与模型自动巡查救援", "*/15 * * * *", "patrol-automation-prompt.md", "auto_patrol_rescue.py"),
    "memory": ("2.🧹 全服记忆洁净与无损瘦身巡检", "0 20 * * 0", "memory-hygiene-automation-prompt.md", "audit_memory_hygiene.py"),
}


def _orca(*args):
    p = subprocess.run([resolve_orca_bin(), *args, "--json"], capture_output=True,
                       encoding="utf-8", errors="replace", timeout=30, check=True)
    data = json.loads(p.stdout)
    if not isinstance(data, dict) or data.get("ok") is False:
        raise RuntimeError("Orca returned an unsuccessful response")
    return data.get("result", data)


def _chats(prefix):
    result = _orca("bot", "chats", "--bot", "Router")
    rows = result.get("chats") if isinstance(result, dict) else None
    if not isinstance(rows, list):
        raise RuntimeError("Cannot read Router chats; refusing to create a duplicate")
    return [c for c in rows if isinstance(c, dict) and not c.get("closed")
            and str(c.get("title") or "").startswith(prefix) and c.get("id")]


def create(kind, root=ROOT):
    root = Path(root).resolve()
    title, cron, template_name, precheck_file = JOBS[kind]
    template = root / "templates" / template_name
    prompt = template.read_text(encoding="utf-8-sig")
    prompt = prompt.replace("{{QUOTA_ROUTER_DIR}}", str(root))
    if "{{SIDECAR_CLI_PATH}}" in prompt:
        config_path = root / "config.json"
        config = json.loads(config_path.read_text(encoding="utf-8-sig")) if config_path.is_file() else {}
        sidecar = (config.get("chat_switch") or {}).get("sidecar_cli")
        if isinstance(sidecar, str) and sidecar.strip() and Path(sidecar).is_file():
            prompt = prompt.replace("{{SIDECAR_CLI_PATH}}", sidecar)
        else:
            prompt = prompt.replace('`node "{{SIDECAR_CLI_PATH}}" chat stop --session <session_id> --json`',
                f"先按 `{root / 'docs' / 'SIDECAR-CLI.md'}` 配置可用的旁路 CLI；未完成前不得声称已刹车")
            prompt = prompt.replace("{{SIDECAR_CLI_PATH}}", "尚未配置旁路 CLI")

    data = _orca("automations", "list")
    rows = data.get("automations") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise RuntimeError("Cannot read automations; refusing to create a duplicate")
    chats = _chats(title)
    if len(chats) > 1:
        raise RuntimeError("Multiple matching Router chats; select and reconcile them before proceeding")
    if not chats:
        # This creates the fixed chat and sends only a setup handoff, not the scheduled prompt.
        _orca("orchestration", "send", "--to", "bot:Router", "--chat", "new", "--type", "handoff",
              "--subject", title, "--body", "此聊天用于固定自动化，等待定时触发即可。")
        for attempt in range(5):
            chats = _chats(title)
            if chats:
                break
            if attempt < 4:
                time.sleep(1)
        if len(chats) != 1:
            raise RuntimeError("New chat not uniquely visible; inspect Router chats before retrying")

    session = str(chats[0]["id"])
    for row in rows:
        if not isinstance(row, dict):
            continue
        bot = row.get("bot") if isinstance(row.get("bot"), dict) else {}
        chat = bot.get("chat") if isinstance(bot.get("chat"), dict) else {}
        if chat.get("sessionId") == session and row.get("rrule") == cron:
            if row.get("enabled") is True:
                return "Already configured"
            automation_id = row.get("id")
            if not automation_id:
                raise RuntimeError("Matching disabled automation has no ID; inspect it before enabling")
            _orca("automations", "edit", str(automation_id), "--enabled")
            return "Enabled existing automation"

    precheck_args = [sys.executable, str(root / precheck_file), "precheck"]
    if kind == "memory":
        precheck_args += ["--check-orca-settings", "--out", str(root / "out" / "memory-hygiene-live.json")]
    precheck = subprocess.list2cmdline(precheck_args) if os.name == "nt" else shlex.join(precheck_args)
    _orca("automations", "create", "--name", title, "--bot", "Router", "--trigger", cron,
          "--prompt", prompt, "--runs-in", "chat:" + session, "--precheck", precheck, "--enabled")
    return "Created"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=JOBS)
    args = parser.parse_args()
    print(create(args.kind))


if __name__ == "__main__":
    main()
