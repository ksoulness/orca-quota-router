# 上游重置监控（Muse / 外部 Agent）配置与接入指南

> 适用：上游监控 Agent（以 **Muse** 为例，也可以是任意自定义定时监控脚本 / 云端 Agent）接入本机 `quota-router` 的 `reset_signals.py` 重置信号引擎。
> 分工铁律：上游只做「盯官方源 + 发一条标准消息」，本机 0 Token 做「解析 → 去重与状态升级 → 5 条规则判定 → 冲刺 / 推送 / 忽略」。
> 全文通用化脱敏，不含任何私有域名、群名、邮箱、IP、Token 与本地绝对路径，可直接对外公开。

---

## 1. 整体链路

```mermaid
flowchart TD
    SRC["官方 / 公开数据源<br/>公开重置追踪页 · 官方状态页 / 产品公告 · 维护者公开公告"] --> AGENT["上游监控 Agent<br/>（Muse 或任意自定义定时监控脚本）"]
    AGENT -->|"核对确认后按模板生成<br/>一条带 reset-watch-ID 的标准消息"| A["方式 A：中转 thread（默认 codex-gemini-reset-forward）<br/>中转 Bot handoff 直转 bot:Router"]
    A -->|"每 30m 0-Token 兜底"| INBOX["orca orchestration inbox<br/>reset_signals.sync_from_orca_inbox()"]
    AGENT -->|"方式 B：外部脚本 / Webhook"| CLI["reset_signals.py ingest / record"]
    INBOX --> STORE["out/reset-signals.json<br/>（运行态文件，不入库）"]
    CLI --> STORE
    STORE --> ENGINE["parse_muse_text → record_signal（去重 / 状态升级）<br/>→ classify_reset_signal（5 条规则）"]
    ENGINE --> R1["action = sprint → 冲刺切通道"]
    ENGINE --> R2["action = notify_owner → 推送 Needs you"]
    ENGINE --> R3["action = ignore / ignore_keep_plan → 忽略 / 按原计划"]
    STORE --> CQ["collect_quota.py → decide_route()<br/>有效重置时间 + 动态底线 + 冲刺门控"]
    STORE --> PATROL["auto_patrol_rescue.py precheck<br/>muse_reset_status"]
```

| 环节 | 谁做 | 产出 |
| --- | --- | --- |
| 监测官方 / 公开数据源 | 上游监控 Agent（Muse / 自定义脚本） | 原始事实：公告时间、重置时间、通道、范围、原因、来源 |
| 按模板生成消息 | 上游监控 Agent | 一条带 `reset-watch-<ID>` 的标准文本 |
| 传输 | 中转 thread 的 `handoff`，或 CLI / Webhook | 一条消息 / 一次 CLI 调用 |
| 解析 + 去重 + 判定 | 本机 `reset_signals.py`（0 Token、不联网、不跑子进程） | `out/reset-signals.json` + `action` |
| 落地 | `collect_quota.py` / `auto_patrol_rescue.py` | 冲刺切分析聊 / 推 `Needs you` / 忽略 |

### 1.1 上游该看哪些源

- **公开的重置追踪页**（无需登录、任何人可复核）；
- **官方状态页 / 官方产品公告 / 官方公告帖**；
- **官方或维护者本人公开发布的说明**。

原则上只有官方 / 公开可复核来源才发；第三方传闻、转述、猜测一律不发（**不发比发错安全**）。
只有官方来源自己说「可能重置」时，才允许发「可能重置」。

### 1.2 本机收到之后发生什么

1. `parse_muse_text(text)`：从中文原文里抽出 `event_id`（`reset-watch-<ID>`）、`provider`、`kind`、`certainty`、`time_precision`、`reset_at`。
2. `record_signal(store, signal)`：按 `event_id` 去重；同一事件等级更高时覆盖升级，同级或更低直接丢弃。
3. `classify_reset_signal(signal)`：按 5 条规则给出 `action`。
4. 落盘 `out/reset-signals.json` → `collect_quota.py` 的 `decide_route()` 读它算有效重置时间与动态底线；`auto_patrol_rescue.py precheck` 读它决定冲刺切通道或推 `Needs you`（切换决策首要看 **实时剩余额度 + 距重置剩余时间 + 是否触发 Muse 直接重置**，再叠加套餐三档门控）。
5. 执行完 `reset_signals.py ingest` + `collect_quota.py`（刷新插件实时快照）+ 按需 `auto_patrol_rescue.py execute` 后，务必同步回执协作板（经 Hub 转 `codex-gemini-reset-forward`）。
6. `reset_signals.py prune` CLI 默认每通道至少保留最近 5 条（`--keep-recent-per-provider 5`），供插件面板第 2 页「🔄 重置说明」实时展示最近 5 次 GPT / Gemini 重置记录与倒计时。

### 1.3 5 条判定规则总表（`classify_reset_signal`）

| # | 信号 | action | 本机行为 |
| --- | --- | --- | --- |
| 1 | `kind == reset_card`（重置卡 / banked reset / 到期提醒） | `ignore` | 什么都不做：不改预期重置时间、不改阈值、不冲刺、不推送、不打搅 |
| 2 | `certainty == possible`（可能重置 / 未确认落地）或 `kind == unknown`（类型未说明） | `ignore_keep_plan` | 只落盘留痕，**按原计划走**，严禁冲刺 / 改时间 / 切模型 |
| 3 | `direct_reset` + `confirmed_scheduled` + `time_precision == exact` | `reset_at > now` → `sprint`；`now >= reset_at` → `refresh_now` | 提前有效重置时间 + 激活该通道冲刺；过点则强刷实时额度 |
| 4 | `direct_reset` + `confirmed_scheduled` + `time_precision in (estimated, none)` | `notify_owner` | `needs_owner_push = True`，推 `Needs you` 请负责人拍板，绝不自动冲刺 |
| 5 | `direct_reset` + `completed`（已重置落地） | `refresh_now` | 终结该通道全部活跃冲刺信号并强刷实时额度 |

- 状态等级 `state_rank = (kind, certainty, time_precision)`，从低到高：`unknown(0) < reset_card(1) < direct_reset(2)`、`possible(0) < confirmed_scheduled(1) < completed(2)`、`none(0) < estimated(1) < exact(2)`。
- `reset_card` / `possible` 两类信号**绝不**触发 30m 巡查唤醒，保持全绿 0 Token 跳过。

---

## 2. 给 Muse / 云端 Agent 的配置说明模板（整段可直接复制）

> 把下面代码块原样发给上游监控 Agent（Muse / 云端 Agent / 自建定时脚本）作为它的输出规范即可，无需任何本机权限或凭据。

```text
# 上游重置监控 Agent 配置说明（quota-router 重置信号协议 v1）

你是一个上游重置监控 Agent（名字可以是 Muse，也可以是任意自定义定时监控脚本）。
你的唯一职责：定期监测官方 / 公开数据源，发现「额度重置」相关消息，核对确认后按本说明输出一条标准消息。

## 1. 只采信官方来源
- 允许：公开的重置追踪页、官方状态页 / 产品公告、官方或维护者本人公开发布的公告。
- 只有官方来源自己说「可能重置」时，你才可以发「可能重置」；第三方传闻、转述、猜测不发。
- 官方没有新消息时不发（宁可不发，不要凑）。

## 2. 每条消息固定包含以下 8 行（顺序固定，字段不可省）
第 1 行：类型 + 确定程度，用「·」分隔
  类型三选一：直接重置（额度自动恢复，无需手动兑换）/ 重置卡（banked reset，需手动兑换才生效）/ 类型未说明（判断不了就写这个，不许猜）
  确定程度四选一：已确认预告 / 已重置 / 已发卡 / 可能重置（未确认落地）
第 2 行：通道：Codex/GPT  或  通道：Gemini（一条消息只写一个通道）
第 3 行：公告时间：YYYY-MM-DD HH:MM 北京时间（官方公告 / 发帖时间）
第 4 行：重置时间（按下面三档之一写，且与公告时间分成两行）
第 5 行：适用范围：...
第 6 行：原因：...
第 7 行：来源：<官方来源名称，可附可复核的公开链接>
第 8 行：事件唯一ID：reset-watch-<ID>

## 3. 时间确定度三档（一眼可分）
- 精确时间：精确时间：2026-12-23 04:00 北京时间
- 约 / 估算：约 2026-12-24 10:00 北京时间（正文必须出现「约」「估算」「预计」「大概」之一）
- 未给具体时间：未给具体时间（或写「原文未给重置时间」），此时不要写任何具体时刻
所有时间一律统一换算成北京时间（UTC+8）；公告时间与详细重置时间必须分开两行写。
「精确时间」那一行必须保留「精确时间：」前缀，否则本机会把它降成「约 / 估算」档。

## 4. 去重与状态升级
- 去重键是稳定的 reset-watch-<ID>：同一事件永远用同一个 ID，不复用、不改写。
- 同一 ID、同一阶段的纯重复不发。
- 出现状态升级时必须补发一条更新通知，并在 ID 后带阶段后缀，例如：事件唯一ID：reset-watch-161（阶段后缀 b）
- 必须补发更新通知的升级场景：
  · 可能重置（未确认落地） → 已确认预告
  · 约 / 估算 或 未给具体时间 → 精确时间
  · 已确认预告 → 已重置（落地）
  · 任何阶段 → 已发卡
- 本机按 (类型, 确定程度, 时间确定度) 三元组比较等级，只有等级更高的更新才覆盖旧记录；同级或更低会被当重复丢弃。
  所以升级消息务必真的抬高其中至少一项（例：确定程度「可能重置」→「已确认预告」）。

## 5. 用词禁区（写进正文会被本机整条丢弃）
正文里不要出现这些规则说明用语：转发格式、转发规则、对齐补充、规则对齐、回执确认、
纳入本机自动接续口径、纳入生产线模型协调口径、纳入生产线协调口径。
出现其中任何一个词，本机就会把你这条消息当成「规则说明帖」直接忽略。
本配置说明仅供你阅读，不要把本说明原文当消息发出。

## 6. 一条消息只讲一个通道
同一条消息里同时出现 Gemini 与 GPT / Codex 时，本机会按 Gemini 归通道，请分开发。
```

---

## 3. 4 条可直接照抄的标准消息示例

### 示例 1 · 精确时间直接重置 → `sprint`（冲刺切通道）

```text
直接重置·已确认预告
通道：Codex/GPT
公告时间：2026-12-22 08:00 北京时间
精确时间：2026-12-23 04:00 北京时间
适用范围：Codex（GPT）全线账号
原因：官方计划内重置公告
来源：官方状态页
事件唯一ID：reset-watch-161
```

- 解析结果：`provider=gpt-sol`、`kind=direct_reset`、`certainty=confirmed_scheduled`、`time_precision=exact`、`reset_at=2026-12-22T20:00:00Z`。
- 本机动作：规则 3 → **`sprint`**：有效重置时间提前到该精确时刻并把动态底线降到冲刺档，`auto_patrol_rescue.py` 随即将空闲的固定分析聊原地切到冲刺通道抢先冲刺（冲刺结束自动切回）。
- 若消息到达时已过该时刻，同一规则转为 `refresh_now`（立刻强刷实时额度）。

### 示例 2 · 未给具体时间直接重置 → `notify_owner`（推送 Needs you）

```text
直接重置·已确认预告
通道：Gemini
公告时间：2026-12-22 20:30 北京时间
未给具体时间
适用范围：Gemini 全线
原因：官方已确认将重置但未公布具体时刻
来源：官方公告
事件唯一ID：reset-watch-162
```

- 解析结果：`provider=gemini-neon`、`kind=direct_reset`、`certainty=confirmed_scheduled`、`time_precision=none`、`reset_at=None`。
- 本机动作：规则 4 → **`notify_owner`**（`needs_owner_push=True`）：不自动冲刺、不擅自切模型；30m 巡查把未 ack 的信号写进 `needs_owner_items`，由 Router 建 `Needs you` 卡片请负责人拍板。
- 负责人拍板后执行 `reset_signals.py ack-notify --event-id reset-watch-162` 关闭重复推送。

### 示例 3 · 重置卡发卡 → `ignore`（忽略）

```text
重置卡·已发卡
通道：Codex/GPT
公告时间：2026-12-22 10:00 北京时间
约 2026-12-24 10:00 北京时间
适用范围：Codex（GPT）账号
原因：banked reset 到账，需手动兑换才生效
来源：官方公告
事件唯一ID：reset-watch-163
```

- 解析结果：`kind=reset_card`（正文出现「重置卡」即判为重置卡）、`certainty=possible`。
- 本机动作：规则 1 → **`ignore`**：什么都不做（不改预期重置时间、不改阈值、不冲刺、不推送、不打搅），仅在 `out/reset-signals.json` 留痕。
- 「已发卡」≠「已重置」：重置卡必须手动兑换，永远不会触发冲刺。

### 示例 4 · 可能重置 → `ignore_keep_plan`（按原计划不冲刺）

```text
直接重置·可能重置（未确认落地）
通道：Gemini
公告时间：2026-12-23 00:10 北京时间
约 2026-12-23 12:00 北京时间
适用范围：Gemini 全线
原因：官方表示可能重置，未确认落地
来源：官方状态页
事件唯一ID：reset-watch-164
```

- 解析结果：`kind=direct_reset`、`certainty=possible`、`time_precision=estimated`。
- 本机动作：规则 2 → **`ignore_keep_plan`**：只落盘留痕，**不冲刺、不改时间、不切模型，按原计划走**；巡查只记 `has_reset_feedback`，保持 `precheck` 全绿 0 唤醒。
- 后续若官方确认落地，按第 4 节升级规则用同一 `reset-watch-164` 补发「已确认预告」或「已重置」通知，即自动升档覆盖。

### 速查表

| # | 场景 | 类型 · 确定程度 | 时间档 | action | 本机行为 |
| --- | --- | --- | --- | --- | --- |
| 1 | 精确时间直接重置 | 直接重置 · 已确认预告 | 精确时间 | `sprint` | 冲刺切通道 |
| 2 | 未给具体时间直接重置 | 直接重置 · 已确认预告 | 未给具体时间 | `notify_owner` | 推送 Needs you |
| 3 | 重置卡发卡 | 重置卡 · 已发卡 | 约 / 估算 | `ignore` | 忽略 |
| 4 | 可能重置 | 直接重置 · 可能重置（未确认落地） | 约 / 估算 | `ignore_keep_plan` | 按原计划不冲刺 |

---

## 4. 与本机 Router 的两种接入方式

### 方式 A：经 Orca 中转通道 thread → `handoff` 直转 `bot:Router`（+ 30m 巡查 0-Token 扫收件箱兜底）

适合云端 Agent：它没有本机文件系统权限，也不该拿本机权限。

1. 上游 Agent 把标准消息发到约定的中转 thread（默认 `codex-gemini-reset-forward`，可用 `config.json -> reset_signals.inbox_thread` 改）。
2. 中转 Bot（挂在同一 thread 上）收到真实事件后，把原文 `handoff` 直转 `bot:Router`。
3. Router 收到即执行 `reset_signals.py ingest --text "<原文>"` 入库并判定；漏转也不怕，下有兜底。
4. **兜底：30m 巡查 0-Token 扫收件箱**——`auto_patrol_rescue.py precheck` 每轮在 `collect_quota` 之前先跑 `reset_signals.sync_from_orca_inbox()`，自动把 thread 里的真实事件同步进 `out/reset-signals.json`。

| 项 | 值 / 行为 |
| --- | --- |
| 底层命令 | `orca orchestration inbox --full --json --limit <inbox_limit>`（默认 50） |
| 配置项 | `config.json -> reset_signals.inbox_thread`（默认 `codex-gemini-reset-forward`）、`reset_signals.inbox_limit` |
| 命中条件 | ① 主题 / 正文 / from 里出现 thread 标记 ② 正文含 `reset-watch-<ID>` ③ 不含说明帖关键词 |
| 排序 | 按消息时间升序 ingest |
| 幂等 | 同一 `event_id` 重复同步不入库（`newly_ingested: []`），不重复报、不重复入库 |
| 升级 | 新消息等级更高时覆盖旧记录（`newly_ingested` 里会看到该事件） |
| 降级 | 收件箱不可用时 `inbox_checked: false`，平滑降级、不阻断主巡查、不报错 |

- **自动忽略的规则对齐帖**（`_ADMIN_POST_MARKERS`，主题或正文含任一即整条跳过）：`转发格式`、`转发规则`、`对齐补充`、`规则对齐`、`纳入本机自动接续口径`、`纳入生产线模型协调口径`、`纳入生产线协调口径`、`回执确认`。所以「转发格式说明」「口径对齐补充」「回执确认」这类管理帖永远不会被当成真实重置事件入库。
- 巡查结果新增结构化 `muse_reset_status`：

| 字段 | 含义 |
| --- | --- |
| `inbox_checked` | 本轮是否成功读到收件箱 |
| `inbox_matched` | 命中条件的消息条数 |
| `newly_ingested` | 本轮新入库 / 升级的事件（含事件 ID、通道、action、北京时间） |
| `active_sprints` | 当前活跃冲刺（标出通道、北京时间的重置时刻与事件 ID） |
| `pending_owner_notifications` | 未 ack 的 `notify_owner` 信号数 |
| `recent_signals_24h` | 近 24 小时信号数 |
| `has_reset_feedback` | 有重置反馈（含重置卡 / 可能重置这类只记录不唤醒的） |
| `summary` | 中文一句话摘要 |

- 唤醒规则：只有 `sprint` / `notify_owner` 会驱动后续 `collect_quota.py` 刷新与 `Needs you`；`reset_card` 与 `possible` 只留痕，`precheck` 保持全绿、0 唤醒、0 Token。

### 方式 B：外部脚本 / Webhook 直接调 `reset_signals.py` 的 `ingest` / `record`

适合本机或内网自建的定时监控脚本、Webhook 接收器。

```bash
# 1) 原样入库上游消息（推荐：先把正文写成 UTF-8 文件，避免引号 / 换行被 shell 吞掉）
python reset_signals.py ingest --text-file payload.txt

# 2) 或直接传单行正文
python reset_signals.py ingest --text "reset-watch-161 Codex/GPT 直接重置 已确认预告，精确时间：2026-12-23 04:00 北京时间"

# 3) 不走文本解析：外部系统已有结构化字段时直接 record
python reset_signals.py record \
  --provider gpt-sol --kind direct_reset --certainty confirmed_scheduled \
  --time-precision exact --reset-at "2026-12-23 04:00" \
  --event-id reset-watch-161 --summary "已确认直接重置" --source webhook

# 4) 查看与收尾
python reset_signals.py status
python reset_signals.py ack-notify --event-id reset-watch-161
python reset_signals.py prune --keep-days 7
```

| CLI 参数 | 允许值 | 说明 |
| --- | --- | --- |
| `--provider` | `gpt-sol` / `gemini-neon` | 通道；`ingest` 中文原文另外认 `Codex` / `GPT` / `Sol` / `Gemini` / `Neon` / `agy` |
| `--kind` | `direct_reset` / `reset_card` / `unknown` | 直接重置 / 重置卡 / 类型未说明 |
| `--certainty` | `confirmed_scheduled` / `possible` / `completed` | 已确认预告 / 可能重置（未确认落地） / 已重置 |
| `--time-precision` | `exact` / `estimated` / `none` | 精确时间 / 约估算 / 未给具体时间 |
| `--reset-at` | ISO（UTC 或带偏移）或 `YYYY-MM-DD HH:MM` | 不带时区按北京时间（UTC+8）解释，落盘统一转 UTC ISO |
| `--event-id` | `reset-watch-<ID>` | 稳定去重键；缺省时按字段哈希派生 `evt-…`，同内容天然幂等但**无法表达状态升级**，务必显式给 |
| `--summary` | 文本 | 落盘摘要（截断 240 字） |
| `--source` | `muse` / `webhook` / `manual` … | 来源标记（审计用） |

- **退出码**：`ingest` 认不出通道时返回 `2` 并输出 `provider_not_recognized`（不入库）；正常入库返回 `0`。
- **落盘**：`out/reset-signals.json`（运行态文件，不入库）；`record` / `ingest` 的结果里 `accepted: false` + `reason: duplicate_or_lower_state` 表示被去重拦下的重复或低级状态，属正常现象。
- **Webhook 建议**：正文原样落 UTF-8 文件 → `ingest --text-file`；只有退出码 `0` 才算入库成功，失败只记日志，不做重试风暴。
- `status` 输出活跃冲刺、待推送 `notify_owner` 与最近信号，可用于上游 / 中转侧自检是否真的被本机吃下。

---

## 5. 注意事项

1. **中转通道无关化**：若使用跨平台协作 / 中转通道（哪个 IM、哪个 Bot、哪个 thread 都行），唯一要求是**中转层把指定 thread 的真实事件原样转发至 Router**。本机不读中转平台配置、不需要任何中转凭据，也不要求上游去连本机。
2. **规则对齐类说明帖不要带 `reset-watch-<ID>`**：说明帖靠「说明帖关键词 + 无事件 ID」双重过滤，少一个 ID 就一定不会误触发；也不要在说明帖里粘一条真实事件 ID 当示例。
3. **一条消息只讲一个通道**：正文同时出现 `Gemini` 与 `GPT` / `Codex` 时按 `Gemini` 归通道，会把通道打错。
4. **「已发卡」≠「已重置」**：重置卡（banked reset）需手动兑换，按规则 1 一律忽略，不会触发冲刺。
5. **时间一律北京时间**，公告时间与详细重置时间分开两行写；不带时区的 `YYYY-MM-DD HH:MM` 被当成北京时间，带 `Z` 或偏移则按偏移换算成 UTC。**「精确时间：」前缀不可省**（少了前缀会被降成约 / 估算档）；「约 / 估算」档引擎取正文第一个 `YYYY-MM-DD HH:MM` 作参考重置时间（仅留痕，不影响判定动作）。
6. **别踩用词禁区**：消息正文里出现 `转发格式` / `转发规则` / `对齐补充` / `规则对齐` / `回执确认` / `纳入…口径` 中任一，整条会被当管理帖丢弃。
7. **0 敏感信息**：上游消息、`config.json`、本文档都不得出现私有域名、群名、邮箱、IP、Token、账号 UUID 与本地绝对路径；引擎不联网、0 Token，不需要也不接受任何上游 API 凭据。
8. **责任边界**：本机只做「按信号调冲刺」，不抓取上游、不复核来源；来源可信度由上游把关——官方才发，传闻不发。

---

## 延伸阅读

- [../README.md](../README.md) — 总览、Muse 重置信号 5 条判定规则与常用 CLI
- [ARCHITECTURE.md](ARCHITECTURE.md) — v3 三层架构、双窗口路由与防膨胀换卷
- [ROUTER-BOT-GUIDE.md](ROUTER-BOT-GUIDE.md) — Router 监督 Bot 与 30m 0-Token 自动巡查完整落地方式
