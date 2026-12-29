# Router 监督 Bot 实现指南（v3.1）

本文档完整记录 **Router Bot** 本身在 Orca 中是如何设计、配置并稳定运行的，包含目录结构、人设（`SOUL.md`）、记忆（`MEMORY.md`）、专用 15m 巡查子聊天、Muse 重置信号接入与异常处理边界。

---

## 1. 角色定位与绝对边界

Router 是 Orca 里的**独立监督 Bot**，与其他业务 Bot 严格隔离：

- **只管路由、额度、换卷、队列、插件与技能漂移**；
- **绝不替业务 Bot 干具体业务活**，不改业务代码/服务器/交易策略；
- **列入 `three_layer_exempt_bots`**：Router 自身不建 `0.🧭主控`，避免「监督者自己套三层」造成过度复杂；
- **不存不读任何凭据**：所有查询均通过只读脱敏脚本完成。

---

## 2. Bot 目录结构

位于 `~/.orca/bots/router/`（Windows 默认 `C:\Users\<YourUser>\.orca\bots\router\`）：

```text
~/.orca/bots/router/
├── SOUL.md                                      # 见 bot-templates/router/SOUL.md
├── MEMORY.md                                    # 长期稳定事实（仅 1 行 1 条，删改用 orca bot memory forget）
├── memory/                                      # 按主题拆分的长笔记
├── skills/
│   └── quota-router-supervisor/SKILL.md         # Router 监督技能主路径
└── .agents/
    └── skills/
        └── quota-router-supervisor/SKILL.md     # 与 skills/ 由 install_orca_integration.py 同步保持同 SHA-256
```

> **踩坑经验（双路径漂移）**：某些 Agent 运行时会同时从 `.agents/skills/` 与 `skills/` 发现技能。如果只更新其中一处，Router 会读到旧版技能。`install_orca_integration.py` 已把 Router 的两处路径统一写入同一份源文件。

### 第 0 步 · 新建 Router Bot 并拷贝 SOUL / MEMORY 模板

`install_orca_integration.py` 只会给**已存在**的 Bot 目录灌技能，所以先把 Router 建出来再谈装技能：

1. 在 Orca UI 里新建 Bot、命名 **`Router`**（或用 CLI 新建），确认 `~/.orca/bots/router/` 已生成；
2. 拷入仓库模板（模板原文见 `bot-templates/router/`）：

   ```bash
   cp bot-templates/router/SOUL.md           ~/.orca/bots/router/SOUL.md
   cp bot-templates/router/MEMORY.example.md ~/.orca/bots/router/MEMORY.md
   ```

3. `bot-templates/router/SOUL.md` 里的 `<QUOTA_ROUTER_DIR>` 占位符在拷入时替换成本机克隆目录（PowerShell 一行）：

   ```powershell
   (Get-Content bot-templates/router/SOUL.md -Raw).Replace('<QUOTA_ROUTER_DIR>', (Get-Location).Path) |
     Set-Content "$env:USERPROFILE\.orca\bots\router\SOUL.md" -Encoding utf8
   ```

4. 跑安装脚本（先 `--dry-run` 预览）：`python install_orca_integration.py` —— 它把 `<QUOTA_ROUTER_DIR>` 渲染成本机克隆目录后写入 `skills/` 与 `.agents/skills/` **双路径**，同时把 `bot-templates/router/patrol-prompt.txt` 渲染成 `out/patrol-prompt.rendered.txt`（下一节建 15m 自动化直接取用）。

---

## 3. Router 聊天与定时任务布局

Router 侧边栏保持极简，仅留 **2 条常驻聊天**：

1. **`主聊天（Home）`**：与主人直接对话、处理临时全服巡查/切换/插件开发/规则同步（可用强推理模型，如 `antigravity / gemini-4-neon (high)`）。
2. **`1.🛡️ 全服额度与模型自动巡查救援（每15m）`**（专用子聊天）：
   - **为什么要单独建子聊天？** 不污染主聊天对话流，每次巡查轨迹集中留档。
   - **为什么巡查子聊天选用 `dsh / nas/group/deepseek-v4-1-flash (low)` 而不用 Gemini / GPT？**
     1. 平时全绿时 `--precheck` 返回 `exit 1`，**0 Token 不唤醒**；
     2. 真出异常（尤其是 **Gemini 与 GPT 同时额度归零**）时，如果巡查自己也挂在 Gemini/GPT 上，巡查本身就会撞限瘫痪！挂在廉价独立的 `dsh Flash` 上，任何时候都能稳定拉起并给主人建 `Needs you` 卡片。

### 一键创建巡查子聊天与 15m 自动化

```bash
# 1. 启动专用子聊天
orca agent launch \
  --worktree <ROUTER_FOLDER_WORKTREE_ID> \
  --agent dsh \
  --model nas/group/deepseek-v4-1-flash \
  --effort low \
  --prompt "你是 Router 的 15 分钟全服巡查自动救援专用子聊天。请只回复「已就绪」三个字，不要调用任何工具。" \
  --json

# 2. 重命名子聊天（记下上一步返回的 sessionId）
orca chat rename --session <SUBCHAT_ID> --name "1.🛡️ 全服额度与模型自动巡查救援（每15m）"

# 3. 绑定每 15m 0-Token --precheck 自动化
#    prompt 用上一步装好的渲染件 out/patrol-prompt.rendered.txt（模板原文 = bot-templates/router/patrol-prompt.txt）
orca automations create --bot Router \
  --name "🛡️ 全服 Bot 额度与模型自动巡查救援（每15m）" \
  --trigger "*/15 * * * *" \
  --timezone Asia/Shanghai \
  --runs-in chat:<SUBCHAT_ID> \
  --results-to chat \
  --precheck "python <本机克隆目录>/auto_patrol_rescue.py precheck" \
  --precheck-timeout 120 \
  --prompt "$(cat out/patrol-prompt.rendered.txt)"

# 4. 手动 Run Now 验真首条 4 行战报（Run Now 绕过 precheck）
orca automations run <AUTOMATION_ID>
```

> **巡查 prompt 从哪来**：`bot-templates/router/patrol-prompt.txt` 就是 `bot-templates/router/patrol-automation.example.json` 里 `prompt` 字段的明文版（两者逐字一致，由 `test_install_orca_integration.py` 单测锁定）。
> 装好第 0 步的安装脚本后直接用渲染件 `out/patrol-prompt.rendered.txt`（其中 3 处 `<QUOTA_ROUTER_DIR>` 已换成本机克隆目录）；不想用渲染件就直接拿模板，把 3 处 `<QUOTA_ROUTER_DIR>` 换成本机目录即可。
> PowerShell 用户把 `--prompt "$(cat ...)"` 换成 `--prompt (Get-Content out/patrol-prompt.rendered.txt -Raw)`；当前 Orca CLI（实测 1.4.304）只接受 `--prompt <text>`，没有 `--prompt-file`（传了会报 `Unknown flag --prompt-file`）。

### 失败 Worker 与最终冲刺

`auto_patrol_rescue.py precheck` 每 15 分钟只读发现失败 Worker。首次失败时由 `execute` 按 Orca worktree/folder ID 与 Bot 清单、主控注册表核对归属，以 `handoff` 唤醒唯一所属 Bot 的 L1 Home，并按 dispatch 记录交接。归属不明、交接失败和脚本错误进入 `internal_faults`，静默 handoff 到 Router Home 自修。仅救援确认仍受外部条件阻塞时建去重的 `Needs you`，确认卡片成功后用 `ack-failed-worker --dispatch <id>` 留痕。停滞 Worker 自动刹车续跑，等审批弹窗立即升级。

T-6h 和 T-3h 按底座独立复检，20x/5x 的主控通过周余量及 5h 硬门控且空闲时同底座原地升 Astra/Carbon。各底座重置落地后独立回落 Sol/Neon。standard 禁升顶配，已在目标模型的主控不重复切换。

### 巡查 prompt 的 v3.1 口径（4 行战报，严禁 `NO_REPLY` 隐身）

- 第 1 步先看 `out/patrol-precheck-error.json` 是否刚更新（`precheck` 自检崩溃要纳入 `needs_owner_items`）；
- 第 2 步跑 `auto_patrol_rescue.py execute`（内部已同步 Muse 收件箱并写入 `muse_reset_status`）；
- 被唤醒后**即使 0 切换 / 0 清理 / 0 待确认，也必须**在巡查子聊输出 4 行战报：北京时间 + 战报 / Gemini·GPT 余量与动态档位 / **Muse 重置反馈**（读 `muse_reset_status.summary`）/ 全服状态，不再用 `NO_REPLY` 隐身；
- 平时全绿仍由 `--precheck` 返回 `exit 1` 实现 0 Token 跳过。

---

## 4. 自动处置 vs 必须建 `Needs you` 事项的清晰边界

当 `precheck` 检出异常（`exit 0`）唤醒子聊天后，子聊天只执行一条确定性命令：

```bash
python <QUOTA_ROUTER_DIR>/auto_patrol_rescue.py execute
```

然后严格按 JSON 输出分流：

| 分类 | 典型场景 | Router 动作 |
| :--- | :--- | :--- |
| **规则内自动完成** | Gemini 5h/周跌破动态底线且 GPT Pro 可用（或反向）且目标聊天空闲；瞬态授权/429 过期失败排队；**精确时间直接重置冲刺**（Codex→Sol / Gemini→Neon）；周余量单次突增 `>= 15%`（手动兑换重置卡） | 自动原地切换模型 / 清理队列 / 冲刺切换 / 清救援冷却，仅向主聊天发 1 条精炼汇总 |
| **规则外必建 `Needs you`** | ① 双通道同时低于动态底线；② **其他未约定模型**（DeepSeek / wb2api / `lite` 兜底耗尽 / `free` / Claude 等）报错无替代；③ 受保护模型（Astra/Carbon/Opus）出错；④ `ENOENT` 底层会话损坏；⑤ 运行中聊天需确认强停；⑥ 24h 内连续救援 ≥2 次仍失败；⑦ `runsIn=new` 定时任务绑在耗尽通道；⑧ **已确认直接重置但未给具体时间**；⑨ **插件自动换卷停摆超 6h**（`auto_rollover_stalled`）；⑩ **自动化固定子聊超 `120` 条 / `18` 万字**（`automation_chat_needs_migration`） | 严禁擅自猜测或越界切换；先查 `orca bot item list` 去重，再为每类问题单独建一条带选项的 `Needs you` 事项 |
| **被唤醒但无实效动作** | 0 切换、0 清理且 0 `needs_owner_items`（含手动 Run Now / 复检全绿） | 在巡查子聊输出 4 行战报（含 Muse 重置反馈），**不向主聊天刷屏，也不回 `NO_REPLY` 隐身** |

---

## 5. 二维动态底线与 Muse 重置信号速览

- **二维动态底线**（`config.json -> dynamic_budget.floor_schedule`）：`5h > 2%` 硬门控不变；周底线随距有效周重置剩余小时动态放低 —— `> 48h: 10.0%`、`24 ~ 48h: 6.0%`、`12 ~ 24h: 3.0%`、`<= 12h: 1.0%`；冲刺期（精确时间直接重置 `<= 48h` 或临近自然重置 `<= 18h`）降到 `sprint_floor_percent = 1.0%`；档位 `sprint / abundant / normal / conserve / exhausted`。
- **Muse 通知接入**：Muse → Hub `codex-gemini-reset-forward` → Router，`reset_signals.py` 写入 `out/reset-signals.json`（不入库）并按 5 条规则判定（重置卡忽略 / 可能重置只留痕 / 精确时间直接重置冲刺 / 未给具体时间推 `Needs you` / 已重置落地强刷恢复）。
- **30m 收件箱兜底**：`auto_patrol_rescue.py` 每轮先 `reset_signals.sync_from_orca_inbox()` 扫 `orca orchestration inbox --full --json --limit 50`（只认含 `reset-watch-<ID>` 的真实事件，规则对齐帖一律忽略），结果写进巡查 JSON 的 `muse_reset_status`；`summary` 就是巡查战报第 3 行的内容。
- **时间提取优先级**：`精确时间：` → `详细重置时间 / 预计重置时间 / 重置时间 / 到期时间：`（允许 `约 / 估算` 前缀）→ 全文回退（先剔除 `公告时间 / 发布时间 / 检测时间 / 发帖时间` 行）。详见 [ARCHITECTURE.md](ARCHITECTURE.md) §5。

---

## 6. 与业务 Bot 协作的防吞单纪律

Orca 的跨 Bot `handoff` 要求接收方显式调用 `orca orchestration reply --id <msg_id>` 关单，否则发送方会弹出红色「无法接收此请求」卡片。

- 业务 Bot 第一层 `SOUL.md`（由 `install_orca_integration.py` 统一写入）强制要求：收到任何 `handoff`，先转交 `0.🧭主控` 或记录，再必须回执 `已收悉并转交处理` 关单；
- 固定 `0.🧭主控` 的结论必须回传第一层：`dispatch_branch.py` 优先走 Orca 原生 `orca orchestration send --type handoff`（自带 `[Reply: ...]` 句柄，回传走 `orca orchestration reply`），失败才回退 `orca agent send`（`delivery_mode` 字段标注）；
- Router 收到业务 Bot 的完成回执卡片（`botAnswer`）后，若无冲突或待答问题，严格回复 `NO_REPLY`，绝不发无意义的“收到谢谢”造成回音循环。
