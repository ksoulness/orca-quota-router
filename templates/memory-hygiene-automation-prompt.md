# 每周日 20:00 全服记忆洁净巡检

运行 `python "{{QUOTA_ROUTER_DIR}}/audit_memory_hygiene.py" audit --out "{{QUOTA_ROUTER_DIR}}/out/memory-hygiene-live.json" --md-out "{{QUOTA_ROUTER_DIR}}/out/memory-hygiene-report.md"`，汇总超标和疑似重复或过期条目。只建 `Needs you` 请主人逐项确认后再删；严禁 AI 盲删，严禁修改任何 Bot 的 MEMORY.md 或 SOUL.md。预检命令：`python "{{QUOTA_ROUTER_DIR}}/audit_memory_hygiene.py" precheck --out "{{QUOTA_ROUTER_DIR}}/out/memory-hygiene-live.json"`；全绿 exit 1 跳过，有异常 exit 0。
