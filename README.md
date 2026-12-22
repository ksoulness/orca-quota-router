# Orca Quota Router (v3)

> **多 Bot 三层额度路由 · 5h/周双窗口门控 · 原地跨 Agent 切换 · 30m 0-Token 自动巡查救援 · Orca 实时控制台插件**

一套面向本地 **Orca 多 Bot 协作集群** 的生产级额度治理与成本优化体系，包含四个完整组件：

1. **核心路由与运维引擎（Python）**：只读并行额度采集、5h/周双窗口门控、原地跨 Agent 切模型、上下文双水位防膨胀换卷、0-Token 失败队列清理、全服 30m 自动巡查救援。
2. **Orca 实时控制台插件（`orca-plugin/` · `trusted-worker` v0.3.0）**：闪电图标独立入口、右下角实时显示 Magpie GPT 额度（每 15 分钟 0-Token 自动刷新，点击直开面板）、全服聊天模型扫描与勾选/批量切换（`Gemini / GPT / Lite免 / Free免 / DSH`）、失败排队一键清理、双水位监测与 DIY 配置直改。
3. **双角色技能包（`skills/`）**：
   - `quota-router`：注入全部三层业务 Bot，自带**顶置第一层工具硬禁令**与 `handoff` 防吞单规则。
   - `quota-router-supervisor`：Router 监督 Bot 专用技能。
4. **Router 监督 Bot 完整模板（`bot-templates/router/`）**：`SOUL.md`、`MEMORY.example.md` 与挂在独立子聊天的 30m 0-Token `--precheck` 自动巡查模板。

---

## 核心架构（v3 三层强分流 + Router 总监督）

```mermaid
flowchart TD
    Owner["用户 / 定时任务 / 跨 Bot Handoff"] --> L1["第一层：业务 Bot 主聊天<br/>dsh / DeepSeek V4.1 Flash (low)<br/>⛔ 严禁亲自敲业务命令，只做分流/换卷/回执"]

    L1 -->|"极简纯文字问答"| L1Ans["主聊天直接回答"]
    L1 -->|"明确机械小活 / 跨 Bot 只读取证"| L3["第三层：[工作者] 子聊天<br/>orca orchestration worker-start<br/>默认 dsh Flash / 免费 lite / helium<br/>完成后 2 分钟自动关闭归档"]
    L1 -->|"故障排查 / 数据分析 / 策略规划<br/>dispatch_branch.py"| L2["第二层：每 Bot 固定 1 条<br/>0.🧭主控：分析与规划，Neon / Sol<br/>只分析与拍板，严禁亲自干活"]
    L2 -->|"拍板派发执行<br/>dispatch_execution.py"| L3

    Router["Router 监督 Bot<br/>（豁免三层 · 独立巡查子聊 1.🛡️）"] -->|"每 30m 0-Token --precheck<br/>auto_patrol_rescue.py"| Patrol{"检出异常?"}
    Patrol -->|"全绿 exit 1"| Skip["0 Token 跳过"]
    Patrol -->|"明确规则内<br/>(Neon↔Sol / 过期失败队列)"| AutoFix["原地切换 / 清理队列"]
    Patrol -->|"规则外 / 无替代模型 / ENOENT / runsIn=new"| NeedsYou["单独建 Needs you 事项请主人拍板"]

    Plugin["Orca 插件（trusted-worker v0.3.0）<br/>右下角 ⚡ Magpie GPT 实时额度 + 侧边栏控制台"] -.->|"0-Token 读写 / 15m 静默刷新"| Router
```

### 为什么需要三层 + 顶置硬禁令？

- **省掉 70%+ 贵模型消耗**：廉价 `dsh Flash` 做前台总控，贵模型（Gemini Neon / GPT Pro Sol）只集中在每 Bot 唯一的 `0.🧭主控` 做分析规划，真正跑命令、改代码、查日志全部下沉到 2 分钟自动关闭的第三层 `[工作者]`（以及免费 `nas/group/lite` 机械定时任务）。
- **防止第一层越权撸活、原地轮询与漏建事项（且保留专项聊天特区）**：实测发现，轻量模型（`dsh` Flash `low`）容易被 `SOUL.md` 上半段的业务指令带偏，出现主聊天直接敲 `pwsh`、派完工作者原地死等轮询、或把待拍板只用纯文字发在聊天里而不进右侧 `Needs you` 卡片三大通病。本仓库的 `install_orca_integration.py` 会将 **`## ⛔ 第一层主聊天工具硬禁令`** 直接置顶插入每个三层 Bot 的 `SOUL.md` 紧跟标题之后，锁死四条铁律：**禁敲业务命令 · 派完即停禁轮询 · 待拍板必进右侧 `Needs you` · `handoff` 必回执不吞单**；同时明确**作用域仅限「主聊天（Home）」与「`0.🧭主控`」**——主人在 Bot 下手动新建的其他独立特殊聊天自动豁免三层分流限制与自动换卷（仍保留 30m 无额度自动切模型兜底）。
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
│   ├── ARCHITECTURE.md                    # v3 三层架构、双窗口路由、防膨胀换卷与自动巡查详解
│   ├── ROUTER-BOT-GUIDE.md                # Router 监督 Bot 完整实现指南
│   ├── SIDECAR-CLI.md                     # 原地跨 Agent 切模型与队列清理原理（PR #67731 旁路 CLI）
│   └── COST-OPTIMIZATION.md               # 动脑/机械分离：免费 group/lite 兜底 + --precheck 0-Token 实战
├── bot-templates/router/
│   ├── SOUL.md                            # Router Bot SOUL 模板
│   ├── MEMORY.example.md                  # Router Bot 记忆模板
│   └── patrol-automation.example.json     # 30m 0-Token 巡查自动化定义参考
├── skills/
│   ├── quota-router/SKILL.md              # 业务 Bot 三层路由技能
│   └── quota-router-supervisor/SKILL.md   # Router 监督技能
├── orca-plugin/                           # Orca trusted-worker 控制台插件（v0.3.0）
│   ├── orca-plugin.json
│   ├── worker.mjs
│   └── panel/index.html
├── quota_router.py                        # 纯函数：额度解析、5h/周双窗口决策、主人决策报告
├── collect_quota.py                       # 3 源并行只读额度采集器（Orca + AGY + SSH Magpie）
├── switch_chat.py                         # 单聊探测、原地跨 Agent 切换、撞限救援与主控联动改名
├── dispatch_branch.py                     # 第一层入口：复用/新建 0.🧭主控、按额度切模型并下发
├── dispatch_execution.py                  # 第三层 [工作者] 派发器（dsh / lite / free / helium / self-*）
├── dispatch_review.py                     # 主人指定双/三方会审派发器（Carbon / Astra / Opus）
├── dispatch_worker.py                     # 主人指定特殊 Worker 派发器（pjdsh / pjpi）
├── continue_branch.py                     # 撞限续接（原地优先，被拒才兜底新分支）
├── rollover_analysis.py                   # L1/L2 双水位检测（含底层 DSH 文件体积）、自动换卷与重建
├── scan_model_chats.py                    # 全服聊天真实模型核查（0 Token）与批量原地切换
├── manage_queues.py                       # 全服失败排队消息扫描与 0-Token 一键清理
├── supervise_bots.py                      # 全服异常巡查（6h 窗口 + 真实报错降噪，0 误报）
├── auto_patrol_rescue.py                  # 30m 0-Token precheck + 规则内自动救援 + 规则外 Needs you
├── configure_router.py                    # 非敏感 DIY 阈值与分层模型直改 CLI
├── install_orca_integration.py            # 全服 Bot SOUL 顶置硬禁令 + 技能双路径同步 + 更名自动迁移
├── fixtures/                              # 脱敏离线测试夹具
└── test_*.py                              # 6 组单元测试（53+ 用例，离线秒跑）
```

---

## 快速上手（5 分钟部署）

### 1. 克隆并准备配置

```bash
git clone https://github.com/ksoulness/orca-quota-router.git
cd orca-quota-router
cp config.example.json config.json
```

编辑 `config.json`：
- `neon.roles.main.account_id`：填入 `orca account list --json` 里的主账号 UUID（**不存邮箱与密钥**）。
- `sol.ssh_host` / `sol.quota_command`：填入你的 Magpie 网关 SSH 别名与 `magpie quota --json` 命令。
- `three_layer_exempt_bots`：不需要 `0.🧭主控` 的轻量中转 Bot（默认 `["Router", "Hub"]`）。
- `chat_switch.sidecar_cli`：若所用 Orca 尚未内置 `orca chat model`，填入旁路 CLI 路径（见 [docs/SIDECAR-CLI.md](docs/SIDECAR-CLI.md)）。

### 2. 运行离线自测（验证环境）

```bash
python -m pytest -q
```

### 3. 同步技能与顶置硬禁令到全部本地 Bot

```bash
# 默认读取 ~/.orca/bots（可通过环境变量 ORCA_BOTS_ROOT 覆盖）
python install_orca_integration.py
```

该脚本会自动：
- 给所有非豁免业务 Bot 的 `SOUL.md` 顶部注入 `⛔ 第一层主聊天工具硬禁令`、底部更新完整 v3 规则、同步 `skills/quota-router/SKILL.md`；
- 对 `three_layer_exempt_bots`（如 `Hub`）清理三层规则段，保持单主聊轻架构；
- 将监督技能同步写入 Router 的 `skills/` 与 `.agents/skills/` 双路径，消除漂移；
- 按永久 `bot_id` 自动迁移改名 Bot 在 `config.json -> analysis_chats` 里的键名。

### 4. 加载 Orca 实时控制台插件

```bash
orca plugin validate ./orca-plugin --json
orca plugin dev load ./orca-plugin
```

加载后：
- 右侧边栏出现独立 **⚡（`zap`）Quota Router** 面板（不与 `gauge` 控制室撞图标）；
- 右下角状态栏实时显示 **Magpie GPT Pro 周余量**（低于阈值标红，每 15 分钟 0-Token 静默刷新，点击直接打开 Quota Router 面板）。

### 5. 创建 Router Bot 与 30m 0-Token 自动巡查

完整步骤见 **[docs/ROUTER-BOT-GUIDE.md](docs/ROUTER-BOT-GUIDE.md)**。核心命令：

```bash
# 1) 在 Router 下新建专用巡查子聊（用便宜的 dsh Flash，避免贵模型耗尽把巡查自身卡死）
orca agent launch --worktree <router_worktree_id> --agent dsh \
  --model nas/group/deepseek-v4-1-flash --effort low \
  --prompt "你是 Router 的 30 分钟全服巡查自动救援专用子聊天，请仅回复「已就绪」。" --json

# 2) 创建挂在该子聊天的 30m 0-Token --precheck 自动化
orca automations create --bot Router \
  --name "🛡️ 全服 Bot 额度与模型自动巡查救援（每30m）" \
  --trigger "*/30 * * * *" --timezone Asia/Shanghai \
  --runs-in chat:<patrol_subchat_id> --results-to chat \
  --precheck "python <QUOTA_ROUTER_DIR>/auto_patrol_rescue.py precheck" \
  --precheck-timeout 120 \
  --prompt-file bot-templates/router/patrol-prompt.txt
```

---

## 常用 CLI 速查

```bash
# 1. 实时只读额度采集（3 源并行）
python collect_quota.py --out out/unified-quota-live.json

# 2. 第一层路由到某 Bot 的固定 0.🧭主控（自动按 5h+周额度切 Neon/Sol 并联动改名）
python dispatch_branch.py --bot MyBot --workspace current --task "<任务描述>"

# 3. 派发第三层 [工作者]（完成后 2 分钟自动关闭归档）
python dispatch_execution.py --choice dsh --task "<任务>" --handoff "<执行步骤>"
python dispatch_execution.py --choice lite --task "<机械任务>" --handoff "<脚本与输出模板>"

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

# 7. L1/L2 双水位巡检（含 DSH 底层 session.v4.jsonl 体积）与换卷
python rollover_analysis.py levels
python rollover_analysis.py auto
python rollover_analysis.py rebuild --bot MyBot --summary-file summary.txt

# 8. 30m 全服预检与自动救援
python auto_patrol_rescue.py precheck   # 全绿 exit 1 (0 Token 跳过)；有异常 exit 0
python auto_patrol_rescue.py execute
```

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
