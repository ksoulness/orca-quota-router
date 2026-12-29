# 系统架构详解（v3.1）

> 多电脑原生自适应（`dsh` 宿主 vs `codex`-only 宿主、`detect-env`、重置前 48h 自动吃满 Helium）见 [MULTI-HOST-ADAPTATION.md](MULTI-HOST-ADAPTATION.md)。

本文档说明 **Orca Quota Router v3.1** 的完整工程设计：三层职责划分、5h/周双窗口 + 二维动态底线路由决策、原地跨 Agent 切换、全服动态枚举与全聊天分级换卷、Muse 重置信号接入、0-Token 自动巡查与误报降噪，以及控制台插件侧的运行时兜底。

---

## 1. 为什么是「三层强分流」架构？

在多 Bot 长期运行的 Orca 环境里，直接让每个 Bot 在主聊天里“一把梭”会带来 4 个典型痛点：

1. **费用失控**：日常问答、收发消息、机械巡检全跑在贵模型（Gemini Neon / GPT Pro Sol）上，很快打穿 5h/周额度。
2. **上下文迅速腐烂**：主聊天里夹杂大量 `pwsh`/日志/代码工具输出，几小时就膨胀到数 MB，推理质量断崖下降。
3. **撞限后上下文断裂**：额度耗尽时手工新开聊天会丢上下文；若不切换，定时任务会在队列里不断堆积红色失败卡片。
4. **越权惯性**：如果 `SOUL.md` 上半段写了「一步闭环免问直做」、底部才写三层路由，轻量模型（如 Flash）会在主聊天里直接跑 `pwsh`/查库/改配置。

### v4 三层分工（Leader → 双底座 Analyze → Terra 三主力 Worker）

闭环链路：**`Leader`（Helium） → 双常驻底座 `Analyze`（固定纯名 `💎agy主控` + `🧭gpt主控`，不带模型后缀，批量升配 Astra/Carbon 按底座原地切模型不改名；`--vendor auto` 自动命中路由对应底座固定主控且巡查不跨底座互切） → 三主力并行 `Worker`（`Helium` + `Terra` + `DeepSeek`，≤3 轨） → `Analyze` 验收 → `Leader` 明文回报**。

- **双底座 `Analyze`（固定纯名）**：`dispatch_branch.py --vendor auto|agy|codex [--task-kind auto|planning|architecture|security|design|review|backend|debug|fix|coding]`。固定纯名 **`💎agy主控`**（AGY 家族：`Neon`/`Carbon`）与 **`🧭gpt主控`**（Codex 家族：`Sol`/`Astra`），不再拼 `，Neon` / `，Sol` 等模型后缀；批量升配 Astra/Carbon 时直接按底座原地切换模型且保持纯名不变。`--vendor auto` 在双路均可用且非精确直接重置冲刺期按 `--task-kind` 代码级分流（AGY：`planning`/`architecture`/`security`/`design`；Codex：`review`/`backend`/`debug`/`fix`/`coding`）并做双边 `5h` 软保护削峰（`standard` `$20+$20` 档 `20%`、`5x`/`20x` `10%`，触发记 `rebalanced_by_5h: true`；显式 `--vendor` 与冲刺期优先），并返回只读 `upgrade_hint`（`20x`/`5x` 达门槛时提示 Leader 询问是否批量 **Astra / Carbon** 冲刺，`standard` 档 `premium_blocked_by_plan_tier: "standard"` 绝不提示升顶配）。默认 `auto` 100% 兼容 `analysis_chats[bot]`；显式 `--vendor agy|codex` 或 `--task-kind` 命中时读写独立注册表 `analysis_chats_by_vendor[bot][vendor]`，不破坏既有单聊会话，并保留同族顶配防误降级与手动 `claude` 锁保护。
- **三主力 `Worker`**：`dispatch_execution.py --task-kind auto|frontend|ui|docs|backend|fix|ops|bulk|review`。`frontend|ui|docs` 优先 `helium`（回退 `terra`→`dsh`）；`backend|fix|ops` 优先 `terra`（回退 `helium`→`dsh`）；`bulk` 优先 `dsh`；`free` 仍仅限简单任务 `low` 与兜底。`helium` 与 `terra` 自动分流均受各自 `plan_tier` 的 `5h` 软门控保护（`standard` `$20` 档 `20%`、`5x`/`20x` `10%`），低于门槛时自动避让或回落 `dsh` 为第二层留呼吸空间；快照不含 `5h` 字段时不误拦。
- **Grok X 实测分工表**：`Neon`=规划编排/安全审、`Carbon`=深度推理/复杂后端、`Sol`=均衡代码审/常规分析、`Astra`=极难攻坚/对抗找 Bug（不做开放轮询）、`Helium`=快速执行/UI/构建/并行子代理、`Terra`=仓库级可合并修复/后端边界、`DeepSeek`=极低成本批量编码/杂活、`Grok 4.7`=口碑偏弱仅手动不入自动主力池。
- **Opus / Fable 简称硬规**：两者均须显式指定、绝不自动调用；说 **`5.5`** = AGY (`antigravity / claude-opus-5-5`)；说 **`5.6` / `fable`** = Claude Code (`claude / claude-opus-5-6` / `claude / claude-fable-5-2`，`switch_chat.py --to fable --owner-approved`)；泛说 **`Opus`** 未带版本先问选哪家；禁用 `oh-claude-fable-5-2`。

| 层级 | 运行位置与默认模型 | 唯一职责 | 绝对禁区 |
| :--- | :--- | :--- | :--- |
| **第一层（前台总控）** | Bot Home Chat<br/>`dsh / nas/group/deepseek-v4-1-flash (low)` | 唯一总入口；极简纯文字问答；查额度并控制第二层原地切模型/换卷；转发任务；待拍板必推右侧 `Needs you` 事项卡（跨 Bot `handoff` 单由接单业主单口出卡，下游严禁重复建单或另挂卡）；关闭 `handoff` 回执 | **严禁亲自执行任何业务 `pwsh`/`ssh`/查库/改配置/重启**；**派完 `0.🧭主控` 或 `[工作者]` 立即一句话收尾，严禁原地轮询**；**严禁待拍板只用纯文字问而不建右侧事项**（全部靠 `SOUL.md` 顶置硬禁令锁死） |
| **第二层（固定大脑）** | 每 Bot 仅 1 条固定聊天<br/>`0.🧭主控：分析与规划，Neon / Sol` | 深度分析、故障根因定位、策略/架构规划；常规期保续航，按 `premium_upgrade_policy.plan_tiers` 三档矩阵（`20x` 全量升 `Astra 6.3`/`Carbon`、`5x` 按 `24h/50%` 择优、`standard` 普通档如 `plus`/`consumer` 两路禁升顶配）升档并在重置后自动回落；拍板后调用 `dispatch_execution.py` 派发第三层；**结论必须回传第一层** | **严禁亲自写代码、跑长命令或改线上**；不自行切模型 |
| **第三层（执行层）** | `dispatch_execution.py` 派发 `[工作者]` | Helium、Terra、DeepSeek 按并发、冲刺和额度分流，`low` 固定走 `free` | 完成后 2 分钟自动归档 |

> **三层豁免（`three_layer_exempt_bots`）与全聊天分级作用域**：
> - 纯中转或监督型 Bot（如 `Router`、`Hub`）不建 `0.🧭主控`，保留单主聊轻架构；`Router` 另挂专用 30m 巡查子聊 `1.🛡️`。
> - 受管制 Bot 的三层分流约束 Home 和注册的第二层主控。手动新建的独立或临时聊天可直接执行，保持原模型，豁免冲刺、回落和撞限自动切换。硬错误只提醒人工处理。固定自动化聊天依照其绑定执行巡查。普通支线达到换卷线时，同名续接沿用原底座、模型和 effort。 除 `three_layer_exempt_bots` 外，L1 Home 只派发、管理自己直派的 L3、收到回执后用 3–5 句明文汇报，并为待决事项建 `Needs you`。L1 禁止亲自改文件、读代码、跑业务命令或排查脚本、做复杂分析。无需分析的明确工作由 L1 直派 L3，且只由 L1 管理。复杂任务交 `💎agy主控` 或 `🧭gpt主控`，由接单的 L2 管理自己派出的 L3 并验收回报。

### 跨 Bot 派活：单业主建单 / 单口出卡（防重复事项与双弹窗）

多 Bot 协作时，一个任务常常由总控 Bot 接单后用 `orca orchestration handoff` 派给子机 Bot。若子机 Bot 也为同一件事新建自己的事项并挂 `Needs you` 卡片，右侧侧栏就会出现两张重复卡片、甚至双弹窗，主人也不知道该点哪一张。为此 `install_orca_integration.py` 在顶置硬禁令里追加第五条铁律，并在 `skills/quota-router/SKILL.md` 的 Layer 1 用英文条款 *Single-Owner Item & Needs-You Deduplication across Bots* 对齐：

- **唯一业主原则**：谁直接从主人手里接单，谁就是唯一建单与出 `Needs you` 卡片的业主（例如在总控 Bot 发起并 `handoff` 派给子机 Bot 的任务，总控是唯一业主）。
- **下游严禁重复出卡**：收到其他 Bot 发来的跨 Bot `handoff` 时，**严禁为同一件事重复新建本 Bot 事项，严禁自己另挂 `Needs you` 卡片**；遇到需要主人拍板 / 停手审批的节点，一律把方案选项与证据通过 `orca orchestration reply` 回传给发起方 Bot，由发起方在其唯一事项上单口出卡、获批后再下发。
- **例外**：仅当主人直接在本 Bot 聊天发起，或本 Bot 自身定时巡检独立发现（未走上游总控）时，才由本 Bot 建单出卡。
- **发送端自律**：上游 Bot 向其他 Bot 发 `handoff` 时顺带注明「【单口出卡：本台已建单跟踪，请勿重复建单或另挂 Needs you，需拍板请回传本台统一出卡】」，把约定随单传递。
- **单测护栏**：`test_install_orca_integration.py` 断言该条款被注入 `SOUL.md` 顶置硬禁令（紧跟「待拍板必进右侧事项」之后）、在 `build_policy` 第一层规则中同步简述、技能源文件含英文对照，且二次同步幂等（`changed_count=0`、条款各仅 1 处）。

### 第二层结论必须回传第一层（断链双保险）

`0.🧭主控` 干完只在自窗口输出、从不回传第一层，是第一层「派完即停」之后最容易断链的一环。

- `dispatch_branch.py` 给固定 `0.🧭主控` 派单时优先走 Orca 原生 `orca orchestration send --to bot:<Bot> --chat <session> --type handoff --subject ... --body-file <临时 UTF-8 文件> --json`（发完即清理临时文件），Orca 会原生附带 `[Reply: orca orchestration reply --id <msg_id> ...]` 双向回执通道；
- 仅当未传 `--bot`、或发送端环境报错（如 `no_active_sender_terminal` / `same_chat`）时才平滑回退旧的 `orca agent send`，输出 JSON 用 `delivery_mode: orchestration_handoff | agent_send_fallback` 标注（失败时另带 `handoff_error`）；
- `analysis_prompt()` 写死回传铁律：**严禁只在 `0.🧭主控` 聊天窗口里输出完事而不回传第一层**——有 `[Reply: ...]` 句柄就走 `orca orchestration reply --id <msg_id> --body-file <精炼结论文件>` 原路回传；无句柄（新建聊天 / 切模型重发 / `reply` 因 Home 换卷报 `terminal_not_found`）就走 `orca orchestration send --to bot:<BotName> --type handoff --subject '0.🧭主控结论：<任务简题>' --body-file <精炼结论文件>` 主动推回该 Bot 最新第一层主聊天（自动兼容 Home 换卷）；派了第三层 `[工作者]` 则等全部 `worker_done` 验收汇总后一次性回传。
- **防吞结论双保险（覆盖 Orca `don't repeat` 提示）**：第一层收到本 Bot 自己 `0.🧭主控` 的结论回执（`status` / `botAnswer` / `handoff`）时，即使 Orca 附带跨 Bot 卡片的「don't repeat, quote or summarize it」通用提示也必须无条件覆盖——严禁 `NO_REPLY` 或只写一句「下一步：…」，必须在主聊天最底部用 3–5 句结论先行明文向老大汇报；`analysis_prompt()` 随单要求 `0.🧭主控` 在回执末尾附提醒行 `【请第一层在主聊天底部用 3-5 句明文向老大总结本结论，勿因卡片折叠只写「下一步」或 NO_REPLY】`。

### 第二层 `0.🧭主控` 智能派包决策 6 条准则

1. **并行拆多包（多次调 `dispatch_execution.py`）**：互不依赖、无同文件写冲突的子任务（跨机器/独立模块/只读盘点）并发派发多个 `[工作者]`，收齐所有 `worker_done` 汇总验真后一次性回传第一层；会改同一批文件的活严禁并行。
2. **续用同一个任务包（`dispatch_execution.py --continue-dispatch <dispatch_id> --task "..." --handoff "..."`）**：同一项工作的返工、修小 Bug、追加同类收尾条件，且原工人未跑偏、未超 80 步上限 → 优先唤醒续用原 `dispatch:<id>`（支持 `ctx_xxx` 或 `dispatch:ctx_xxx`，走 `orca orchestration send`，复用上下文最省 Token，不调 `worker-start`）。
3. **必须新开任务包（不续用旧包）**：无关新任务、需要并行的子任务、需要独立盲审（`@verifier` 防先入为主）、原工人上下文过长（>80 步）或已跑偏、以及**原工人是 `free` 简单通道但新需求升级为正常/复杂任务**（绝不让旧 `free` 工人硬扛正常活）。
4. **档位分工**。普通与复杂任务用 `medium|high` 进入三主力评分，`low` 固定走 `free`。
   - L3 按周与 5h 较低余量计 0–100 分，任务匹配加 50 分。单边冲刺目标池空闲时加 200 分，每个在途任务扣 200 分。先比较软上限状态，再比较分数。三池同分按 Helium、Terra、DeepSeek 顺序选择。
   - `orca orchestration worker-list` 的活跃终端按实际 agent/model 统计，探针总超时 5 秒。结果表示派发时的观测，并行请求可能看到同一份负载。探针失败时停用载荷扣分与单池冲刺加分。
   - 更新鲜额度由 `collect_quota.py --read-only` 采集，保留对重置信号的读取。旧 `freecode_first` 链仅在用户启用 FreeCode 且任务类型为 `auto` 时保留。
5. **并发 ≤3 轨 + 公共出口文件串行合入**：按文件依赖拆小 PR，互不撞文件并发 **≤3 轨**；公共入口/导出文件统一最后串行合入。
6. **轻审与 CI 并行**：小改动（`<=8` 文件）主控直接审 Diff（0 冷启动）；中等 PR 推 Draft PR 跑云端 CI 同时并发起轻量只读 Diff 审（`dispatch_review.py --reviewer dsh|free`，**严禁重跑全仓测试**，必要时仅跑 `<=10s` 单点冒烟）。

### PR 临时 Worktree 24h 冷静期 & 开源提交棘轮

- **Worktree 24h 冷静期**（仅针对代码仓独立 git worktree PR 临时树）：手动建的树（`main`、常驻树、探索树）永久受保护，Bot 绝不自动删；自动建的 PR 临时 worktree 合入 `main` 后默认留 **24 小时冷静期**（保留验收微调热上下文），满 24h 确认 `MERGED`、工作区干净且无活跃终端再清。无独立 worktree 的 Bot 任务 `[工作者]` 会话仍保持干完 **2 分钟自动关闭归档**。
- **1 秒自动棘轮验收（`scripts/ratchet_check.py`）**：每次推送 GitHub 前先跑 `python scripts/ratchet_check.py`，一次性校验隐私泄漏（真实路径/内网 IP/私人端口/主机账号/非 example 邮箱/Token）、8 个主 CLI `--help` 冒烟、GBK 默认编码安全及 `config.example.json` 通用开箱默认值。

---

## 2. 双窗口 + 二维动态底线路由（5h + Weekly）

### 采集链路（3 源并行 + 可选 wb2api）

开源默认 `sol.quota_source = "orca"`（零 SSH/零 Magpie 依赖，直读 `orca account list --json` 的 `result.rateLimits.codex`）；走 Magpie 池时设 `sol.quota_source = "magpie"`（支持 `local_command` 或远端 `ssh_host`），`detect-env` 探测到 Magpie 网关但仍读 `orca` 时仅提示 `magpie_suggestion` 不强改。

`collect_quota.py` 使用 `ThreadPoolExecutor` 并发采集只读数据源（耗时从 ~14s 降到 ~6–8s）：

1. `orca account list --json`：识别当前选中的主账号 UUID 与缓存窗口；
2. `agy usage --json`：采集活跃 Antigravity 账号的实时 `5h` 与 `weekly` 剩余百分比；
3. `ssh <host> "docker exec ... magpie quota --json"`：采集远端网关机 Magpie 中的 Codex/GPT Pro 池剩余百分比；
4. （可选）`config.json -> wb2api` 启用且 `ssh_host` 非空时，把 wb2api 只读聚合积分并进同一线程池（`ssh ... python3 -c <base64 聚合脚本>`，只回传脱敏汇总数字，绝不影响主路由，详见 §7）。

所有邮箱、Token、历史费用明细（`holds`）在解析阶段即丢弃，不进入统一 JSON。写入 `--out` 与 `out/last-quota-snapshot.json` 一律走 `_atomic_write_text()`（同目录临时文件 + `os.replace`），并发读者不会读到半截 JSON。

### 决策规则（`quota_router.py -> decide_route`）

```text
Step 0 · 二维动态底线 compute_dynamic_budget(remaining_percent, reset_at, now, config, sprint_signal)
  周底线随「距有效周重置剩余小时」动态放低（config.json -> dynamic_budget.floor_schedule）：
    > 48h  → 10.0%
    24 ~ 48h → 6.0%
    12 ~ 24h → 3.0%
    <= 12h → 1.0%
  冲刺期（精确时间直接重置 <= 48h、临近自然重置 <= 18h，或常规周重置/已确认直接重置有效截止时间 <= 12h）→ sprint_floor_percent = 1.0%
  无 reset_at（或 possible 未确认传闻）不触发 12h 自动冲刺，无 reset_at 时安全回退静态 threshold_percent（10.0%）
  12h 倒数自动冲刺：单边进入 0 < hours_to_reset <= 12.0h（exact 或已确认 estimated 截止 reset_at）自动锁定该通道冲刺（20x 自动同底座升 Astra/Carbon，standard 档严禁升顶配）
  同时重置：双边均 <= 12.0h 或活跃冲刺相差 <= 6.0h → simultaneous_reset = True / sprint_provider = "both"，双边底线 1.0% 并恢复 --task-kind 正常双边分配
  档位 budget_tier：sprint / abundant / normal / conserve / exhausted

Step 1 · Gemini 主账号
  要求：status == "ok" 且 active == True 且 weekly > dynamic_floor 且 5h > 2%
  命中 → 路由至 Gemini Neon (antigravity / gemini-4-neon / high)

Step 2 · GPT Pro 接管（仅 plan == "pro"，Plus 与月窗口永久排除）
  要求：status == "ok" 且 weekly >= dynamic_floor 且 (无 5h 读数 或 5h > 2%)
  命中 → 路由至 GPT Pro Sol (codex / gpt-5.2-pro / medium)

Step 3 · 冲刺覆盖（reset_signals 给出确切重置时间时优先）
  Codex / GPT 直接重置 → 自动优先切 Sol 冲刺（reason = sol_direct_reset_sprint）
  Gemini 直接重置 → 锁定 Neon 冲刺（reason = neon_direct_reset_sprint）
  超过 48h 只提前 effective_reset_at，进入 48h 窗自动转冲刺；冲刺结束/已重置后回落常规顺序

Step 4 · 均不可用
  返回 status = "owner_decision_required" + owner_recommendations：
  - force_recommendation：余量相对最多的通道（说明绕过的门槛）
  - schedule_recommendation：最早重置时间（若因 5h 归零受阻，优先推荐更早的 5h 重置时间而非周重置）
```

- **`5h > 2%` 硬门控不可绕过**：动态底线与冲刺只影响「周底线」。
- `decide_route(..., reset_signals=None)` 返回体附带 `dynamic_budget` 摘要（每通道 `hours_to_reset` / `dynamic_floor` / `budget_tier` / `effective_reset_at` / `sprint_active`）。

---

## 3. 原地跨 Agent 切换与主控联动改名

- `dispatch_branch.py` 按 `bot_id`（而非易变的 Bot 显示名）查找 `config.json -> analysis_chats`；即使 Bot 在 Orca 中改名，也会自动迁移键名，**绝不重复新建 `0.🧭主控`**。
- 当实时额度指向的模型与当前 `0.🧭主控` 不同时，`switch_chat.py` 调用 `orca chat model`（官方支持时优先官方，否则自动走 PR #67731 旁路 CLI）在同一会话内原地跨 Agent 切换（保留完整对话历史，不动 Bot 默认配置），并自动把聊天标题同步为：
  - `0.🧭主控：分析与规划，Neon`
  - `0.🧭主控：分析与规划，Sol`

---

## 4. 全服动态枚举与全聊天分级换卷（`rollover_analysis.py`）

- **动态发现全服 Bot**：`collect_context_levels()` 用 `orca bot list --json` 动态枚举全服 Bot（与 `config.json` 的 `analysis_chats` / `three_layer_exempt_bots` 取并集；命令失败平滑回退 config 列表），新建 Bot 自动纳入，不再靠手工登记。
- **全聊天分级**：每个 Bot 的全部聊天都会测水位，排除 `Home`、固定 `0.🧭主控`、`归档·` 旧聊、`[工作者]` 临时子聊、已关闭聊天与 `config.json -> rollover_exempt_sessions`：

| 角色 | 判定 | warn / max | auto 行为 |
| :--- | :--- | :--- | :--- |
| `Home` | 主聊天 | `60` 条 / `8 万字` → `100` 条 / `14 万字` | 超线空闲 → 向该 Bot Home 发换卷 nudge（自落盘 `memory/handover-YYYY-MM-DD.md` 并把路径与核心未完事项置顶写入 `MEMORY.md`，再自跑 `orca bot new-chat --json`）；**仅当 Home 自身 `agent == dsh` 时才看 `5MB` 的 `dsh_mb` 触发**（`antigravity`/`codex` 永不触发，且自动排除同目录 worker 会话 jsonl） |
| `0.🧭主控` | 固定第二层 | `30` 条 / `4.5 万字` → `40` 条 / `6 万字` | 超线空闲 → nudge 该 Bot Home 后跑 `rollover_analysis.py rebuild`（新建 `0.🧭主控` → 旧聊改名 `归档·分析与规划（MM-DD）` → 摘要归档 `memory/` 并喂入新聊 → 原子更新 `config.json` → 自动 `chat close` 从侧边栏收起旧标签页、完整保留历史，`--keep-old-open` 跳过） |
| `branch` | 非自动化普通支线 | `60` 条 / `8 万字` → `100` 条 / `14 万字` | 超线空闲 → 向该 Bot Home 发支线 nudge，由该 Bot 整理摘要后跑 `rollover-branch`（摘要落盘 `memory/branch-handover-<slug>-YYYY-MM-DD.md`、原聊改名 `归档·<原标题>（MM-DD）`、`continue_branch.py --mode new-branch` 同名新开并喂摘要 → 自动 `chat close` 收起旧标签页、完整保留历史，`--keep-old-open` 跳过） |
| `automation_bound` | `orca automations list --json` 绑定固定 chat/session 的自动化子聊 | `80` 条 / `12 万字` → `120` 条 / `18 万字` | **只输出 `action: warn_automation_migrate`，绝不自动新建换卷（防断绑）**，超硬线进 `Needs you` 提醒人工原子迁绑 |

- **插件后台**：`worker.mjs` 每 2h 0-Token 跑 `rollover_analysis.py auto`（超时 180s）。无终端句柄的独立进程按候选链自动补 `--from`：`config.auto_rollover.sender_run_id`（`run:<id>`，durable 且业务 Bot 可回执）→ `orca_session_id:<Router Home chat>`（Orca 当前拒收 `session_caller_chat_not_declarable`，自动跳过）→ `bot:<sender_bot>` 兜底，有 session env 时不传。
- **nudge 静默收尾**：`home` / `analysis` / `branch` 三类 nudge 正文都写明「后台例行上下文保洁：完成后先 `orca orchestration reply --id <原消息ID> --body '已完成换卷'` 关掉 handoff，回执若报 `terminal_not_found` 忽略不重试，最终回复直接 `NO_REPLY`，不要在主聊天向主人播报换卷详情（仅换卷失败或有待拍板阻塞项才提醒主人）」。
- **性能**：bot 元数据 6 并发 + 全部会话 16 并发测量，并用 `out/rollover-levels-cache.json` 按 `lastActivityAt` 复用未变化聊天的计数（冷跑约 33s，热跑约 3s）。

> **DSH 底层体积防漏检**：仅统计 Orca 外层对话条数时，大量 `pwsh` 工具输出可能导致底层 `session.v4.jsonl` 膨胀到数 MB 却只显示十几条外层消息。`rollover_analysis.py` 额外检查最新活跃的 `session.v4.jsonl` 体积，并加 `messages >= 8` 防误判门控，防止刚换完的新 Home Chat 被旧文件误触发。

---

## 5. Muse 重置信号接入与 30m 收件箱兜底

链路：Muse → Hub `codex-gemini-reset-forward` → Router，由 `reset_signals.py` 写入 `out/reset-signals.json`（运行态文件，不入库）并判定：

| # | 信号 | action | 处理 |
| --- | --- | --- | --- |
| 1 | `kind == reset_card`（重置卡 / banked reset / 到期提醒） | `ignore` | 完全忽略：不改时间/阈值、不冲刺、不推送；靠 `collect_quota.py` 周余量单次突增 `>= 15%`（`out/last-quota-snapshot.json`）自动识别手动兑换并解救援冷却 |
| 2 | `certainty == possible`（可能重置 / 未确认落地）或 `kind == unknown`（类型未说明） | `ignore_keep_plan` | 仅落盘留痕，按原计划走；**绝不冲刺、不改时间、不切模型** |
| 3 | `direct_reset` + `confirmed_scheduled` + `time_precision == exact` | `reset_at > now` → `sprint`；否则 `refresh_now` | 提前该通道有效重置时间并激活冲刺（Codex→Sol / Gemini→Neon）；已过重置时刻则清冲刺并立刻强刷额度 |
| 4 | `direct_reset` + `confirmed_scheduled` + `time_precision in (estimated, none)` | `notify_owner` | 不自动冲刺、不擅自切模型；`needs_owner_push = True`，巡查进 `needs_owner_items` 建 **`Needs you`** 卡片请主人拍板 |
| 5 | `direct_reset` + `completed`（已重置落地） | `refresh_now` | 终结该通道此前所有活跃冲刺信号，强刷实时额度、解冷却、恢复常规路由 |

- **事件去重 / 状态升级**：按 `event_id`（`reset-watch-<ID>`）存储；同一事件从 `possible` / `estimated` 升级到 `exact` / `completed` 会覆盖更新，同级或更低状态才被去重忽略。
- **时间提取优先级（#163 口径）**：正文会把「公告时间」与「详细重置时间」分开写，因此解析按序取时间 —— ① `精确时间\s*[：:]`；② `(?:详细重置时间|预计重置时间|重置时间|到期时间)\s*[：:]`（允许中间带 `约/估算` 前缀）；③ 都没有才回退扫描全文，且先整行剔除以 `公告时间 / 发布时间 / 检测时间 / 发帖时间` 开头的行，避免把公告时间误当成重置时间。
- **30m 巡查 0-Token 收件箱兜底**：`auto_patrol_rescue.py` 每轮先跑 `reset_signals.sync_from_orca_inbox()`（`orca orchestration inbox --full --json --limit 50`，读 `config.json -> reset_signals.inbox_thread`，默认 `codex-gemini-reset-forward`），只认正文含 `reset-watch-<ID>` 的真实 Muse 重置事件（`转发格式` / `对齐补充` / `纳入…口径` / `回执确认` 等规则对齐帖一律忽略，`#161/#163/#166` 绝不当真事件），按消息时间顺序 `ingest` 入库并输出 `muse_reset_status`（`inbox_checked` / `inbox_matched` / `newly_ingested` / `active_sprints` / `pending_owner_notifications` / `recent_signals_24h` / `has_reset_feedback` / 中文 `summary`）。重置卡或可能重置只记 `has_reset_feedback` 保持 precheck 全绿 0 唤醒；精确时间直接重置或已重置落地会立刻驱动紧随其后的 `collect_quota.py` 刷新并进冲刺/恢复。

---

## 6. 30 分钟 0-Token 自动巡查救援与降噪

`auto_patrol_rescue.py` 采用「**0-Token `precheck` + 规则内自动救援 + 规则外 `Needs you`**」三段式闭环：

1. **并行扫描（~18s）**：`ThreadPoolExecutor(max_workers=5)` 同时跑实时额度、`supervise_bots`、全服模型盘点（`scan_model_chats`）、失败队列扫描（`manage_queues`）、0-Token 工作者看门狗（`scan_stalled_workers`）、Muse 收件箱兜底与 `runsIn: new` 定时任务检查。
2. **全绿 0 Token 跳过 + 防假绿**：无任何异常时 `precheck` 输出 `ALL_CLEAN` 并返回 **exit code 1**，Orca 调度器直接跳过本次唤醒（消耗 0 Token）；扫描自身抛错时顶层 `try/except` 写 `out/patrol-precheck-error.json` 并返回 **exit 0**（唤醒巡查建 `Needs you`），绝不伪装全绿。
3. **误报降噪（`supervise_bots.py`）**：
   - 仅扫描 6 小时内活跃未关闭聊天；
   - 优先识别真实硬错误前缀（`[error]`、`ENOENT:`、`DeepSeek couldn't start`、`unknown model option`、`429`、`用量上限`）；
   - **尾部 `kind == "error"` 实读（`check_trailing_error`）**：Orca 红框永远进不了 `orca bot chats --json` 的 `lastSaid`（`lastSaid` 还是上一轮成功回复，甚至带 `— 执行端：` 命中 `COMPLETED_REPORT_RE` 直接返回 `False`，所以 `429` / `code:6004` / `503` / `rate_limit_error` / `usage limit` / `ENOENT` 整类漏报）。改为对全服非关闭、6h 内活跃聊天（实测约 29 条）用 `ThreadPoolExecutor(max_workers=8)` 并行 `orca agent read <chat_id> --limit 4 --json`，按 `out/supervise-tail-cache.json`（`session_id + lastActivityAt`，原子写 `tmp + os.replace`）复用未变动聊天，热跑约 0.6s。判定：从最新条目往前（跳过 `tool` 与空文本），停在 `kind == "error"` 且其后没有新的带文本 `role == "assistant"` 成功回复、也不是 `state == "working"` 重试中 → `kind = model_or_quota_failure` + `error_source = "trailing_error_entry"` + `snippet = error.text[:260]`；用户发「继续」拿到新回复后尾部不再是 `error`，绝不误报；`state == "working"` 只记 `trailing_error_check.retrying`，不误打断；
   - `FAILURE_RE` 另覆盖 `code":6004`、`超出频率限制`、`soft_rate`、`503 UNAVAILABLE`、`rate_limit_error`；`COMPLETED_REPORT_RE` 补 `已自愈 / 已处理完 / 不用换卷`，防「已自愈汇报正文引用 503 UNAVAILABLE」误报；
   - 过滤正常复盘/汇报正文中顺带提及“额度/ENOENT/quota-router”的段落，确保异常清单 0 误报。
4. **分层处置**：
   - **明确规则内**：空闲 Gemini↔GPT 互切（附 2h 冷却与 24h ≥2 次防震荡熔断）、清理已知瞬态授权/限流失败排队、精确时间直接重置冲刺切空闲固定分析聊（并在冲刺结束后切回）、周余量突增 `>= 15%` 清救援冷却。
   - **规则外一律建 `Needs you`**：双额度同低、未约定模型（DeepSeek / wb2api / `lite` 兜底耗尽 / `free` / Claude）出错、**尾部 `kind == "error"` 实读命中但属非 Neon/Sol 通道**（`dsh / wb2api` 429 / `code:6004` / `rate_limit_error` → `trailing_error_needs_owner`，绝不再静默漏报）、受保护模型（Astra/Carbon/Opus）出错、`ENOENT` 会话损坏、运行中聊天需确认强停、`runsIn: new` 定时任务滞留耗尽通道、**已确认直接重置但未给具体时间**、**插件自动换卷停摆超 6h**（`out/auto-rollover-state.json` 超 6h 未更新 → `auto_rollover_stalled`）、**自动化固定子聊超硬线**（`automation_chat_needs_migration`）、`precheck` 自检崩溃。
5. **巡查战报（严禁 `NO_REPLY` 隐身）**：被唤醒后即使本轮 0 切换、0 清理、`needs_owner_items` 为空，也要在巡查子聊内输出 4 行精简战报（北京时间 + 战报 / Gemini·GPT 余量与动态档位 / **Muse 重置反馈** `muse_reset_status.summary` / 全服状态）；`muse_reset_status` 随 `out/patrol-findings-live.json` 输出。

### 6.1 Antigravity Cloud Code 瞬时 503（`unknown model key MODEL_PLACEHOLDER_*`）识别与两级轻兜底

- **根因**：Antigravity Cloud Code 瞬时 503 时 AGY 把错误写成**普通 `assistant` 消息**（`⚠ failed to construct executor: unknown model key MODEL_PLACEHOLDER_M532: model not found`），Orca 记 `completed (error: null)` 且**不生成 `kind == "error"`**，上面那套只认 `kind == "error"` 的尾部实读与只认错误词的 `FAILURE_RE` 全部漏掉。
- **识别（`supervise_bots.py`）**：`HARD_SYSTEM_ERROR_RE` 新增 `^\s*(?:⚠\s*)?failed to construct executor\b` 与 `^\s*(?:⚠\s*)?unknown model key\s+MODEL_PLACEHOLDER_[A-Za-z0-9_]+`；`FAILURE_RE` 新增 `failed to construct executor|unknown model key\s+MODEL_PLACEHOLDER_[A-Za-z0-9_]+`；`is_agy_transient_model_key_error()` 要求同时含 `failed to construct executor` 与 `unknown model key` / `MODEL_PLACEHOLDER_`。尾部实读把「`kind == "message"` + `role == "assistant"` 且正文直接命中 `HARD_SYSTEM_ERROR_RE`、不命中 `COMPLETED_REPORT_RE`」判为 `error_source = "trailing_hard_error_message"`，命中 AGY 模式打 `failure_subtype = "agy_transient_model_key"` 并保留 `last_activity_at`；复盘/汇报正文引用该字符串一律不误报。
- **两级轻兜底（`auto_patrol_rescue.py`）**：先过「绑定启用定时任务 `nextRunAt <= 30 分钟` → `skipped_soon_automation_retry`」与「`busy` / 距上次活动 `< 120s` → 静默等待」两道闸；**第 1 级** `agy.usage ok == True` + 距上次活动 `>= 120s` + 2h 内未轻试 → `auto_retryable`，`execute` 原位 `orca agent send` 轻推 1 次并写 `agy_503_retries`（每聊每 2h 至多 1 次）；**第 2 级** 轻试已用完仍再败或 `agy.usage` 仍失败 → `gpt-sol` 可用（高于动态底线且 `5h > 2%`）则 `auto_switchable` 切 `sol`，否则 `agy_503_no_fallback` 进 `needs_owner_items`。**绝不切 AGY 账号**。

### 6.2 0-Token 工作者停滞/弹窗看门狗（`config.json -> worker_monitor`，v3.9 · Win 事项 433 方案 1）

- **配置**：`worker_monitor = {"enabled": true, "stalled_minutes": 25}`（默认 25 分钟，硬夹在 `20~30` 分钟之间）。
- **纯确定性扫描**：`auto_patrol_rescue.scan_stalled_workers(config, agents_payload=None, workers_payload=None, now_ms=None)`，payload 与 `now_ms` 可注入单测；orca 命令失败只记 `errors` 平滑降级，绝不阻断主巡查。
  - **规则 A（等人工弹窗，立刻告警）**：`orca agent list --json` 或 `orca orchestration worker-list --json`（+ 对活跃/非终态 dispatch 按需 `worker-show --dispatch` 查 `waitingOnHuman`）里任意在途 worker/agent `waitingOnHuman == True`（或 `"yes"`）或 `state ∈ {blocked, waiting_permission}` → **立刻**进 `needs_owner_items`（`category = worker_waiting_human`），**不等待 25 分钟**。
  - **规则 B（静默停滞）**：`state == working` 的第三层工作者/子会话 `updatedAt` 距今 `>= stalled_minutes` → `category = worker_stalled`（写明 Bot/workspace、session/dispatch、标题与已停滞分钟数）。
  - 终态 dispatch（`succeeded/failed/stopped` 或 `liveness == exited`）一律不查 `worker-show`，省调用；活跃/空闲/已完成工作者零误报，全绿仍 `precheck exit 1`。
- **巡查输出**：`findings["worker_monitor_summary"] = {checked, waiting_human_count, stalled_count, stalled_minutes}`（+ 失败时 `errors`），并同步进 `summary.worker_waiting_human` / `summary.worker_stalled` 与 `has_action`。

---

## 7. 控制台插件（`trusted-worker` v0.4.0）与运行时兜底

- **入口与状态栏**：`zap` 图标独立面板 + 右下角状态栏实时显示 Magpie GPT Pro 周余量（低于阈值标红，含冲刺态），每 15 分钟 0-Token 静默刷新，点击直开面板；后台每 2h 0-Token 跑 `rollover_analysis.py auto`。
- **可选 wb2api 聚合卡片**：`config.json -> wb2api`（`enabled` / `ssh_host` / `ssh_connect_timeout_seconds` / `config_path` / `overview_url`）；`collect_quota.py` 并行 `ssh …` 远端读 `config_path` 的 `api_key` 调 `overview_url`，**只回传脱敏汇总数字**（绝不回传 `api_key` / `nickname` / `uid`），`quota_router.summarize_wb2api_overview()` 纯聚合 `credits_remaining / credits_total / remaining_percent / total_accounts / healthy_accounts / cooling_accounts / disabled_accounts / sticky_sessions`（禁用账号不计入），写入 `unified-quota-live.json` 顶层 `wb2api`；未启用 / 失败绝不影响 Gemini·GPT 路由决策。面板在 `GPT · 周` 行下方渲染 `wb2api · 积分` 行，未启用时不占版面。
- **ssh 源加固**：`~/.ssh/config` 存在时显式带 `-F`（服务 / Electron 子进程的 HOME 与交互 shell 可能不同）；`magpie.quota` 与 `wb2api.overview` 首次 `exit_code=255` 或超时后隔 `0.8s` 自动重试一次（源记录多一个 `attempts`）；ssh 传输层失败把 stderr 归一成白名单短类别（`hostname_unresolved` / `connection_refused` / `connection_timed_out` / `permission_denied` / `network_unreachable` / `host_key_unverified` / `ssh_failed`），绝不回显主机名 / IP / 用户名 / 密钥。
- **`PROGRAMDATA` 补齐**：插件 worker 的 Electron 风格 env 缺 `PROGRAMDATA`（Windows OpenSSH 必需，缺失会 ~12ms 退出 255 且 stderr 全空）；`worker.mjs -> ensureWindowsEnv()` 与 `collect_quota._ssh_subprocess_env()` 两侧按 `SystemDrive` / `USERPROFILE` 补齐 `PROGRAMDATA / SystemRoot / WINDIR / ComSpec / SYSTEMDRIVE / USERPROFILE / HOME`，已有变量一律不覆盖。
- **原子写盘 + 快照兜底**：`--out` 与 `out/last-quota-snapshot.json` 全程原子替换；`worker.mjs -> loadState()` 缓存 `lastValidQuota`，`QUOTA_OUT` 读失败时依次回退「内存上次成功配额 → `out/last-quota-snapshot.json`」（`restored_from_snapshot=true` + `generated_at`），面板显示「（历史快照）· 等待下次刷新」而不是「暂无快照」；`state.quotaOrigin` 记录 `live / memory / snapshot / none`。
- **额度行常驻**：`GPT · 周` 与 `wb2api · 积分` 两行在任何状态下都渲染，失败轮用 `last_known`（各带 `captured_at`）显示「（拉取失败）· 上次 X%」，状态栏区分 `GPT: 拉取失败`（warning）与 `GPT: 待刷新`。

---

## 8. 急刹车转向 / 按需 `@verifier` 盲审 / 省流定档（v3.9 · Win 事项 433）

### 铁律

付费增强功能需主人明确指定，免费池按下方规则使用最高可用强度。

### 8.1 急刹车转向 `dispatch_branch.py --steer`

- 仅在**复用已有固定 `0.🧭主控`（`existing_session`）且无需切模型**时生效：原生 `orca orchestration send --type handoff ...` 追加 `--interrupt`，回退 `orca agent send` 追加 `--now`；输出 JSON 增加 `"steered": bool(args.steer)`（切模型 / 新建聊天路径恒为 `false`）。
- **只对正在运行的第二层 `0.🧭主控` 急刹车/急补关键条件有效；实测 `--interrupt` 对 `dsh` 第三层工人无效**（help 文本、SKILL 与 README 均已注明）。

### 8.2 按需轻量 `@verifier` 只读盲审 `dispatch_review.py --reviewer dsh|lite`

- `--reviewer dsh` → `dsh / nas/group/deepseek-v4-1-flash / high`；`--reviewer lite` → `dsh / nas/group/lite / high`（4 免费 NIM + Flash 兜底）；agent/model/effort 读 `config.diy.layers.execution.choices`，缺省落回硬编码兜底。
- 盲审 spec：**严格只读**（不改业务代码/配置、不 git 提交、不碰线上）、**不继承作者偏见**（只认真实 `git diff`/改动文件与亲手复跑的输出）、复跑验证命令、逐条对照验收清单、输出 `VERDICT: PASS | FAIL` + 缺陷清单、完成后 2 分钟自动关闭归档；JSON 输出带 `trigger = explicit_manual`。
- 原有 `--mode bilateral|trilateral|single`（Carbon/Astra/Opus）路径 100% 向后兼容。


### 8.3 按额度档位调整 effort

- `branch_spec(route, config, *, budget_tier=None, effort_override=None, is_new_chat=False)` 保持元组返回向后兼容；`branch_spec_detail()` 给出 `effort_source` 与 `conserve_downgraded_effort`。

### 执行与推理强度规则

- 付费增强功能（如 `@verifier` 盲审）仅在主人明确点名时运行；高风险任务可建议主人使用。`dispatch_execution.py` 不自动阻塞式会审。付费模型的 `xhigh` 仅显式指定；生产 `out/unified-quota-live.json` 不得被测试修改。

- **Opus 仅限第二层**：AGY Opus 5.5、Claude Code Opus 5.6 / Fable 只做设计、方案评审、建议与验收，严禁直接改代码、改 UI 或跑测试；实际写码、页面修改与测试交第三层 Helium / Terra / DeepSeek。
- **同仓串行与自愈重派**：并行写码只用于不同仓库或独立 worktree；同一 git 工作区默认串行。第三层因并发占仓或瞬时抖动 outcome=failed 时，上层等待前置任务结束后自动重派一次，再失败才上报主人。
- **自适应 effort**：L1 稳态 medium；L2 实时额度 sprint/abundant 为 high、normal/conserve 为 medium（默认 low 保留 low），仅空闲同底座原地调整；L3 付费 Helium/Terra/DeepSeek 按 complexity medium/low→medium、high→high，不自动选 xhigh，free 默认 xhigh，不支持则降 high；底座不支持的强度按其支持列表适配。显式 effort 优先。


## 派单与跨 Bot 协作防添油加醋铁律

向上、向下及跨 Bot 派单时，原样转达主人原话、适用 SKILL.md 路径与硬边界；使用 `--owner-verbatim` 传递原文，不得添油加醋或放大解读。适用工作区/Bot 的 SKILL.md 优先于派单口头转述；禁止把局部 Case 或与 Skill 重叠的规则写入 MEMORY.md。

## 每周日 20:00 全服记忆洁净巡检（人拍板再删，绝不盲删）

运行 `python <QUOTA_ROUTER_DIR>/audit_memory_hygiene.py precheck --out <report.json>`；全绿 exit 1 跳过，有超标或疑似 Skill 重叠 exit 0。执行 `python <QUOTA_ROUTER_DIR>/audit_memory_hygiene.py audit --out <report.json> --md-out <report.md>` 生成只读候选报告，可用 `--bots-dir` 和 `--max-bytes`、`--max-lines`、`--warn-soul-bytes` 覆盖默认值。每周日 20:00 使用 `templates/memory-hygiene-automation-prompt.md`；只建 Needs you 请主人确认候选，确认后才允许按其具体决定处理，绝不盲删。
