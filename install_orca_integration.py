#!/usr/bin/env python3
"""Install the v4 quota-router skills and strict Chinese SOUL policy into every local business Orca Bot."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any


BOT_ROOT = Path.home() / ".orca" / "bots"
HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "config.json"
SOURCE_SKILL = HERE / "skills" / "quota-router" / "SKILL.md"
SOURCE_SUPERVISOR_SKILL = HERE / "skills" / "quota-router-supervisor" / "SKILL.md"
QUOTA_ROUTER_DIR_PLACEHOLDER = "<QUOTA_ROUTER_DIR>"
PATROL_PROMPT_TEMPLATE = Path("bot-templates") / "router" / "patrol-prompt.txt"
PATROL_PROMPT_RENDERED = Path("out") / "patrol-prompt.rendered.txt"
OLD_MARKER = "## Quota Router · automatic branch policy"
LEGACY_V3_MARKER = "## Quota Router · v3 三层强分流铁律（最高优先级）"
MARKER = "## Quota Router · v4 三层强分流铁律（最高优先级）"
TOP_GUARD_MARKER = "## ⛔ 第一层主聊天工具硬禁令（高于本文件其余所有规则）"
DEFAULT_EXEMPT_BOTS = {"router", "hub"}
SELF_REPAIR_HEADING = "## Quota Router · 自主排障与升级边界"
SELF_REPAIR_END = "<!-- quota-router:self-repair:end -->"
SELF_REPAIR_BLOCK = f"""\
{SELF_REPAIR_HEADING}

技术故障、脚本 Bug、工作者归属错配和失败救援，按既有职责和授权主动调查、修复、复核。受管制 L1/L2 按三层分工派发并验收，内部故障沿派发链交接处理。只有涉及花钱、破坏性操作或经排查仍需主人介入的真实外部阻塞，才请主人拍板。所有付费和破坏性操作仍须遵守原审批边界。

{SELF_REPAIR_END}
"""


def render_quota_router_dir(text: str, root: Path | None = None) -> str:
    """Replace the sanitized `<QUOTA_ROUTER_DIR>` placeholder with this machine's clone directory."""
    if QUOTA_ROUTER_DIR_PLACEHOLDER not in text:
        return text
    target = root.resolve() if root is not None else HERE
    return text.replace(QUOTA_ROUTER_DIR_PLACEHOLDER, str(target))


def render_patrol_prompt(root: Path, *, write: bool = True) -> str | None:
    """Render bot-templates/router/patrol-prompt.txt into out/patrol-prompt.rendered.txt (None if no template)."""
    template = root / PATROL_PROMPT_TEMPLATE
    if not template.is_file():
        return None
    rendered = render_quota_router_dir(template.read_text(encoding="utf-8"), root)
    out_path = root / PATROL_PROMPT_RENDERED
    if write and (not out_path.is_file() or out_path.read_text(encoding="utf-8") != rendered):
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
    return str(out_path)


def update_self_repair_section(path: Path, *, write: bool = True) -> bool:
    """Maintain the fleet-wide policy independently of business and three-layer settings."""
    if not path.is_file():
        return False
    text = path.read_bytes().decode("utf-8")
    newline = "\r\n" if "\r\n" in text else "\n"
    block = SELF_REPAIR_BLOCK.replace("\n", newline)
    managed = rf"(?ms)^{re.escape(SELF_REPAIR_HEADING)}\r?\n(?:(?!^## ).)*?^{re.escape(SELF_REPAIR_END)}(?:\r?\n|\Z)"
    updated, replaced = re.subn(managed, lambda _: block, text, count=1)
    if not replaced:
        if SELF_REPAIR_HEADING in text:
            raise ValueError(f"Unclosed quota-router policy in {path}")
        separator = newline if text.endswith(newline) else newline * 2
        updated = text + separator + block if text else block
    if updated == text:
        return False
    if write:
        path.write_bytes(updated.encode("utf-8"))
    return True


def load_config_safe(config_path: Path | None = None) -> dict[str, Any]:
    target = config_path if config_path is not None else CONFIG_PATH
    if not target.is_file():
        return {}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def load_exempt_bots(config: dict[str, Any] | None = None) -> set[str]:
    cfg = config if config is not None else load_config_safe()
    raw = cfg.get("three_layer_exempt_bots")
    if isinstance(raw, list):
        return {str(x).strip().lower() for x in raw if str(x).strip()}
    return set(DEFAULT_EXEMPT_BOTS)


def describe_host_profile(config: dict[str, Any] | None = None) -> dict[str, str]:
    """Summarize this host's L1/L2/L3 model profile strictly from config.json."""
    cfg = config if isinstance(config, dict) else {}
    layers = (cfg.get("diy") or {}).get("layers") or {}

    router_choices = (layers.get("router") or {}).get("choices") or {}
    router_default_key = (layers.get("router") or {}).get("default_choice") or "dsh"
    l1 = router_choices.get(router_default_key) or (next(iter(router_choices.values()), {}) if isinstance(router_choices, dict) else {})
    l1_agent = str(l1.get("agent") or "dsh").strip()
    l1_model = str(l1.get("model") or "nas/group/deepseek-v4-1-flash").strip()
    l1_effort = str(l1.get("effort") or "low").strip()
    l1_label = f"`{l1_agent}` (`{l1_model}`)"

    analysis_choices = (layers.get("analysis") or {}).get("choices") or {}
    l2_neon_model = str((analysis_choices.get("neon") or {}).get("model") or "gemini-4-neon").strip()
    l2_sol_model = str((analysis_choices.get("sol") or {}).get("model") or "nas/group/gpt-6-2-sol").strip()

    exec_choices = (layers.get("execution") or {}).get("choices") or {}
    l3_primary = exec_choices.get("dsh") or {}
    l3_primary_agent = str(l3_primary.get("agent") or l1_agent).strip()
    l3_primary_model = str(l3_primary.get("model") or l1_model).strip()
    l3_primary_effort = str(l3_primary.get("effort") or "low").strip()

    l3_free = exec_choices.get("free") or {}
    l3_free_agent = str(l3_free.get("agent") or l3_primary_agent).strip()
    l3_free_model = str(l3_free.get("model") or ("nas/group/free" if l3_free_agent == "dsh" else "nas-magpie/group/free")).strip()

    l3_helium = exec_choices.get("helium") or {}
    l3_helium_model = str(l3_helium.get("model") or "gemini-helium").strip()

    exec_routing = cfg.get("execution_routing") or {}
    before_reset_hours = exec_routing.get("prefer_helium_before_reset_hours", 48)
    before_reset_min_weekly = exec_routing.get("prefer_helium_before_reset_min_weekly_percent", 15)

    home_rollover = cfg.get("home_rollover") or {}
    warn_mb = home_rollover.get("warn_dsh_mb", 2.0)
    max_mb = home_rollover.get("max_dsh_mb", 3.5)
    if l1_agent.lower() == "dsh":
        home_dsh_mb_note = f"，`dsh` Home 额外看 `{warn_mb}MB` 预警 / `{max_mb}MB` 换卷"
    else:
        home_dsh_mb_note = ""

    if l1_agent.lower() == "dsh" and "nas/group/" in l1_model:
        dsh_prefix_note = "DSH 模型 ID 必须带 `nas/group/` 前缀"
    else:
        dsh_prefix_note = "本机模型 ID 以 `config.json -> diy.layers` 为准"

    return {
        "l1_agent": l1_agent,
        "l1_model": l1_model,
        "l1_effort": l1_effort,
        "l1_label": l1_label,
        "l3_primary_agent": l3_primary_agent,
        "l3_primary_model": l3_primary_model,
        "l3_primary_effort": l3_primary_effort,
        "l3_free_agent": l3_free_agent,
        "l3_free_model": l3_free_model,
        "l3_helium_model": l3_helium_model,
        "l2_neon_model": l2_neon_model,
        "l2_sol_model": l2_sol_model,
        "home_dsh_mb_note": home_dsh_mb_note,
        "dsh_prefix_note": dsh_prefix_note,
        "before_reset_hours": str(int(before_reset_hours) if float(before_reset_hours).is_integer() else before_reset_hours),
        "before_reset_min_weekly": str(int(before_reset_min_weekly) if float(before_reset_min_weekly).is_integer() else before_reset_min_weekly),
    }


def build_top_guard(bot_name: str, config: dict[str, Any] | None = None) -> str:
    p = describe_host_profile(config)
    return f"""{TOP_GUARD_MARKER}

**作用域边界（先判自己在哪条聊天）**：
- 本顶置禁令适用于受管制 Bot 的 Home。双底座固定主控继续遵守第二层职责。
- 受管制 Bot 的三层分流约束 Home 和注册的第二层主控。手动新建的独立或临时聊天可直接执行，保持原模型，豁免冲刺、回落和撞限自动切换。硬错误只提醒人工处理。固定自动化聊天依照其绑定执行巡查。普通支线达到换卷线时，同名续接沿用原底座、模型和 effort。

**当前位于受管制 Bot 的第一层主聊天（{p['l1_label']}）时**。除 `three_layer_exempt_bots` 外，L1 Home 只派发、管理自己直派的 L3、收到回执后用 3–5 句明文汇报，并为待决事项建 `Needs you`。L1 禁止亲自改文件、读代码、跑业务命令或排查脚本、做复杂分析。无需分析的明确工作由 L1 直派 L3，且只由 L1 管理。复杂任务交 `💎agy主控` 或 `🧭gpt主控`，由接单的 L2 管理自己派出的 L3 并验收回报。
- **Home 工具范围**。只使用 `dispatch_branch.py`、`dispatch_execution.py`、`orca orchestration reply/send` 与 `orca bot item` 处理派发、回执和待决事项。
- **禁止亲自执行**。禁止阅读代码、修改文件、运行排查脚本或业务命令，也禁止在 Home 做复杂分析。
  - 凡涉及**故障排查、数据分析、策略/参数评估、配置/架构方案或需要多步判断**，**严禁自己查数或直接干**，必须立刻跑 `python {HERE}\\dispatch_branch.py --bot "{bot_name}" --workspace current [--vendor auto|agy|codex] [--task-kind auto|planning|architecture|security|design|review|backend|debug|fix|coding] --task "<原始任务>"` 交给 **`💎agy主控` / `🧭gpt主控`**。
  - **无需分析的工作**。用 `dispatch_execution.py --choice auto --complexity low|medium|high` 直派 L3，仅由 Home 管理该工作者。复杂任务由接单的 L2 管理其工作者。
- **防吞结论（必填）**：主聊天收到直派 L3 或本 Bot 的 `💎agy主控` / `🧭gpt主控` 回执时，即使 Orca 提示 `don't repeat`，也**必须在主聊天最底部用 3–5 句明文向老大汇报核心结论**（结论/改动与验真、关键数据/风险、下一步或待拍板项），严禁只回 `NO_REPLY` 或只写一句「下一步」。
- **派完即停，严禁轮询**：通过 `dispatch_branch.py` 或 `dispatch_execution.py` 派发完成后，**立即一句话收尾结束本轮，严禁在第一层原地轮询/反复查工作者状态**（Orca 会在工作者完成时自动唤醒你回报结果）。
- **待拍板必进右侧「事项（Needs you）」**：凡有需要老大审批、确认或选择的事项（含 `💎agy主控` / `🧭gpt主控` 汇报上来的待拍板项），**严禁只在主聊天用纯文字写“是否/要不要…”了事**！必须立刻调用 `orca bot item add` + `orca bot item set <n> --expected-version <v> --status needs-you --comment '<背景>' --ask '<简短问题?>' --option '<选项1>' --option '<选项2>'` 挂进右侧「事项」卡片，主聊天仅简述已在右侧出卡。
- **Needs you 唯一出口**。三层体系内仅 L1 Home 可给主人建立决策卡。L2 和 L3 禁止直接建卡或向主人提问，须沿派发链回传并汇总选项、依据与影响，由 L1 合并为一张 `Needs you` 卡。主人点卡后由 L1 将决定转交对应主控或工作者。主人手动新建的独立或临时聊天豁免本条。

- **跨 Bot 派活单业主建单 / 单口出卡铁律（防重复事项与双弹窗）**：
  - **谁直接从老大手里接单，谁就是唯一建单与出 `Needs you` 卡片的业主**（例如：在总控 Bot 发起并 `handoff` 派给子机 Bot 的任务，总控是唯一业主）。
  - **收到其他 Bot 发来的跨 Bot `handoff` 时**：**严禁为同一件事重复新建本 Bot 事项，严禁自己另挂 `Needs you` 卡片！** 遇到需要老大拍板/停手审批的节点，一律把方案选项与证据通过 `orca orchestration reply` 回传给发起方 Bot，由发起方在其唯一事项上单口出卡、获批后再下发。
  - 仅当老大直接在本 Bot 聊天发起，或本 Bot 自身定时巡检独立发现（未走上游总控）时，才由本 Bot 建单出卡。
  - 上游 Bot 向其他 Bot 发 `handoff` 时顺带注明：「【单口出卡：本台已建单跟踪，请勿重复建单或另挂 Needs you，需拍板请回传本台统一出卡】」。
- 下文若出现「一步闭环免问直做」「当轮实查」等表述，**在主聊天内仅指由你往下派给 `💎agy主控` / `🧭gpt主控` 或第三层 `[工作者]` 一步闭环完成**（仅老大手动新建的独立特殊聊天可直接亲自执行）！"""


def build_policy(bot_name: str, config: dict[str, Any] | None = None) -> str:
    p = describe_host_profile(config)
    return f"""

{MARKER}

本规则适用于受管制 Bot。受管制 Bot 的三层分流约束 Home 和注册的第二层主控。手动新建的独立或临时聊天可直接执行，保持原模型，豁免冲刺、回落和撞限自动切换。硬错误只提醒人工处理。固定自动化聊天依照其绑定执行巡查。普通支线达到换卷线时，同名续接沿用原底座、模型和 effort。

1. **第一层（你的主聊天 · {p['l1_label']}）**。除 `three_layer_exempt_bots` 外，L1 Home 只派发、管理自己直派的 L3、收到回执后用 3–5 句明文汇报，并为待决事项建 `Needs you`。L1 禁止亲自改文件、读代码、跑业务命令或排查脚本、做复杂分析。无需分析的明确工作由 L1 直派 L3，且只由 L1 管理。复杂任务交 `💎agy主控` 或 `🧭gpt主控`，由接单的 L2 管理自己派出的 L3 并验收回报。
   - **派发责任**。Home 仅管理自己直派的 L3，接单 L2 管理并验收其派出的 L3。
   - **严禁越级绕过第二层主控**：凡涉及**故障排查、原因定位（如“为什么模拟有单实盘为 0”）、日志/配置深查、策略分析、架构/代码改造规划或需要多步判断的事项**，第一层主聊天**绝对禁止自己动手查、也绝对禁止直接 reopen/续派旧 worker 绕过第二层**！必须立即运行下面命令路由给本 Bot 双常驻底座主控 **`💎agy主控` / `🧭gpt主控`**（保留纯名不拼模型后缀）：
     `python {HERE}\\dispatch_branch.py --bot "{bot_name}" --workspace current [--vendor auto|agy|codex] [--task-kind auto|planning|architecture|security|design|review|backend|debug|fix|coding] --task "<原始任务>"`
   - **防吞结论（必填）**：收到本 Bot 的 `💎agy主控` / `🧭gpt主控` 回执时，即使 Orca 提示 `don't repeat`，也**必须在主聊天最底部用 3–5 句明文向老大汇报核心结论**，严禁只回 `NO_REPLY` 或只写一句「下一步」。
   - **严禁对 `handoff` 直接 `NO_REPLY` 吞单**：收到子聊（如 `1.🧠 进化主控`）、定时任务或其他 Bot 发来的 `handoff`（带 `[Payload: {{"botRequest": ...}}]`），**哪怕正文末尾写了“无需回复致谢”也严禁直接回 `NO_REPLY` 吞掉**！凡涉及故障根因、排查或需立项/决策的事项，先按上面规则转交第二层主控或记入 Item/汇报老大，并**必须执行一次 `orca orchestration reply --id <原消息ID> --body '已收悉并转交处理'` 关掉原 `handoff` 单**（来自 `bot:Router` 的无终端后台换卷 nudge 例外，完成后直接 `NO_REPLY`）。
   - **跨 Bot 单口出卡（防重复事项与双弹窗）**：谁直接从老大手里接单，谁就是这单唯一建单并出右侧 `Needs you` 卡片的业主；收到其他 Bot 发来的跨 Bot `handoff` 时**严禁为同一件事重复新建本 Bot 事项、严禁另挂 `Needs you` 卡片**，需拍板的节点一律用 `orca orchestration reply` 把方案选项与证据回传发起方 Bot，由发起方在其唯一事项上单口出卡、获批后再下发；给其他 Bot 发 `handoff` 时顺带注明「【单口出卡：本台已建单跟踪，请勿重复建单或另挂 Needs you，需拍板请回传本台统一出卡】」。仅老大直接在本 Bot 发起、或本 Bot 自身定时巡检独立发现（未走上游总控）时才由本 Bot 建单出卡。
   - **明确且无需任何分析的纯机械小活**：仅当老大明确给出确定步骤、无需排查分析时，才由第一层直接 `dispatch_execution.py --choice auto --complexity low|medium|high [--task-kind ...] [--critical-chain]` 派第三层 `[工作者]`（v4 三主力 = `Helium` + `Terra` + 常规 `{p['l3_primary_agent']} / {p['l3_primary_model']}` `low`；`free` 仅用于非关键简单/机械工作 `complexity=low`，严禁用于重要业务链，`group/lite` 已永久退役；三主力均不可用时暂停并请主人拍板，绝不静默兜底 `free`）；**派完 `[工作者]` 立即一句话收尾，严禁原地轮询等待**（等 Orca 自动唤醒）。机械定时任务优先「确定性脚本 + 短 SKILL + Orca `--precheck` 0-Token 门控 + `{p['l3_free_agent']} / {p['l3_free_model']}`」；{p['dsh_prefix_note']}。
   - **二维动态底线（取代静态 10%）**：`5h > 2%` 硬门控不变；周余量底线随「距有效周重置剩余小时」动态放低（`config.json -> dynamic_budget`：`> 48h` → `10%`，`24~48h` → `6%`，`12~24h` → `3%`，`<= 12h` 或冲刺期 → `1%`）；日常 Gemini 周余量高于自身动态底线且 `5h > 2%` 优先，其次 GPT Pro 周余量达到自身动态底线且 `5h > 2%` 接管；**Codex/GPT 直接重置冲刺自动优先切 Sol**（Gemini 直接重置锁 Neon），冲刺结束后回落常规顺序；**临近重置高余量/直接重置冲刺顶配升档**（`config.json -> premium_upgrade_policy`）：`20x` 档 `<=12h` / `T-6h` / `T-3h` 自动复检直切 Astra/Carbon，`5x` 档走自身门槛，`standard` 档绝不升顶配；全不满足返回 `owner_decision_required`，汇报余量与重置时间等老大拍板。
   - **0-Token 巡查模板（每 15m `*/15 * * * *`）**：`bot-templates/router/patrol-prompt.txt`（使用 `<QUOTA_ROUTER_DIR>` 占位符）。
- **双水位换卷**。受管制 Home 将写文件和执行脚本的步骤派给获授权的换卷执行者。主聊天超线（`100` 条/`14 万` 字{p['home_dsh_mb_note']}）时先落盘 `memory/handover-YYYY-MM-DD.md`，**务必把交接文件路径与核心未完事项置顶写入 `MEMORY.md`**（新卷第一轮即可读回旧上下文），再自跑 `orca bot new-chat --json`；双底座第二层超线（`40` 条/`6 万` 字）时等其空闲后提炼 <=500 字摘要并跑 `rollover_analysis.py rebuild --bot "{bot_name}" --vendor agy|codex --summary-file <文件>`（保留纯名 `💎agy主控` / `🧭gpt主控`，旧聊改名归档并自动关闭标签页）；普通支线长聊超 `80` 条/`11 万` 字时走 `rollover_analysis.py rollover-branch` 摘要归档并同名续接，绑定自动化的固定子聊（`120` 条/`18 万` 字）只告警不盲换。

2. **第二层（双常驻底座纯名 `💎agy主控` + `🧭gpt主控`）——只分析规划，绝对不亲自 work**：
   - 严禁在 `💎agy主控` / `🧭gpt主控` 里直接写代码、跑长命令或改线上，也不自己切模型。
   - 分析出方案后，**由接单的第二层主控管理、验收其工作者，并直接调用 `dispatch_execution.py`**（底层 `orca orchestration worker-start`，完成后 2 分钟自动关闭归档）派发第三层 `[工作者]`：**v4 三主力 = `Helium`（前端/UI/文档） + `Terra`（后端/修bug/运维） + `DeepSeek`（常规 `{p['l3_primary_agent']} / {p['l3_primary_model']}` 批量杂活）**；**`free` 组（`{p['l3_free_agent']} / {p['l3_free_model']}`）仅用于非关键简单/机械工作（`complexity=low`），严禁用于重要业务链**，三主力均不可用时暂停回传 L1 请主人拍板。全服所有 Bot 默认走 `--choice auto`（`standard` 档 `helium`/`terra` 自动分流均受 `5h >= 20%` 保护）；**严禁绕开 `dispatch_execution.py` 裸起高耗第三层工人**；仅老大明确授权“用 Neon/Sol 自己干”时，才用 `--choice self-neon|self-sol --owner-approved` 开第三层 `[工作者]`。
   - **完成后必须回传第一层主聊天（铁律，两道硬保险）**：**严禁只在 `💎agy主控` / `🧭gpt主控` 窗口里输出完事而不回传第一层**；若本任务派了第三层 `[工作者]`，必须等全部工作者 `worker_done` 验收汇总后**一次性**回传；回传优先用原消息自带的 `[Reply: ...]` 句柄原路唤醒第一层，若没有句柄或报 `terminal_not_found` 则执行 `orca orchestration send --to bot:{bot_name} --type handoff --subject '主控结论：<任务简题>' --body-file <精炼结论文件>` 主动推回；正文末尾附提醒行 `【请第一层在主聊天底部用 3-5 句明文向老大总结本结论，勿因卡片折叠只写「下一步」或 NO_REPLY】`。

3. **第三层（`[工作者]` · `orca orchestration worker-start`）**：
   - 全部具体执行、授权贵模型自干、双/三方会审（`dispatch_review.py`）和 `pjdsh`/`pjpi`（`dispatch_worker.py`）一律以自动关闭归档的 `[工作者]` 运行，严禁裸跑 `orca agent launch` 在侧边栏堆永久聊天。
   - **⛔ 老大铁律（Win 事项 433）**：**凡会耗 Token 的增强功能（`@verifier` 盲审 `dispatch_review.py --reviewer dsh|free`、`--effort xhigh` 等）默认绝不自动触发** —— 只能由老大明确手动点名，或在改线上配置 / 核心代码 / 复杂脚本等高危交付时由上层建议老大触发；L2 `effort` 在新建/换卷定档时按 `budget_tier` 设定，热聊仅在安全空闲白名单状态下同底座平滑调整（绝不打断运行中的会话）；急刹车转向 `dispatch_branch.py --steer` 只对第二层 `💎agy主控` / `🧭gpt主控` 生效（实测 `--interrupt` 对 `dsh` 工人无效）；0-Token `@monitor` 看门狗（`worker_monitor`：`waitingOnHuman` 立刻告警 + `[工作者]` 无活动 `>= 25m` 停滞告警，排除手动独立聊）常开。
"""


def strip_top_guard(text: str, bot_name: str | None = None, config: dict[str, Any] | None = None) -> str:
    """Remove a previously injected ⛔ hard-ban block, never touching the Bot's own SOUL prose.

    Exact block match comes first: the legacy `(?=^## )` regex also swallowed any body text sitting
    between the block and the next heading, so re-running the installer could delete a SOUL's own prose.
    """
    if bot_name:
        block = build_top_guard(bot_name, config).strip()
        if block and block in text:
            if f"{block}\n\n" in text:
                return text.replace(f"{block}\n\n", "", 1)
            return text.replace(block, "", 1)
    return re.sub(rf"(?ms)\n*^{re.escape(TOP_GUARD_MARKER)}\n.*?(?=^## |\Z)", "\n\n", text)


def update_policy_section(path: Path, bot_name: str, *, write: bool = True, config: dict[str, Any] | None = None) -> bool:
    if not path.exists():
        return False
    text = path.read_text(encoding="utf-8")
    top_block = build_top_guard(bot_name, config).strip()
    policy_block = build_policy(bot_name, config).strip() + "\n\n"
    updated = text

    # 1. Remove any existing top guard so we can place it cleanly right after the `# Title` line.
    updated = strip_top_guard(updated, bot_name, config)

    # Insert top guard immediately after first `# ...` heading (or at file top if none).
    m_title = re.match(r"^(# [^\r\n]*\r?\n)", updated)
    if m_title:
        rest = updated[m_title.end():].lstrip("\r\n")
        updated = f"{m_title.group(1)}\n{top_block}\n\n{rest}"
    else:
        updated = f"{top_block}\n\n{updated.lstrip()}"

    # 2. Replace or append the full v4 policy block (also migrate legacy v3 marker).
    replaced = False
    for m in (MARKER, LEGACY_V3_MARKER, OLD_MARKER):
        section = rf"(?ms)^{re.escape(m)}\n.*?(?=^## |\Z)"
        updated, count = re.subn(section, lambda _: policy_block, updated, count=1)
        if count > 0:
            replaced = True
    if not replaced:
        updated = updated.rstrip() + "\n\n" + policy_block
    updated = re.sub(r"\n{3,}", "\n\n", updated).rstrip() + "\n"
    if updated != text:
        if write:
            path.write_text(updated, encoding="utf-8")
        return True
    return False


def remove_policy_section(path: Path, *, write: bool = True, bot_name: str | None = None) -> bool:
    if not path.exists():
        return False
    text = path.read_text(encoding="utf-8")
    updated = strip_top_guard(text, bot_name) if bot_name else text
    for m in (() if bot_name else (TOP_GUARD_MARKER,)) + (MARKER, LEGACY_V3_MARKER, OLD_MARKER):
        section = rf"(?ms)\n*^{re.escape(m)}\n.*?(?=^## |\Z)"
        updated = re.sub(section, "\n\n", updated)
    updated = re.sub(r"\n{3,}", "\n\n", updated).rstrip() + "\n"
    if updated != text:
        if write:
            path.write_text(updated, encoding="utf-8")
        return True
    return False


def reconcile_analysis_chat_keys(bot_id_to_name: dict[str, str]) -> list[str]:
    """Keep config.json -> analysis_chats keys synced when any Bot is renamed in Orca."""
    if not CONFIG_PATH.is_file() or not bot_id_to_name:
        return []
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    analysis_chats = cfg.get("analysis_chats")
    if not isinstance(analysis_chats, dict):
        return []
    migrated: list[str] = []
    updated: dict[str, dict] = {}
    for key, rec in analysis_chats.items():
        if not isinstance(rec, dict):
            continue
        bid = str(rec.get("bot_id") or "").strip()
        target_name = bot_id_to_name.get(bid) if bid else None
        if target_name and target_name != key:
            updated[target_name] = rec
            migrated.append(f"{key}->{target_name}")
        else:
            updated[key] = rec
    if migrated:
        cfg["analysis_chats"] = updated
        CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return migrated


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Install the v4 quota-router skills (skills/quota-router + skills/quota-router-supervisor) and the "
            "strict Chinese SOUL policy into every local Orca Bot. Every <QUOTA_ROUTER_DIR> placeholder in the "
            "skills is rendered to this script's folder (or --render-root), and bot-templates/router/"
            "patrol-prompt.txt is rendered to out/patrol-prompt.rendered.txt. Without flags it rewrites every "
            "Bot's files; pass --dry-run to only report what would change."
        )
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report what would change without writing any files.",
    )
    parser.add_argument("--skip-doctor", action="store_true", help="Skip the post-install read-only audit.")
    parser.add_argument("--skip-config-reconcile", action="store_true", help="Do not rewrite analysis chat keys in config.json.")
    parser.add_argument(
        "--bot-root",
        default=str(BOT_ROOT),
        help="Override the Orca bots root (default: ~/.orca/bots on Windows).",
    )
    parser.add_argument(
        "--render-root",
        default=str(HERE),
        help=(
            "Directory that <QUOTA_ROUTER_DIR> is rendered to, and where "
            "bot-templates/router/patrol-prompt.txt -> out/patrol-prompt.rendered.txt is written "
            "(default: this script's folder, i.e. your clone directory)."
        ),
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None, *, config_path: Path | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
    args = parse_args(argv)
    dry_run = bool(args.dry_run)
    bot_root = Path(args.bot_root)
    render_root = Path(args.render_root)
    skill_text = render_quota_router_dir(SOURCE_SKILL.read_text(encoding="utf-8"), render_root)
    supervisor_text = render_quota_router_dir(SOURCE_SUPERVISOR_SKILL.read_text(encoding="utf-8"), render_root)
    config = load_config_safe(config_path)
    exempt_bots = load_exempt_bots(config)
    synced: list[str] = []
    changed: list[str] = []
    agents_attention: list[str] = []
    bot_id_to_name: dict[str, str] = {}

    for bot_dir in sorted(bot_root.iterdir()):
        bot_json = bot_dir / "bot.json"
        if not bot_json.is_file():
            continue
        meta = json.loads(bot_json.read_text(encoding="utf-8"))
        name = str(meta.get("name") or bot_dir.name)
        bid = str(meta.get("id") or "").strip()
        if bid:
            bot_id_to_name[bid] = name
        soul_path = bot_dir / "SOUL.md"
        agents_path = bot_dir / "AGENTS.md"
        if not agents_path.is_file() or "SOUL.md" not in agents_path.read_text(encoding="utf-8-sig"):
            agents_attention.append(str(agents_path))
        if update_self_repair_section(soul_path, write=not dry_run):
            changed.append(str(soul_path))

        if name.lower() == "router" or bot_dir.name.lower() == "router":
            for sup_dir in (
                bot_dir / "skills" / "quota-router-supervisor",
                bot_dir / ".agents" / "skills" / "quota-router-supervisor",
            ):
                target = sup_dir / "SKILL.md"
                before = target.read_bytes() if target.is_file() else None
                if before != supervisor_text.encode("utf-8"):
                    changed.append(str(target))
                    if not dry_run:
                        sup_dir.mkdir(parents=True, exist_ok=True)
                        target.write_text(supervisor_text, encoding="utf-8", newline="\n")
            synced.append(f"{name}(supervisor)")
            continue

        if name.lower() in exempt_bots or bot_dir.name.lower() in exempt_bots:
            if remove_policy_section(soul_path, write=not dry_run, bot_name=name) and str(soul_path) not in changed:
                changed.append(str(soul_path))
            synced.append(f"{name}(exempt)")
            continue

        # 双路径同写：DSH/AGY 运行时读 `.agents/skills/`，只写 `skills/` 会留下僵尸旧版覆盖新规则。
        for skill_dir in (
            bot_dir / "skills" / "quota-router",
            bot_dir / ".agents" / "skills" / "quota-router",
        ):
            target = skill_dir / "SKILL.md"
            before = target.read_bytes() if target.is_file() else None
            if before != skill_text.encode("utf-8"):
                changed.append(str(target))
                if not dry_run:
                    skill_dir.mkdir(parents=True, exist_ok=True)
                    target.write_text(skill_text, encoding="utf-8", newline="\n")
        if update_policy_section(soul_path, name, write=not dry_run, config=config) and str(soul_path) not in changed:
            changed.append(str(soul_path))
        synced.append(name)

    migrated = [] if dry_run or args.skip_config_reconcile else reconcile_analysis_chat_keys(bot_id_to_name)
    rendered_patrol = None if dry_run else render_patrol_prompt(render_root)
    print(
        json.dumps(
            {
                "synced_bots": synced,
                "count": len(synced),
                "changed_files": changed,
                "changed_count": len(changed),
                "agents_attention": agents_attention,
                "dry_run": dry_run,
                "migrated_analysis_keys": migrated,
                "patrol_prompt_rendered": rendered_patrol,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    if not dry_run and not args.skip_doctor:
        try:
            from router_doctor import run_doctor, format_doctor
            report = run_doctor(CONFIG_PATH, bot_root=bot_root)
            report["post_install"] = True
            print(format_doctor(report), file=sys.stderr)
        except Exception as exc:
            print(f"Post-Install Doctor Summary\nNEEDS_ACTION: audit unavailable: {exc}\npython configure_router.py doctor", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
