# 多电脑原生自适应部署指南（Multi-Host Adaptation）

本指南说明如何在不同宿主环境（例如装有 `dsh` 的主控机、以及无 `dsh` 仅使用 `codex` + `antigravity` 的机器）上共用同一套 `orca-quota-router` 代码，零硬编码、零机器专属分支。

## 1. 两类典型宿主对比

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

## 2. 跨机一键部署 / 升级步骤

```bash
# 1) 拉取最新代码
git pull origin main

# 2) 只读探测本机环境（识别 host_type / 网关前缀 / helium / free / 残留 lite / 非法 effort）
python configure_router.py detect-env

# 3) 安全应用 L3 execution_routing 与缺失的 execution choices（硬保证绝不修改 L1 router 与 analysis_chats）
python configure_router.py detect-env --apply

# 4) 刷新本机全部 Bot 的技能与 SOUL 策略（先 --dry-run 预览）
python install_orca_integration.py --dry-run
python install_orca_integration.py

# 5) 重启 Orca 插件使面板生效
orca plugin restart local.quota-router --json
```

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

- **第三层双主力口径**：`wb2api`（常规 DeepSeek Flash `low`） + AGY 充裕/临近重置时的 `AGY Helium`（质量优先）；**`free` 组仅用于简单/机械工作（`complexity=low`）与双枯竭兜底**，绝不拿 `free` 硬顶复杂活。
- **常规充裕**：Gemini Neon 周余 `>= 30%` 且 5h `>= 10%` → `medium`/`high` 自动优先走 `helium`（省积分）。
- **重置前自然冲刺窗口**：距周重置 `<= 48h` 且周余 `>= 15%` 且 5h `>= 10%` → 无论 `wb2api` 是否启用，自动优先走 `helium` 把即将清零的额度吃满；面板 L3 徽标显示 `距重置 X.Xh · 重置前自动冲刺`。
- **回落兜底**：超出上述两个窗口时，自动回落本机 `diy.layers.execution.choices.dsh`（WIN 为 `dsh`，`codex`-only 宿主为 `codex`），`low` 与双枯竭兜底一律走本机 `free` 组。
- **第二层顶配升档三档矩阵（`premium_upgrade_policy.plan_tiers`）**：常规期第二层走 `Neon`/`Sol` 保续航；按 `infer_plan_tier()` 自动识别套餐档位（可选 `account_tier_overrides` 显式覆盖），重置后自动回落常规主力：

| 套餐档位 | 适用账号 | 升配规则 |
| :--- | :--- | :--- |
| **`20x`** | GPT `pro`/`20x` · Gemini `20x` | 精确直接重置冲刺或距自然重置 `<=36h` 且周余 `>=40%`（`5h>=20%`），可全量升配 `Astra 6.3` / `Carbon` |
| **`5x`** | GPT `5x-pro` · Gemini `5x`/`ultra` | 更严门槛（距重置 `<=24h` / 周余 `>=50%` / `5h>=25%`），标 `selective_by_time`（按时间与重活择优切换，非全量常驻） |
| **`standard`** | GPT `plus`/`free` · Gemini `consumer`/`2x`/`1x`/`free`/空（如 Host B 普通档） | `allow_upgrade: false`，两路一律禁升 `Astra 6.3` / `Carbon`（GPT 冲刺只保持 `Sol 6.2`，Gemini 保持 `Neon`） |
