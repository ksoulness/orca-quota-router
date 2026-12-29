# 每周日 20:00 全服记忆洁净巡检

预检命令为 `python "{{QUOTA_ROUTER_DIR}}/audit_memory_hygiene.py" precheck --check-orca-settings --out "{{QUOTA_ROUTER_DIR}}/out/memory-hygiene-live.json"`。全绿 exit 1 直接跳过。有 Bot 的 MEMORY.md 超过 3 KB / 40 行、疑似与 SKILL.md 重叠或检查到 Orca 受管设定漂移时，exit 0 唤醒巡查。

1. 运行 `python "{{QUOTA_ROUTER_DIR}}/audit_memory_hygiene.py" audit --check-orca-settings --out "{{QUOTA_ROUTER_DIR}}/out/memory-hygiene-live.json" --md-out "{{QUOTA_ROUTER_DIR}}/out/memory-hygiene-report.md"`，核实超标与重叠候选。
2. 对须瘦身的 Bot，把完整原始 MEMORY.md 按字节归档到该 Bot 的 `memory/archive-memory-YYYY-MM-DD.md`，核验归档与原件 SHA256 一致后继续。同日归档已存在且内容不同，先保全已有归档，再保存和验证本轮原文。
3. 用 UTF-8 Python 调用 `orca bot memory forget --bot <Bot官方名> --fact <完整原行> --json`，逐条清理已核实的过期流水及与技能重复的规则，保留长期定案。每个 Bot 的 MEMORY.md 保持 ≤2.8 KB / ≤35 行，并留一条指向已验证归档的指针。
4. 每周同轮核查全服 SOUL.md、SKILL.md 与 Orca 生成的 AGENTS.md。先运行 `python "{{QUOTA_ROUTER_DIR}}/install_orca_integration.py" --dry-run`；有受管漂移就直接运行安装器对齐，再跑一次确认 `changed_count=0`。保持 Bot 业务设定和原授权边界，AGENTS.md 由 Orca 生成，仅检查引用并在 Orca 内核实来源。技术故障、脚本 Bug、归属错配和失败救援先按职责自主查修，只有花钱、破坏性操作或自修无果且需主人介入的外部阻塞才请主人决定。
5. 复跑带 `--check-orca-settings` 的预检，核对 exit 1，在记忆巡查子聊输出前后字节数、行数、重叠数与归档验证战报。记录仍存的实际规则冲突和复检失败，先自主查修。只有需要主人作决定的真实阻塞才建立 `Needs you`。瘦身步骤只处理记忆，由安装器维护 SOUL 和 SKILL 的受管段落。
