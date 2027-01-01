---
name: quota-router-supervisor
description: 监督所有 Orca Bot 的 v4 三层额度路由、双常驻底座主控（`💎agy主控` / `🧭gpt主控`）、三主力 `[工作者]`（`Helium` + `Terra` + `DeepSeek`）、二维动态底线与 5h/周双窗口门控、Muse 重置信号冲刺、15m 0-Token 自动巡查救援、全服模型切换、失败排队清理、全聊天分级防膨胀换卷与插件/技能一致性。
---

# Quota Router Supervisor (v4)

15m 巡查自动发现非豁免且未暂停的新 Bot，补齐受管技能及本机启用的 `💎agy主控` / `🧭gpt主控`；失败冷却并交 Router 自修。

## AI 零提醒一键接入 / 升级施工单（Zero-Nudge Bootstrap Protocol）

新装或升级须补齐：建立 1.🛡️ 与 2.🧹 两条自动化；首次对全部超 3KB/40 行或与 Skill 重叠的 Bot 先按字节归档并核验 SHA256，再无损瘦身；确认套餐后运行 `python configure_router.py apply-onboarding --neon-tier <tier>` 与 `python configure_router.py doctor --fix-safe`。完工硬门禁：`python configure_router.py doctor --strict` 返回 exit 0 且 `needs_action_count == 0` 才允许向主人报完工。

1. 自动运行 `python configure_router.py onboarding-plan --json` 与 `python configure_router.py doctor --json`，核对本机实际底座、额度来源及套餐，严禁盲套作者的 Magpie 或 20x 配置。
2. 合并两份结果与六项缺口为唯一一次确认清单给主人。
3. 确认后一次性补齐环境与额度、豁免清理、双底座分析聊、Router 自动化、记忆卫生、插件与技能六项，复跑 `python configure_router.py doctor --strict` 全绿后才报完工；不可验证或有缺口须如实报告。

这是 Router Bot 的专用技能。负责全机 Bot 额度巡查、15 分钟自动救援与 `Needs you` 异常上报、二维动态底线与冲刺路由、Muse 重置信号入库判定、固定第二层分析聊原地切换与全聊天分级防膨胀换卷、全服模型盘点/批量切换、失败排队清理与路由资产维护，不替代业务 Bot 执行具体业务任务。

## 1. v3 三层分工与豁免边界

- **v4 三层闭环架构**：**`Leader`（Helium） → 双常驻底座 `Analyze`（固定纯名 `💎agy主控` + `🧭gpt主控`，不带模型后缀，批量升配 Astra/Carbon 按底座原地切模型不改名；`dispatch_branch.py --vendor auto|agy|codex [--task-kind auto|planning|architecture|security|design|review|backend|debug|fix|coding]`，注册在 `analysis_chats_by_vendor[bot][vendor]`，兼容旧 `analysis_chats[bot]`；`--vendor auto` 优先遵循显式/冲刺路由，双路均可用且非冲刺期按 `--task-kind` 自动分流并做双边 `5h` 削峰，`standard` `$20+$20` 档软底线 `20%`、`5x`/`20x` 为 `10%`，触发时记 `rebalanced_by_5h: true`；15m 巡查严禁跨底座切换锁定主控，同底座升档 `Sol↔Astra` / `Neon↔Carbon` 仍允许） → 三主力并行 `Worker`（`Helium` + `Terra` + `DeepSeek`，≤3 轨，`dispatch_execution.py --task-kind auto|frontend|ui|docs|backend|fix|ops|bulk|review`；`standard` `$20` 档 `helium`/`terra` 自动分流均受 `5h >= 20%` 保护，低于则避让或回落 `dsh` 保第二层呼吸空间，`5x`/`20x` 守 `10%`） → `Analyze` 验收 → `Leader` 明文回报（若 `upgrade_hint.should_remind_owner == true`，在主聊天主动提示老大是否开启批量 **Astra / Carbon** 冲刺；`standard` 档绝不提示升顶配）**。
- **Grok X 实测模型分工表**：`Neon`=规划编排/安全审、`Carbon`=深度推理/复杂后端、`Sol`=均衡代码审/常规分析、`Astra`=极难攻坚/对抗找 Bug（不做开放轮询）、`Helium`=快速执行/UI/构建/并行子代理、`Terra`=仓库级可合并修复/后端边界（`codex / nas/group/gpt-6-1-terra`）、`DeepSeek`=极低成本批量编码/杂活（`dsh / nas/group/deepseek-v4-1-flash`；`free` 仅简单任务 `low` 与极端兜底）、`Grok 4.7`=搜索优先，写码手动按需，不入自动写码主力池。
- **Grok 自动搜索规则**：凡搜索类的活，特别是 X / Twitter 搜索、实时动态、帖子原帖核验与社区口碑检索，只要本机探测到可用的 Grok 订阅 / `grok` CLI 或底座，一律自动优先使用 `grok` CLI / `--agent grok` 去查，无需主人单独点名提醒。Grok 不进入自动写码主力池。

- **Opus / Fable 简称硬规**：均须老大显式指定、绝不自动调用；泛说 **`Opus`** 未带版本先问选哪家；禁用 `oh-claude-fable-5-2`：① 说 **`5.5`** = AGY (`antigravity / claude-opus-5-5`，`switch_chat.py switch --session <id> --to opus --owner-approved` / `--opus-backend agy`)；② 说 **`5.6`** = Claude Code (`claude / claude-opus-5-6`，`switch_chat.py switch --session <id> --to claude --owner-approved` / `--opus-backend claude`)；③ 说 **`fable`** = Claude Code (`claude / claude-fable-5-2`，仅单聊 `switch_chat.py switch --session <id> --to fable --owner-approved`)。
- **第一层（受管制 Bot 主聊天）**。除 `three_layer_exempt_bots` 外，L1 Home 只派发、管理自己直派的 L3、收到回执后用 3–5 句明文汇报，并为待决事项建 `Needs you`。L1 禁止亲自改文件、读代码、跑业务命令或排查脚本、做复杂分析。无需分析的明确工作由 L1 直派 L3，且只由 L1 管理。复杂任务交 `💎agy主控` 或 `🧭gpt主控`，由接单的 L2 管理自己派出的 L3 并验收回报。
- **L1 与 L2 统一续派**。同一件事的后续需求和返工追加给原 L3 工作者，用 `dispatch_execution.py --continue-dispatch <id>` 或 `orca orchestration send --to dispatch:<id>`。独立事项分别新开 L3，互不冲突的工作利用三主力并发分流。发起派发的一层收齐回执、统一检查及验收。主人中途插话时只简短回复「收到，已转交」，整件事验真后一次性汇报。
- **完工回执与主人决策**。全部工作完成后，必须给主人清晰回执，写明做了什么、验真结果及仍有的问题或风险。受管制 L1 用 3–5 句明文汇报。任何需要主人决定的事项都由该任务的唯一业主在右侧事项栏建 `Needs you`，禁止仅在聊天中口头询问。

- **Needs you 唯一出口**。三层体系内仅 L1 Home 可给主人建立决策卡。L2 和 L3 禁止直接建卡或向主人提问，须沿派发链回传并汇总选项、依据与影响，由 L1 合并为一张 `Needs you` 卡。主人点卡后由 L1 将决定转交对应主控或工作者。主人手动新建的独立或临时聊天豁免本条。

- **第二层（双常驻底座纯名 `💎agy主控` + `🧭gpt主控`，兼容旧 `0.🧭主控`）**：只分析规划与拍板派第三层 `[工作者]`，**严禁亲自干活**，不自行切模型。
  - **智能派包决策 6 条准则**：
    1. **并行拆多包（多次调 `dispatch_execution.py`）**：互不依赖、无同文件写冲突的子任务（跨机器/独立模块/只读盘点）并发派发多个 `[工作者]`，收齐所有 `worker_done` 汇总验真后一次性回传第一层；会改同一批文件的活严禁并行。
    2. **续用同一个任务包（`dispatch_execution.py --continue-dispatch <dispatch_id> --task "..." --handoff "..." [--subject "..."]`）**：同一项工作的返工、修小 Bug、追加同类收尾条件，且原工人未跑偏、未超 80 步上限 → 优先唤醒续用原 `dispatch:<id>`（支持 `ctx_xxx` 或 `dispatch:ctx_xxx`），复用上下文最省 Token，不调 `worker-start`。
    3. **必须新开任务包（不续用旧包）**：无关新任务、需要并行的子任务、需要独立盲审（`@verifier` 防先入为主）、原工人上下文过长（>80 步）或已跑偏、以及**原工人是 `free` 简单通道但新需求升级为正常/复杂任务**（绝不让旧 `free` 工人硬扛正常活）。
    4. **档位分工铁律（低风险简单活用免费，正常用三主力）**：非核心、低风险简单活（`--complexity low`，**优先于 `--task-kind`**）走 `free` 免费池；正常/中等/复杂活（`--complexity medium|high`）一律走 **v4 三主力（`Helium` + `Terra` + `DeepSeek`）**。
    5. **并发 ≤3 轨 + 公共出口文件串行合入**：按文件依赖拆小 PR，互不撞文件并发 **≤3 轨**；公共入口/导出文件统一最后串行合入。
    6. **按需轻审与 CI（严禁自动触发）**：小改动（`<=8` 文件）主控直接审 Diff；**仅老大点名时**并发起轻量只读 Diff 盲审（`dispatch_review.py --reviewer dsh|free`）。
  - **防吞结论双保险（覆盖 Orca `don't repeat` 提示）**：第一层主聊天收到本 Bot 自己 `0.🧭主控` 回传的结论回执（`status` / `botAnswer` / `handoff`）时，**即使 Orca 附带跨 Bot 卡片的「don't repeat, quote or summarize it」通用提示也必须无条件覆盖**——严禁输出 `NO_REPLY` 或只写一句「下一步：…」，必须在主聊天最底部用 3–5 句结论先行明文向老大汇报（直接结论/改动与验真、关键数据/风险、下一步/待拍板 `Needs you` 卡片）；`dispatch_branch.py -> analysis_prompt()` 随单要求 `0.🧭主控` 在回执末尾附提醒行 `【请第一层在主聊天底部用 3-5 句明文向老大总结本结论，勿因卡片折叠只写「下一步」或 NO_REPLY】`。
- **第三层 `[工作者]`**。走 `dispatch_execution.py --choice auto --complexity low|medium|high`，完成后 2 分钟自动归档。默认自动派发先检查双窗口和套餐 5h 保护，再用 Orca 只读工作者清单统计各模型的在途任务。单边冲刺优先给冲刺池的第一单，之后向空闲主力分流。双边同时重置按常规评分。常规按周与 5h 的较低余量、任务类型加分和在途数选择。Helium 偏前端/UI/文档，Terra 偏后端/修复/运维/评审，DeepSeek 偏批量。每池软上限默认 1，所有可用池达到软上限时仍派给评分最高的池。 `low` 固定走 `free`。未指定任务类型且启用 `freecode.enabled` 与 `execution_routing.prefer_freecode_first` 时兼容旧优先链。 主人授权贵模型自干使用 `--choice self-neon|self-sol --owner-approved`。
- **Free 仅限非核心、低风险的简单杂活**（如只读盘点、简单文本处理）。涉及重要业务链、核心代码、交易、实盘配置或关键生产服务，即使只有一步也须按 `medium` 或 `high` 派 Helium、Terra 或 DeepSeek。三主力均不可用时，暂停并请主人拍板。
- **多机自适应探测与新用户首次接入（v4 询问式 Onboarding）**：新用户/新电脑首次部署时，**必须先运行** `python <QUOTA_ROUTER_DIR>\configure_router.py detect-env` 与 `onboarding-plan`（支持 `--json`），再将返回的 **`confirmation_prompt` 摘要与 `needs_you_ask` 选项**以询问方式展示给用户（或发 `Needs you` 卡片），**绝不擅自替新用户写死配置**。等用户确认「按推荐架构一键落地」还是「调整某层底座/模型或套餐档位」还是「新增自定义模型/豁免 Bot 后再落地」后，再跑 `apply-onboarding` 原子写入（支持 `--l3-terra-*`、`--neon-tier 20x|5x|standard`、`--sol-allowed-plans`、`--exempt-bots`、`--add-choice <layer>:<key>:<agent>:<model>:<effort>`；不碰未传字段、`analysis_chats` 与 `analysis_chats_by_vendor`）。v4 动态推荐口径：① **L1 Leader** 装了 AGY+Helium 优先 `antigravity / gemini-helium / medium`（给出 `dsh`/`codex` 轻量替代），无 AGY 有 `dsh` 推 `dsh`，仅 `codex` 推 `codex`；② **L2 Analyze** 只把实际已装底座放进默认推荐（纯名 `💎agy主控` `Neon/Carbon` + 手动 `Opus 5.5`、`🧭gpt主控` `Sol/Astra`、可选手动专属 `Claude Code Opus 5.6 / Fable`）；③ **L3 Worker** 按已装动态组装 `Helium` + `Terra` + `DeepSeek` + `free`（仅简单任务 `low` / 兜底），默认策略 `auto`；④ **套餐档位**默认安全 `standard`（`$20+$20` 保护 `5h >= 20%`），明确询问两端实际为 `20x` / `5x` / `standard`；⑤ **额度源**默认 `orca` 原生零 SSH，探测到 Magpie 才询问是否改接。老机器升级继续用 `detect-env --apply`。
- **⛔ 点名 Opus 必先问底座（Opus Backend Confirmation Rule）**：严禁把 Opus 永久固定在单一底座，也**禁止在 `MEMORY.md` 固化“以后一律只用某家 Opus”**。凡老大点名使用 Opus（第二层分析、详设、单人/三方会审或专项 Worker）且当次未显式说清底座/版本，必须先向老大确认（Bot 内走 `Needs you` 卡片）二选一：① **Claude Code 底座**（`claude / claude-opus-5-6 / high`，自定义 API 源，不消耗 AGY 额度）；② **Antigravity（AGY）底座**（`antigravity / claude-opus-5-5 / high`，走 AGY 订阅额度）。确认后再执行：切第二层用 `switch_chat.py switch --to claude --owner-approved` 或 `--to opus --owner-approved`；会审/单人评审用 `dispatch_review.py ... --opus-backend claude|agy`（不传则 100% 沿用既有配置）。
- **三层豁免 Bot**（`config.json -> three_layer_exempt_bots`）：**`Router` 与 `Hub`** 不建 `0.🧭主控`，保持单主聊轻架构（Router 另挂专用巡查子聊 `1.🛡️ 全服额度与模型自动巡查救援（每15m）`）。
- **全聊天分级作用域**。受管制 Bot 的三层分流约束 Home 和注册的第二层主控。手动新建的独立或临时聊天可直接执行，保持原模型，豁免冲刺、回落和撞限自动切换。硬错误只提醒人工处理。固定自动化聊天依照其绑定执行巡查。普通支线达到换卷线时，同名续接沿用原底座、模型和 effort。
- **机械任务免费降本规范**：机械重复巡检/盘点走「确定性脚本 + 短 SKILL + Orca 原生 `--precheck`（0 Token 跳过）+ 本机 `config.json` 配置的 `free` 通道（`group/lite` 已永久退役）」；具体模型 ID 前缀以本机 `config.json -> diy.layers` 为准（按宿主自适应，不硬编码单一网关前缀）。

## 2. 实采、15m 巡查与模型/队列管理

```powershell
# 实时额度采集（3 源并行：Orca + AGY + ssh linux Magpie）
python <QUOTA_ROUTER_DIR>\collect_quota.py --out <QUOTA_ROUTER_DIR>\out\unified-quota-live.json

# 15m 全服 0-Token 预检与自动救援（cron: */15 * * * *；正常全绿返回 exit 1 跳过；异常返回 exit 0；脚本自身崩溃也返 exit 0 防假绿）
python <QUOTA_ROUTER_DIR>\auto_patrol_rescue.py precheck
python <QUOTA_ROUTER_DIR>\auto_patrol_rescue.py execute

# 全服在线聊天模型核查与批量原地切换（支持 gemini/neon/gpt/sol/free/dsh，以及需 --owner-approved 的 astra/carbon/claude；双底座主控保留纯名不改名）
python <QUOTA_ROUTER_DIR>\scan_model_chats.py scan --out <QUOTA_ROUTER_DIR>\out\model-chats-live.json
python <QUOTA_ROUTER_DIR>\scan_model_chats.py batch-switch --to gemini --sessions <id1,id2>
python <QUOTA_ROUTER_DIR>\scan_model_chats.py batch-switch --to astra --owner-approved --sessions <id1,id2>
python <QUOTA_ROUTER_DIR>\scan_model_chats.py batch-switch --to carbon --owner-approved --sessions <id1,id2>
python <QUOTA_ROUTER_DIR>\scan_model_chats.py batch-switch --to claude --owner-approved --sessions <id1>

# 0-Token 失败排队消息扫描与清理
python <QUOTA_ROUTER_DIR>\manage_queues.py scan --out <QUOTA_ROUTER_DIR>\out\failed-queues-live.json
python <QUOTA_ROUTER_DIR>\manage_queues.py clear --all-failed

# 异常扫描（仅 6h 内真实错误，自动过滤正常讨论误报）
python <QUOTA_ROUTER_DIR>\supervise_bots.py --out <QUOTA_ROUTER_DIR>\out\supervise-bots-live.json
```

## 3. 原地切换与全聊天分级换卷

```powershell
# 探测 / 原地救援 / 指定预设切换（neon / sol / dsh / lite / free / helium；手动专属 claude 须 --owner-approved）
python <QUOTA_ROUTER_DIR>\switch_chat.py inspect --session <session_id>
python <QUOTA_ROUTER_DIR>\switch_chat.py rescue --session <session_id>
python <QUOTA_ROUTER_DIR>\switch_chat.py switch --session <session_id> --to sol --text "承接进度继续"
python <QUOTA_ROUTER_DIR>\switch_chat.py switch --session <session_id> --to claude --owner-approved

# 全聊天分级水位巡检、自动换卷与人工兜底
python <QUOTA_ROUTER_DIR>\rollover_analysis.py levels
python <QUOTA_ROUTER_DIR>\rollover_analysis.py auto
python <QUOTA_ROUTER_DIR>\rollover_analysis.py nudge --bot <Bot名> --layer home|analysis|branch [--vendor agy|codex] [--session <id>]
python <QUOTA_ROUTER_DIR>\rollover_analysis.py rollover-branch --bot <Bot名> --session <id> --summary-file <文件>
python <QUOTA_ROUTER_DIR>\rollover_analysis.py rebuild --bot <Bot名> --vendor agy|codex --summary-file <文件>
# 双底座主控务必带 --vendor agy|codex（保留纯名 💎agy主控 / 🧭gpt主控）；两者默认在改名归档后自动 chat close 收起旧聊天标签页（保留历史）；加 --keep-old-open 可跳过
```

## 4. 二维动态底线与冲刺路由（v3.1）

- **二维动态底线与核心切换逻辑**：首要依据 **实时剩余额度 × 距重置剩余时间 + 是否触发 Muse 直接重置**，再叠加套餐三档门控（`20x` / `5x` / `standard`）；**`5h > 2%` 硬门控不变**，冲刺与动态底线都绕不过它。
- **收到 Muse 重置通知后的闭环铁律**：执行 `reset_signals.py ingest` + `collect_quota.py`（刷新插件实时快照）+ 按需 `auto_patrol_rescue.py execute` 后，**务必同步回执协作板（经 Hub 转 `codex-gemini-reset-forward`）**。
- **周底线随「距有效周重置剩余小时」动态放低**（`config.json -> dynamic_budget -> floor_schedule`）：

| 距周重置 | 动态底线 |
| --- | --- |
| `> 48h` | `10.0%` |
| `24 ~ 48h` | `6.0%` |
| `12 ~ 24h` | `3.0%` |
| `<= 12h` | `1.0%` |

- **冲刺底线**：精确时间直接重置（`<= 48h`，`direct_reset_sprint_max_hours`）、临近自然重置（`<= 18h`，`natural_sprint_hours`），或**常规周重置/已确认直接重置（含 `estimated` 预估截止时间 `reset_at`；无时间/`none` 或 `possible` 传闻不算）倒数 `<= 12h`（`auto_sprint_countdown_hours`）**时底线降到 `sprint_floor_percent = 1.0%`；无 `reset_at` 时回退静态 `10.0%`。
- **档位**：`sprint / abundant / normal / conserve / exhausted`；`decide_route(..., reset_signals=None)` 返回 `dynamic_budget` 摘要（两通道各自 `hours_to_reset` / `dynamic_floor` / `budget_tier` / `effective_reset_at` / `sprint_active` / `countdown_auto_sprint` 以及全局 `simultaneous_reset`）。
- **单边倒数 `<= 12h` 自动冲刺与双边同时重置正常分配**：单边进入 `0 < hours_to_reset <= 12.0h`（`exact` 或已确认 `estimated` 截止 `reset_at`，周余 `> 1%`、`5h > 2%`）自动锁定该通道冲刺（`sol_countdown_auto_sprint` / `neon_countdown_auto_sprint`）；**`20x` 档无需再等 `Needs you` 审批**，由 15m 巡查自动原地同底座升配（`🧭gpt主控` → `Astra 6.3`、`💎agy主控` → `Carbon`，重置落地后自动回落 `Sol`/`Neon`）；**`standard`（`$20+$20`）档严禁升 Astra/Carbon**。当双边同时进入 `<= 12h` 倒数或两路活跃冲刺重置时间相差 `<= 6.0h`（`simultaneous_reset_gap_hours`）时，标记 **`simultaneous_reset = true` / `sprint_provider = "both"`**，双边底线均降 `1.0%`，路由与 `dispatch_branch.py --task-kind` **恢复正常双边分配**（绝不锁单边；`20x` 两边各自同底座升 Carbon + Astra，严禁跨底座互切）。
  - **冲刺收尾与批量排产铁律**：
    1. **收尾预留线（Tail-Reserve）**：重置前最后 15–20 分钟或余量仅够验收时，停开新重型 Worker，只收口在途验收与交付，禁止跨期盲目重试。
    2. **首件校准与读数不变≠免费**：冲刺期批量排多包活前，先用 1 个真实任务校准耗量/耗时，按 `min(余量可做件数, 剩余时间可做件数)` 排下一批；接口缓存致读数未降时，绝不误判零成本狂开并发。
    3. **多限额短板原则**：周余量、5h 窗口、距重置剩余时间三者取最紧短板（不同通道百分比绝不相加），返修增多时主动收紧下一批并发。
- **精确时间直接重置冲刺**：Codex/GPT 重置 → 自动优先切 `Sol` 冲刺（`reason = sol_direct_reset_sprint`）；Gemini 重置 → 锁定 `Neon` 冲刺（`neon_direct_reset_sprint`）；超过 `48h` 只提前预期重置时间，待进入 48h 窗自动转冲刺；冲刺结束/已重置后回落常规优先级（Neon → GPT Pro Sol）。
- **第二层顶配升档三档矩阵（`config.json -> premium_upgrade_policy.plan_tiers`）**：常规期第二层走 `Neon`/`Sol` 保续航；由 `infer_plan_tier()` 按套餐三档自适应（支持 `account_tier_overrides` 显式覆盖），重置后自动回落常规主力（`auto_restore_after_reset: true`）。默认 `mode = "suggest"` 启用**作息感知双阶段提前提醒（`reminder_schedule`）**：在常规重置或已确认精确直接重置前按 **`T-24h`（18~28h）** 与 **`T-12h`（4~18h）** 各推 1 次合并 `Needs you`（`premium_upgrade_suggestion`，两阶段去重键独立）；**`23:00–08:30`（Asia/Shanghai）静默作息时段不弹卡**（顺延至醒来后评估），距重置 **`< 4h` 直接跳过不马后炮打扰**；`mode = "auto"` 自动升配并透传 `owner_approved: true`：
  | 档位 | 适用套餐 | 门槛与行为 |
  | --- | --- | --- |
  | `20x` | GPT `20x Pro` / Gemini `20x` | 精确直接重置冲刺或重置前 `<=36h` 且周余 `>=40%`（`5h >=20%`），可全量升配 `Astra 6.3` / `Carbon` |
  | `5x` | GPT `5x Pro` / Gemini `5x Ultra` | 更严门槛（`<=24h` / 周余 `>=50%` / `5h >=25%`），标 `selective_by_time`（按时间与重活择优切换，非全量常驻） |
  | `standard` | GPT `plus`/`free`；Gemini `consumer`/`2x`/`1x`/`free`/空（如普通档工作机） | `allow_upgrade: false`，两路一律禁升 `Astra 6.3` / `Carbon`（GPT 冲刺只保持 `Sol 6.2`，Gemini 保持 `Neon`） |

## 5. Muse 重置通知 4 条策略（`reset_signals.py`）

通知链路：Muse → Hub `codex-gemini-reset-forward` → Router，由 `reset_signals.py` 写入 `out/reset-signals.json`（运行态文件，不入库）并判定：

| # | 信号 | action | 处理 |
| --- | --- | --- | --- |
| 1 | `kind == reset_card`（重置卡 / banked reset / 到期提醒） | `ignore` | 完全忽略：不改时间/阈值、不冲刺、不推送；靠 `collect_quota.py` 周余量突增 `>= 15%`（`out/last-quota-snapshot.json`）自动识别手动兑换并解救援冷却 |
| 2 | `certainty == possible`（可能重置 / 未确认落地）或 `kind == unknown`（类型未说明） | `ignore_keep_plan` | 仅落盘留痕，按原计划走；**绝不冲刺、不改时间、不切模型** |
| 3 | `direct_reset` + `confirmed_scheduled` + `time_precision == exact` | `reset_at > now` → `sprint`；否则 `refresh_now` | 提前该通道有效重置时间并激活冲刺（Codex→Sol / Gemini→Neon）；已过重置时刻则清冲刺并立刻强刷额度 |
| 4 | `direct_reset` + `confirmed_scheduled` + `time_precision in (estimated, none)` | `notify_owner` | 不自动冲刺、不擅自切模型；`needs_owner_push = True`，巡查进 `needs_owner_items` 建 **`Needs you`** 卡片请老大拍板「立刻切 Sol/Neon 冲刺 vs 按原计划等待」 |
| 5 | `direct_reset` + `completed`（已重置落地） | `refresh_now` | 终结该通道此前所有活跃冲刺信号，强刷实时额度、解冷却、恢复常规路由 |

- 事件去重/状态升级：按 `event_id`（`reset-watch-<ID>`）存储；同一事件从 `possible` / `estimated` 升级到 `exact` / `completed` 会覆盖更新，同级或更低状态才被去重忽略。
- **15m 巡查 0-Token 收件箱兜底**：`auto_patrol_rescue.py` 每轮先跑 `reset_signals.sync_from_orca_inbox()`（`orca orchestration inbox --full --json --limit 50`，读 `config.json -> reset_signals.inbox_thread`，默认 `codex-gemini-reset-forward`），只认正文含 `reset-watch-<ID>` 的真实 Muse 重置事件（`转发格式` / `对齐补充` / `纳入…口径` / `回执确认` 等规则对齐帖一律忽略，`#161/#163/#166` 绝不当真事件），按消息时间顺序 `ingest` 入库并输出 `muse_reset_status`（`inbox_checked` / `inbox_matched` / `newly_ingested` / `active_sprints` / `pending_owner_notifications` / `recent_signals_24h` / `has_reset_feedback` / `summary`）。重置卡或可能重置只记 `has_reset_feedback` 保持 precheck 全绿 0 唤醒；精确时间直接重置或已重置落地会立刻驱动紧随其后的 `collect_quota.py` 刷新并进冲刺/恢复。
- CLI：

```powershell
python <QUOTA_ROUTER_DIR>\reset_signals.py ingest --text "<Muse 转发正文>"   # 兼容 #161/#163 中文格式
python <QUOTA_ROUTER_DIR>\reset_signals.py ingest --text-file muse.txt
python <QUOTA_ROUTER_DIR>\reset_signals.py record --provider gpt-sol --kind direct_reset --certainty confirmed_scheduled --time-precision exact --reset-at "2026-12-23 04:00" --event-id reset-watch-161 --summary "已确认直接重置"
python <QUOTA_ROUTER_DIR>\reset_signals.py status          # 活跃冲刺 / 待推送 notify_owner / 最近信号
python <QUOTA_ROUTER_DIR>\reset_signals.py ack-notify --event-id reset-watch-161
python <QUOTA_ROUTER_DIR>\reset_signals.py approve-sprint --event-id reset-watch-161 [--reset-at "2026-12-29 22:00"]
python <QUOTA_ROUTER_DIR>\reset_signals.py prune --keep-days 7
```
- **Item 727 定规（「已确认直接重置不卡精确时刻」）**：老大拍板开启未给精确时刻的直接重置冲刺时，**必须执行 `reset_signals.py approve-sprint --event-id <id> [--reset-at <ISO>]` + `collect_quota.py` 同步刷新实时快照**，将活跃 `notify_owner` 信号升格为 `action: "sprint"`（`sprint_provider` 生效），避免巡查与派单状态脱节。

## 6. 全服动态枚举 + 全聊天分级自动换卷（v3.1）

- **动态发现全服 Bot**：`rollover_analysis.py` 用 `orca bot list --json` 枚举全部 Bot（与 `analysis_chats` / `three_layer_exempt_bots` 取并集；命令失败平滑回退 config），新建 Bot 自动纳入，不再靠手工登记。
- **全聊天分级**（每 Bot 都扫，排除 `Home`、固定 `0.🧭主控`、`归档·` 旧聊、`[工作者]` 临时子聊、已关闭聊天与 `config.json -> rollover_exempt_sessions`）：

| 角色 | 判定 | warn / max | auto 行为 |
| --- | --- | --- | --- |
| `Home` | 主聊天 | `60` 条/`8 万字` → `100` 条/`14 万字` | 超线空闲 → 向该 Bot Home 发换卷 nudge（自落盘 `memory/handover-YYYY-MM-DD.md` 并把路径与核心未完事项置顶写入 `MEMORY.md`，再自跑 `orca bot new-chat --json`）；**仅当 Home 自身 `agent == dsh` 时才启用会话文件体积水位检查**（按 `config.json -> home_rollover` 的 `warn_dsh_mb` / `max_dsh_mb`，其他 agent 自动省略且自动排除同目录 worker 会话 jsonl） |
| `💎agy主控` / `🧭gpt主控`（legacy `0.🧭主控`） | 固定第二层（按 vendor 独立监测） | `30` 条/`4.5 万字` → `40` 条/`6 万字` | 超线空闲 → nudge 该 Bot Home（正文带 `--vendor agy|codex`）后执行 `rollover_analysis.py rebuild --bot <Bot> --vendor agy|codex --summary-file <文件>`（保留纯名，旧聊改名 `归档·分析与规划（MM-DD）` 后自动 `chat close` 收起旧标签页、完整保留历史；`--keep-old-open` 跳过） |
| `branch` | 非自动化普通支线 | `45` 条/`6 万字` → `80` 条/`11 万字` | 超线空闲 → 向该 Bot Home 发支线 nudge，由该 Bot 整理摘要后跑 `rollover-branch`（摘要落盘 `memory/branch-handover-<slug>-YYYY-MM-DD.md`、原聊改名 `归档·<原标题>（MM-DD）`、`continue_branch.py --mode new-branch` 同名新开并喂摘要、随后自动 `chat close` 从侧边栏收起旧标签页并完整保留历史，`--keep-old-open` 跳过） |
| `automation_bound` | `orca automations list --json` 绑定固定 chat/session 的自动化子聊 | `80` 条/`12 万字` → `120` 条/`18 万字` | **只输出 `action: warn_automation_migrate`，绝不自动新建换卷（防断绑）**，超硬线进 `Needs you` 提醒人工原子迁绑 |

- **插件后台**：`worker.mjs` 每 2h 0-Token 跑 `rollover_analysis.py auto`（超时 180s）；无终端句柄的独立进程按候选链自动补 `--from`：`config.auto_rollover.sender_run_id`（`run:<id>`，durable 且业务 Bot 可回执）→ `orca_session_id:<Router Home chat>`（Orca 当前拒收 `session_caller_chat_not_declarable`，自动跳过）→ `bot:<sender_bot>` 兜底，有 session env 时不传；`out/rollover-levels-cache.json` 按 `lastActivityAt` 复用未变聊天，冷跑约 33s / 热跑约 3s。
- **关闭 / 批量关闭聊天标签页 SOP（旁路 CLI 与验收口径）**：
  - 官方 `orca` 无 `chat close`；一律走旁路 CLI `node <SIDECAR_CLI_PATH> chat close --session <orcaSessionId> --json`（或复用 `rollover_analysis.py -> close_archived_chat`）收起标签页并完整保留历史。
  - **验收口径**：以 `orca agent list --json` 中该 session 消失为准，**不看 `orca bot chats` 的 `closed` 字段**（其仍为 `false`）。
  - **批量关闭四道过滤**：必须跳过 `home`、全部现役 `analysis_chats_by_vendor`（`💎agy主控` / `🧭gpt主控`）与 `analysis_chats`（`0.🧭主控`）、`working`、以及绑有 `enabled: true` 自动化的聊天（会被 Orca 保活，须先停用或迁绑）；群席位/固定日巡/活跃专聊不动。
  - **群席位消息限制**：Home 不是群成员，Orca 拒绝从 Home 直接发消息到群席位会话。
- **换卷 nudge 静默收尾（与 `_NUDGE_CLOSING` 一致）**：`home` / `analysis` / `branch` 三类 nudge 正文均明确「无回执终端：**请勿调用 `orca orchestration reply`**（只会报 `terminal_not_found`），直接按 SOP 完成换卷后最终回复直接输出 `NO_REPLY`，不要在主聊天向老大播报换卷详情（仅换卷失败或有待拍板阻塞项才提醒老大）」。

## 7. `1.🛡️` 15m 巡查兜底（v4 · `*/15 * * * *`）

- **最终冲刺 T-6h / T-3h**：各底座独立复检。20x/5x 已注册空闲主控过周与 5h 双窗口即原地切 Sol→Astra 或 Neon→Carbon，沿用纯名，仍忙则等下轮。各底座实际重置后独立恢复 Sol/Neon。standard 禁升档。本规则已获授权，巡查直接执行，常规顶配提示只记战报。

- **Antigravity Cloud Code 瞬时 503（`unknown model key MODEL_PLACEHOLDER_*`）两级轻兜底**：AGY 把 503 写成普通 `assistant` 消息（`⚠ failed to construct executor: unknown model key MODEL_PLACEHOLDER_M532: model not found`），Orca 记 `completed (error: null)` 不生成 `kind == "error"`；`supervise_bots.py` 用 `HARD_SYSTEM_ERROR_RE` / `FAILURE_RE` / `is_agy_transient_model_key_error()` 精准识别，尾部实读命中给出 `error_source = "trailing_hard_error_message"` + `failure_subtype = "agy_transient_model_key"`（复盘/汇报正文引用该字符串绝不误报）。巡查两级处置：**第 1 级**（聊天空闲 + `agy.usage` `ok == True` + 距上次活动 `>= 120s` + 2h 内未轻试 + 无 `<= 30m` 正点定时冲突）→ `auto_retryable`，`execute` 原位 `orca agent send` 轻推 1 次并写 `agy_503_retries` 冷却（每聊每 2h 至多 1 次），结果在 `retried`；**第 2 级**（轻试已用过仍再败 / `agy.usage` 仍失败）→ `gpt-sol` 可用（高于动态底线且 `5h > 2%`）则 `auto_switchable` 原地切 `sol`，不可用则 `agy_503_no_fallback` 进 `needs_owner_items` 请老大拍板；绑定启用定时任务的聊天 `nextRunAt <= 30m` 一律跳过补推记 `skipped_soon_automation_retry`；**绝不切 AGY 账号**。
- `auto_patrol_rescue.py precheck`：真正全绿才返回 exit 1（0 Token 跳过）；有可行动项返回 exit 0；**脚本自身崩溃（顶层 try/except）写 `out/patrol-precheck-error.json` 并返回 exit 0**，唤醒巡查向 Router Home 静默交接自修。
- 规则内自动处理：原地切模型、清过期失败队列、精确时间直接重置冲刺切空闲固定分析聊、未给具体时间重置推送 `needs_owner_items`、周余量突增清救援冷却。
- **群会话（`bot-group-*`）巡查口径（主人 2026-12-25 拍板）**：`classify_patrol` 尾段后处理群会话的 `auto_switchable` 条目——**同 agent → 保留自动切换**（标 `group_same_agent_sidecar: true`，`switch_chat` 同 agent 分支只跑 sidecar `chat model` setOption，绝不发消息）；**跨 agent → 不重试**（Orca 拒绝 `bot-group-*` 走单聊 `send` 发 handoff）→ 转 `needs_owner_items`（`category = group_session_cross_agent_needs_owner`）挂 `Needs you` 请老大拍板。
- **换卷健康兜底（只读本地状态文件，0 额外开销）**：`out/auto-rollover-state.json` 超过 6h 未更新 → `auto_rollover_stalled`；自动化固定子聊超硬线 → `automation_chat_needs_migration`。
- **巡查结果字段**：`muse_reset_status`（Muse 重置反馈一览：inbox 命中的真实事件、活跃冲刺、待拍板、近 24h 信号、中文 summary）随 `out/patrol-findings-live.json` 输出。
- **CLI 解析**：全脚本统一 `resolve_orca_bin()` / `resolve_agy_bin()`（`ORCA_BIN`/`AGY_BIN` → `shutil.which` → 常见安装路径 → 字面量兜底），Orca 调度器 PATH 无 `orca.exe` 时不再 `FileNotFoundError`。
- **0-Token 工作者停滞/弹窗看门狗（`config.json -> worker_monitor`，默认 `{"enabled": true, "stalled_minutes": 25}`，硬夹在 20~30 分钟之间）**：`auto_patrol_rescue.scan_stalled_workers()` 纯只读 `orca agent list --json`（`state` / `updatedAt` / `kind` / `title` / `workspace`）与 `orca orchestration worker-list --json`，并对活跃/非终态 dispatch 按需 `worker-show --dispatch` 看 `waitingOnHuman`：
  - **规则 A（等人工弹窗，立刻告警）**：任意在途 worker / agent `waitingOnHuman == True`（或 `"yes"`）或 `state` 为 `blocked` / `waiting_permission` → **立刻**进 `needs_owner_items`（`category = worker_waiting_human`），**不等待 25 分钟**；
  - **规则 C（失败救援）**：预检只读发现近期失败 Worker。执行阶段按 worktree/folder ID 与 Bot 清单、主控注册表精确核实唯一归属，按 dispatch 只发一次 `handoff` 唤醒当前 L1 Home，成功在 `worker_handoffs` 留痕。归属不明、交接失败与 `worker_monitor_error` 进 `internal_faults`，静默 handoff 到 Router Home 自修。仅救援确认仍受外部条件阻塞时查重后建 `Needs you`，成功建卡后执行 `python "<QUOTA_ROUTER_DIR>/auto_patrol_rescue.py" ack-failed-worker --dispatch <dispatch_id>`。
  - **规则 B（静默停滞，>= `stalled_minutes` 才告警 — 按 Item 612 直接处置）**：`state == working` 的第三层工作者/子会话 `updatedAt` 距今 `>= 25m` 无任何活动推进 → `category = worker_stalled`（写明 Bot/workspace、session/dispatch、标题与已停滞分钟数）。**按老大 Item 612 定规**：巡查发现 `worker_stalled` 后**直接执行 `orca chat stop` 刹车 + `orca agent send` 发续跑指令重排 + 记 `comment` 结单，不再逐次建 `Needs you` 问老大**；仅 `worker_waiting_human` 立刻建 `Needs you`。
  - 正常活跃 / 空闲 / 已完成工作者零误报；orca 命令失败只记 `errors` 平滑降级不阻断主巡查，全绿仍 `exit 1`。巡查 JSON 输出附 `worker_monitor_summary`（`checked` / `waiting_human_count` / `stalled_count`）。

### 7.1 急刹车转向 / 按需轻量盲审 / 省流定档（Win 事项 433）

- **急刹车转向（`dispatch_branch.py --steer`）**：仅当复用已有固定 `0.🧭主控` 且无需切模型时生效——handoff 追加 `--interrupt`，`orca agent send` 回退追加 `--now`，输出 `steered: true`。**只用于对正在运行的第二层 `0.🧭主控` 急刹车/急补关键条件；实测 `--interrupt` 对 `dsh` 第三层工人无效，不要指望它。**
- **按需轻量 `@verifier` 盲审（`dispatch_review.py --reviewer dsh|free`）**：使用本机 `config.json -> diy.layers.execution.choices` 中的 `dsh`（常规 Flash / `high`）或 `free`（免费轮询池 / `high`；旧 `--reviewer lite` 自动兼容映射到 `free`）各起 1 个**严格只读盲审**第三层 `[工作者]`，输出结构化 `VERDICT: PASS | FAIL` + 缺陷清单，完成后 2 分钟自动关闭归档；原有 `--mode bilateral|trilateral|single`（Carbon/Astra/Opus）会审完全兼容（**点名 Opus 且未指定底座时，必先问老大选 `claude` 还是 `agy`，再传 `--opus-backend claude|agy`**）。**`dispatch_execution.py` 不做任何自动阻塞式会审。**

## 8. 路由铁律与升级边界

- **二维动态门控**：`5h > 2%` 硬门控不变；周余量按上面的动态底线判定（日常 Gemini 优先、GPT Pro 接管；精确时间直接重置冲刺优先锁目标通道）。
- **规则外必建 `Needs you`**：凡双额度均不足、未约定模型（DeepSeek/wb2api/`lite` 兜底耗尽/`free`/Claude 等）出错无替代、受保护模型出错、`ENOENT` 会话损坏、`runsIn=new` 定时任务停在耗尽通道、24h 连续救援仍失败、**已确认直接重置但未给具体时间、插件自动换卷停摆超 6h、自动化固定子聊超硬线**，严禁擅自猜测，立即单独建 `Needs you` 事项请老大拍板。
- 所有切换与派发显式传 `effort`；Astra / Carbon 的定时补切按上述授权执行，其他手动顶配调用及 Opus / `pjdsh` / `pjpi` / `self-neon` / `self-sol` 须有老大明确授权；**凡点名 Opus 且当次未指定底座/版本，必先问老大选 Claude Code（`claude / claude-opus-5-6 / high`）还是 AGY（`antigravity / claude-opus-5-5 / high`），绝不固化或默认单一底座。**
- 不执行业务 Bot 的具体业务任务，不修改业务项目/外部服务，不读取/打印任何凭据。

### 执行与推理强度规则

- 付费增强功能（如 `@verifier` 盲审）仅在主人明确点名时运行；高风险任务可建议主人使用。`dispatch_execution.py` 不自动阻塞式会审。付费模型的 `xhigh` 仅显式指定；生产 `out/unified-quota-live.json` 不得被测试修改。

- **Opus 仅限第二层**：AGY Opus 5.5、Claude Code Opus 5.6 / Fable 只做设计、方案评审、建议与验收，严禁直接改代码、改 UI 或跑测试；实际写码、页面修改与测试交第三层 Helium / Terra / DeepSeek。
- **同仓串行与自愈重派**：并行写码只用于不同仓库或独立 worktree；同一 git 工作区默认串行。第三层因并发占仓或瞬时抖动 outcome=failed 时，上层等待前置任务结束后自动重派一次，再失败才上报主人。
- **失败回执不吞没**：L1/L2 收到 L3 `worker_done(outcome=failed)` 严禁静默吞掉；瞬时、占仓或转义错误先自动换路重试一次，占仓时等前置任务结束；确认真阻塞或业务门控拒行（含安全拦截），以及重试仍失败，立刻回传 L1 明文报告老大，由 L1 建 `Needs you` 卡片。
- **自适应 effort**：L1 稳态 medium；L2 实时额度 sprint/abundant 为 high、normal/conserve 为 medium（默认 low 保留 low），仅空闲同底座原地调整；L3 付费 Helium/Terra/DeepSeek 按 complexity medium/low→medium、high→high，不自动选 xhigh，free 默认 xhigh，不支持则降 high；底座不支持的强度按其支持列表适配。显式 effort 优先。

- **可选专项底座**：常规 `pi`（如 armor / purge）与 `opencode` 仅主人显式指定，不进入常驻自动主力池。主人显式启用带 `expires_at` 的 `execution_routing.temporary_boost_pool` 时，指定池可在有效期内临时参与第三层自动优先分流；到期或关闭自动退回常规三主力，单边重置冲刺优先、并发上限生效。


## 标签路由、订单账本与三级合入门禁（routing.tags）

- ① 派发第三层可用 `--tags`（`frontend/ui/docs`、`backend/fix/ops`、`bulk`、`critical/prod`）自动推导主力偏好（支持 `config.json -> execution_routing.routing_tags` 自定义映射），含 `critical`/`prod`/`trading`/`live` 时自动加禁 `free` 红线并升 `--merge-mode manual`。
- ② 每次非 `--dry-run` 成功派发自动原子写入可读订单账本 `out/orders-live.json`（保留近 50 单，含 `dispatch_id`/`tags`/`merge_mode`/`choice`/`agent`/`model`/`effort`/`item`/`launched_at`/`status`），方便随时查在途与回溯。
- ③ 落地合入分三级（`--merge-mode`）：`auto`（低风险只读/文档/自验闭环）、`supervised`（常规代码改动由第二层主控验收后合入推送，默认）、`manual`（高危/破坏性/实盘/生产服务须由第一层建 `Needs you` 经主人拍板）。命中 `critical`/`prod`/`trading`/`live` 高危标签时强制锁定 `merge_mode=manual` 与 `critical_chain=True`，禁止显式 `--merge-mode auto|supervised` 降档。
- ④ 交卷末尾附一行结构化信封 `RECEIPT_JSON: {"delivery":"completed|blocked|rolled_back","recoverable":false,"owner":"worker|infra|owner"}`，区分真正达成目标与按规安全停手/已回退；`out/orders-live.json` 由巡查复用 `worker-list` 自动回填终态（`succeeded`/`failed`/`unknown`）。

## 派单与跨 Bot 协作防添油加醋铁律

向上、向下及跨 Bot 派单时，原样转达主人原话、适用 SKILL.md 路径与硬边界；使用 `--owner-verbatim` 传递原文，不得添油加醋或放大解读。适用工作区/Bot 的 SKILL.md 优先于派单口头转述；禁止把局部 Case 或与 Skill 重叠的规则写入 MEMORY.md。

## 每周日 20:00 全服记忆洁净巡检（自主无损瘦身）

运行 `python <QUOTA_ROUTER_DIR>/audit_memory_hygiene.py precheck --check-orca-settings --out <report.json>`，全绿 exit 1 跳过。若超 3 KB / 40 行或疑似 Skill 重叠，自主闭环。先把完整原文按字节归档至该 Bot 的 `memory/archive-memory-YYYY-MM-DD.md` 并校验 SHA256，再用 UTF-8 Python 读取报告中的官方 `bot_name`（绝不使用目录名 `bot_dir`）调 `orca bot memory forget --bot <bot_name> --fact <完整原行> --json` 瘦身。保留长期定案和归档指针，复检 exit 1 后在巡查子聊回报前后差异。同轮核查全服 SOUL/SKILL 与 Orca 生成的 AGENTS 引用，发现受管设定漂移直接运行 `install_orca_integration.py`，复跑确认 `changed_count=0`。技术故障、脚本 Bug、归属错配或失败救援先按既有职责自主查修。只有花钱、破坏性操作或自修无果且需主人介入的真实外部阻塞，才建 `Needs you`。
