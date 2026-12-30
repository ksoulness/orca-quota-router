"""Read-only, best-effort integration audit for quota-router."""
from __future__ import annotations

import contextlib
import io
import json
import shutil
import subprocess
from pathlib import Path
from datetime import date

from audit_memory_hygiene import scan
from configure_router import _extract_installed_agents, _extract_model_ids, _detect_gateway_prefix
from quota_router import resolve_orca_bin, resolve_sol_quota_source

ROOT = Path(__file__).resolve().parent
NAMES = ("environment_and_quota", "exempt_bot_cleanup", "dual_base_analysis_chats",
         "router_automations", "memory_hygiene", "plugin_and_skills")


def _query(*args):
    try:
        p = subprocess.run([resolve_orca_bin(), *args, "--json"], capture_output=True,
                           encoding="utf-8", errors="replace", timeout=20)
        data = json.loads(p.stdout) if p.returncode == 0 else None
        if not isinstance(data, dict) or data.get("ok") is False:
            return None
        return data.get("result", data)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def run_doctor(config_path, *, skip_memory_audit=False, bot_root=None):
    bot_root = Path(bot_root or Path.home() / ".orca" / "bots")
    checks = {name: {"status": "OK", "issues": [], "details": {}} for name in NAMES}

    def issue(name, message, action):
        checks[name]["issues"].append({"message": message, "action": action})
        checks[name]["status"] = "NEEDS_ACTION"

    try:
        config = json.loads(Path(config_path).read_text(encoding="utf-8-sig"))
        if not isinstance(config, dict):
            raise ValueError("config must be an object")
    except (OSError, ValueError) as exc:
        config = {}
        issue(NAMES[0], f"配置不可读取: {exc}", "python configure_router.py onboarding-plan")

    installed = _query("agent", "installed")
    models = _query("agent", "models")
    bots_data = _query("bot", "list")
    accounts = _query("account", "list")
    agents = _extract_installed_agents({"result": installed}) if installed is not None else []
    models_list = _extract_model_ids({"result": models}) if models is not None else []
    bots = bots_data.get("bots", []) if isinstance(bots_data, dict) else []
    if not isinstance(bots, list):
        bots = []
    def obj(value):
        return value if isinstance(value, dict) else {}
    neon_main = obj(obj(obj(config.get("neon")).get("roles")).get("main"))
    tier = neon_main.get("tier")
    source = resolve_sol_quota_source(config)
    sol_config = config.get("sol") if isinstance(config.get("sol"), dict) else {}
    local_magpie = bool(shutil.which("magpie"))
    remote_magpie = bool((sol_config.get("ssh_host") and sol_config.get("quota_command")) or
                         ((sol_config.get("remote_url") or sol_config.get("url")) and
                          isinstance(sol_config.get("local_command"), list) and sol_config.get("local_command")))
    meta = obj(config.get("onboarding_meta"))
    confirmed = bool(tier and meta.get("confirmed_tier") == tier and meta.get("tier_confirmed_by_owner") is True and meta.get("confirmed_at"))
    checks[NAMES[0]]["details"] = {"installed_agents": agents, "sol_quota_source": source,
        "magpie_detected": bool(_detect_gateway_prefix(models_list)), "local_magpie": local_magpie,
        "remote_magpie_configured": remote_magpie, "configured_neon_tier": tier,
        "tier_verified": False, "tier_confirmed_by_owner": confirmed}
    if source == "magpie" and not (sol_config.get("local_command") or remote_magpie):
        issue(NAMES[0], "配置使用 Magpie，但未发现额度采集入口", "python configure_router.py onboarding-plan")
    if source == "orca":
        if not isinstance(accounts, dict):
            issue(NAMES[0], "无法读取 Orca 原生额度账户", "orca account list --json")
        else:
            rate = accounts.get("rateLimits") or {}
            codex = rate.get("codex") or {} if isinstance(rate, dict) else {}
            plan = codex.get("planType") if isinstance(codex, dict) else None
            allowed = (config.get("routing_policy") or {}).get("sol_allowed_plans", [])
            checks[NAMES[0]]["details"]["native_codex_plan"] = plan
            if plan and allowed and plan not in allowed:
                issue(NAMES[0], f"原生 Codex 套餐 {plan} 不在配置允许列表", "python configure_router.py onboarding-plan")
    for data, label, command in ((installed, "底座", "orca agent installed --json"),
                                 (models, "模型", "orca agent models --json")):
        if data is None:
            issue(NAMES[0], f"无法读取{label}信息", command)
    if installed is not None:
        known = {"antigravity", "codex", "claude", "dsh", "grok", "pi", "opencode"}
        layers = obj(obj(config.get("diy")).get("layers"))
        for layer, settings in layers.items():
            for choice, item in obj(obj(settings).get("choices")).items():
                item = obj(item)
                agent = str(item.get("agent") or "").lower()
                if item.get("enabled", True) and agent in known and agent not in agents:
                    issue(NAMES[0], f"{layer}.{choice} 使用未安装底座 {agent}", "python configure_router.py onboarding-plan")
    if tier not in ("standard", "5x", "20x"):
        issue(NAMES[0], "套餐档位缺失或不受支持，请核实实际订阅", "python configure_router.py onboarding-plan")
    elif not confirmed:
        issue(NAMES[0], "套餐档位仅来自配置，尚未独立核实；请先向主人确认实际套餐", f"python configure_router.py apply-onboarding --neon-tier {tier}")
    for warning in __import__("configure_router").detect_native_pairing_warnings(config):
        issue(NAMES[0], warning, "python configure_router.py onboarding-plan")

    exempt = {str(x).casefold() for x in config.get("three_layer_exempt_bots", []) or []}
    switch_exempt = {str(x).casefold() for x in obj(config.get("chat_switch")).get("exempt_bots", []) or []}
    if exempt != switch_exempt:
        issue(NAMES[1], "chat_switch.exempt_bots 与 three_layer_exempt_bots 不一致", "python configure_router.py doctor --fix-safe")
    if bots_data is None:
        for name in (NAMES[1], NAMES[2], NAMES[3]):
            issue(name, "无法读取 Bot 列表", "orca bot list --json")
    chats_by_bot = {}
    for bot in bots:
        if not isinstance(bot, dict):
            continue
        name = str(bot.get("name") or bot.get("id") or "")
        if not name:
            continue
        data = _query("bot", "chats", "--bot", name)
        target = NAMES[1] if name.casefold() in exempt else NAMES[2]
        if not isinstance(data, dict) or not isinstance(data.get("chats"), list):
            issue(target, f"无法读取 {name} 的聊天", "orca bot chats --bot " + json.dumps(name, ensure_ascii=False) + " --json")
            continue
        chats = [c for c in data["chats"] if isinstance(c, dict) and not c.get("closed")]
        chats_by_bot[name.casefold()] = chats
        titles = [str(c.get("title") or "") for c in chats]
        legacy = [t for t in titles if t.startswith("0.🧭主控")]
        if name.casefold() in exempt:
            legacy += [t for t in titles if t in ("💎agy主控", "🧭gpt主控")]
        else:
            for agent, title in (("antigravity", "💎agy主控"), ("codex", "🧭gpt主控")):
                if installed is not None and agent in agents and title not in titles:
                    issue(target, f"{name} 缺少 {title}", "python dispatch_branch.py --help")
        if legacy:
            issue(target, f"{name} 存在待归档主控: {', '.join(legacy)}", "orca bot chats --bot " + json.dumps(name, ensure_ascii=False) + " --json")

    automations = _query("automations", "list")
    router = next((b for b in bots if isinstance(b, dict) and str(b.get("name", "")).casefold() == "router"), None)
    router_chats = chats_by_bot.get("router", [])
    if not router:
        issue(NAMES[3], "未发现 Router Bot", "orca bot list --json")
    if not isinstance(automations, dict) or not isinstance(automations.get("automations"), list):
        issue(NAMES[3], "无法读取自动化列表", "orca automations list --json")
    else:
        for prefix, cron in (("1.🛡️ 全服额度与模型自动巡查救援", "*/15 * * * *"),
                             ("2.🧹 全服记忆洁净与无损瘦身巡检", "0 20 * * 0")):
            matches = [c for c in router_chats if str(c.get("title", "")).startswith(prefix)]
            ids = {c.get("id") for c in matches}
            good = any(a.get("enabled") is True and a.get("rrule") == cron
                       and a.get("bot", {}).get("botId") == (router or {}).get("id")
                       and obj(a.get("bot", {}).get("chat")).get("sessionId") in ids
                       for a in automations["automations"] if isinstance(a, dict) and isinstance(a.get("bot"), dict))
            if not matches or not good:
                template = ROOT / "templates" / ("patrol-automation-prompt.md" if prefix.startswith("1.") else "memory-hygiene-automation-prompt.md")
                kind = "patrol" if prefix.startswith("1.") else "memory"
                helper = ROOT / "repair_router_automation.py"
                action = (f'执行 python "{helper}" {kind}。该 UTF-8 Python 命令读取模板 {template} 并渲染本机路径；'
                          f'如缺固定子聊，以参数列表执行 orca orchestration send --to bot:Router --chat new --type handoff '
                          f'--subject {json.dumps(prefix, ensure_ascii=False)} --body "此聊天用于固定自动化，等待定时触发即可。"，'
                          '然后用 orca bot chats --bot Router --json 获取该聊天 ID；'
                          f'最后执行 orca automations create --name {json.dumps(prefix, ensure_ascii=False)} --bot Router '
                          f'--trigger {json.dumps(cron)} --prompt 渲染后的模板全文 --runs-in chat:所获聊天ID --precheck 对应预检命令 --enabled。'
                          '上述完整参数由该命令以 subprocess.run 参数列表传递，无须手工拼接或转义。')
                issue(NAMES[3], f"{prefix} 聊天或启用的 {cron} 自动化缺失", action)

    if skip_memory_audit:
        checks[NAMES[4]]["status"] = "SKIPPED"
    else:
        try:
            audit = scan(bot_root, 3072, 40, 16384)
            checks[NAMES[4]]["details"] = audit["summary"]
            for bot in audit["bots"]:
                overlap = any("skill_overlap" in c["reasons"] for c in bot["candidates"])
                if bot["over_limit"] or overlap:
                    archive = bot_root / bot["bot_dir"] / "memory" / f"archive-memory-{date.today().isoformat()}.md"
                    action = (f"先按字节归档 MEMORY.md 至 {archive} 并核验 SHA256；若同名归档内容不同，保全原归档并另存核验；"
                              f"再用 UTF-8 Python subprocess.run 参数列表调用 orca bot memory forget --bot {json.dumps(bot['bot'], ensure_ascii=False)} --fact 并传入完整原行瘦身；"
                              f"复跑 python {ROOT / 'audit_memory_hygiene.py'} precheck。")
                    issue(NAMES[4], f"{bot['bot']}: {bot['memory_bytes']} 字节/{bot['memory_lines']} 行，Skill 重叠={overlap}", action)
        except (OSError, ValueError, UnicodeError) as exc:
            issue(NAMES[4], f"记忆巡检不可用: {exc}", "python audit_memory_hygiene.py audit")

    plugins = _query("plugin", "list")
    if not isinstance(plugins, dict) or not isinstance(plugins.get("plugins"), list):
        issue(NAMES[5], "无法读取插件状态", "orca plugin list --json")
    else:
        plugin = next((p for p in plugins["plugins"] if isinstance(p, dict) and p.get("pluginKey") == "local.quota-router"), None)
        if not plugin or plugin.get("status") in ("disabled", "error", "failed") or plugin.get("needsReconsent"):
            issue(NAMES[5], "local.quota-router 缺失、停用或需要重新授权", "orca plugin list --json")
        checks[NAMES[5]]["details"]["plugin_status"] = plugin.get("status") if plugin else "missing"
    try:
        import install_orca_integration as installer
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            installer.main(["--dry-run", "--skip-doctor", "--bot-root", str(bot_root)], config_path=Path(config_path))
        changes = json.loads(buf.getvalue()).get("changed_files", [])
        if changes:
            issue(NAMES[5], f"技能或受管策略有 {len(changes)} 处待同步", "python install_orca_integration.py")
        checks[NAMES[5]]["details"]["pending_files"] = changes
    except (OSError, ValueError, SystemExit) as exc:
        issue(NAMES[5], f"无法核查技能同步: {exc}", "python install_orca_integration.py --dry-run --skip-doctor")
    return {"checks": checks, "needs_action_count": sum(len(c["issues"]) for c in checks.values())}


def format_doctor(report):
    lines = ["Post-Install Doctor Summary" if report.get("post_install") else "Doctor Summary"]
    for name, check in report["checks"].items():
        lines.append(f"[{check['status']}] {name}")
        for item in check["issues"]:
            lines.append(f"  NEEDS_ACTION: {item['message']}\n    {item['action']}")
    return "\n".join(lines)
