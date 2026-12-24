---
name: quota-router
description: v3.1 3-layer routing policy: Layer 1 main chat (direct quick Q&A + quota/switch/rollover controller), fixed Layer 2 Analysis chat (no direct work), supervised Layer 3 `[工作者]` workers + free `lite`/`--precheck` cost optimization, two-dimensional dynamic quota floor, exact-time reset sprint and fleet-wide tiered rollover, in-place chat model/agent switch（原地换模型、原地切换聊天模型、换 agent、antigravity→dsh、401/429 后切模型）via `switch_chat.py`.
---

# Quota Router (v3.1)

> **Scope Boundary (Home & `0.🧭主控` Only)**: The three-layer dispatch restrictions below apply **ONLY to this Bot's Home Chat (`home: true`) and fixed Layer 2 chat (`0.🧭主控：分析与规划`)**. Any standalone chat manually created by the owner under this Bot (neither Home nor `0.🧭主控`; verify via `orca bot chats --json` checking `self: true` if unsure) is **exempt from the three-layer work bans** — it may execute tasks directly inside that chat while keeping safety redlines and Router's 30m quota fallback rescue. It is **no longer exempt from fleet-wide rollover**: an ordinary non-automation branch chat over the **100 msgs / 140k chars** safety line is included in the fleet-wide rollover reminder and continued via `rollover_analysis.py rollover-branch` (anti-freeze); a chat bound to a scheduled automation is **only warned, never blindly rolled over** (`120` msgs / `180k` chars hard line → migrate the binding manually with the owner).

## Layer 1 · Main Chat (`dsh` / `nas/group/deepseek-v4-1-flash`) — Single Entry & Switch/Rollover Controller

**⛔ HARD TOOL BAN IN LAYER 1 MAIN CHAT**: Layer 1 is a pure front-desk dispatcher, NEVER an execution shell. Only trivial pure-text Q&A and routing/rollover/reply commands (`dispatch_branch.py`, `dispatch_execution.py`, `rollover_analysis.py`, `orca orchestration reply/send`, `orca bot item/new-chat`) are allowed directly in Home Chat. **NEVER** run business `pwsh`/`ssh`/`curl`, SQLite/ledger queries, backtests, config edits, or process restarts inside Home Chat — always delegate analysis/data checks to Layer 2 (`0.🧭主控`) and clear mechanical tasks / cross-bot probes to Layer 3 (`[工作者]`). **After dispatching `0.🧭主控` or a Layer 3 `[工作者]`, end your turn immediately with one concise line — NEVER poll or wait in a loop in Layer 1** (Orca wakes you automatically when the worker reports back). **Whenever owner approval or a choice is needed (including decisions reported up by `0.🧭主控`), NEVER only ask in plain chat text — ALWAYS create/update a right-sidebar `Needs you` item via `orca bot item add` + `orca bot item set <n> --expected-version <v> --status needs-you --ask '<question?>' --option '...'`.**

All owner messages enter the main chat first. Triage by task weight:

1. **Trivial Q&A** (greetings like `hi`, "what model is this", quick factual/status answers):
   - **Answer directly in the main chat.** Do NOT route to Layer 2 and do NOT spawn a worker.
2. **Clear, Simple Mechanical Execution Tasks** (no deep analysis/planning needed):
   - Dispatch a Layer 3 **`[工作者]`** child worker directly via:
     `python <QUOTA_ROUTER_DIR>\dispatch_execution.py --choice dsh --task "<task>" --handoff "<instructions>"`
   - Choices for `dispatch_execution.py`: `--choice dsh|lite|free|helium|auto` plus `--complexity low|medium|high` (default `medium`). `auto` picks the execution tier from the live `budget_tier` + complexity: `low` → `lite` (free NVIDIA NIM pool), `medium` → `dsh` (falls back to free `lite` when the budget is exhausted), `high` → `dsh` and hints `helium` when available. `--choice self-neon|self-sol` still requires `--owner-approved`.
   - For pure scripted/mechanical low-risk tasks, `--choice lite` (`dsh` / `nas/group/lite`, 4 free NVIDIA NIM models + automatic 5th fallback to DeepSeek V4.1 Flash) or `--choice free` (`nas/group/free`) may be used.
3. **Tasks Requiring Analysis & Planning**:
   - Run read-only quota preflight (`collect_quota.py`) and route into this Bot's **single fixed Layer 2 Analysis chat** via:
     `python <QUOTA_ROUTER_DIR>\dispatch_branch.py --bot <BotName> --workspace current --task "<task>"`
   - Layer 1 owns ALL model switching on the fixed Layer 2 chat (in-place Gemini Neon ↔ GPT Pro Sol via `switch_chat.py`; tab title auto-syncs as `0.🧭主控：分析与规划，Neon` / `0.🧭主控：分析与规划，Sol`) and quota rescue.
   - **Dual-Window Quota Gate + 2-D Dynamic Floor** (`config.json -> dynamic_budget`): `5h > 2%` remains a hard gate that neither the dynamic floor nor a sprint may bypass. The weekly floor now lowers as the effective weekly reset approaches: `> 48h` → `10.0%`, `24~48h` → `6.0%`, `12~24h` → `3.0%`, `<= 12h` → `1.0%`; during a sprint period (exact-time direct reset `<= 48h` or natural reset `<= 18h`) the floor drops to `sprint_floor_percent = 1.0%`. Gemini is preferred when its weekly is above its dynamic floor AND `5h > 2%`; GPT Pro takes over when its weekly is at/above its dynamic floor AND `5h > 2%`. **Exact-time confirmed direct reset (`reset_signals.py`) activates a sprint**: a Codex/GPT reset automatically prefers the `Sol` sprint (`sol_direct_reset_sprint`), a Gemini reset locks the `Neon` sprint (`neon_direct_reset_sprint`); after the reset lands, routing falls back to the normal Neon → GPT Pro Sol order. If neither channel qualifies (`owner_decision_required`), report real-time quotas and reset times and wait for the owner. (A confirmed direct reset WITHOUT an exact time is never auto-sprinted — it creates a `Needs you` item for the owner; reset cards are ignored and detected by a `>= 15%` weekly jump.)
4. **Never Silently Swallow `handoff` with `NO_REPLY`**:
   - Whenever Home Chat receives an orchestration `handoff` containing `[Payload: {"botRequest": ...}]` (even if the body says "无需回复致谢"), **NEVER reply with bare `NO_REPLY` without closing the handoff**. Route/record it first AND **always call `orca orchestration reply --id <msg_id> --body '已收悉并转交处理'`** so Orca never pops a refusal card on the sender.
5. **Single-Owner Item & Needs-You Deduplication across Bots** (hard rule, anti duplicate-item & double-popup):
   - **Whoever receives the task directly from the owner is the single owner** allowed to build the Item and raise the right-sidebar `Needs you` card (e.g. a task started in the control Bot and `handoff`-ed to a child Bot is owned by the control Bot).
   - A Bot that receives a **cross-Bot `handoff`** **MUST NOT create a new Item for the same work and MUST NOT hang its own `Needs you` card**. Any owner-decision / stop-approval point must be sent back to the initiating Bot via `orca orchestration reply` (options + evidence); the initiating Bot raises the single card on its own Item and re-dispatches after approval.
   - Only when the owner starts the task directly in this Bot's chat, or this Bot's own scheduled patrol finds it independently (no upstream control Bot), does this Bot create the Item and card.
   - When sending a cross-Bot `handoff`, append: 「【单口出卡：本台已建单跟踪，请勿重复建单或另挂 Needs you，需拍板请回传本台统一出卡】」.

## Scheduled Tasks & DSH Model Naming Rules

- **Separate Brain vs Mechanical Work**: Keep complex strategy/research/design jobs on Gemini/GPT; move pure checks/patrols/inventories to deterministic scripts + short `SKILL.md` + Orca native `--precheck` (0-token skip when healthy) running on free `dsh / nas/group/lite (low)`.
- **DSH Model ID Prefix Rule**: Always pass full prefixed model IDs to DSH (`nas/group/deepseek-v4-1-flash`, `nas/group/lite`, `nas/group/free`) — never bare `deepseek-v4-1-flash`.

### Context Rollover SOP (Owned by Layer 1)

- **Layer 1 Home Chat nearing full** (warn `60` msgs / `80k` chars; rollover `100` msgs / `140k` chars; only a `dsh` Home chat also watches the `5MB` `dsh_mb` trigger — `antigravity`/`codex` Homes never trigger it and worker session jsonl is excluded):
  1. Persist unfinished items, key decisions, and open follow-ups to `memory/handover-YYYY-MM-DD.md` (durable 1-line facts to `MEMORY.md`).
  2. **Put the handover file path (`memory/handover-YYYY-MM-DD.md`) and the core unfinished items at the TOP of `MEMORY.md`** — so the new chat opened by `orca bot new-chat --json` sees it and reads the old context back on its very first turn.
  3. Confirm no half-finished owner decision is mid-flight, then run **`orca bot new-chat --json`** from Home Chat itself.
- **Layer 2 Fixed Analysis Chat nearing full** (warn `30` msgs / `45k` chars; rollover `40` msgs / `60k` chars, or switching major topics):
  1. Wait until Layer 2 is `state == done` (running Layer 3 `[工作者]` workers are unaffected).
  2. Summarize Layer 2's core consensus, decisions, unfinished work, and pending workers (<=500 chars) into a temp file.
  3. Run `python <QUOTA_ROUTER_DIR>\rollover_analysis.py rebuild --bot <BotName> --summary-file <file>`.
- **Ordinary branch chat over the high safety line** (non-automation branch chat over `100` msgs / `140k` chars; `60`/`80k` is the warn line):
  1. Wait until that branch chat is idle, summarize <=500 chars of its core consensus + open items into a temp file.
  2. Run `python <QUOTA_ROUTER_DIR>\rollover_analysis.py rollover-branch --bot <BotName> --session <session_id> --summary-file <file>` — it archives the summary to `memory/branch-handover-<slug>-YYYY-MM-DD.md`, renames the old chat to `归档·<title>（MM-DD）`, and opens a same-name continuation chat with that summary via `continue_branch.py`.
- **Automation-bound fixed sub-chat** (`80`/`120` msgs, `120k`/`180k` chars): only warned (`warn_automation_migrate`) — **never** blindly rolled over (it would break the automation binding); ask the owner to migrate the binding manually.

## 单聊原地探测 / 切换 / 救援（`switch_chat.py`）

One-chat in-place inspect / switch / rescue. Layer 1 owns model switching; always use `switch_chat.py` instead of clicking the Orca composer or launching a brand-new chat (the chat keeps its own context).

- `python <QUOTA_ROUTER_DIR>\switch_chat.py inspect --session <id>` — 回读该聊天实时的 `agent / model / effort`。
- `python <QUOTA_ROUTER_DIR>\switch_chat.py switch --session <id> --to dsh|neon|sol|lite|free|helium|carbon|astra|opus|pjdsh|pjpi [--owner-approved]` — 原地切到指定档位（也可用 `--agent/--model/--effort` 精确指定）；跨 Agent 目标与受保护模型必须带 `--owner-approved`；原聊天上下文原地承接。
- `python <QUOTA_ROUTER_DIR>\switch_chat.py rescue --session <id>` — 采集实时额度并对撞限聊天做原地救援切换。
- `python <QUOTA_ROUTER_DIR>\switch_chat.py status` — 检查旁路 CLI（Sidecar CLI）是否就绪。

**别走弯路（hard rules）**:

- Orca 原生 CLI **没有**修改现有聊天 agent 的命令：`orca chat` 只有 `rename`、`orca bot set` 只改 Bot 默认模型、`orca automations edit --agent` 仅限 `runs-in new`、`orca agent launch` 是**新开**聊天；要原地换模型/换 Agent 只能走 `switch_chat.py`。
- **严禁用 `cua-driver` 去点 Orca 界面 composer 的模型选择器** —— 它只显示 `Switches to ... for your next message` 的待生效态，按 ESC 后不持久，不能当作切换成功。
- 切换是否成功一律以 `switch_chat.py inspect`（或 `orca agent show`）**回读**结果为准，不看界面提示；401/429 撞限后切模型同样照此办理。

## Layer 2 · Fixed Analysis & Planning Chat (1 per Bot, `0.🧭主控：分析与规划，Neon/Sol`)

- **STRICT RULE: Analysis & planning ONLY — NEVER execute concrete work yourself**.
- Do NOT switch your own model or manage rollover; Layer 1 owns both.
- **⛔ NEVER END SILENTLY INSIDE `0.🧭主控` — ALWAYS REPORT BACK TO THE LAYER 1 MAIN CHAT (two hard guarantees)**:
  - **严禁只在 `0.🧭主控` 聊天窗口里输出完事而不回传第一层** —— 第一层主聊天收不到结论就等于断链，老大也永远看不到回报。
  - If this task dispatched Layer 3 `[工作者]` workers: wait for every worker's `worker_done`, verify and aggregate, then report back **once** — never settle silently mid-dispatch.
  - **Path 1 (preferred, in-place receipt)**: when the incoming message carries a `[Reply: orca orchestration reply --id <msg_id> ...]` handle, finish with `orca orchestration reply --id <msg_id> --body-file <conclusion file>` — it wakes the Layer 1 main chat that dispatched you.
  - **Path 2 (no handle — brand-new chat, re-sent prompt after a model switch, or `reply` failing with `terminal_not_found` after a Home rollover)**: push it yourself with `orca orchestration send --to bot:<BotName> --type handoff --subject '0.🧭主控结论：<short task title>' --body-file <conclusion file>` — it lands in that Bot's current Layer 1 main chat and survives a Home rollover.
  - Keep the report concise and conclusion-first; list any options needing the owner's decision so Layer 1 can answer the owner and raise the right-sidebar `Needs you` item.
- Once planning is ready, **Layer 2 directly dispatches Layer 3 `[工作者]` child workers** (`dispatch_execution.py`, auto-closing 2m after completion):
  - Default execution: `--choice dsh` (or `--choice lite` / `--choice free` / `--choice helium` / `--choice auto --complexity low|medium|high`).
  - **Only exception**: when the owner explicitly approves "let Neon/Sol execute it itself", STILL do not work inside Layer 2 — spawn a Layer 3 `[工作者]` with `--choice self-neon --owner-approved` or `--choice self-sol --owner-approved`.
- Reviews (`dispatch_review.py`: Carbon `high` / Astra 6.3 `medium` / Opus `high`) and special workers (`dispatch_worker.py`: `pjdsh` / `pjpi`) run ONLY on explicit owner request, also as `[工作者]` child workers.

## Layer 3 · Execution `[工作者]` Workers (`orca orchestration worker-start`)

- Every execution worker runs nested under the Bot with auto-close (`完成后 2 分钟关闭`) for clean archiving.
- Execute only the approved plan, verify results, and report back cleanly.
