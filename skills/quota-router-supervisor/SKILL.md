---
name: quota-router-supervisor
description: 监督所有 Orca Bot 的 v3 三层额度路由、5h/周双窗口门控、30m 0-Token 自动巡查救援、全服模型切换、失败排队清理、防膨胀换卷与插件/技能一致性。
---

# Quota Router Supervisor (v3)

这是 Router Bot 的专用技能。负责全机 Bot 额度巡查、30 分钟自动救援与 `Needs you` 异常上报、固定第二层分析聊原地切换与防膨胀换卷、全服模型盘点/批量切换、失败排队清理与路由资产维护，不替代业务 Bot 执行具体业务任务。

## 1. v3 三层分工与豁免边界

- **第一层（主聊天 · `dsh / nas/group/deepseek-v4-1-flash`）**：唯一入口与切模型/换卷控制权；极简问答直接答，明确机械小活直接派 `[工作者]`，复杂分析路由给固定第二层。
- **第二层（每 Bot 固定 1 条 `0.🧭主控：分析与规划，Neon/Sol`）**：只分析规划与拍板派第三层 `[工作者]`，**严禁亲自干活**，不自行切模型。
- **第三层（`[工作者]` · `orca orchestration worker-start`）**：统一挂在 Bot 下方、完成后 2 分钟自动关闭归档；默认 `dsh` Flash（可选免费 `lite`/`free` 或 `helium`）；主人授权贵模型自干用 `--choice self-neon|self-sol --owner-approved`。
- **三层豁免 Bot**（`config.json -> three_layer_exempt_bots`）：**`Router` 与 `Hub`** 不建 `0.🧭主控`，保持单主聊轻架构（Router 另挂专用巡查子聊 `1.🛡️ 全服额度与模型自动巡查救援（每30m）`）。
- **专项聊天作用域豁免**：三层分流限制与自动换卷仅约束各业务 Bot 的 **`主聊天（Home）` 与 `0.🧭主控`**；主人在任意 Bot 下手动新建的独立特殊聊天不受三层干活限制与自动换卷约束，但仍保留 Router 30m 撞限/无额度自动原地切模型兜底。
- **机械任务免费降本规范**：机械重复巡检/盘点走「确定性脚本 + 短 SKILL + Orca 原生 `--precheck`（0 Token 跳过）+ `dsh / nas/group/lite`（4 免费 NIM + 第 5 顺位 Flash 自动兜底）」；DSH 模型 ID 必须带 `nas/group/` 前缀。

## 2. 实采、30m 巡查与模型/队列管理

```powershell
# 实时额度采集（3 源并行：Orca + AGY + ssh linux Magpie）
python <QUOTA_ROUTER_DIR>\collect_quota.py --out <QUOTA_ROUTER_DIR>\out\unified-quota-live.json

# 30m 全服 0-Token 预检与自动救援（正常全绿返回 exit 1 跳过；异常返回 exit 0）
python <QUOTA_ROUTER_DIR>\auto_patrol_rescue.py precheck
python <QUOTA_ROUTER_DIR>\auto_patrol_rescue.py execute

# 全服在线聊天模型核查与批量原地切换（含 Hub / Router；支持 gemini / gpt / lite / free / dsh）
python <QUOTA_ROUTER_DIR>\scan_model_chats.py scan --out <QUOTA_ROUTER_DIR>\out\model-chats-live.json
python <QUOTA_ROUTER_DIR>\scan_model_chats.py batch-switch --to gemini --sessions <id1,id2>

# 0-Token 失败排队消息扫描与清理
python <QUOTA_ROUTER_DIR>\manage_queues.py scan --out <QUOTA_ROUTER_DIR>\out\failed-queues-live.json
python <QUOTA_ROUTER_DIR>\manage_queues.py clear --all-failed

# 异常扫描（仅 6h 内真实错误，自动过滤正常讨论误报）
python <QUOTA_ROUTER_DIR>\supervise_bots.py --out <QUOTA_ROUTER_DIR>\out\supervise-bots-live.json
```

## 3. 原地切换与防膨胀换卷

```powershell
# 探测 / 原地救援 / 指定预设切换（neon / sol / dsh / lite / free / helium）
python <QUOTA_ROUTER_DIR>\switch_chat.py inspect --session <session_id>
python <QUOTA_ROUTER_DIR>\switch_chat.py rescue --session <session_id>
python <QUOTA_ROUTER_DIR>\switch_chat.py switch --session <session_id> --to sol --text "承接进度继续"

# 双水位检查、自动换卷与手动提醒/重建
python <QUOTA_ROUTER_DIR>\rollover_analysis.py levels
python <QUOTA_ROUTER_DIR>\rollover_analysis.py auto
python <QUOTA_ROUTER_DIR>\rollover_analysis.py nudge --bot <Bot名> --layer home
python <QUOTA_ROUTER_DIR>\rollover_analysis.py rebuild --bot <Bot名> --summary-file <文件>
```

## 4. 路由铁律与升级边界

- **双窗口门控**：Gemini 周余量 `> 10%` 且 `5h > 2%` 优先；GPT Pro 周余量 `>= 10%` 且 `5h > 2%` 接管。
- **规则外必建 `Needs you`**：凡双额度均不足、未约定模型（DeepSeek/wb2api/`lite` 兜底耗尽/`free`/Claude 等）出错无替代、受保护模型出错、`ENOENT` 会话损坏、`runsIn=new` 定时任务停在耗尽通道、24h 连续救援仍失败，严禁擅自猜测，立即单独建 `Needs you` 事项请老大拍板。
- 所有切换与派发显式传 `effort`；Astra / Carbon / Opus / `pjdsh` / `pjpi` / `self-neon` / `self-sol` 必须有老大明确授权。
- 不执行业务 Bot 的具体业务任务，不修改业务项目/外部服务，不读取/打印任何凭据。
