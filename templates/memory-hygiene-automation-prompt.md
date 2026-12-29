# 每周日 20:00 全服记忆洁净巡检

运行 `python "{{QUOTA_ROUTER_DIR}}/audit_memory_hygiene.py" audit --out "{{QUOTA_ROUTER_DIR}}/out/memory-hygiene-live.json" --md-out "{{QUOTA_ROUTER_DIR}}/out/memory-hygiene-report.md"`，汇总超标和疑似重复或过期条目。只建 `Needs you` 请主人逐项确认后再删；严禁 AI 盲删，严禁修改任何 Bot 的 MEMORY.md 或 SOUL.md。预检命令：`python "{{QUOTA_ROUTER_DIR}}/audit_memory_hygiene.py" precheck --out "{{QUOTA_ROUTER_DIR}}/out/memory-hygiene-live.json"`；全绿 exit 1 跳过，有异常 exit 0。

报告逐 Bot 列出字节数、行数与候选原因，按 3 KB / 40 行红线建 `Needs you`。如需派只读盘点，就用 `dispatch_execution.py --choice auto --complexity low`，保留原始报告供复核。
获批后的处理单须先把原文无损归档到各 Bot 的 `memory/archive-memory-YYYY-MM-DD.md` 并核对 SHA256，再通过 `orca bot memory forget --fact` 逐条移除批准范围内的条目。复跑预检并回报超标数、Skill 重叠数及退出码。
