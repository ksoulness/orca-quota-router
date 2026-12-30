# Orca Quota Router (v3.1)

## AI 零提醒一键接入 / 升级施工单（Zero-Nudge Bootstrap Protocol）

新装或升级必须补齐易漏项：建立 1.🛡️ 与 2.🧹 两条自动化；首次对全部超 3KB/40 行或与 Skill 重叠的 Bot 先按字节归档并核验 SHA256，再无损瘦身；确认实际套餐后运行 `python configure_router.py apply-onboarding --neon-tier <tier>`，并运行 `python configure_router.py doctor --fix-safe` 对齐豁免名单。完工硬门禁：`python configure_router.py doctor --strict` 必须返回 exit 0，且 `needs_action_count == 0`，才允许向主人报完工。

1. 自动运行 `python configure_router.py onboarding-plan --json` 和 `python configure_router.py doctor --json`，核对本机实际底座、额度来源及套餐，严禁盲套作者的 Magpie 或 20x 配置。
2. 将两份结果与六项缺口合并为唯一一次确认清单给主人；明确待选套餐、额度来源及需授权的动作。
3. 获确认后一次性补齐环境与额度、豁免清理、双底座分析聊、Router 自动化、记忆卫生、插件与技能六项；复跑 `python configure_router.py doctor --strict` 全绿后才报完工。不可验证或仍有缺口须如实报告。

> **多 Bot 三层额度路由 · 5h/周双窗口门控 + 二维动态底线 · 原地跨 Agent 切换 · 15m 0-Token 自动巡查救援 · Muse 重置信号冲刺 · Orca 实时控制台插件**

一套面向本地 **Orca 多 Bot 协作集群** 的生产级额度治理与成本优化体系，包含四个完整组件：

1. **核心路由与运维引擎（Python）**：只读并行额度采集（**开源默认直读 Orca 原生 Codex 额度，零 SSH/零 Magpie；走 Magpie 网关时由 `detect-env` 建议切换 `sol.quota_source = "magpie"`**）、5h/周双窗口门控、原地跨 Agent 切模型、上下文双水位防膨胀换卷、0-Token 失败队列清理、全服 30m 自动巡查救援。
2. **Orca 实时控制台插件（`orca-plugin/` · `trusted-worker` v0.4.0）**：闪电图标独立入口、右下角实时显示 Magpie GPT 额度与冲刺态（每 15 分钟 0-Token 自动刷新，点击直开面板）、**双页 Tab（`⚡ 实时额度` / `🔄 重置说明`，第 2 页展示核心切换口径 + 套餐三档矩阵 + GPT/Gemini 最近 5 次重置记录与 30s 本地实时倒计时）**、可选 `wb2api · 积分` 只读聚合行、全服聊天模型扫描与勾选/批量切换（`Gemini / GPT / Lite免 / Free免 / DSH`）、失败排队一键清理、全聊天水位监测、后台每 2h 0-Token 自动换卷与 DIY 配置直改。
3. **双角色技能包（`skills/`）**：
   - `quota-router`：注入全部三层业务 Bot，自带**顶置第一层工具硬禁令**与 `handoff` 防吞单规则。
   - `quota-router-supervisor`：Router 监督 Bot 专用技能。
4. **Router 监督 Bot 完整模板（`templates/` & `bot-templates/router/`）**：`templates/patrol-automation-prompt.md`（**v4 最新脱敏版每 15m `*/15 * * * *` 0-Token 巡查自动化 Prompt 模板**，含 `{{QUOTA_ROUTER_DIR}}` / `{{SIDECAR_CLI_PATH}}` 占位符、双底座锁定、`worker_stalled` 刹车续跑、`approve-sprint` 与 4 行精简战报铁律），以及 `bot-templates/router/` 下的 `SOUL.md`、`MEMORY.example.md`。

---

## 目录导航

1. [核心架构（v3.1 三层强分流 + Router 总监督）](#核心架构v31-三层强分流--router-总监督) — 三层分工、`SOUL.md` 顶置硬禁令、跨 Bot 单口出卡防重复弹窗、第二层结论回传双保险
2. [目录结构](#目录结构) — 全仓文件地图
3. [快速上手（从零安装 6 步）](#快速上手从零安装-6-步) — 克隆 → 建 Router Bot → 同步技能 → 加载插件 → 建巡查 → 接上游监控
4. [常用 CLI 速查](#常用-cli-速查) — 10 组常用命令
5. [二维动态额度预算与 Muse 重置信号](#二维动态额度预算与-muse-重置信号) — 动态底线表 + 12h 倒数自动冲刺与同时重置正常分配 + 5 条判定规则 + 15m 收件箱兜底
6. [全聊天分级换卷 + precheck 硬化](#全聊天分级换卷--precheck-硬化) — 全服动态枚举、分级换卷、precheck 防假绿、wb2api 积分、原子写盘与快照兜底
7. [Antigravity Cloud Code 瞬时 503 识别 + 两级轻兜底](#7-antigravity-cloud-code-瞬时-503-识别--通用两级轻兜底supervise_botspy--auto_patrol_rescuepy) — 普通 assistant 消息里的 503 硬错误识别、原地轻试 1 次与 `sol` 兜底
8. [0-Token 工作者看门狗 + 按需 `@verifier` 盲审 + 省流定档](#0-token-工作者看门狗--按需-verifier-盲审--省流定档v39--win-事项-433-方案-123) — `worker_monitor`（`waitingOnHuman` 立刻告警 + `>=25m` 停滞告警）、`--steer` 急刹车、`--reviewer dsh|lite` 只读盲审、`conserve` 仅新建/换卷降 `medium`、耗 Token 功能默认绝不自动触发铁律
9. [安全与隐私原则](#安全与隐私原则) — 脱敏与只读边界
10. [延伸阅读](#延伸阅读) — 其余专项文档
11. [可选扩展：Windows 本机 FreeCode 桌面 relay 桥](docs/WIN-LOCAL-FREECODE-GROUP.md) — **仅限 Windows 本机装有 FreeCode 桌面端且自建本地网关的高级用户**（默认关闭）

---

## 核心架构（v4 三层强分流：Leader → 双底座 Analyze → Terra 三主力 Worker）

**闭环链路**：`Leader`（Helium） → 双常驻底座 `Analyze`（固定纯名 `💎agy主控` + `🧭gpt主控`，不带模型后缀，批量升配 Astra/Carbon 按底座原地切模型不改名；`dispatch_branch.py --vendor auto|agy|codex [--task-kind auto|planning|architecture|security|design|review|backend|debug|fix|coding]`，注册表 `analysis_chats_by_vendor`，兼容既有 `analysis_chats`；`--vendor auto` 在非冲刺且双路均可用时按 `--task-kind` 代码级分流并做双边 `5h` 削峰，`standard` `$20+$20` 档软底线 `20%`、`5x`/`20x` 为 `10%`，触发记 `rebalanced_by_5h: true`；返回只读 `upgrade_hint` 提醒 `20x`/`5x` 冲刺窗询问批量 **Astra / Carbon** 冲刺，`standard` 档绝不提示升顶配；15m 巡查严禁跨底座切换锁定主控，同底座升档仍允许） → 三主力并行 `Worker`（`Helium` + `Terra` + `DeepSeek`，≤3 轨，`dispatch_execution.py --task-kind ...`；`standard` `$20` 档 `helium`/`terra` 自动分流均受 `5h >= 20%` 保护，低于则避让或回落 `dsh` 保第二层呼吸空间） → `Analyze` 验收 → `Leader` 明文回报。

### Grok X 公开实测分工表 & Opus 简称硬规

| 模型 | 渠道 | 实测定位 / 推荐用途 |
| :--- | :--- | :--- |
| **`Neon`** | AGY (`antigravity`) | 规划编排 / 安全审 / 主力分析 |
| **`Carbon`** | AGY (`antigravity`) | 深度推理 / 复杂后端（显式/升档） |
| **`Sol`** | Magpie (`codex`) | 均衡代码审 / 常规分析 |
| **`Astra`** | Magpie (`codex`) | 极难攻坚 / 对抗找 Bug（不做开放轮询） |
| **`Helium`** | AGY (`antigravity`) | 快速执行 / UI / 前端 / 文档 / 并行子代理 |
| **`Terra`** | Magpie (`codex`) | 仓库级可合并修复 / 后端边界 / 运维（`--choice terra`） |
| **`DeepSeek`** | Magpie (`dsh`) | 极低成本批量编码 / 杂活（`--task-kind bulk`）；`free` 仅简单任务 `low` 与兜底 |
| **`Grok 4.7`** | 手动按需 | 口碑偏弱，不入自动主力池，仅显式手动调用 |

> **Opus / Fable 简称硬规**：两者均须显式指定、绝不自动调用；说 **`5.5`** = AGY (`antigravity / claude-opus-5-5`)；说 **`5.6` / `fable`** = Claude Code (`claude / claude-opus-5-6` / `claude / claude-fable-5-2`，`switch_chat.py --to fable --owner-approved`)；泛说 **`Opus`** 未带版本先问选哪家；禁用 `oh-claude-fable-5-2`。

```mermaid
flowchart TD
    Owner["用户 / 定时任务 / 跨 Bot Handoff"] --> L1["第一层：业务 Bot 主聊天<br/>dsh / DeepSeek V4.1 Flash (low)<br/>⛔ 严禁亲自敲业务命令，只做分流/换卷/回执"]

    L1 -->|"极简纯文字问答"| L1Ans["主聊天直接回答"]
    L1 -->|"明确机械小活 / 跨 Bot 只读取证"| L3["第三层：[工作者] 子聊天<br/>orca orchestration worker-start<br/>三主力 = Helium + Terra + DeepSeek<br/>free 仅简单活与兜底 · 完成后 2m 自动关闭"]
    L1 -->|"故障排查 / 数据分析 / 策略规划<br/>dispatch_branch.py"| L2["第二层：每 Bot 固定 1 条<br/>0.🧭主控：分析与规划，Neon / Sol<br/>常规保续航 · 三档套餐矩阵(20x/5x/standard)升顶配"]
    L2 -->|"拍板派发执行<br/>dispatch_execution.py"| L3

    Router["Router 监督 Bot<br/>（豁免三层 · 独立巡查子聊 1.🛡️）"] -->|"每 15m 0-Token --precheck<br/>auto_patrol_rescue.py"| Patrol{"检出异常?"}
    Patrol -->|"全绿 exit 1"| Skip["0 Token 跳过"]
    Patrol -->|"明确规则内<br/>(Neon↔Sol / 过期失败队列 / 精确重置冲刺)"| AutoFix["原地切换 / 清理队列 / 冲刺切 Sol"]
    Patrol -->|"规则外 / 无替代模型 / ENOENT / runsIn=new / 换卷停摆 / 自动化子聊超线"| NeedsYou["单独建 Needs you 事项请主人拍板"]
    Muse["Muse 重置通知<br/>Hub → codex-gemini-reset-forward"] -.->|"15m 巡查 0-Token 收件箱兜底<br/>sync_from_orca_inbox() → muse_reset_status"| Router

    Plugin["Orca 插件（trusted-worker v0.4.0）<br/>右下角 ⚡ Magpie GPT 实时额度 + 侧边栏控制台"] -.->|"0-Token 读写 / 15m 静默刷新"| Router
```

### 为什么需要三层 + 顶置硬禁令？

- **省掉 70%+ 贵模型消耗**：廉价 `dsh Flash` 做前台总控，贵模型（Gemini Neon / GPT Pro Sol）只集中在每 Bot 唯一的 `0.🧭主控` 做分析规划，真正跑命令、改代码、查日志全部下沉到 2 分钟自动关闭的第三层 `[工作者]`（以及免费 `nas/group/lite` 机械定时任务）。
- **受管制 Bot 的 Home**。除 `three_layer_exempt_bots` 外，L1 Home 只派发、管理自己直派的 L3、收到回执后用 3–5 句明文汇报，并为待决事项建 `Needs you`。L1 禁止亲自改文件、读代码、跑业务命令或排查脚本、做复杂分析。无需分析的明确工作由 L1 直派 L3，且只由 L1 管理。复杂任务交 `💎agy主控` 或 `🧭gpt主控`，由接单的 L2 管理自己派出的 L3 并验收回报。 受管制 Bot 的三层分流约束 Home 和注册的第二层主控。手动新建的独立或临时聊天可直接执行，保持原模型，豁免冲刺、回落和撞限自动切换。硬错误只提醒人工处理。固定自动化聊天依照其绑定执行巡查。普通支线达到换卷线时，同名续接沿用原底座、模型和 effort。
- **跨 Bot 派活「单业主建单 / 单口出卡」铁律（防重复事项与双弹窗）**：总控 Bot 把任务 `handoff` 给子机 Bot 后，如果子机也为同一件事新建事项并挂卡，右侧就会冒出两张重复的 `Needs you` 卡片、甚至双弹窗。因此顶置硬禁令追加第五条铁律：**谁直接从主人手里接单，谁就是唯一建单与出 `Needs you` 卡片的业主**（例如在总控 Bot 发起并 `handoff` 派给子机 Bot 的任务，总控是唯一业主）；下游 Bot **收到跨 Bot `handoff` 时严禁为同一件事重复新建本 Bot 事项、严禁自己另挂 `Needs you` 卡片**，遇到需要主人拍板/停手审批的节点一律把方案选项与证据用 `orca orchestration reply` 回传发起方 Bot，由发起方在其唯一事项上单口出卡、获批后再下发（上游发 `handoff` 时顺带注明「【单口出卡：本台已建单跟踪，请勿重复建单或另挂 Needs you，需拍板请回传本台统一出卡】」）；仅当主人直接在本 Bot 聊天发起，或本 Bot 自身定时巡检独立发现（未走上游总控）时才由本 Bot 建单出卡。该约定同时写进 `skills/quota-router/SKILL.md` 的 Layer 1 英文条款 *Single-Owner Item & Needs-You Deduplication across Bots*。
- **第二层结论必回传第一层（断链双保险）**：`0.🧭主控` 干完只在自窗口输出、从不回传第一层主聊天，是第一层「派完即停」之后最容易断链的一环。`dispatch_branch.py` 给固定 `0.🧭主控` 派单时优先走 Orca 原生 `orca orchestration send --to bot:<Bot> --chat <session> --type handoff --subject ... --body-file <临时 UTF-8 文件> --json`（发完即清理临时文件），Orca 会原生附带 `[Reply: orca orchestration reply --id <msg_id> ...]` 双向回执通道；仅当未传 `--bot`、或发送端环境报错（如 `no_active_sender_terminal` / `same_chat`）时才平滑回退旧的 `orca agent send`，输出 JSON 用 `delivery_mode: orchestration_handoff | agent_send_fallback` 标注（失败时另带 `handoff_error`）。同时 `analysis_prompt()` 第 5 条写死回传铁律：**严禁只在 `0.🧭主控` 聊天窗口里输出完事而不回传第一层**——有 `[Reply: ...]` 句柄就走 `orca orchestration reply --id <msg_id> --body-file <精炼结论文件>` 原路回传，无句柄（新建聊天 / 切模型重发 / `reply` 因 Home 换卷报 `terminal_not_found`）就走 `orca orchestration send --to bot:<BotName> --type handoff --subject '0.🧭主控结论：<任务简题>' --body-file <精炼结论文件>` 主动推回该 Bot 最新第一层主聊天（自动兼容 Home 换卷）；派了第三层 `[工作者]` 则等全部 `worker_done` 验收汇总后一次性回传。**防吞结论双保险（覆盖 Orca `don't repeat` 提示）**：第一层收到本 Bot 自己 `0.🧭主控` 回执（`status` / `botAnswer` / `handoff`）时，即使 Orca 附带跨 Bot 卡片的「don't repeat, quote or summarize it」提示也必须无条件覆盖，严禁 `NO_REPLY` 或只写「下一步：…」，必须在主聊天最底部用 3–5 句明文总结结论；`analysis_prompt()` 随单要求回执末尾附提醒行。
- **第二层手动专属 Claude Code 通道（`claude-opus-5-6 · high`）**：配置于 `diy.layers.analysis.choices.claude`（`manual_only: true`、`owner_approved_only: true`）。**仅手动切换/指定使用，绝不参与自动兜底**（Gemini/GPT 双耗尽时也不会自动切到 Claude）；一旦在插件面板或通过 `switch_chat.py switch --to claude --owner-approved` / `dispatch_branch.py --force-claude --owner-approved` 手动切至 Claude，常规 `dispatch_branch.py` 派单与 15m 巡查冲刺/回落均会自动锁定并保留该 Claude 会话（`manual_model_preserved: true`），不被静默覆盖回 Neon/Sol。**点名 Opus 必先问底座（Opus Backend Confirmation Rule）**：凡点名使用 Opus（分析、详设、单人/三方会审或专项 Worker）且当次未显式说清底座/版本，绝不擅自固定或默认某一家底座（也禁止在 `MEMORY.md` 固化“以后一律只用某家 Opus”），必先确认二选一：① Claude Code（`claude / claude-opus-5-6 / high`）或 ② Antigravity/AGY（`antigravity / claude-opus-5-5 / high`），再执行 `switch_chat.py --to claude|opus --owner-approved` 或 `dispatch_review.py ... --opus-backend claude|agy`。
- **事前绕过 5h 撞限**：路由判定同时校验 **周余量（>10% / ≥10%）** 与 **5h 短期窗口（>2%）**，防止周余量充足但 5h 归零时继续往里派单撞限。

---

## 目录结构

```text
orca-quota-router/
├── README.md                              # 总览与快速上手
├── LICENSE                                # MIT
├── pyproject.toml                         # Python 配置与 pytest
├── config.example.json                    # 脱敏配置模板（复制为 config.json 后使用）
├── docs/
│   ├── ARCHITECTURE.md                    # v3.1 三层架构、双窗口 + 二维动态底线路由、全聊天分级换卷、Muse 重置信号与自动巡查详解
│   ├── MULTI-HOST-ADAPTATION.md           # 多电脑原生自适应部署指南（dsh 宿主 / codex-only 宿主 / detect-env / 重置前 48h Helium 冲刺）
│   ├── ROUTER-BOT-GUIDE.md                # Router 监督 Bot 完整实现指南
│   ├── SIDECAR-CLI.md                     # 原地跨 Agent 切模型与队列清理原理（PR #67731 旁路 CLI）
│   ├── COST-OPTIMIZATION.md               # 动脑/机械分离：免费 group/lite 兜底 + --precheck 0-Token 实战
│   ├── UPSTREAM-RESET-MONITOR.md          # 上游重置监控（Muse / 外部 Agent）配置与接入指南（消息模板 / 时间三档 / 状态升级 / 两种接入方式）
│   ├── WIN-LOCAL-FREECODE-GROUP.md        # 可选扩展（默认关闭）：Windows 本机 FreeCode 桌面 relay 桥接入说明
│   └── win-freecode-bridge/               # 可选扩展：本机回环桥与开机启动脚本示例（默认端口 18080）
├── templates/
│   └── patrol-automation-prompt.md        # v4 脱敏版每 15m（*/15 * * * *）0-Token 巡查自动化 Prompt 模板
├── bot-templates/router/
│   ├── SOUL.md                            # Router Bot SOUL 模板
│   ├── MEMORY.example.md                  # Router Bot 记忆模板
│   ├── patrol-prompt.txt                  # 15m 巡查 prompt 原文（`<QUOTA_ROUTER_DIR>` 占位符，可直接 --prompt-file / 渲染后使用）
│   └── patrol-automation.example.json     # 15m 0-Token 巡查自动化定义参考（含同款 prompt）
├── skills/
│   ├── quota-router/SKILL.md              # 业务 Bot 三层路由技能
│   └── quota-router-supervisor/SKILL.md   # Router 监督技能
├── orca-plugin/                           # Orca trusted-worker 控制台插件（v0.4.0）
│   ├── orca-plugin.json
│   ├── worker.mjs
│   └── panel/index.html
├── quota_router.py                        # 纯函数：额度解析、5h/周双窗口决策、二维动态预算、主人决策报告
├── reset_signals.py                       # Muse 重置信号判定引擎（5 条规则 + 事件状态升级 + out/reset-signals.json）
├── collect_quota.py                       # 3 源并行只读额度采集器（Orca + AGY + SSH Magpie）+ 周余量突增感知
├── switch_chat.py                         # 单聊探测、原地跨 Agent 切换、撞限救援与主控联动改名
├── dispatch_branch.py                     # 第一层入口：复用/新建 0.🧭主控、按额度切模型并下发（优先原生 orchestration handoff，失败回退 agent send）；`--steer` 急刹车 + `--effort` 显式覆盖 + 按实时额度档位调整 effort
├── dispatch_execution.py                  # L3 自动派发与原任务包续接
├── dispatch_review.py                     # 主人指定双/三方会审派发器（Carbon / Astra / Opus，支持可选 `--opus-backend claude|agy`）+ 按需轻量只读盲审 `--reviewer dsh|lite`（`@verifier`，默认绝不自动触发）
├── dispatch_worker.py                     # 主人指定特殊 Worker 派发器（pjdsh / pjpi）
├── continue_branch.py                     # 撞限续接（原地优先，被拒才兜底新分支）
├── rollover_analysis.py                   # 全服动态发现 + 全聊天分级水位（Home / L2 / 支线 / 自动化子聊）+ 并行缓存 + 自动换卷（旧聊改名归档后自动 chat close 收起标签页）
├── scan_model_chats.py                    # 全服聊天真实模型核查（0 Token）与批量原地切换
├── manage_queues.py                       # 全服失败排队消息扫描与 0-Token 一键清理
├── supervise_bots.py                      # 全服异常巡查（6h 窗口 + 真实报错降噪 + 尾部 kind=error 实读，0 误报）
├── auto_patrol_rescue.py                  # 15m 0-Token precheck + 规则内自动救援 + 规则外 Needs you + 0-Token 工作者停滞/弹窗看门狗（`scan_stalled_workers`）
├── configure_router.py                    # v4 自适应宿主探测（detect-env）、询问式引导（onboarding-plan：confirmation_prompt / needs_you_ask）、原子应用与扩展（apply-onboarding：--l3-terra-* / --neon-tier / --sol-allowed-plans / --exempt-bots / --add-choice）及 DIY 阈值直改 CLI
├── install_orca_integration.py            # 全服 Bot SOUL 顶置硬禁令 + 技能双路径同步 + `<QUOTA_ROUTER_DIR>` 自动渲染 + 更名自动迁移
├── scripts/
│   └── ratchet_check.py                   # 1s 自动棘轮检查（隐私/CLI --help/GBK/config.example 默认值）
├── fixtures/                              # 脱敏离线测试夹具
└── test_*.py                              # 12 组单元测试（离线秒跑）
```

---

## 快速上手（从零安装 6 步）

### 前置条件

- **Python 3.11+**（`python --version` 可验，与 `pyproject.toml` 的 `requires-python` 一致；脚本与单测零第三方依赖）。
- **已安装 Orca 且 `orca --version` 可用**：PATH 里找不到 `orca` 时设环境变量 **`ORCA_BIN`** 指向 `orca.exe`（`quota_router.resolve_orca_bin()` 全程读取它）。
- **按需准备数据源**（只跑离线自测时**不需要**）：本机 `agy`（Gemini 额度通道）、Magpie 网关 SSH 别名（`ssh <别名> magpie quota --json` 能通，供 GPT 侧额度采集）。
- **写盘范围**：`install_orca_integration.py` 会改写 `~/.orca/bots/*/SOUL.md` 与技能文件，所以下面第 3 步**先 `--dry-run` 预览**再真装。

### 第 1 步 · 克隆仓库、建配置、跑离线自测

```bash
git clone https://github.com/ksoulness/orca-quota-router.git
cd orca-quota-router
cp config.example.json config.json      # Windows: copy config.example.json config.json
python -m pytest -q                     # 离线自测 210 用例，不联网、不碰本机 Orca
```

编辑 `config.json`（**推荐首次接入先跑自适应询问式引导，绝不擅自写死**）：
```bash
python configure_router.py detect-env
python configure_router.py onboarding-plan          # 输出 confirmation_prompt 与 needs_you_ask 询问卡片
python configure_router.py onboarding-plan --json   # 给 Router Bot 直接发 Needs you 卡片确认
```
向用户展示探测到的已装底座与 v4 推荐三层架构（L1 Leader 优先 AGY Helium，L2 `💎agy主控` / `🧭gpt主控` 只启已装底座，L3 `Helium + Terra + DeepSeek` + `free` 仅简单任务，套餐默认安全 `standard`），**等用户确认「按推荐一键落地」还是「自定义各层模型 / 新增底座或豁免 Bot」后**，再执行 `python configure_router.py apply-onboarding ...`（支持 `--l3-terra-*`、`--neon-tier`、`--sol-allowed-plans`、`--exempt-bots`、`--add-choice <layer>:<key>:<agent>:<model>:<effort>`）。

关键配置字段：
- `neon.roles.main.account_id`：填入 `orca account list --json` 里的主账号 UUID（**不存邮箱与密钥**）。
- `sol.ssh_host` / `sol.quota_command`：填入你的 Magpie 网关 SSH 别名与 `magpie quota --json` 命令。
- `three_layer_exempt_bots`：不需要 `0.🧭主控` 的轻量中转 Bot（默认 `["Router", "Hub"]`）。
- `chat_switch.sidecar_cli`：若所用 Orca 尚未内置 `orca chat model`，填入旁路 CLI 路径（见 [docs/SIDECAR-CLI.md](docs/SIDECAR-CLI.md)）。

### 第 2 步 · 新建 Router Bot 并拷贝 `SOUL.md` / `MEMORY.md` 模板

`Router` 是独立监督 Bot（列入 `three_layer_exempt_bots`，自己不再建 `0.🧭主控`）。**先有 Bot 目录**，第 3 步的安装脚本才认得出它并把监督技能灌进去：

1. 在 Orca UI 里新建一个名为 **`Router`** 的 Bot（或用 CLI 新建），确认 `~/.orca/bots/router/` 已生成；
2. 拷入人设与记忆模板：

```bash
cp bot-templates/router/SOUL.md           ~/.orca/bots/router/SOUL.md
cp bot-templates/router/MEMORY.example.md ~/.orca/bots/router/MEMORY.md
```

> `bot-templates/router/SOUL.md` 里有一处 `<QUOTA_ROUTER_DIR>/config.json` 占位符，复制时一并替换成本机克隆目录（PowerShell 一行；bash 用户 `sed "s|<QUOTA_ROUTER_DIR>|$PWD|g"` 同理）：
> ```powershell
> (Get-Content bot-templates/router/SOUL.md -Raw).Replace('<QUOTA_ROUTER_DIR>', (Get-Location).Path) |
>   Set-Content "$env:USERPROFILE\.orca\bots\router\SOUL.md" -Encoding utf8
> ```

### 第 3 步 · 一键安装全服技能与 `SOUL.md` 顶置硬禁令

```bash
python install_orca_integration.py --dry-run   # 先预览：只报告会改哪些文件，一个字节都不落盘
python install_orca_integration.py             # 真正安装（默认读 ~/.orca/bots，可用 --bot-root 或 ORCA_BOTS_ROOT 覆盖）
```

该脚本会自动：
- **自动替换 `<QUOTA_ROUTER_DIR>`**：仓库里的技能源文件保持 100% 脱敏占位符，写入 Bot 前把 `<QUOTA_ROUTER_DIR>` 换成本机克隆目录（`str(HERE)`，也可 `--render-root <目录>` 显式指定），**新手不必手工改任何路径**；
- 顺手把 `bot-templates/router/patrol-prompt.txt` 渲染成 `out/patrol-prompt.rendered.txt`（第 5 步直接用；`--dry-run` 时不写盘）；
- 给所有非豁免业务 Bot 的 `SOUL.md` 顶部注入 `⛔ 第一层主聊天工具硬禁令`、底部更新完整 v3 规则、同步 `skills/quota-router/SKILL.md`（已渲染）；
- 对 `three_layer_exempt_bots`（如 `Hub`）清理三层规则段，保持单主聊轻架构；
- 将监督技能同步写入 Router 的 `skills/` 与 `.agents/skills/` **双路径**，消除漂移；
- 按永久 `bot_id` 自动迁移改名 Bot 在 `config.json -> analysis_chats` 里的键名。

> 重复运行是幂等的：不会重复注入规则段，也不会动 Bot 自己的 SOUL 正文。

### 第 4 步 · 安装与验证 Orca 控制台插件

```bash
orca plugin validate ./orca-plugin --json      # 校验清单、能力声明与面板贡献
orca plugin dev load ./orca-plugin             # 以开发插件载入本机 Orca
orca plugin list --json                        # 核对 local.quota-router 的 status = running
```

日常改完插件（`worker.mjs` / `panel/index.html`）后的重载命令：

```bash
orca plugin dev reload                     # 重载开发插件
orca plugin restart local.quota-router     # 重启该插件 worker（改了 worker.mjs 后）
orca plugin list --json                    # 再核对 status = running
```

加载后：
- 右侧边栏出现独立 **⚡（`zap`）Quota Router** 面板（不与 `gauge` 控制室撞图标）；
- 右下角状态栏实时显示 **Magpie GPT Pro 周余量**（低于阈值标红，每 15 分钟 0-Token 静默刷新，点击直接打开 Quota Router 面板）。

### 第 5 步 · 创建 `1.🛡️` 巡查子聊并绑定 15m 0-Token 自动化

完整步骤见 **[docs/ROUTER-BOT-GUIDE.md](docs/ROUTER-BOT-GUIDE.md)**。核心命令（按顺序跑，`<...>` 换成上一步返回的真实 ID）：

```bash
# 1) 在 Router 下新建专用巡查子聊（用便宜的 dsh Flash，避免贵模型耗尽把巡查自身卡死）
orca agent launch --worktree <ROUTER_WORKTREE_ID> --agent dsh \
  --model nas/group/deepseek-v4-1-flash --effort low \
  --prompt "你是 Router 的 15 分钟全服巡查自动救援专用子聊天，请仅回复「已就绪」。" --json

# 2) 用上一步返回的 sessionId 重命名子聊
orca chat rename --session <PATROL_SUBCHAT_ID> --name "1.🛡️ 全服额度与模型自动巡查救援（每15m）"

# 3) 绑定每 15m 0-Token --precheck 自动化
#    prompt 直接吃第 3 步渲染好的 out/patrol-prompt.rendered.txt（路径已是本机克隆目录，零手工改）
orca automations create --bot Router \
  --name "🛡️ 全服 Bot 额度与模型自动巡查救援（每15m）" \
  --trigger "*/15 * * * *" --timezone Asia/Shanghai \
  --runs-in chat:<PATROL_SUBCHAT_ID> --results-to chat \
  --precheck "python <本机克隆目录>/auto_patrol_rescue.py precheck" \
  --precheck-timeout 120 \
  --prompt "$(cat out/patrol-prompt.rendered.txt)"

# 4) 手动 Run Now，验真首条 4 行战报（Run Now 会绕过 precheck，与 Orca UI 的 Run now 一致）
orca automations run <AUTOMATION_ID>
```

- **PowerShell 用户**：把最后一行换成 `--prompt (Get-Content out/patrol-prompt.rendered.txt -Raw)`；
- 不想用渲染件也可以直接拿模板 `bot-templates/router/patrol-prompt.txt`，**记得把里面 3 处 `<QUOTA_ROUTER_DIR>` 换成本机克隆目录**；
- `--precheck` 里的 `<本机克隆目录>` 同样要换成真实路径（如 `E:\Code\orca-quota-router`，JSON/命令行里反斜杠请写双反斜杠或改用正斜杠）；
- 首跑 `orca automations run <AUTOMATION_ID>` 应立即在 `1.🛡️` 子聊产出一条 4 行战报：北京时间 + 战报 / Gemini·GPT 余量与动态档位 / **Muse 重置反馈**（读 `muse_reset_status.summary`）/ 全服状态；口径详见 [docs/ROUTER-BOT-GUIDE.md](docs/ROUTER-BOT-GUIDE.md)。

### 第 6 步 ·（可选）接入上游重置监控（如 Muse）

想让「上游 Agent 通知重置」自动驱动冲刺切换与主人推送，按 **[docs/UPSTREAM-RESET-MONITOR.md](docs/UPSTREAM-RESET-MONITOR.md)** 配：Muse → Hub `codex-gemini-reset-forward` → Router 的 30m 收件箱兜底，或外部脚本直调 `reset_signals.py ingest` / `record`。

---

## 常用 CLI 速查

```bash
# 1. 实时只读额度采集（3 源并行）
python collect_quota.py --out out/unified-quota-live.json

# 2. 第一层路由到某 Bot 的固定 0.🧭主控（自动按 5h+周额度切 Neon/Sol 并联动改名）
python dispatch_branch.py --bot MyBot --workspace current --task "<任务描述>"

# 3. 派发第三层 [工作者]（完成后 2 分钟自动关闭归档；返工/追加收尾可 --continue-dispatch 续用原包）
python dispatch_execution.py --choice dsh --task "<任务>" --handoff "<执行步骤>"
python dispatch_execution.py --choice lite --task "<机械任务>" --handoff "<脚本与输出模板>"
python dispatch_execution.py --continue-dispatch <dispatch_id> --task "<返工/追加目标>" --handoff "<补充说明>"

# 4. 单聊探测 / 原地跨 Agent 切换 / 撞限救援
python switch_chat.py inspect --session <session_id>
python switch_chat.py switch --session <session_id> --to sol --text "承接进度继续"
python switch_chat.py rescue --session <session_id>

# 5. 全服在线聊天模型核查与批量切换（0 Token）
python scan_model_chats.py scan --out out/model-chats-live.json
python scan_model_chats.py batch-switch --to gemini --sessions <id1,id2>

# 6. 失败排队消息扫描与 0-Token 清理
python manage_queues.py scan --out out/failed-queues-live.json
python manage_queues.py clear --all-failed

# 7. 全聊天分级水位巡检与换卷
python rollover_analysis.py levels
python rollover_analysis.py auto
python rollover_analysis.py nudge --bot MyBot --layer branch --session <支线会话ID>
python rollover_analysis.py rollover-branch --bot MyBot --session <支线会话ID> --summary-file summary.txt
python rollover_analysis.py rebuild --bot MyBot --summary-file summary.txt
# 两者在旧聊改名归档后默认自动 chat close 收起旧聊天标签页（完整保留历史）；加 --keep-old-open 可跳过

# 8. 30m 全服预检与自动救援
python auto_patrol_rescue.py precheck   # 全绿 exit 1 (0 Token 跳过)；有异常 exit 0
python auto_patrol_rescue.py execute

# 9. Muse 重置信号（5 条判定规则）
python reset_signals.py ingest --text "<Muse 转发正文>"
python reset_signals.py ingest --text-file muse.txt
python reset_signals.py record --provider gpt-sol --kind direct_reset \
  --certainty confirmed_scheduled --time-precision exact \
  --reset-at "2026-12-23 04:00" --event-id reset-watch-161 --summary "已确认直接重置"
python reset_signals.py status          # 活跃冲刺 / 待推送 notify_owner / 最近信号
python reset_signals.py ack-notify --event-id reset-watch-161
python reset_signals.py prune --keep-days 7

# 10. 第三层派发档位：--choice lite / free / auto + --complexity low|medium|high
python dispatch_execution.py --choice auto --complexity high --task "<任务>" --handoff "<方案>"

# 11. 急刹车转向 / 按需轻量只读盲审 @verifier / 显式 effort（Win 事项 433，三项都只能手动或建议触发）
python dispatch_branch.py --bot <Bot名> --task "停手，先补一条关键条件" --steer
python dispatch_review.py --reviewer dsh --task "<验收目标>" --context "<改动文件、测试、验收清单>"
python dispatch_review.py --reviewer lite --task "<验收目标>" --context "<验收清单>"
python dispatch_review.py --mode single --reviewer opus --opus-backend claude --task "<评审目标>"   # 点名 Opus 先问底座：claude|agy
python dispatch_branch.py --bot <Bot名> --task "<任务>" --effort xhigh   # 仅主人手动点名时才允许
```

---

## 第三层自动派发

默认自动派发先检查双窗口和套餐 5h 保护，再用 Orca 只读工作者清单统计各模型的在途任务。单边冲刺优先给冲刺池的第一单，之后向空闲主力分流。双边同时重置按常规评分。常规按周与 5h 的较低余量、任务类型加分和在途数选择。Helium 偏前端/UI/文档，Terra 偏后端/修复/运维/评审，DeepSeek 偏批量。每池软上限默认 1，所有可用池达到软上限时仍派给评分最高的池。

- `execution_routing.concurrency_soft_limits` 按 `helium`、`terra`、`dsh` 配置。 并发数据来自当前执行主机的 Orca 工作清单，探针失败时使用额度和任务类型分数。 额度快照默认最多复用 2 分钟，过期则只读实采。
- `low` 固定走 `free`。启用 `freecode.enabled` 和 `prefer_freecode_first` 后，`medium/high` 且 `--task-kind auto` 保留原 FreeCode 优先及回退顺序。
- `--explain` 输出池级在途数、软上限、额度分、任务类型加分与冲刺加分。

## 二维动态额度预算与 Muse 重置信号

### 1. 二维动态底线（`config.json -> dynamic_budget`）

`compute_dynamic_budget(remaining_percent, reset_at, now, config, sprint_signal=None)` 用「剩余% × 距周重置剩余小时」两个维度算出 `dynamic_floor` 与 `budget_tier`：

| 距周重置 | 动态底线 | 说明 |
| --- | --- | --- |
| `> 48h` | `10.0%` | 刚重置，保守 |
| `24 ~ 48h` | `6.0%` | 常规推进 |
| `12 ~ 24h` | `3.0%` | 临界放低 |
| `<= 12h` | `1.0%` | 冲刺底线（临近自然重置 `<= 18h` 亦用冲刺底线） |

- `budget_tier`：`sprint` / `abundant` / `normal` / `conserve` / `exhausted`。
- **5h > `short_window_min`（2.0%）硬门控不变**，冲刺也不能绕过。
- 无 `reset_at` 时安全回退到静态 `threshold_percent`（10.0%），旧数据/旧测试完全兼容。
- `decide_route(entries, config, now=None, reset_signals=None)` 的返回体附带 `dynamic_budget` 摘要（每通道 `hours_to_reset` / `dynamic_floor` / `budget_tier` / `effective_reset_at` / `sprint_active`）。

### 2. Muse 重置信号 5 条判定规则（`reset_signals.py`）

| # | 信号 | action | 影响 |
| --- | --- | --- | --- |
| 1 | `kind == reset_card`（重置卡 / banked reset / 到期提醒） | `ignore` | 什么都不做 |
| 2 | `certainty == possible` 或 `kind == unknown` | `ignore_keep_plan` | 只落盘留痕，按原计划走 |
| 3 | `direct_reset` + `confirmed_scheduled` + `time_precision == exact` | `reset_at > now` → `sprint`；`now >= reset_at` → `refresh_now` | 提前有效重置时间 + 激活该通道冲刺 |
| 4 | `direct_reset` + `confirmed_scheduled` + `estimated / none` | `notify_owner` | `needs_owner_push=True`，推主人拍板，不自动冲刺 |
| 5 | `direct_reset` + `completed` | `refresh_now` | 终结该通道所有活跃冲刺信号并强刷实时额度 |

- 存储：`out/reset-signals.json`（运行态文件，不入库）。
- 事件去重：按 `event_id`（如 `reset-watch-161`）；同一事件从 `possible` / `estimated` 升级到 `exact` / `completed` 会覆盖更新，同级或更低状态才被去重忽略。
- `ingest` 兼容 Muse 转发中文原文：`直接重置` / `重置卡` / 类型未说明、`已重置` / `已确认预告` / `可能重置（未确认落地）`、`Codex/GPT` vs `Gemini`、`精确时间：YYYY-MM-DD HH:MM 北京时间`（`+08:00` 自动转 UTC ISO）、`约 / 估算` vs `未给具体时间` / `原文未给重置时间`、`reset-watch-<ID>`。
- **上游 Agent 接入指南**：给 Muse / 云端 Agent 直接复制用的配置说明模板、4 条可照抄的标准消息示例、时间三档与状态升级规则、两种接入方式（中转 thread `handoff` 直转 `bot:Router` + 15m 巡查 0-Token 收件箱兜底 / 外部脚本 Webhook 直调 `ingest`·`record`）见 **[docs/UPSTREAM-RESET-MONITOR.md](docs/UPSTREAM-RESET-MONITOR.md)**。

### 3. 联动

- `collect_quota.py` 默认读 `out/reset-signals.json` 传给 `decide_route()`，并把每次采集的周余量写入 `out/last-quota-snapshot.json`：某通道周余量单次突增 `>= 15%`（`surge_reset_delta_percent`）即判定手动用了重置卡/发生重置，输出 `quota_surges: [...]`。
- `auto_patrol_rescue.py`：
  - 检测到 `quota_surges` → 立刻清掉对应 provider 相关会话在救援状态文件里的冷却时间戳；
  - `routing.dynamic_budget.sprint_active == True` → 把空闲、且不在冲刺目标家族的固定 `0.🧭主控` 分析聊原地切到 `sol` / `neon`，切换前家族记在状态文件 `sprint_switched`；冲刺结束、常规主力换回另一通道后自动原地切回并清空；
  - 存在未 ack 的 `notify_owner` 信号 → 进入 `needs_owner_items`（`precheck` exit 0 唤醒 Router 建 `Needs you` 卡，附「立刻切 Sol/Neon 冲刺」与「按原计划等待」两个选项）；
  - **作息感知双阶段冲刺提醒（`premium_upgrade_policy.reminder_schedule`）**：`mode=suggest` 下按 **`T-24h`（18~28h）** 与 **`T-12h`（4~18h）** 两阶段各弹 1 次 `Needs you`（去重键按阶段独立）；静默作息时段 **`23:00–08:30`（`Asia/Shanghai`）** 暂不弹卡（顺延至醒来后评估）；距重置 **`< 4h`** 直接跳过，不再马后炮打扰。
  - `reset_card` 与 `possible` 信号**绝不**触发 `precheck` exit 0，保持全绿 0 Token 跳过。
- **15m 巡查 0-Token 收件箱兜底**：`run_patrol_scan()` 先把 `reset_signals.sync_from_orca_inbox()` 跑在 `collect_quota` 之前 —— 调 `orca orchestration inbox --full --json --limit 50`（`config.json -> reset_signals.inbox_thread`，默认 `codex-gemini-reset-forward`；inbox 不可用时平滑降级不阻断主巡查），只把正文含 `reset-watch-<ID>` 的真实 Muse 重置事件按消息时间顺序 `ingest` 进 `out/reset-signals.json`（同一个 `event_id` 幂等、状态升级覆盖）。`转发格式` / `对齐补充` / `纳入…口径` / `回执确认` 这类规则对齐帖一律忽略（`#161/#163/#166` 不会误入库）。巡查结果新增结构化 `muse_reset_status`：`inbox_checked` / `inbox_matched` / `newly_ingested` / `active_sprints` / `pending_owner_notifications` / `recent_signals_24h` / `has_reset_feedback` / 中文 `summary`（活跃冲刺标出模型、北京时间与事件 ID；重置卡或可能重置只记 `has_reset_feedback` 保持 `precheck` 全绿；精确时间直接重置/已重置落地立刻驱动随后的 `collect_quota.py` 刷新进冲刺或恢复）。

---

## 全聊天分级换卷 + precheck 硬化

### 1. 动态发现与全聊天分级（`rollover_analysis.py`）

- `collect_context_levels()` 用 `orca bot list --json` 动态枚举全服 Bot（与 `config.json` 的 `analysis_chats` / `three_layer_exempt_bots` 取并集；命令失败回退 config 列表），新建 Bot 自动纳入。
- 每个 Bot 的全部聊天都会测水位，排除 `Home`、固定 `0.🧭主控`、`归档·` 旧聊、`[工作者]` 临时子聊、已关闭聊天与 `config.json -> rollover_exempt_sessions`：

| role | 识别方式 | warn / max | auto 行为 |
| --- | --- | --- | --- |
| `automation_bound` | `orca automations list --json` 里 `bot.chat.sessionId` 绑定的固定子聊 | `automation_rollover`: 80 条/12 万字 · 120 条/18 万字 | **绝不自动新建换卷（防断绑）**，超硬线输出 `action: warn_automation_migrate` |
| `branch` | 其余普通支线长聊 | `branch_rollover`: 60 条/8 万字 · 100 条/14 万字 | 超硬线且空闲时向该 Bot Home 发支线换卷 nudge |

- `rollover-branch --bot <Bot> --session <id> --summary-file <file>`：摘要落盘 `memory/branch-handover-<slug>-YYYY-MM-DD.md` → 原聊改名 `归档·<原标题>（MM-DD）` → 调 `continue_branch.py --mode new-branch` 同名新开并把摘要喂给新聊 → 自动 `chat close` 从侧边栏收起旧标签页（完整保留历史，`--keep-old-open` 跳过）。
- `rebuild` / `rollover-branch` 的旧聊自动关闭：`close_archived_chat(session_id, config)` 优先探测官方 `orca chat close`（上游合入后自动走官方），否则复用 `switch_chat.resolve_chat_model_cli` 解析的 PR #67731 旁路 CLI 执行 `chat close --session <id> --json`；CLI 不可用或执行失败一律返回 `{"ok": false, "skipped": ..., "error": ...}` 平滑降级，**绝不阻塞换卷主流程**；成功结果写入返回 JSON 的 `old_chat_close` 字段。旧聊只是从侧边栏收起，聊天历史完整保留（历史列表 / `orca bot chats open` 可找回）。
- Home 换卷 nudge 明确要求把 `memory/handover-YYYY-MM-DD.md` 路径与核心未完事项**置顶写入 `MEMORY.md`**，新卷第一轮即可读回旧上下文。
- 性能：bot 元数据 6 并发 + 全部会话 16 并发测量，并用 `out/rollover-levels-cache.json` 按 `lastActivityAt` 复用未变化聊天的计数（冷跑约 33s，热跑约 3s）。

### 2. Orca/AGY 二进制解析（`quota_router.py`）

- `resolve_orca_bin()`：`ORCA_BIN` → `shutil.which("orca")` → 常见安装路径（`%LOCALAPPDATA%\Programs\Orca\resources\bin\orca.exe`）→ 字面量 `"orca"` 兜底。
- `resolve_agy_bin()`：`AGY_BIN` → `shutil.which`（`agy` / `agy.cmd` / `agy.exe`）→ `%LOCALAPPDATA%\agy\bin\agy.exe` 等常见路径 → `"agy"` 兜底。
- 全仓所有 `subprocess` 的 `orca` / `agy` 调用都改用解析结果，避免 Orca 调度器（`--precheck`）环境 PATH 里没有 `orca.exe` 时一路 `FileNotFoundError`。

### 3. `precheck` 不再假装「全绿」

- `auto_patrol_rescue.py precheck` 顶层 `try/except`：扫描自身抛错时写 `out/patrol-precheck-error.json` 并返回 **exit 0**（唤醒巡查向 Router Home 静默交接自修）；只有扫描真正成功且 `should_wake == False` 才返回 `exit 1`（0 Token 跳过），成功时清掉历史错误文件。
- 巡查另加两项只读本地状态文件的兜底：`out/auto-rollover-state.json` 超过 6 小时未更新 → `auto_rollover_stalled`；自动化固定子聊超硬线 → `automation_chat_needs_migration`。

### 4. nudge 的发送身份（`--from`）与静默收尾

- 插件后台（`worker.mjs`）没有 `ORCA_AGENT_SESSION_ID` / `ORCA_TERMINAL_HANDLE`，`orca orchestration send` 不显式给 `--from` 会报 `no_active_sender_terminal`。
- `nudge_bot_rollover()` 在无 orchestration 身份时传 `--from bot:<sender_bot>`（`config.auto_rollover.sender_bot`，默认 `Router`；环境变量 `QUOTA_ROUTER_SENDER_BOT` 覆盖），有 session env 时不传；Orca 目前拒收 `--from orca_session_id:<chat>`（`session_caller_chat_not_declarable`），而 `bot:` 发件人没有回执终端（业务 Bot 的 `orca orchestration reply` 会报 `terminal_not_found`）。
- 因此三类换卷 nudge 正文（`home` / `analysis` / `branch`）统一写明：本提醒来自插件后台 headless 发件人、**请勿调用 `orca orchestration reply`**（只会报 `terminal_not_found`），直接按 SOP 完成换卷后**最终回复 `NO_REPLY`** 静默收尾，仅当换卷失败或存在待拍板阻塞项时才在主聊天提醒主人。

### 5. wb2api 积分显示 + `GPT 距重置` 修复

- `config.json -> wb2api`（`enabled` / `ssh_host` / `ssh_connect_timeout_seconds` / `config_path` / `overview_url`）；`collect_quota.py` 在启用且 `ssh_host` 非空时把 wb2api 采集并进线程池，并行跑 `ssh … sudo -n python3 -c <base64 聚合脚本>`（远端读 `config_path` 的 `api_key` → 调 `overview_url` → **只回传脱敏汇总数字**，绝不回传 `api_key`/`nickname`/`uid`），`quota_router.summarize_wb2api_overview()` 纯聚合 `credits_remaining / credits_total / remaining_percent / total_accounts / healthy_accounts / cooling_accounts / disabled_accounts / sticky_sessions`（禁用账号不计入），写进 `unified-quota-live.json` 顶层 `wb2api`；未启用 / 失败绝不影响 Gemini·GPT 路由决策。
- 插件面板在 `GPT · 周` 行正下方新增同风格 `wb2api · 积分` 行（副标题 `可用 36/43 · 冷却 5 · 禁用 2（不含已禁用）`，右侧 `23,532 / 111,956` + 百分比，`< 15%` 警告色），未启用时不占版面。
- ssh 源加固：`collect_quota.py` 调 `ssh` 时若 `~/.ssh/config` 存在就显式带 `-F`（部分 Windows 服务 / Electron 子进程环境下 HOME 与交互 shell 不同，找不到 config 会秒退 255）；`magpie.quota` 与 `wb2api.overview` 首次 `exit_code=255` 或超时后隔 `0.8s` 自动重试一次（源记录多一个 `attempts`）；ssh 传输层失败时把 stderr 归一成白名单短类别追加进 `error`（`hostname_unresolved` / `connection_refused` / `connection_timed_out` / `permission_denied` / `network_unreachable` / `host_key_unverified` / `ssh_failed`），绝不回显主机名 / IP / 用户名 / 密钥。
- 面板占位兜底：`wb2api · 积分` 行不再绑死在 `gpt-sol` 条目上——`entries` 循环结束后仍有兜底渲染；`magpie.quota` 明确失败且本轮没有 gpt-sol 条目时渲染 `GPT · 周（拉取失败）` 占位行（副标题显示错误类别，如 `magpie.quota 失败 · exit_code=255:hostname_unresolved`）。状态栏同步区分 `GPT: 拉取失败`（warning，tooltip 带错误原因）与 `GPT: 待刷新`，不再笼统误报。
- 额度行常驻 + 上次读数：`GPT · 周` 与 `wb2api · 积分` 两行在任何状态下都渲染在 QUOTA 卡片里——`collect_quota.py` 在 `last-quota-snapshot.json` 里缓存 `last_known`（最近一次成功的 `gpt-sol` 周读数与 `wb2api` 聚合读数，各带 `captured_at`），失败轮把上次数值挂到 `unified-quota-live.json` 顶层 `last_known` 与失败 `wb2api.last_known`（`status=error` / `warnings` 保持不变），面板据此显示「GPT · 周（拉取失败）· 上次 6%」「wb2api · 不可用（…）· 上次 28,134 / 116,072（24.2%）」，未加载时显示「待刷新」，只有禁用且无历史才不占版面；状态栏失败时显示 `GPT: 上次 6%（拉取失败）`（warning，tooltip 带错误类别）。
- 插件内 ssh 秒退 255 的根因：Orca 插件 worker 的 Electron 风格 env 缺 `PROGRAMDATA`（Windows OpenSSH 必需，少了会 ~12ms 退出 255 且 stderr 全空）；`worker.mjs -> ensureWindowsEnv()` 与 `collect_quota._ssh_subprocess_env()` 两侧按 `SystemDrive` / `USERPROFILE` 补齐 `PROGRAMDATA / SystemRoot / WINDIR / ComSpec / SYSTEMDRIVE / USERPROFILE / HOME`，已有变量一律不覆盖。
- 原子写 + 快照兜底：`collect_quota.py` 写 `--out` 与 `out/last-quota-snapshot.json` 一律走 `_atomic_write_text()`（同目录临时文件 + `os.replace`），并发读者不会读到半截 JSON；`worker.mjs -> loadState()` 缓存 `lastValidQuota`，`QUOTA_OUT` 读失败时依次回退内存上次成功配额 → `out/last-quota-snapshot.json`（`restored_from_snapshot=true` + `generated_at`），面板显示「（历史快照）· 显示上次成功快照 · 等待下次刷新」而不是「暂无快照」；`state.quotaOrigin` 记录 `live / memory / snapshot / none`。
- 顺修 `GPT 距重置 —`：`decide_route()` 在 Neon 命中/冲刺分支里也把「有读数的 Sol 候选里最优一条」传给 `_dynamic_summary()`，`dynamic_budget['gpt-sol']` 的 `hours_to_reset` / `effective_reset_at` 不再为空。

### 6. 尾部 `kind == "error"` 实读：补齐 429 / `code:6004` 漏报盲区（`supervise_bots.py`）

- **盲区根因**：Orca 的红色错误框在底层只存为 `orca agent read <sid> --limit 4 --json` 里的 `{"kind": "error", "text": "429: ..."}`，**不会写进 `orca bot chats --json` 的 `lastSaid`** —— `lastSaid` 仍保留上一轮成功的旧回复（常常还带 `— 执行端：`，直接命中 `COMPLETED_REPORT_RE` 返回 `False`）。只靠 `lastSaid` / `lastAsked` 的巡查因此把 `429` / `code:6004` / `503` / `rate_limit_error` / `usage limit` / `ENOENT` 整类漏报（真实事故：某 Bot Home 16:00 撞 wb2api 429 卡死 1h48m，期间 4 轮巡查全部报 `ALL_CLEAN`）。
- **`check_trailing_error(chat_id, ...)`**：对全服所有非关闭、`max_age_hours`（默认 6h）内活跃的聊天（实测约 29 条）用 `ThreadPoolExecutor(max_workers=8)` 并行 `orca agent read <chat_id> --limit 4 --json`（`reader` 可注入/mock）；命中后产出 `kind = model_or_quota_failure` + `error_source = "trailing_error_entry"` + `snippet = error.text[:260]`，**无论 `lastSaid` 是什么（带 `— 执行端：` 也不拦截）**。
- **判定逻辑**：从最新条目往前扫（跳过 `tool` 与空文本）：停在 `kind == "error"` → 真实失败；中途遇到带文本的 `role == "assistant"` → 干净成功、不误报（用户发「继续」并已拿到新回复即恢复，尾部不再是 `error`）；`state == "working"`（正在重试）→ 只记 `trailing_error_check.retrying` / `summary.trailing_error_retrying`，**不判失败、不误打断**。
- **缓存**：`out/supervise-tail-cache.json` 按 `session_id + lastActivityAt` 缓存未变动聊天（仅首次扫码或 `lastActivityAt` 变更才重新 `orca agent read`），原子写入（`tmp + os.replace`）；热跑尾部检测约 0.6s，冷跑 27 条约 11s，不拖慢 30m `--precheck`。
- **`FAILURE_RE` 扩展**：新增 `code":6004`、`超出频率限制`、`soft_rate`、`503 UNAVAILABLE`、`rate_limit_error` 等真实报错特征；同时给 `COMPLETED_REPORT_RE` 补 `已自愈 / 已处理完 / 不用换卷`，避免「已自愈汇报正文引用 503 UNAVAILABLE」被误伤。
- **巡查归类（`auto_patrol_rescue.py`）**：`error_source == "trailing_error_entry"` 的 Gemini / GPT 撞限仍走原有规则内原地互切；`dsh / wb2api` 429（`code:6004` / `rate_limit_error`）及其他未约定模型 → 新类别 `trailing_error_needs_owner` 进 `needs_owner_items`，第一时间唤醒 15m 巡查建 `Needs you` 卡片（绝不再静默漏报）。
- CLI：`supervise_bots.py --no-tail-check` 可关掉尾部实读，`--tail-cache <path>` 可改缓存位置。

### 7. Antigravity Cloud Code 瞬时 503 识别 + 通用两级轻兜底（`supervise_bots.py` + `auto_patrol_rescue.py`）

- **漏报根因**：Antigravity Cloud Code 瞬时 503 时，AGY 把错误写成一条**普通 `assistant` 消息**：`⚠ failed to construct executor: unknown model key MODEL_PLACEHOLDER_M532: model not found`，Orca 记为 `completed (error: null)`、**不生成 `kind == "error"`**；`FAILURE_RE` / `HARD_SYSTEM_ERROR_RE` / `check_trailing_error()` 原先都没覆盖该模式，15m 巡查连续漏报。
- **精准识别（`supervise_bots.py`）**：`HARD_SYSTEM_ERROR_RE` 新增 `^\s*(?:⚠\s*)?failed to construct executor\b` 与 `^\s*(?:⚠\s*)?unknown model key\s+MODEL_PLACEHOLDER_[A-Za-z0-9_]+`；`FAILURE_RE` 新增 `failed to construct executor|unknown model key\s+MODEL_PLACEHOLDER_[A-Za-z0-9_]+`；新增 `is_agy_transient_model_key_error(text)`（同时含 `failed to construct executor` 与 `unknown model key` / `MODEL_PLACEHOLDER_`）。
- **尾部实读升级（`check_trailing_error` / `analyze_tail_entries`）**：除尾部 `kind == "error"` 外，若最后一条有效条目是 `kind == "message"` + `role == "assistant"` 且正文**直接命中** `HARD_SYSTEM_ERROR_RE`、且**不**命中 `COMPLETED_REPORT_RE`，同样判尾部失败：`error_source = "trailing_hard_error_message"`、AGY 503 模式标 `failure_subtype = "agy_transient_model_key"`，并保留 `last_activity_at` 供 2 分钟最小间隔判断；`is_real_failure_chat()` 对 `lastSaid` 以硬错误开头同样返回 `True`；`summary` 新增 `trailing_hard_error_message_failures` / `agy_transient_model_key_failures`。正常复盘/汇报正文引用该字符串（含 `已修复 / 已恢复 / — 执行端：`）**绝不误报**。
- **通用两级轻兜底（`auto_patrol_rescue.py`）**：
  - **防重推门控**：该 `session_id` 绑定在 `orca automations list --json` 的启用定时任务且 `nextRunAt <= 30 分钟` → 跳过原地补推，记 `skipped_soon_automation_retry`（既覆盖每日定时窗又全服通用，避免刚推完马上撞正点定时双跑）；聊天 `busy` 或距 `lastActivityAt < 120s` → 本轮静默等待下一轮巡查。
  - **第 1 级（原地轻试 1 次，不切模型）**：`quota.sources` 里 `agy.usage` 已恢复 `ok == True` + 距上次活动 `>= 120s` + `agy_503_retries` 最近 2h 内未轻试过 → 归 `auto_retryable`（计入 `has_action` / `should_wake`）；`execute` 调 `orca agent send <session_id> "上一轮因 Antigravity Cloud Code 瞬时 503（unknown model key）中断，现服务已恢复，请承接上一条待办继续执行。" --json`，写 `agy_503_retries[session_id]` 到 `out/auto-rescue-state.json`，输出进 `retried`；发送失败 → `agy_503_retry_failed` 进 `needs_owner_items`。
  - **第 2 级（轻试已用过仍再败 / `agy.usage` 仍失败）**：`gpt-sol`（Pro）可用（周余量高于动态底线且 `5h > 2%`）→ 归 `auto_switchable` 原地切 `sol`；`gpt-sol` 不可用 → `needs_owner_items` 的 `agy_503_no_fallback`，唤醒建 `Needs you` 请主人拍板。**绝不切 AGY 账号**（同一生态同吃 503）。
- **单测**：`test_supervise_bots.py` 5 条 + `test_auto_patrol_rescue.py` 9 条 = 14 条新增（100% 检出、汇报正文提及 `MODEL_PLACEHOLDER_*` 绝不误报（含不带 `已修复/— 执行端：` 关键词的纯正文）、两级兜底、自动化 `<=30m` 门控、`execute_patrol` 真发 `orca agent send` 并落盘冷却）；全量 `pytest` 234 passed。

---

## 0-Token 工作者看门狗 + 按需 `@verifier` 盲审 + 省流定档（v3.9 · Win 事项 433 方案 1+2+3）


### 方案 1 · 0-Token 停滞/弹窗看门狗 `@monitor` + `dispatch_branch.py --steer`

- **可配参数（`config.json -> worker_monitor`）**：`{"enabled": true, "stalled_minutes": 25}`（默认 25 分钟，硬夹在 `20~30` 分钟之间）。
- **纯确定性扫描 `auto_patrol_rescue.scan_stalled_workers(config, agents_payload=None, workers_payload=None, now_ms=None)`**（payload 可注入单测、orca 命令失败只记 `errors` 平滑降级不阻断主巡查）：
  - 输入：`orca agent list --json`（`state` / `updatedAt` / `kind` / `title` / `workspace`）+ `orca orchestration worker-list --json`，并对活跃/非终态 dispatch 按需 `orca orchestration worker-show --dispatch <id> --json` 看 `waitingOnHuman`（终态 dispatch 一律不查，省调用）。
  - **规则 A（等人工弹窗，立刻告警）**：任意在途 worker / agent `waitingOnHuman == True`（或 `"yes"`）或 `state ∈ {blocked, waiting_permission}` → **立刻**进 `needs_owner_items`（`category = worker_waiting_human`），**不等待 25 分钟**。
  - **规则 B（静默停滞，`>= stalled_minutes` 告警）**：`state == working` 的第三层工作者 / 子会话 `updatedAt` 距当前 `>= 25m` 无任何活动推进 → `category = worker_stalled`（写明 Bot/workspace、session/dispatch、标题与已停滞分钟数）。
  - 正常活跃 / 空闲 / 已完成工作者零误报；`run_patrol_scan()` 在巡查 JSON 输出中附 `worker_monitor_summary`（`checked` / `waiting_human_count` / `stalled_count`）并进 `summary` 与 `has_action`，全绿仍 `precheck exit 1`。
- **轻量 `dispatch_branch.py --steer`**（默认 `False`）：仅当复用已有固定 `0.🧭主控`（`existing_session`）且**无需切模型**时生效 —— 原生 `orca orchestration send --to bot:<Bot> --chat <sid> --type handoff ...` 追加 `--interrupt`，回退 `orca agent send <sid> <prompt> --json` 追加 `--now`；输出 JSON 带 `"steered": bool(args.steer)`。**`--steer` 只用于对正在运行的第二层 `0.🧭主控` 急刹车/急补关键条件；不要指望对 `dsh` 第三层工人使用 `--interrupt`（实测对 dsh 工人无效）。**

### 方案 2 · 按需轻量 `@verifier` 盲审（`dispatch_review.py --reviewer dsh|lite`）

```powershell
python dispatch_review.py --reviewer dsh  --task "<验收目标>" --context "<改动文件、测试与验收清单>"
python dispatch_review.py --reviewer lite --task "<验收目标>" --context "<验收清单>"
```

- `--reviewer dsh` → 1 个只读盲审第三层 `[工作者]`（`dsh / nas/group/deepseek-v4-1-flash / high`）；`--reviewer lite` → 1 个免费只读盲审第三层 `[工作者]`（`dsh / nas/group/lite / high`，4 免费 NIM + Flash 兜底）；agent/model/effort 读 `config.diy.layers.execution.choices`，缺省落回硬编码兜底。
- **盲审 spec 硬要求**：**严格只读盲审**（不修改业务代码、不 git 提交、不碰线上）、**不继承作者偏见**（只认真实 `git diff` / 改动文件与自己复跑的命令输出）、复跑指定验证命令、逐条对照验收清单核查并输出结构化 `VERDICT: PASS | FAIL` + 缺陷清单，完成后 2 分钟自动关闭归档；输出 JSON 标 `trigger = explicit_manual`。
- **不动 `dispatch_execution.py`**（绝不做自动阻塞式会审）；原有 `--mode bilateral|trilateral|single`（Carbon / Astra / Opus）逻辑 100% 向后兼容（无需 `--mode` 的盲审与需要 `--mode` 的会审互不干扰）。


### 方案 3 · 按额度档位调整 effort

- `branch_spec(route, config, *, budget_tier=None, effort_override=None, is_new_chat=False)` 保持元组返回向后兼容；`branch_spec_detail()` 额外给出 `effort_source` 与 `conserve_downgraded_effort`。
- `switch_chat.py switch --effort` 支持显式 `xhigh` 覆盖（仅手动调用生效，绝不自动触发）。

---

## 可选扩展：Windows 本机 FreeCode 桌面 relay 桥（默认关闭）

> ⚠️ **可选高级扩展**：仅限 Windows 本机装有 FreeCode 桌面端且自建本地 Magpie 网关的高级用户。
> 开源模板 `config.example.json` 默认关闭（`freecode.enabled: false`、`execution_routing.prefer_freecode_first: false`），开箱用户无需安装。

> ⚠️ **只能建在 Windows 本机 Magpie（`127.0.0.1:<LOCAL_MAGPIE_PORT>`），不能在上游网关（`<UPSTREAM_MAGPIE_HOST>:<PORT>`）新建** ——
> FreeCode 腿依赖本机 FreeCode 桌面客户端（`freecode.exe` 的 local relay），远端主机没有该客户端，建了也是 not served / 403。

- 示例组成：`freecode-desktop/deepseek-4.1-flash`（本机 `127.0.0.1:18080` 桥 → FreeCode 桌面 relay，端口可通过 `FREECODE_BRIDGE_PORT` 覆盖）→ `nas/group/deepseek-v4-1-flash`（上游 Magpie → `wb2api` 兜底）。
- 桌面 relay 只讲 Anthropic `/v1/messages` 且要引擎身份头（`user-agent: opencode/latest/<ver>/desktop` + `x-freecode-conversation*`）→ 本机可起回环小桥 `docs/win-freecode-bridge/freecode_desktop_bridge.py`（`relayOrigin/relayKey` 按 `opencode.json` mtime 现读，重启换端口/key 免改配置）。
- 如需在生产配置启用，请手动将 `config.json` 中 `freecode.enabled` 设为 `true`，并将 `freecode.plugin_dir` 设为本机 `dsh-freecode-connect` 插件目录（或通过环境变量 `FREECODE_PLUGIN_DIR` 传入）。
- 建组 CLI、依赖链、验证与回滚见 [docs/WIN-LOCAL-FREECODE-GROUP.md](docs/WIN-LOCAL-FREECODE-GROUP.md)。

---

## 工程护栏与编排规范（棘轮 / 并行轻审 / Worktree 冷静期）

- **1 秒自动棘轮验收**：每次推送 GitHub 前先运行 `python scripts/ratchet_check.py`（零第三方依赖、纯标准库；支持 `--repo <dir>` 与 `--json`），自动校验 4 项硬指标：
  1. **隐私泄漏扫描**：全量 git 跟踪文件禁含本机真实路径、内网 IP、私人端口、私人主机/账号、非 `example` 邮箱与 API Key/Token；
  2. **主 CLI `--help` 冒烟**：并发实跑 8 个主 CLI `--help` 确保全部 `exit 0`；
  3. **GBK 默认编码安全**：`PYTHONIOENCODING=gbk` 下校验 `configure_router.py --help` 与 `detect-env` 无 `UnicodeEncodeError`；
  4. **`config.example.json` 开箱默认安全**：确认 `freecode.enabled: false`、`prefer_freecode_first: false`、`redirect_dsh_to_helium: false`、`sol.quota_source: "orca"` 且 L1/L3 默认模型不含私有组名。
- **并发 ≤3 轨 + 公共出口串行合入**：按文件依赖拆小 PR，互不撞文件并发 **≤3 轨**；公共入口/导出文件统一最后串行合入。
- **轻审与 CI 并行**：小改动（`<=8` 文件）主控直接审 Diff（0 冷启动）；中等 PR 推 Draft PR 跑云端 CI 同时并发起轻量只读 Diff 审（`dispatch_review.py --reviewer dsh|free`，**严禁重跑全仓测试**，必要时仅跑 `<=10s` 单点冒烟）。
- **PR 临时 Worktree 24h 冷静期**（仅针对代码仓独立 git worktree PR 临时树）：手动树（`main`、常驻树、探索树）永久受保护，Bot 绝不自动删；自动建的 PR 临时 worktree 合入 `main` 后默认留 **24 小时冷静期**，满 24h 确认 `MERGED`、工作区干净且无活跃终端再清。Bot 任务 `[工作者]` 会话仍保持干完 **2 分钟自动关闭归档**。

---

## 安全与隐私原则

- 仓库中**绝不含**真实邮箱、密码、Token、Cookie、`.env`、私钥、真实账号 UUID 或生产环境 `config.json`。
- `collect_quota.py` 为纯只读采集器：不切账号、不写上游配置、不复制 `holds`/费用明细/邮箱字段。
- 所有离线测试基于 `fixtures/` 脱敏夹具运行，无需连接外网或本机 Orca 守护进程即可通过全量单测。

## 延伸阅读

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — v3 三层架构、5h/周双窗口决策、换卷引擎与防误报设计
- [docs/ROUTER-BOT-GUIDE.md](docs/ROUTER-BOT-GUIDE.md) — Router 监督 Bot 的完整落地方式
- [docs/SIDECAR-CLI.md](docs/SIDECAR-CLI.md) — 原地切模型、清队列与停对话旁路 CLI 说明
- [docs/COST-OPTIMIZATION.md](docs/COST-OPTIMIZATION.md) — 动脑/机械分离 + `group/lite` 免费池 + `--precheck` 降本指南
- [docs/UPSTREAM-RESET-MONITOR.md](docs/UPSTREAM-RESET-MONITOR.md) — 上游重置监控（Muse / 外部 Agent）配置与接入指南：消息模板、时间三档、状态升级与两种接入方式
- [docs/WIN-LOCAL-FREECODE-GROUP.md](docs/WIN-LOCAL-FREECODE-GROUP.md) — 可选扩展：Windows 本机 FreeCode 桌面 relay 桥接入说明（默认关闭）

### 执行与推理强度规则

- 付费增强功能（如 `@verifier` 盲审）仅在主人明确点名时运行；高风险任务可建议主人使用。`dispatch_execution.py` 不自动阻塞式会审。付费模型的 `xhigh` 仅显式指定；生产 `out/unified-quota-live.json` 不得被测试修改。

- **Opus 仅限第二层**：AGY Opus 5.5、Claude Code Opus 5.6 / Fable 只做设计、方案评审、建议与验收，严禁直接改代码、改 UI 或跑测试；实际写码、页面修改与测试交第三层 Helium / Terra / DeepSeek。
- **同仓串行与自愈重派**：并行写码只用于不同仓库或独立 worktree；同一 git 工作区默认串行。第三层因并发占仓或瞬时抖动 outcome=failed 时，上层等待前置任务结束后自动重派一次，再失败才上报主人。
- **自适应 effort**：L1 稳态 medium；L2 实时额度 sprint/abundant 为 high、normal/conserve 为 medium（默认 low 保留 low），仅空闲同底座原地调整；L3 付费 Helium/Terra/DeepSeek 按 complexity medium/low→medium、high→high，不自动选 xhigh，free 默认 xhigh，不支持则降 high；底座不支持的强度按其支持列表适配。显式 effort 优先。

可选专项底座：`pi` 可用于自定义专项网关链路，`opencode` 可用于第三方 CLI 包装。两者默认仅主人显式指定（`owner_specified_only`），不进入自动主力池；可按需配置 `special_workers` 或使用 `apply-onboarding --add-choice` 显式扩展，并确保不设为自动默认。`onboarding-plan` 的 `optional_special_agents` 展示已探测的扩展底座；Grok 优先用于搜索，写码仅手动。


## 派单与跨 Bot 协作防添油加醋铁律

向上、向下及跨 Bot 派单时，原样转达主人原话、适用 SKILL.md 路径与硬边界；使用 `--owner-verbatim` 传递原文，不得添油加醋或放大解读。适用工作区/Bot 的 SKILL.md 优先于派单口头转述；禁止把局部 Case 或与 Skill 重叠的规则写入 MEMORY.md。

## 15 分钟巡查的失败 Worker 交接与最终冲刺

`auto_patrol_rescue.py precheck` 每 15 分钟只读发现失败 Worker。首次失败时由 `execute` 按 Orca worktree/folder ID 与 Bot 清单、主控注册表核对归属，以 `handoff` 唤醒唯一所属 Bot 的 L1 Home，并按 dispatch 记录交接。归属不明、交接失败和脚本错误进入 `internal_faults`，静默 handoff 到 Router Home 自修。仅救援确认仍受外部条件阻塞时建去重的 `Needs you`，确认卡片成功后用 `ack-failed-worker --dispatch <id>` 留痕。停滞 Worker 自动刹车续跑，等审批弹窗立即升级。

T-6h 和 T-3h 按底座独立复检，20x/5x 的主控通过周余量及 5h 硬门控且空闲时同底座原地升 Astra/Carbon。各底座重置落地后独立回落 Sol/Neon。standard 禁升顶配，已在目标模型的主控不重复切换。

## 每周日 20:00 全服记忆洁净巡检（自主无损瘦身）

超 3 KB / 40 行或发现与 Skill 重叠时，先原样归档完整 MEMORY.md 到各自的 `memory/archive-memory-YYYY-MM-DD.md`，核验 SHA256，再以 UTF-8 Python 调用 `orca bot memory forget --bot <name> --fact <完整原行> --json` 保留长期定案及归档指针。复跑预检，exit 1 后在巡查子聊报告前后差异。仅瘦身失败、遇到真实规则冲突或复检仍有异常时建 `Needs you`。周检同时使用 `--check-orca-settings` 检测 SOUL/SKILL 受管设定漂移和 AGENTS 引用缺失，发现受管漂移运行安装器并二次验证零变更。详见巡查模板 `templates/memory-hygiene-automation-prompt.md`。
