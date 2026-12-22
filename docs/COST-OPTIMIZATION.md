# 成本优化实战：动脑/机械分离 + 免费池兜底 + `--precheck` 0-Token 门控

单纯把所有任务都降级到廉价模型会拉垮研究与策略质量；把所有巡检都放在贵模型上又会迅速烧光周额度。本套体系在生产中验证出的最佳平衡点是 **「动脑与机械彻底拆开」**。

---

## 1. 四档模型分层矩阵

| 档位 | 推荐配置 | 典型适用场景 | 成本 |
| :--- | :--- | :--- | :---: |
| **大脑档（主力推理）** | `antigravity / gemini-4-neon (high)`<br/>↔ `codex / nas/group/gpt-6-2-sol (medium)` | 每 Bot 固定 `0.🧭主控`、策略进化主控、深度挖掘与设计官、冠军池复盘、知识蒸馏 | 贵模型额度（双窗口自动互切） |
| **前台与可靠执行档** | `dsh / nas/group/deepseek-v4-1-flash`<br/>（第一层 `low` / 第三层执行 `high`） | 所有业务 Bot 第一层主聊天、Router 30m 巡查子聊、第三层常规 `[工作者]` 代码与运维执行 | 极低 |
| **免费高稳机械档** | `dsh / nas/group/lite (low / high)` | 每 30m/2h/4h 巡检、实时体检、每日盘点与淘汰归档、纯机械数据抓取、例行账单/健康体检 | **免费优先 + 自动兜底** |
| **零 Token 门控层** | Orca 原生 `--precheck` + 确定性本地脚本 | 所有周期性健康检查、开关巡检、水位巡查、全服异常巡查 | **全绿时 0 Token** |

---

## 2. Magpie `group/lite` 免费优先 + Flash 兜底配置

在网关机（如 Linux 上的 Magpie 容器）中配置顺序池 `group/lite`：
- **顺位 1–4**：免费推理通道（例如 4 个免费 NVIDIA NIM 模型），按顺序自动轮换；
- **顺位 5（兜底）**：廉价稳定的 `deepseek-v4.1-flash`；
- **路由模式**：`routing = order`，`stays = turn`（每轮优先从第 1 顺位免费模型起试，仅当免费通道限流/超时时才无缝跌落到第 5 顺位 Flash，下一轮自动回到免费通道）。

这样机械定时任务平时 **100% 白嫖免费算力**，偶发限流也 **绝不会断跑失败**。

---

## 3. 「脚本吞逻辑 + 短技能 + `--precheck`」三步改造法

给免费模型写 3,000 字长 Prompt 往往适得其反（免费小模型容易漏步骤、编造字段）。真正有效的做法是：

1. **确定性脚本吞掉全部取数与阈值判断**：
   - 把查端口、查 SQLite、算止损、算缺口、校验 SHA-256 全部封进一个 Node/Python 脚本；
   - 脚本支持 `--precheck` 模式：一切健康时输出 `ALL_CLEAN` 并返回 **非 0 退出码（如 `exit 1` 或 `exit 10`）**；仅发现真实异常或探针报错时写入 `state/<task>-alert.json` 并返回 **`exit 0`**。
2. **挂上 Orca 原生 `--precheck`**：
   - `orca automations edit <id> --precheck "node scripts/health-check.mjs --precheck" --precheck-timeout 40`
   - 平时 95% 全绿轮次直接跳过，**0 Token 消耗、0 队列堆积**。
3. **短 `SKILL.md` + 极简 Prompt**：
   - 定时任务 Prompt 压缩到 300–500 字以内，只让模型做两件事：**读 `alert.json`（或跑 1 条脚本）→ 按短 `SKILL.md` 的固定模板输出结论与交接**。
4. **DSH 模型 ID 前缀铁律**：
   - 传给 `dsh` Agent 的模型 ID 必须带完整网关前缀（`nas/group/deepseek-v4-1-flash`、`nas/group/lite`、`nas/group/free`），切勿裸传 `deepseek-v4-1-flash`（会触发 `unknown model option`）。
