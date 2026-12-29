# 多电脑原生自适应部署指南（Multi-Host Adaptation）

本指南说明如何在不同宿主环境（例如装有 `dsh` 的主控机、以及无 `dsh` 仅使用 `codex` + `antigravity` 的机器）上共用同一套 `orca-quota-router` 代码，零硬编码、零机器专属分支。

## 1. 两类典型宿主对比

> **v4 三层闭环**：`Leader`（Helium） → 双常驻底座 `Analyze`（`💎agy主控` + `🧭gpt主控`，`--vendor agy|codex`） → 三主力并行 `Worker`（`Helium` + `Terra` + `DeepSeek`，≤3 轨，`--task-kind`） → `Analyze` 验收 → `Leader` 明文回报。
> **Grok X 分工与 Opus 简称**：`Neon`=规划编排/安全审、`Carbon`=深度推理/复杂后端、`Sol`=均衡代码审、`Astra`=极难攻坚（不做开放轮询）、`Helium`=快速执行/UI/构建/并行子代理、`Terra`=仓库级可合并修复/后端边界、`DeepSeek`=极低成本批量编码/杂活、`Grok 4.7`=仅手动。Opus/Fable 须显式指定：`5.5`=AGY `claude-opus-5-5`，`5.6`/`fable`=Claude Code，泛说 `Opus` 先问选哪家；禁用 `oh-claude-fable-5-2`。

| 维度 | `dsh_host`（如主控机） | `codex_only_host`（如独立工作机） |
| :--- | :--- | :--- |
| L1 主聊天（`diy.layers.router`） | `dsh` / `nas/group/deepseek-v4-1-flash` | `codex` / `nas-magpie/group/deepseek-v4-1-flash` |
| L2 分析 Sol（`diy.layers.analysis.choices.sol`） | `codex` / `nas/group/gpt-6-2-sol`（pro） | `codex` / `gpt-6.2-sol`（按本机账号） |
| L3 常规执行（`diy.layers.execution.choices.dsh`） | `dsh` / `nas/group/deepseek-v4-1-flash` | `codex` / `nas-magpie/group/deepseek-v4-1-flash` |
| L3 免费执行（`diy.layers.execution.choices.free`） | `dsh` / `nas/group/free` | `codex` / `nas-magpie/group/free` |
| L3 Helium（`diy.layers.execution.choices.helium`） | `antigravity` / `gemini-helium` | `antigravity` / `gemini-helium` |
| `effort` 合法值 | `dsh`: `default/low/high/max` | `codex`/`antigravity`: `low/medium/high/xhigh` |
| `wb2api` 监控 | 按 `config.json -> wb2api.enabled` 开启 | 未启用时不占面板行 |
| GPT 额度源（`sol.quota_source`） | 开源默认 `orca`（直读 Orca 原生 Codex，零 SSH）；走 Magpie 池时显式设 `magpie` + `ssh_host`/`local_command` | 同左；`detect-env` 探测到 Magpie 网关但仍读 `orca` 时会给出 `magpie_suggestion` 建议（`--apply` 不强改） |
| Home `dsh_mb` 体积水位 | 启用（`2.0MB/3.5MB`） | 自动省略，只看条数/字符数 |

> 关键原则：所有模型 ID、网关前缀（`nas/group/` vs `nas-magpie/group/`）、Agent 类型与 `effort` 全部从本机 `config.json -> diy.layers` 读取；`dispatch_execution.py` 内置 `normalize_effort_for_agent()` 自动规范化跨 Agent 的 `effort`。

## 2. 新用户 / 新电脑首次接入（v4 自适应询问式 Onboarding）与跨机升级步骤

面向新用户或新电脑，**必须先自动探测本机底座，再以询问方式向用户展示探测结果与 v4 推荐三层架构，等用户确认「按推荐一键落地」还是「自定义/新增模型」后再执行 `apply-onboarding`（绝不擅自替新用户写死配置）**：

```bash
# 1) 拉取最新代码
git pull origin main

# 2) 探测本机底座（antigravity / codex / claude / dsh / grok / pi）、Magpie、Bot 列表与原生配对提示
python configure_router.py detect-env

# 3) 生成 v4 自适应引导清单（含 confirmation_prompt 与结构化 needs_you_ask 卡片选项）
python configure_router.py onboarding-plan
python configure_router.py onboarding-plan --json

#    推荐流程：把 confirmation_prompt 展示给用户（或用 needs_you_ask 发 Needs you 卡片）：
#    - 选项 1：按推荐架构一键落地
#    - 选项 2：调整某层底座/模型或套餐档位
#    - 选项 3：新增自定义模型/豁免 Bot 后再落地
#    v4 动态推荐口径：
#    - L1 Leader：装了 AGY+Helium 优先 antigravity/gemini-helium/medium（给出 dsh/codex 替代）；无 AGY 有 dsh 推 dsh；仅 codex 推 codex
#    - L2 Analyze：只启实际已装的纯名底座（💎agy主控 Neon/Carbon + 手动 Opus 5.5；🧭gpt主控 Sol/Astra；可选手动 Claude Code Opus 5.6/Fable）
#    - L3 Worker：策略 auto，按已装动态组装 Helium + Terra(gpt-6-1-terra) + DeepSeek + free(仅简单任务 low/兜底)
#    - 套餐档位：默认安全 standard（$20+$20 保护 5h >= 20%，禁升顶配），询问两端实际为 20x / 5x / standard

# 4) 等用户确认后，再原子写入（只改显式传入字段，绝不碰未传字段、analysis_chats 或 analysis_chats_by_vendor）
python configure_router.py apply-onboarding \
  --l1-agent antigravity --l1-model gemini-helium --l1-effort medium \
  --l2-neon-agent antigravity --l2-neon-model gemini-4-neon --l2-neon-effort high \
  --l2-sol-agent codex --l2-sol-model nas-magpie/group/gpt-6-2-sol --l2-sol-effort medium \
  --l3-primary-agent codex --l3-primary-model nas-magpie/group/deepseek-v4-1-flash --l3-primary-effort low \
  --l3-helium-agent antigravity --l3-helium-model gemini-helium --l3-helium-effort medium \
  --l3-terra-agent codex --l3-terra-model nas-magpie/group/gpt-6-1-terra --l3-terra-effort medium \
  --l3-free-agent codex --l3-free-model nas-magpie/group/free --l3-free-effort low \
  --l3-default-choice auto --neon-tier standard --sol-allowed-plans plus,pro \
  --exempt-bots Router,Hub --sol-quota-source orca

#    扩展入口：后续随时用 --add-choice 往 L1/L2/L3 注册自定义模型或新底座（可重复传）
python configure_router.py apply-onboarding \
  --add-choice execution:myfast:dsh:custom/fast-model:low

# （已有老机器升级）仅安全补齐 L3 execution_routing 与缺失的 execution choices（不改 L1 router 与 analysis_chats）
python configure_router.py detect-env --apply

# 5) 刷新本机全部 Bot 的技能与 SOUL 策略（先 --dry-run 预览）
python install_orca_integration.py --dry-run
python install_orca_integration.py

# 6) 重启 Orca 插件使面板生效（面板 L3 标签与说明自动读取常规底座 agent，不再写死 dsh）
orca plugin restart local.quota-router --json
```

> **第二层原生底座推荐配对、双底座固定纯名、Claude 手动专属保护与「点名 Opus 必先问底座」硬规**：双底座主控固定为纯名 **`💎agy主控`**（AGY 家族：`Neon`/`Carbon`）与 **`🧭gpt主控`**（Codex 家族：`Sol`/`Astra`），不再带模型后缀；批量升配 Astra/Carbon 直接按底座原地切换模型并保持纯名不变。`detect-env` 与 `apply-onboarding` 会输出 `native_pairing_warnings`：GPT（Sol/Astra）推荐 **`codex`**、Gemini（Neon/Carbon）推荐 **`antigravity`**、Claude（`claude-opus-5-6 · high`，可选需 `--enable-claude` 或插件勾选启用）推荐 **`claude`**（Claude Code）。Claude 第二层为**仅手动切换/指定通道，绝不参与自动兜底**（Gemini/GPT 双耗尽时也不会自动切到 Claude）；一旦将某个 `0.🧭主控` 手动切至 Claude，常规 `dispatch_branch.py` 派单与 30m 巡查冲刺/回落都会自动锁定并保留该会话（`manual_model_preserved: true`），不被静默切回 Neon/Sol。若用户有意跨底座混用，工具只提示、绝不擅自改写。
>
> **⛔ 点名 Opus 必先问底座（Opus Backend Confirmation Rule）**：严禁把 Opus 永久固定在单一底座，也禁止在 `MEMORY.md` 固化“以后一律只用某家 Opus”。凡用户点名使用 Opus（第二层分析、详设、单人/三方会审或专项 Worker）且当次未显式说清底座/版本，必须先向用户确认二选一：① **Claude Code 底座**（`claude / claude-opus-5-6 / high`，自定义 API 源，不消耗 AGY 额度）；② **Antigravity（AGY）底座**（`antigravity / claude-opus-5-5 / high`，走 AGY 订阅额度）。确认后再执行：切第二层用 `switch_chat.py switch --to claude --owner-approved` 或 `--to opus --owner-approved`；会审/单人评审用 `dispatch_review.py --mode single --reviewer opus --opus-backend claude|agy` 或 `dispatch_review.py --mode trilateral --opus-backend claude|agy`（不传 `--opus-backend` 则 100% 沿用既有配置）。

## 3. 重置前自动吃满 AGY Helium 机制

在 `config.json -> execution_routing` 中配置：

```json
{
  "prefer_helium_for_medium": true,
  "redirect_dsh_to_helium": true,
  "prefer_helium_when_neon_weekly_min_percent": 30.0,
  "prefer_helium_when_neon_5h_min_percent": 10.0,
  "prefer_helium_before_reset_hours": 48.0,
  "prefer_helium_before_reset_min_weekly_percent": 15.0,
  "prefer_helium_when_wb2api_below_percent": 30.0,
  "snapshot_cache_max_age_minutes": 20
}
```

- **第三层双主力口径**：`wb2api`（常规 DeepSeek Flash `low`） + AGY 充裕/临近重置时的 `AGY Helium`（质量优先） + GPT Pro 符合条件时的 `Terra`；**`free` 组仅用于简单/机械工作（`complexity=low`）与双枯竭兜底**，绝不拿 `free` 硬顶复杂活。
- **`$20+$20`（`standard` 档）双边 `5h` 窗口削峰保护（L2 + L3 联动）**：
  - **L2 `dispatch_branch.py --task-kind`**：`planning`/`architecture`/`security`/`design` 偏好 `agy`（Neon），`review`/`backend`/`debug`/`fix`/`coding` 偏好 `codex`（Sol）。双路均可用且非冲刺期时，偏好底座 `5h` 低于软底线（`standard` **`20%`** / `5x`·`20x` **`10%`**）而另一底座更健康（`>=` 对侧软底线或至少高出 `15%`）会自动削峰切到对侧（`reason = task_kind_5h_rebalance`、`rebalanced_by_5h = true`）。
  - **L3 `dispatch_execution.py --choice auto`**：`helium`（AGY）与 `terra`（GPT）均受各自 `plan_tier` 的 `5h` 软门控保护——`standard`（`$20`）档 `5h < 20%`（`standard_tier_min_5h_percent`）自动避让至另一主力或回落 `dsh`（DeepSeek），把宝贵的 `$20` 5h 额度留给第二层分析；`5x`/`20x` 守 `10%`（`prefer_helium_when_neon_5h_min_percent` / `prefer_terra_when_gpt_5h_min_percent`）。快照未上报 `5h` 字段时不误拦。
  - **Leader `upgrade_hint`**：`dispatch_branch.py` 返回只读 `upgrade_hint`，`20x`/`5x` 达冲刺/重置前门槛时提示询问老大是否开启批量 **Astra / Carbon** 冲刺；`standard` 档明确标 `premium_blocked_by_plan_tier: "standard"` 且绝不提示升顶配。
- **常规充裕**：Gemini Neon 周余 `>= 30%` 且 5h `>= 10%` → `medium`/`high` 自动优先走 `helium`（省积分）。
- **重置前自然冲刺窗口**：距周重置 `<= 48h` 且周余 `>= 15%` 且 5h `>= 10%` → 无论 `wb2api` 是否启用，自动优先走 `helium` 把即将清零的额度吃满；面板 L3 徽标显示 `距重置 X.Xh · 重置前自动冲刺`。
- **回落兜底**：超出上述两个窗口时，自动回落本机 `diy.layers.execution.choices.dsh`（WIN 为 `dsh`，`codex`-only 宿主为 `codex`），`low` 与双枯竭兜底一律走本机 `free` 组。
- **第二层顶配升档三档矩阵（`premium_upgrade_policy.plan_tiers`）**：常规期第二层走 `Neon`/`Sol` 保续航；按 `infer_plan_tier()` 自动识别套餐档位（可选 `account_tier_overrides` 显式覆盖），重置后自动回落常规主力：

| 套餐档位 | 适用账号 | 升配规则 |
| :--- | :--- | :--- |
| **`20x`** | GPT `pro`/`20x` · Gemini `20x` | 精确直接重置冲刺或距自然重置 `<=36h` 且周余 `>=40%`（`5h>=20%`），可全量升配 `Astra 6.3` / `Carbon` |
| **`5x`** | GPT `5x-pro` · Gemini `5x`/`ultra` | 更严门槛（距重置 `<=24h` / 周余 `>=50%` / `5h>=25%`），标 `selective_by_time`（按时间与重活择优切换，非全量常驻） |
| **`standard`** | GPT `plus`/`free` · Gemini `consumer`/`2x`/`1x`/`free`/空（如 Host B 普通档） | `allow_upgrade: false`，两路一律禁升 `Astra 6.3` / `Carbon`（GPT 冲刺只保持 `Sol 6.2`，Gemini 保持 `Neon`） |

- **作息感知双阶段冲刺提醒（`premium_upgrade_policy.reminder_schedule`）**：`mode = "suggest"` 默认在常规重置或已确认精确直接重置前按 **`T-24h`（18~28h）** 与 **`T-12h`（4~18h）** 各提醒 1 次（去重键按阶段独立）；静默作息时段 **`23:00–08:30`（`Asia/Shanghai`）** 不弹 `Needs you` 卡（顺延至 `08:30` 后再评估）；若届时距重置 **`< 4h`** 则直接跳过不再马后炮打扰（精确直接重置冲刺若距重置 `28~48h` 记为 `sprint_early`）。

可选专项底座：`pi` 可用于自定义专项网关链路，`opencode` 可用于第三方 CLI 包装。两者默认仅主人显式指定（`owner_specified_only`），不进入自动主力池；可按需配置 `special_workers` 或使用 `apply-onboarding --add-choice` 显式扩展，并确保不设为自动默认。`onboarding-plan` 的 `optional_special_agents` 展示已探测的扩展底座；Grok 优先用于搜索，写码仅手动。
