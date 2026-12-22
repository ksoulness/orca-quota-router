# 系统架构详解（v3）

本文档说明 **Orca Quota Router v3** 的完整工程设计，覆盖三层职责划分、双窗口路由决策、原地跨 Agent 切换、上下文双水位换卷、0-Token 自动巡查与误报降噪。

---

## 1. 为什么是「三层强分流」架构？

在多 Bot 长期运行的 Orca 环境里，直接让每个 Bot 在主聊天里“一把梭”会带来 4 个典型痛点：

1. **费用失控**：日常问答、收发消息、机械巡检全跑在贵模型（Gemini Neon / GPT Pro Sol）上，很快打穿 5h/周额度。
2. **上下文迅速腐烂**：主聊天里夹杂大量 `pwsh`/日志/代码工具输出，几小时就膨胀到数 MB，推理质量断崖下降。
3. **撞限后上下文断裂**：额度耗尽时手工新开聊天会丢上下文；若不切换，定时任务会在队列里不断堆积红色失败卡片。
4. **越权惯性**：如果 `SOUL.md` 上半段写了「一步闭环免问直做」、底部才写三层路由，轻量模型（如 Flash）会在主聊天里直接跑 `pwsh`/查库/改配置。

### v3 三层分工

| 层级 | 运行位置与默认模型 | 唯一职责 | 绝对禁区 |
| :--- | :--- | :--- | :--- |
| **第一层（前台总控）** | Bot Home Chat<br/>`dsh / nas/group/deepseek-v4-1-flash (low)` | 唯一总入口；极简纯文字问答；查额度并控制第二层原地切模型/换卷；转发任务；待拍板必推右侧 `Needs you` 事项卡；关闭 `handoff` 回执 | **严禁亲自执行任何业务 `pwsh`/`ssh`/查库/改配置/重启**；**派完 `0.🧭主控` 或 `[工作者]` 立即一句话收尾，严禁原地轮询**；**严禁待拍板只用纯文字问而不建右侧事项**（全部靠 `SOUL.md` 顶置硬禁令锁死） |
| **第二层（固定大脑）** | 每 Bot 仅 1 条固定聊天<br/>`0.🧭主控：分析与规划，Neon / Sol` | 深度分析、故障根因定位、策略/架构规划；拍板后直接调用 `dispatch_execution.py` 派发第三层 | **严禁亲自写代码、跑长命令或改线上**；不自行切模型 |
| **第三层（执行层）** | `orca orchestration worker-start`<br/>`[工作者]` 嵌套子聊天 | 所有具体干活、只读取证、代码改造、授权贵模型自干（`self-neon/sol`）、会审（Carbon/Astra/Opus） | 严禁裸跑 `orca agent launch` 在侧边栏堆永久聊天；**完成后 2 分钟自动关闭归档** |

> **三层豁免（`three_layer_exempt_bots`）与专项聊天特区**：
> - 纯中转或监督型 Bot（如 `Router`、`Hub`）不建 `0.🧭主控`，保留单主聊轻架构。
> - 三层分流限制与自动换卷**仅对每个业务 Bot 的「主聊天（Home，`home: true`）」与「`0.🧭主控：分析与规划`」两条聊天生效**；主人在任意 Bot 下手动新建的独立特殊聊天自动豁免三层干活限制与自动换卷，可直接在该聊天内执行专项任务，同时仍保留 Router 30m 巡查的撞限/无额度自动原地切模型兜底。

---

## 2. 双窗口实时额度路由（5h + Weekly）

### 采集链路（3 源并行）

`collect_quota.py` 使用 `ThreadPoolExecutor(max_workers=3)` 并发采集三路只读数据源（耗时从 ~14s 降到 ~6–8s）：

1. `orca account list --json`：识别当前选中的主账号 UUID 与缓存窗口；
2. `agy usage --json`：采集活跃 Antigravity 账号的实时 `5h` 与 `weekly` 剩余百分比；
3. `ssh <host> "docker exec ... magpie quota --json"`：采集远端网关机 Magpie 中的 Codex/GPT Pro 池剩余百分比。

所有邮箱、Token、历史费用明细（`holds`）在解析阶段即丢弃，不进入统一 JSON。

### 决策规则（`quota_router.py -> decide_route`）

```text
Step 1 · Gemini 主账号
  要求：status == "ok" 且 active == True 且 weekly > 10% 且 5h > 2%
  命中 → 路由至 Gemini Neon (antigravity / gemini-4-neon / high)

Step 2 · GPT Pro 接管（仅 plan == "pro"，Plus 与月窗口永久排除）
  要求：status == "ok" 且 weekly >= 10% 且 (无 5h 读数 或 5h > 2%)
  命中 → 路由至 GPT Pro Sol (codex / nas/group/gpt-6-2-sol / medium)

Step 3 · 均不可用
  返回 status = "owner_decision_required" + owner_recommendations：
  - force_recommendation：余量相对最多的通道（说明绕过的门槛）
  - schedule_recommendation：最早重置时间（若因 5h 归零受阻，优先推荐更早的 5h 重置时间而非周重置）
```

---

## 3. 原地跨 Agent 切换与主控联动改名

- `dispatch_branch.py` 按 `bot_id`（而非易变的 Bot 显示名）查找 `config.json -> analysis_chats`；即使 Bot 在 Orca 中改名，也会自动迁移键名，**绝不重复新建 `0.🧭主控`**。
- 当实时额度指向的模型与当前 `0.🧭主控` 不同时，`switch_chat.py` 调用 `orca chat model`（官方支持时优先官方，否则自动走 PR #67731 旁路 CLI）在同一会话内原地跨 Agent 切换（保留完整对话历史，不动 Bot 默认配置），并自动把聊天标题同步为：
  - `0.🧭主控：分析与规划，Neon`
  - `0.🧭主控：分析与规划，Sol`

---

## 4. 上下文双水位防膨胀换卷（`rollover_analysis.py`）

同时监控 **L1 Home Chat** 与 **L2 固定 `0.🧭主控`** 的上下文健康度：

| 层级 | 预警线（`warn`） | 换卷线（`rollover`） | 换卷执行方式 |
| :--- | :--- | :--- | :--- |
| **L1 Home Chat** | 60 条 / 80k 字 / 底层 DSH 3.0 MB | 100 条 / 140k 字 / 底层 DSH 5.0 MB | 唤醒第一层将未完事项落盘 `memory/handover-YYYY-MM-DD.md` 后自跑 `orca bot new-chat` |
| **L2 `0.🧭主控`** | 30 条 / 45k 字 | 40 条 / 60k 字 | 等空闲后提炼 ≤500 字摘要，跑 `rollover_analysis.py rebuild`：新建 `0.🧭主控` → 旧聊改名 `归档·分析与规划（MM-DD）` → 摘要归档 `memory/` → 原子更新 `config.json` |

> **DSH 底层体积防漏检**：仅统计 Orca 外层对话条数时，大量 `pwsh` 工具输出可能导致底层 `session.v4.jsonl` 膨胀到数 MB 却只显示十几条外层消息。`rollover_analysis.py` 额外检查最新活跃的 `session.v4.jsonl` 体积，并加 `messages >= 8` 防误判门控，防止刚换完的新 Home Chat 被旧文件误触发。

---

## 5. 30 分钟 0-Token 自动巡查救援与降噪

`auto_patrol_rescue.py` 采用「**0-Token `precheck` + 规则内自动救援 + 规则外 `Needs you`**」三段式闭环：

1. **并行扫描（~18s）**：`ThreadPoolExecutor(max_workers=4)` 同时跑实时额度、`supervise_bots`、全服模型盘点（`scan_model_chats`）、失败队列扫描（`manage_queues`）及 `runsIn: new` 定时任务检查。
2. **全绿 0 Token 跳过**：无任何异常时 `precheck` 输出 `ALL_CLEAN` 并返回 **exit code 1**，Orca 调度器直接跳过本次唤醒，**消耗 0 Token**。
3. **误报降噪（`supervise_bots.py`）**：
   - 仅扫描 6 小时内活跃未关闭聊天；
   - 优先识别真实硬错误前缀（`[error]`、`ENOENT:`、`DeepSeek Harness couldn't start`、`unknown model option`、`429`、`用量上限`）；
   - 过滤正常复盘/汇报正文中顺带提及“额度/ENOENT/quota-router”的段落，确保异常清单 0 误报。
4. **分层处置**：
   - **明确规则内**：空闲 Gemini↔GPT 互切（附 2h 冷却与 24h ≥2 次防震荡熔断）、清理已知瞬态授权/限流失败排队。
   - **规则外一律建 `Needs you`**：双额度同低、未约定模型（DeepSeek / wb2api / `lite` 兜底耗尽 / `free` / Claude）出错、受保护模型（Astra/Carbon/Opus）出错、`ENOENT` 会话损坏、运行中聊天需确认强停、`runsIn: new` 定时任务滞留耗尽通道。
