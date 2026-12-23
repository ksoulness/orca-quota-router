# Memory

One line per fact, newest first. Longer notes go in memory/<topic>.md.

YYYY-MM-DD 二维动态底线已上线（`config.json -> dynamic_budget`）：`5h > 2%` 硬门控不变，周底线按距有效周重置剩余小时动态放低（`>48h 10%` / `24~48h 6%` / `12~24h 3%` / `<=12h` 或冲刺期 `1%`），自动分档 `sprint / abundant / normal / conserve / exhausted`。

YYYY-MM-DD Muse 重置链路已通（Muse → Hub `codex-gemini-reset-forward` → Router）：`reset_signals.py` 5 条判定规则 + 30m 巡查 0-Token 收件箱兜底 `sync_from_orca_inbox()` 输出 `muse_reset_status`；精确时间直接重置冲刺（Codex→Sol / Gemini→Neon），重置卡完全忽略并靠周余量突增 `>= 15%` 感知手动兑换；时间提取按 `精确时间：` → `详细重置时间 / 预计重置时间 / 重置时间 / 到期时间：` → 全文回退（先剔 `公告时间` 行）优先级取。

YYYY-MM-DD 全服动态枚举 + 全聊天分级换卷：`rollover_analysis.py auto` 由插件后台每 2h 0-Token 跑（`Home` 100 条/14 万字、`0.🧭主控` 40 条/6 万字、普通支线 100 条/14 万字可 auto 续接、自动化固定子聊超 120 条/18 万字只告警不盲换）；`precheck` 自身崩溃写 `out/patrol-precheck-error.json` 并返 `exit 0` 防假绿。

YYYY-MM-DD Magpie `group/lite` 已配第 5 顺位 DeepSeek Flash 兜底并设为 `stays=turn`；Router 已建 30m 0-Token `--precheck` 自动巡查子聊（`1.🛡️`），规则内自动切换/清队列，规则外或无替代模型单建 `Needs you` 事项；巡查被唤醒一律输出 4 行战报，不再 `NO_REPLY` 隐身。

YYYY-MM-DD `Hub` 与 `Router` 列入 `config.json -> three_layer_exempt_bots`（不建 `0.🧭主控`）；所有三层业务 Bot 的 `SOUL.md` 顶部均已钉死 `⛔ 第一层主聊天工具硬禁令`（作用域仅限 Home 与 `0.🧭主控`）。

YYYY-MM-DD 额度采集口径 = 本机 Orca/AGY Gemini 主账号 + 远端 Magpie GPT Pro 池；入口 `collect_quota.py`（3 源并行，5h/周双窗口门控 + 原子写盘 + `last_known` 上次读数兜底），可选 `wb2api` 只读聚合积分行。
