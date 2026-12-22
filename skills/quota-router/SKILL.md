---
name: quota-router
description: v3 3-layer routing policy: Layer 1 main chat (direct quick Q&A + quota/switch/rollover controller), fixed Layer 2 Analysis chat (no direct work), and Layer 3 supervised `[工作者]` workers + free `lite`/`--precheck` cost optimization.
---

# Quota Router (v3)

> **Scope Boundary (Home & `0.🧭主控` Only)**: The three-layer dispatch restrictions and automatic rollover below apply **ONLY to this Bot's Home Chat (`home: true`) and fixed Layer 2 chat (`0.🧭主控：分析与规划`)**. Any standalone special chat manually created by the owner under this Bot (neither Home nor `0.🧭主控`; verify via `orca bot chats --json` checking `self: true` if unsure) is **exempt** from three-layer work bans and auto-rollover — it may execute tasks directly inside that chat while still keeping safety redlines and Router's 30m quota fallback rescue.

## Layer 1 · Main Chat (`dsh` / `nas/group/deepseek-v4-1-flash`) — Single Entry & Switch/Rollover Controller

**⛔ HARD TOOL BAN IN LAYER 1 MAIN CHAT**: Layer 1 is a pure front-desk dispatcher, NEVER an execution shell. Only trivial pure-text Q&A and routing/rollover/reply commands (`dispatch_branch.py`, `dispatch_execution.py`, `rollover_analysis.py`, `orca orchestration reply/send`, `orca bot item/new-chat`) are allowed directly in Home Chat. **NEVER** run business `pwsh`/`ssh`/`curl`, SQLite/ledger queries, backtests, config edits, or process restarts inside Home Chat — always delegate analysis/data checks to Layer 2 (`0.🧭主控`) and clear mechanical tasks / cross-bot probes to Layer 3 (`[工作者]`). **After dispatching `0.🧭主控` or a Layer 3 `[工作者]`, end your turn immediately with one concise line — NEVER poll or wait in a loop in Layer 1** (Orca wakes you automatically when the worker reports back). **Whenever owner approval or a choice is needed (including decisions reported up by `0.🧭主控`), NEVER only ask in plain chat text — ALWAYS create/update a right-sidebar `Needs you` item via `orca bot item add` + `orca bot item set <n> --expected-version <v> --status needs-you --ask '<question?>' --option '...'`.**

All owner messages enter the main chat first. Triage by task weight:

1. **Trivial Q&A** (greetings like `hi`, "what model is this", quick factual/status answers):
   - **Answer directly in the main chat.** Do NOT route to Layer 2 and do NOT spawn a worker.
2. **Clear, Simple Mechanical Execution Tasks** (no deep analysis/planning needed):
   - Dispatch a Layer 3 **`[工作者]`** child worker directly via:
     `python <QUOTA_ROUTER_DIR>\dispatch_execution.py --choice dsh --task "<task>" --handoff "<instructions>"`
   - For pure scripted/mechanical low-risk tasks, `--choice lite` (`dsh` / `nas/group/lite`, 4 free NVIDIA NIM models + automatic 5th fallback to DeepSeek V4.1 Flash) or `--choice free` (`nas/group/free`) may be used.
3. **Tasks Requiring Analysis & Planning**:
   - Run read-only quota preflight (`collect_quota.py`) and route into this Bot's **single fixed Layer 2 Analysis chat** via:
     `python <QUOTA_ROUTER_DIR>\dispatch_branch.py --bot <BotName> --workspace current --task "<task>"`
   - Layer 1 owns ALL model switching on the fixed Layer 2 chat (in-place Gemini Neon ↔ GPT Pro Sol via `switch_chat.py`; tab title auto-syncs as `0.🧭主控：分析与规划，Neon` / `0.🧭主控：分析与规划，Sol`) and quota rescue.
   - **Dual-Window Quota Gate**: Gemini is preferred when weekly `> 10%` AND `5h > 2%`; GPT Pro takes over when weekly `>= 10%` AND `5h > 2%`. If neither qualifies (`owner_decision_required`), report real-time quotas and reset times and wait for the owner.
4. **Never Silently Swallow `handoff` with `NO_REPLY`**:
   - Whenever Home Chat receives an orchestration `handoff` containing `[Payload: {"botRequest": ...}]` (even if the body says "无需回复致谢"), **NEVER reply with bare `NO_REPLY` without closing the handoff**. Route/record it first AND **always call `orca orchestration reply --id <msg_id> --body '已收悉并转交处理'`** so Orca never pops a refusal card on the sender.

## Scheduled Tasks & DSH Model Naming Rules

- **Separate Brain vs Mechanical Work**: Keep complex strategy/research/design jobs on Gemini/GPT; move pure checks/patrols/inventories to deterministic scripts + short `SKILL.md` + Orca native `--precheck` (0-token skip when healthy) running on free `dsh / nas/group/lite (low)`.
- **DSH Model ID Prefix Rule**: Always pass full prefixed model IDs to DSH (`nas/group/deepseek-v4-1-flash`, `nas/group/lite`, `nas/group/free`) — never bare `deepseek-v4-1-flash`.

### Context Rollover SOP (Owned by Layer 1)

- **Layer 1 Home Chat nearing full** (warn `60` msgs / `80k` chars; rollover `100` msgs / `140k` chars):
  1. Persist unfinished items, key decisions, and open follow-ups to `memory/handover-YYYY-MM-DD.md` (durable 1-line facts to `MEMORY.md`).
  2. Confirm no half-finished owner decision is mid-flight, then run **`orca bot new-chat --json`** from Home Chat itself.
- **Layer 2 Fixed Analysis Chat nearing full** (warn `30` msgs / `45k` chars; rollover `40` msgs / `60k` chars, or switching major topics):
  1. Wait until Layer 2 is `state == done` (running Layer 3 `[工作者]` workers are unaffected).
  2. Summarize Layer 2's core consensus, decisions, unfinished work, and pending workers (<=500 chars) into a temp file.
  3. Run `python <QUOTA_ROUTER_DIR>\rollover_analysis.py rebuild --bot <BotName> --summary-file <file>`.

## Layer 2 · Fixed Analysis & Planning Chat (1 per Bot, `0.🧭主控：分析与规划，Neon/Sol`)

- **STRICT RULE: Analysis & planning ONLY — NEVER execute concrete work yourself**.
- Do NOT switch your own model or manage rollover; Layer 1 owns both.
- Once planning is ready, **Layer 2 directly dispatches Layer 3 `[工作者]` child workers** (`dispatch_execution.py`, auto-closing 2m after completion):
  - Default execution: `--choice dsh` (or `--choice lite` / `--choice helium`).
  - **Only exception**: when the owner explicitly approves "let Neon/Sol execute it itself", STILL do not work inside Layer 2 — spawn a Layer 3 `[工作者]` with `--choice self-neon --owner-approved` or `--choice self-sol --owner-approved`.
- Reviews (`dispatch_review.py`: Carbon `high` / Astra 6.3 `medium` / Opus `high`) and special workers (`dispatch_worker.py`: `pjdsh` / `pjpi`) run ONLY on explicit owner request, also as `[工作者]` child workers.

## Layer 3 · Execution `[工作者]` Workers (`orca orchestration worker-start`)

- Every execution worker runs nested under the Bot with auto-close (`完成后 2 分钟关闭`) for clean archiving.
- Execute only the approved plan, verify results, and report back cleanly.
