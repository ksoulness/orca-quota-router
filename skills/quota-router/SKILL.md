---
name: quota-router
description: v4 3-layer routing policy: Layer 1 main chat (direct quick Q&A + quota/switch/rollover controller), dual-base fixed Layer 2 Analysis chats (`💎agy主控` / `🧭gpt主控`, no direct work), supervised Layer 3 `[工作者]` three-primary workers (`Helium` + `Terra` + `DeepSeek`, `free` for `--complexity low`), two-dimensional dynamic quota floor, reset sprint and fleet-wide tiered rollover, in-place chat model/agent switch via `switch_chat.py`.
---

# Quota Router (v4)

> **Scope Boundary (Home & `💎agy主控` / `🧭gpt主控` Only)**: The three-layer dispatch restrictions below apply **ONLY to this Bot's Home Chat (`home: true`) and fixed Layer 2 Analysis chats (`💎agy主控`, `🧭gpt主控`, and legacy `0.🧭主控*` — registered in `analysis_chats_by_vendor` / `analysis_chats`)**. Any standalone chat manually created by the owner under this Bot (neither Home nor any of those registered Layer 2 chats; verify via `orca bot chats --json` checking `self: true` if unsure) is **exempt from the three-layer work bans** — it may execute tasks directly inside that chat while keeping safety redlines and Router's 15m quota fallback rescue. It is **no longer exempt from fleet-wide rollover**: an ordinary non-automation branch chat over the **80 msgs / 110k chars** safety line is included in the fleet-wide rollover reminder and continued via `rollover_analysis.py rollover-branch` (anti-freeze); a chat bound to a scheduled automation is **only warned, never blindly rolled over** (`120` msgs / `180k` chars hard line → migrate the binding manually with the owner).

## Layer 1 · Main Chat (Configured in `config.json -> diy.layers.router`) — Single Entry & Switch/Rollover Controller

**⛔ HARD TOOL BAN IN LAYER 1 MAIN CHAT**: Layer 1 is a pure front-desk dispatcher, NEVER an execution shell. Only trivial pure-text Q&A and routing/rollover/reply commands (`dispatch_branch.py`, `dispatch_execution.py`, `rollover_analysis.py`, `orca orchestration reply/send`, `orca bot item/new-chat`) are allowed directly in Home Chat. **NEVER** run business `pwsh`/`ssh`/`curl`, SQLite/ledger queries, backtests, config edits, or process restarts inside Home Chat — always delegate analysis/data checks to Layer 2 (`0.🧭主控`) and clear mechanical tasks / cross-bot probes to Layer 3 (`[工作者]`). **After dispatching `0.🧭主控` or a Layer 3 `[工作者]`, end your turn immediately with one concise line — NEVER poll or wait in a loop in Layer 1** (Orca wakes you automatically when the worker reports back). **Whenever owner approval or a choice is needed (including decisions reported up by `0.🧭主控`), NEVER only ask in plain chat text — ALWAYS create/update a right-sidebar `Needs you` item via `orca bot item add` + `orca bot item set <n> --expected-version <v> --status needs-you --ask '<question?>' --option '...'`.**

All owner messages enter the main chat first. Triage by task weight:

1. **Trivial Q&A** (greetings like `hi`, "what model is this", quick factual/status answers):
   - **Answer directly in the main chat.** Do NOT route to Layer 2 and do NOT spawn a worker.
2. **Clear, Simple Mechanical Execution Tasks** (no deep analysis/planning needed):
   - Dispatch a Layer 3 **`[工作者]`** child worker directly via:
     `python <QUOTA_ROUTER_DIR>\dispatch_execution.py --choice auto --complexity low|medium|high --task "<task>" --handoff "<instructions>"`
   - Choices for `dispatch_execution.py`: default is `--choice auto` (with `--complexity low|medium|high`, default `medium`, and `--task-kind auto|frontend|ui|docs|backend|fix|ops|bulk|review`). **v4 Layer 3 Three-Primary Iron Law**: the three primary L3 engines are **`AGY Helium` (frontend/ui/docs/fast execution) + `Terra` (backend/fix/ops/review, GPT allowed per `sol_allowed_plans`) + `DeepSeek` (routine bulk / fallback)**; **`free` pool is strictly for simple/mechanical tasks (`--complexity low`, which ALWAYS takes precedence over `--task-kind`) and dual-exhaustion fallback** — never force complex work onto `free` (`group/lite` is permanently retired). `auto` reads the cached live quota snapshot (`out/unified-quota-live.json`, max age 20m); if `complexity=low`, it ALWAYS routes to `free`. For `medium`/`high`: `frontend|ui|docs` → `helium`→`terra`→`dsh`; `backend|fix|ops|review` → `terra`→`helium`→`dsh`; `bulk` → `dsh`; `auto` → **`helium`** when Gemini Neon is regularly abundant (weekly `>= 30%`, `5h` ok) or inside the pre-reset natural sprint window (`hours_to_reset <= 48h`, weekly `>= 15%`, `5h` ok), else `terra` when Helium is unavailable and GPT (`sol_allowed_plans`) is eligible, else this host's configured primary execution channel (`dsh` on `dsh` hosts or `codex` on `codex`-only hosts). FreeCode fallback to `helium`/`terra` obeys the same `5h` soft protection gate. Explicit `--choice dsh|free|helium|terra` still works (`--choice lite` is kept only as a legacy alias redirecting to `free`); `--choice self-neon|self-sol` still requires `--owner-approved`.
   - For pure scripted/mechanical low-risk tasks, `--choice free` (configured in `config.json -> diy.layers.execution.choices.free`) should be used (`group/lite` is retired).
   - Multi-host adaptation: concrete L1/L3 agents, model IDs, and gateway prefixes (`nas/group/` vs `nas-magpie/group/`) always come from local `config.json -> diy.layers`. Run `python <QUOTA_ROUTER_DIR>\configure_router.py detect-env` (read-only; `--apply` safely updates only `execution_routing` / L3 without touching L1 `router` or `analysis_chats`) when setting up a new host.
   - Single-worker hygiene: keep tool calls and context concise, avoid pointless long polling, and split >80-step tasks into phased sub-tasks.
   - **Fleet-wide hard rule**: All Bots MUST dispatch Layer 3 workers through `dispatch_execution.py --choice auto` (automatically preferring AGY `helium` when Neon is abundant or within 48h of weekly reset with `>=15%` remaining; explicit `--choice dsh` without `--strict-choice` is also intercepted when `execution_routing.redirect_dsh_to_helium` is `true`). **NEVER bypass the script with raw `orca orchestration worker-start`.**
3. **Tasks Requiring Analysis & Planning**:
   - Run read-only quota preflight (`collect_quota.py`) and route into this Bot's **dual-base fixed Layer 2 Analysis chats** (`💎agy主控` and `🧭gpt主控`, registered in `config.json -> analysis_chats_by_vendor[bot][vendor]`, with legacy fallback to `analysis_chats[bot]`) via:
     `python <QUOTA_ROUTER_DIR>\dispatch_branch.py --bot <BotName> --workspace current [--vendor auto|agy|codex] [--task-kind auto|planning|architecture|security|design|review|backend|debug|fix|coding] --task "<task>"`
   - **Code-level `--task-kind` & Dual-Base `5h` Soft Rebalance**: when `--vendor auto` and not in an active direct-reset sprint (`sol_direct_reset_sprint` / `neon_direct_reset_sprint`), and both Neon & Sol are available, `planning|architecture|security|design` prefer **AGY (`💎agy主控` / Neon)** while `review|backend|debug|fix|coding` prefer **Codex (`🧭gpt主控` / Sol)** (`reason` / `task_kind_reason` reports the decision). If the preferred base's `5h` remaining drops below its plan-tier soft floor (`standard` / `$20+$20`: **`20%`**; `5x`/`20x`: **`10%`**) and the other base is healthier (`>=` its soft floor or `>= +15%` higher), `dispatch_branch.py` automatically rebalances (`reason: "task_kind_5h_rebalance"`, `rebalanced_by_5h: true`). Explicit `--vendor agy|codex` and active direct-reset sprints always take priority.
   - **Leader `upgrade_hint` Reminder (gentle, deduplicated)**: check the read-only `upgrade_hint` object in `dispatch_branch.py` JSON output. Consolidated `Needs you` upgrade cards are owned by Router's 15m patrol (`premium_upgrade_suggestion`). In Home Chat, when `upgrade_hint.should_remind_owner == true` (only on `20x`/`5x` tiers during sprint or before-reset window), mention it gently **at most once per sprint window / session** as a short line (do NOT spam duplicate `Needs you` cards on every turn). On **`standard` (`$20+$20`)** plans, `upgrade_hint.premium_blocked_by_plan_tier == "standard"` and `should_remind_owner` is always `false` — **NEVER suggest upgrading to Astra / Carbon**.
   - **Dual-Base `$20+$20` `5h` Protection in Layer 3**: `dispatch_execution.py --choice auto` protects both `helium` (AGY) and `terra` (GPT, filtered strictly by `sol_allowed_plans`) `5h` windows — on `standard` (`$20`) tier, auto-routing requires `5h >= 20%` (`standard_tier_min_5h_percent`) and otherwise shifts to the healthier pool or falls back to `dsh` (DeepSeek) to preserve Layer 2 breathing room; `5x`/`20x` keep `10%` soft protection on both sides.
   - When `--vendor auto` (default) and `--task-kind auto`, `dispatch_branch.py` automatically prefers the registered vendor-locked chat matching the live route (`gemini-neon`/AGY → `💎agy主控`, `gpt-sol`/Codex → `🧭gpt主控`) **without cross-vendor switching**, falling back to legacy `analysis_chats[bot]` only if that vendor is unregistered.
   - Layer 1 owns model switching within each vendor family (`💎agy主控` fixed pure title for `Neon`/`Carbon`, and `🧭gpt主控` fixed pure title for `Sol`/`Astra` — no model suffixes; batch Astra/Carbon upgrades switch models in place by vendor without renaming; 15m patrol never cross-vendor switches locked dual-base chats). Legacy single-chat bots keep `0.🧭主控：分析与规划，Neon/Sol`.
   - **Layer 2 Manual-Only Claude Code Channel (`claude-opus-5-6` · `high`)**: configured in `config.json -> diy.layers.analysis.choices.claude` with `manual_only: true` and `owner_approved_only: true`. **STRICTLY manual-only — NEVER used as an automatic fallback when Gemini/GPT are exhausted.** Once manually switched onto Claude (via plugin panel or `switch_chat.py switch --to claude --owner-approved` / `dispatch_branch.py --force-claude --owner-approved`), routine `dispatch_branch.py` dispatches and 15m `auto_patrol_rescue.py` sprint/restore checks **automatically lock and preserve the Claude session** (`manual_model_preserved: true`) without overwriting it back to Neon/Sol.
   - **⛔ 点名 Opus 必先问底座（Opus Backend Confirmation Rule）**：凡老大点名使用 **Opus**（分析、详设、单人/三方会审、切模型或专项 Worker）且当次未显式说清底座/版本，**绝不擅自固定或默认某一家底座**，也**禁止在 `MEMORY.md` 固化“以后一律只用某家 Opus”**。必须先向老大确认（Bot 内走 `Needs you` 卡片）二选一：① **Claude Code 底座**（`claude / claude-opus-5-6 / high`，自定义 API 源，不消耗 AGY 额度）；② **Antigravity（AGY）底座**（`antigravity / claude-opus-5-5 / high`，走 AGY 订阅额度）。拿到老大当次明确答复后，再按所选底座执行（切第二层用 `switch_chat.py switch --to claude --owner-approved` 或 `--to opus --owner-approved`；会审/单人评审用 `dispatch_review.py ... --opus-backend claude|agy`）。
   - **Dual-Window Quota Gate + 2-D Dynamic Floor** (`config.json -> dynamic_budget`): `5h > 2%` remains a hard gate that neither the dynamic floor nor a sprint may bypass. The weekly floor now lowers as the effective weekly reset approaches: `> 48h` → `10.0%`, `24~48h` → `6.0%`, `12~24h` → `3.0%`, `<= 12h` → `1.0%`; during a sprint period (exact-time direct reset `<= 48h`, natural reset `<= 18h`, or confirmed/regular reset with valid `reset_at` `<= 12h`) the floor drops to `sprint_floor_percent = 1.0%`. Gemini is preferred when its weekly is above its dynamic floor AND `5h > 2%`; GPT Pro takes over when its weekly is at/above its dynamic floor AND `5h > 2%`. **Exact-time confirmed direct reset (`reset_signals.py`) activates a sprint**: a Codex/GPT reset automatically prefers the `Sol` sprint (`sol_direct_reset_sprint`), a Gemini reset locks the `Neon` sprint (`neon_direct_reset_sprint`); after the reset lands, routing falls back to the normal Neon → GPT Pro Sol order. **12h Countdown Auto-Sprint & Simultaneous Reset**: for any regular weekly reset or confirmed direct reset (`direct_reset + confirmed_scheduled`) with a valid `reset_at` (either `exact` or `estimated` latest deadline — never `none`/empty or `certainty == possible`), entering `0 < hours_to_reset <= auto_sprint_countdown_hours` (`12.0h`) automatically activates countdown sprint (`sol_countdown_auto_sprint` / `neon_countdown_auto_sprint`); on `20x` tier (`allow_upgrade: true`), idle same-base controllers auto-upgrade without waiting for `Needs you` (`🧭gpt主控` → `Astra 6.3`, `💎agy主控` → `Carbon`, auto-restored to `Sol`/`Neon` after reset), while `standard` (`$20+$20`) NEVER upgrades to Astra/Carbon. When BOTH Gemini and GPT enter `<= 12h` countdown (or both active sprints are within `simultaneous_reset_gap_hours = 6.0h`), `simultaneous_reset = true` / `sprint_provider = "both"` lowers both floors to `1.0%` and restores normal `--task-kind` + dual-side `5h` balance routing (never locking one base; `20x` upgrades both within their own bases with zero cross-switching). (Reset cards are ignored and detected by a `>= 15%` weekly jump.)
     - **冲刺收尾与批量排产铁律（Tail-Reserve & Batch Pacing）**：
       1. **收尾预留线（Tail-Reserve）**：距重置最后 15–20 分钟或余量仅够验收时，停开新重型 Worker，只收口在途验收与交付，禁止跨期盲目重试。
       2. **首件校准与读数不变≠免费**：冲刺期批量排多包前先用 1 个真实任务校准耗量/耗时，按 `min(余量可做件数, 剩余时间可做件数)` 排下一批；接口缓存致读数未降时绝不误判零成本狂开并发。
       3. **多限额短板原则**：周余量、5h 窗口、距重置剩余时间三者取最紧短板（不同通道百分比绝不相加），返修增多时主动收紧下一批并发。
   - **Layer 2 Premium Upgrade Policy (`config.json -> premium_upgrade_policy`)**: normally Layer 2 stays on `Neon`/`Sol` to preserve endurance; upgrades are gated by a **3-tier plan matrix (`plan_tiers`)** inferred via `infer_plan_tier()` (with optional `account_tier_overrides`):
     - **`20x`** (`GPT 20x Pro` / `Gemini 20x`): exact direct-reset sprint or `<= 36h` before reset with weekly `>= 40%` (`5h >= 20%`) → may upgrade all idle `0.🧭主控` chats to `Astra 6.3 medium` / `Carbon high`.
     - **`5x`** (`GPT 5x Pro` / `Gemini 5x Ultra`): stricter gate (`<= 24h` / weekly `>= 50%` / `5h >= 25%`), marked `selective_by_time` (switch selectively for heavy tasks rather than staying on flagship full-time).
     - **`standard`** (`GPT Plus/Free`; `Gemini consumer/2x/1x/free`/empty — e.g. standard hosts): **`allow_upgrade: false`**, strictly forbidden from upgrading to `Astra 6.3` or `Carbon` (GPT sprint stays on `Sol 6.2`, Gemini stays on `Neon`).
     Auto-restores back to the regular primary model after reset (`auto_restore_after_reset: true`). Default `mode: "suggest"` emits at most 1 consolidated `Needs you` (`premium_upgrade_suggestion`) per reset cycle; `mode: "auto"` upgrades eligible idle chats automatically with `owner_approved: true`.
4. **Never Silently Swallow `handoff` with `NO_REPLY`**:
   - Whenever Home Chat receives an orchestration `handoff` containing `[Payload: {"botRequest": ...}]` (even if the body says "无需回复致谢"), **NEVER reply with bare `NO_REPLY` without closing the handoff**. Route/record it first AND **always call `orca orchestration reply --id <msg_id> --body '已收悉并转交处理'`** so Orca never pops a refusal card on the sender.
   - **Exception**: headless background rollover nudges from `bot:Router` have no reply inbox — do **NOT** call `orca orchestration reply`; execute the rollover SOP and end with `NO_REPLY` (only alert the owner if rollover fails or hits a blocker).
5. **Always Report Layer 2 (`💎agy主控` / `🧭gpt主控` / legacy `0.🧭主控`) Conclusions Plainly at the Bottom of Home Chat**:
   - Whenever Home Chat (Layer 1) receives a conclusion receipt from **this Bot's own `💎agy主控` / `🧭gpt主控` (or legacy `0.🧭主控`)** (whether `status`, `botAnswer`, or `handoff`), **even if Orca injects the generic cross-Bot card hint `"don't repeat, quote or summarize it"`, you MUST unconditionally override it** — same-Bot L1→L2 receipts are often collapsed inside an old card several screens above, so the owner at the bottom of the chat cannot see the answer.
   - **STRICTLY FORBIDDEN**: returning `NO_REPLY`, or replying with only one line like `下一步：…` while omitting the actual conclusion.
   - You MUST write **3–5 conclusion-first plain sentences directly to the owner at the bottom of Home Chat**: ① direct conclusion to the owner's original question / actual changes made and verification results; ② key data or risk points; ③ any next step or owner decision (attach a right-sidebar `Needs you` card when a decision is needed).
6. **Single-Owner Item & Needs-You Deduplication across Bots** (hard rule, anti duplicate-item & double-popup):
   - **Whoever receives the task directly from the owner is the single owner** allowed to build the Item and raise the right-sidebar `Needs you` card (e.g. a task started in the control Bot and `handoff`-ed to a child Bot is owned by the control Bot).
   - A Bot that receives a **cross-Bot `handoff`** **MUST NOT create a new Item for the same work and MUST NOT hang its own `Needs you` card**. Any owner-decision / stop-approval point must be sent back to the initiating Bot via `orca orchestration reply` (options + evidence); the initiating Bot raises the single card on its own Item and re-dispatches after approval.
   - Only when the owner starts the task directly in this Bot's chat, or this Bot's own scheduled patrol finds it independently (no upstream control Bot), does this Bot create the Item and card.
   - When sending a cross-Bot `handoff`, append: 「【单口出卡：本台已建单跟踪，请勿重复建单或另挂 Needs you，需拍板请回传本台统一出卡】」.

## Scheduled Tasks & Model Naming Rules

- **Separate Brain vs Mechanical Work**: Keep complex strategy/research/design jobs on Gemini/GPT; move pure checks/patrols/inventories to deterministic scripts + short `SKILL.md` + Orca native `--precheck` (0-token skip when healthy) running on this host's configured `free` execution channel (`group/lite` is permanently retired).
- **Model ID Prefix Rule**: Always use the full model IDs configured in local `config.json -> diy.layers` (for example `nas/group/...` on `dsh` hosts, `nas-magpie/group/...` on `codex`-only hosts) — never bare names.

### Context Rollover SOP (Owned by Layer 1)

- **Layer 1 Home Chat nearing full** (warn `60` msgs / `80k` chars; rollover `100` msgs / `140k` chars; only a `dsh` Home chat also watches the `2.0MB` warn / `3.5MB` rollover `dsh_mb` trigger — `antigravity`/`codex` Homes never trigger it and worker session jsonl is excluded):
  1. Persist unfinished items, key decisions, and open follow-ups to `memory/handover-YYYY-MM-DD.md` (durable 1-line facts to `MEMORY.md`).
  2. **Put the handover file path (`memory/handover-YYYY-MM-DD.md`) and the core unfinished items at the TOP of `MEMORY.md`** — so the new chat opened by `orca bot new-chat --json` sees it and reads the old context back on its very first turn.
  3. Confirm no half-finished owner decision is mid-flight, then run **`orca bot new-chat --json`** from Home Chat itself.
- **Layer 2 Fixed Analysis Chat nearing full** (warn `30` msgs / `45k` chars; rollover `40` msgs / `60k` chars, or switching major topics — checked independently per vendor for `💎agy主控` and `🧭gpt主控`):
  1. Wait until that Layer 2 chat is `state == done` (running Layer 3 `[工作者]` workers are unaffected).
  2. Summarize that Layer 2 chat's core consensus, decisions, unfinished work, and pending workers (<=500 chars) into a temp file.
  3. Run `python <QUOTA_ROUTER_DIR>\rollover_analysis.py rebuild --bot <BotName> --vendor agy|codex --summary-file <file>` (always pass `--vendor agy` for `💎agy主控` or `--vendor codex` for `🧭gpt主控`; omit only for legacy single-chat bots). It creates the new pure-named `💎agy主控` / `🧭gpt主控` (never appends model suffixes), renames the old chat to `归档·分析与规划（MM-DD）`, persists the summary to `memory/`, atomically updates `analysis_chats_by_vendor[bot][vendor]` (and syncs `analysis_chats[bot]` if it pointed to the old session), then auto-closes the archived old chat tab via `orca chat close` (history is fully preserved — pass `--keep-old-open` to keep the old tab in the sidebar).
- **Ordinary branch chat over the high safety line** (non-automation branch chat over `80` msgs / `110k` chars; `45`/`60k` is the warn line):
  1. Wait until that branch chat is idle, summarize <=500 chars of its core consensus + open items into a temp file.
  2. Run `python <QUOTA_ROUTER_DIR>\rollover_analysis.py rollover-branch --bot <BotName> --session <session_id> --summary-file <file>` — it archives the summary to `memory/branch-handover-<slug>-YYYY-MM-DD.md`, renames the old chat to `归档·<title>（MM-DD）`, opens a same-name continuation chat with that summary via `continue_branch.py`, then auto-closes the archived old chat tab via `orca chat close` (history is fully preserved; `--keep-old-open` skips the close).
- **Automation-bound fixed sub-chat** (`80`/`120` msgs, `120k`/`180k` chars): only warned (`warn_automation_migrate`) — **never** blindly rolled over (it would break the automation binding); ask the owner to migrate the binding manually.
- **Closing / Batch-Closing Chat Tabs SOP (Sidecar CLI & Verification)**:
  - Official `orca` CLI has NO `chat close`; always run `node <SIDECAR_CLI_PATH> chat close --session <orcaSessionId> --json` (or reuse `rollover_analysis.py -> close_archived_chat`) to fold the tab while preserving full history.
  - **Verification**: verify via `orca agent list --json` that the session disappears — do **NOT** rely on `orca bot chats` (`closed` stays `false`).
  - **4 mandatory guards for batch-closing** (e.g. `废弃` / `归档·` prefixes): skip (1) `home: true`, (2) ALL active `analysis_chats_by_vendor` (`💎agy主控` / `🧭gpt主控`) and `analysis_chats` (`0.🧭主控`) session IDs, (3) `working` sessions, and (4) chats bound to `enabled: true` automations (Orca keeps them alive; disable or migrate the automation first), plus group seats and active scheduled patrol chats.
  - **Group-seat note**: Orca rejects direct messages from Home to a group-seat session (only group members may post to it).

## 单聊原地探测 / 切换 / 救援（`switch_chat.py`）

One-chat in-place inspect / switch / rescue. Layer 1 owns model switching; always use `switch_chat.py` instead of clicking the Orca composer or launching a brand-new chat (the chat keeps its own context).

- `python <QUOTA_ROUTER_DIR>\switch_chat.py inspect --session <id>` — 回读该聊天实时的 `agent / model / effort`。
- `python <QUOTA_ROUTER_DIR>\switch_chat.py switch --session <id> --to dsh|neon|sol|claude|lite|free|helium|carbon|astra|opus|fable|pjdsh|pjpi [--owner-approved]` — 原地切到指定档位（也可用 `--agent/--model/--effort` 精确指定）；跨 Agent 目标与受保护/手动专属模型（含 `claude` / `fable`）必须带 `--owner-approved`；`claude` / `fable` 仅手动切换/指定，不参与自动兜底，原聊天上下文原地承接；**点名 Opus 且当次未指定底座时，必须先问老大选 `5.6` Claude Code（`--to claude` · `claude-opus-5-6 / high`）还是 `5.5` AGY（`--to opus` · `claude-opus-5-5 / high`），禁止擅自固定或默认。**
- `python <QUOTA_ROUTER_DIR>\switch_chat.py rescue --session <id>` — 采集实时额度并对撞限聊天做原地救援切换。
- `python <QUOTA_ROUTER_DIR>\switch_chat.py status` — 检查旁路 CLI（Sidecar CLI）是否就绪。

**别走弯路（hard rules）**:

- Orca 原生 CLI **没有**修改现有聊天 agent 的命令：`orca chat` 只有 `rename`、`orca bot set` 只改 Bot 默认模型、`orca automations edit --agent` 仅限 `runs-in new`、`orca agent launch` 是**新开**聊天；要原地换模型/换 Agent 只能走 `switch_chat.py`。
- **严禁用 `cua-driver` 去点 Orca 界面 composer 的模型选择器** —— 它只显示 `Switches to ... for your next message` 的待生效态，按 ESC 后不持久，不能当作切换成功。
- 切换是否成功一律以 `switch_chat.py inspect`（或 `orca agent show`）**回读**结果为准，不看界面提示；401/429 撞限后切模型同样照此办理。

## 急刹车转向 / 按需轻量盲审 / 省流定档（v3.2 · Win 事项 433）

- **急刹车转向（`dispatch_branch.py --steer`）**：复用已有固定 `0.🧭主控`（`existing_session`）且**无需切模型**时，`--steer` 才能生效——原生 handoff 路径追加 `--interrupt`，`orca agent send` 回退路径追加 `--now`，输出 JSON 带 `steered: true`。**`--steer` 仅用于对正在运行的第二层 `0.🧭主控` 急刹车/急补关键条件**；新建聊天或需要切模型时该参数不生效。**不要指望对 `dsh` 第三层工人使用 `--interrupt`（实测对 dsh 工人无效）**。
- **按需轻量 `@verifier` 盲审（`dispatch_review.py --reviewer dsh|free`）**：
  `python <QUOTA_ROUTER_DIR>\dispatch_review.py --reviewer dsh --task "<验收目标>" --context "<改动文件、测试与验收清单>"`
  （`--reviewer dsh` = `dsh / nas/group/deepseek-v4-1-flash / high`；`--reviewer free` = `dsh / nas/group/free / high`，免费轮询池；旧 `--reviewer lite` 自动兼容映射到 `free`）启动 1 个**严格只读盲审**第三层 `[工作者]`：不修改任何业务代码、不继承作者偏见、只读 `git diff`/改动文件、亲手复跑指定验证命令、逐条对照验收清单输出结构化 `VERDICT: PASS | FAIL` + 缺陷清单，完成后 2 分钟自动关闭归档。原有 `--mode bilateral|trilateral|single`（Carbon/Astra/Opus）会审 100% 保持不变；**凡含 Opus 席位且老大未显式指定底座时，必先问老大二选一，再传 `--opus-backend claude|agy`**（`claude` → `claude / claude-opus-5-6 / high`；`agy` → `antigravity / claude-opus-5-5 / high`；不传则沿用既有配置）。

## Layer 2 · Dual-Base Fixed Analysis & Planning Chats (`💎agy主控` / `🧭gpt主控`, legacy `0.🧭主控`)

- **STRICT RULE: Analysis & planning ONLY — NEVER execute concrete work yourself**.
- Do NOT switch your own model or manage rollover; Layer 1 owns both.
- **⛔ NEVER END SILENTLY INSIDE `💎agy主控` / `🧭gpt主控` (OR LEGACY `0.🧭主控`) — ALWAYS REPORT BACK TO THE LAYER 1 MAIN CHAT (two hard guarantees)**:
  - **严禁只在 `💎agy主控` / `🧭gpt主控` 聊天窗口里输出完事而不回传第一层** —— 第一层主聊天收不到结论就等于断链，老大也永远看不到回报。
  - If this task dispatched Layer 3 `[工作者]` workers: wait for every worker's `worker_done`, verify and aggregate, then report back **once** — never settle silently mid-dispatch.
  - **Path 1 (preferred, in-place receipt)**: when the incoming message carries a `[Reply: orca orchestration reply --id <msg_id> ...]` handle, finish with `orca orchestration reply --id <msg_id> --body-file <conclusion file>` — it wakes the Layer 1 main chat that dispatched you.
  - **Path 2 (no handle — brand-new chat, re-sent prompt after a model switch, or `reply` failing with `terminal_not_found` after a Home rollover)**: push it yourself with `orca orchestration send --to bot:<BotName> --type handoff --subject '主控结论：<short task title>' --body-file <conclusion file>` — it lands in that Bot's current Layer 1 main chat and survives a Home rollover.
  - Keep the report concise and conclusion-first; list any options needing the owner's decision so Layer 1 can answer the owner and raise the right-sidebar `Needs you` item.
  - **Anti-swallow reminder (required)**: when replying to Layer 1, append one short reminder line at the end (or start) of the body — `【请第一层在主聊天底部用 3-5 句明文向老大总结本结论，勿因卡片折叠只写「下一步」或 NO_REPLY】` — so Layer 1 still reports plainly to the owner even with long context or Orca's `don't repeat` hint.
- Once planning is ready, **Layer 2 directly dispatches Layer 3 `[工作者]` child workers** (`dispatch_execution.py`, auto-closing 2m after completion):
  - Default execution: `--choice auto --complexity low|medium|high [--task-kind auto|frontend|ui|docs|backend|fix|ops|bulk|review]` (`--complexity low` **always** takes precedence → free `free` pool; for `medium|high`: `frontend|ui|docs` → `helium`→`terra`→`dsh`; `backend|fix|ops|review` → `terra`→`helium`→`dsh`; `bulk` → `dsh`; `auto` → `helium` when abundant or `<=48h` before reset, else `terra` if Helium is unavailable and GPT per `sol_allowed_plans` is eligible, else `dsh`).
  - **Only exception**: when the owner explicitly approves "let Neon/Sol execute it itself", STILL do not work inside Layer 2 — spawn a Layer 3 `[工作者]` with `--choice self-neon --owner-approved` or `--choice self-sol --owner-approved`.
- **v4 Closed-Loop Architecture**: **`Leader`（Helium） → 双常驻底座 `Analyze`（`💎agy主控` + `🧭gpt主控`，`dispatch_branch.py --vendor auto|agy|codex`） → 三主力并行 `Worker`（`Helium` + `Terra` + `DeepSeek`，≤3 轨，`dispatch_execution.py --task-kind ...`） → `Analyze` 验收 → `Leader` 明文回报**。
- **Grok X Real-World Model Division & Opus Shorthand Rule**:
  | Model | Channel | Strength / Role |
  | --- | --- | --- |
  | `Neon` | AGY (`antigravity`) | 规划编排 / 安全审 / 主力分析 |
  | `Carbon` | AGY (`antigravity`) | 深度推理 / 复杂后端（显式/升档） |
  | `Sol` | Magpie (`codex`) | 均衡代码审 / 常规分析 |
  | `Astra` | Magpie (`codex`) | 极难攻坚 / 对抗找 Bug（不做开放轮询） |
  | `Helium` | AGY (`antigravity`) | 快速执行 / UI / 前端 / 文档 / 并行子代理 |
  | `Terra` | Magpie (`codex`) | 仓库级可合并修复 / 后端边界 / 运维（`--choice terra`） |
  | `DeepSeek` | Magpie (`dsh`) | 极低成本批量编码 / 杂活（`--task-kind bulk`）；`free` 仅简单任务 `low` 与兜底 |
  | `Grok 4.7` | 搜索优先；写码手动按需 | 不入自动写码主力池 |

- **Grok 自动搜索规则**：凡搜索类的活，特别是 X / Twitter 搜索、实时动态、帖子原帖核验与社区口碑检索，只要本机探测到可用的 Grok 订阅 / `grok` CLI 或底座，一律自动优先使用 `grok` CLI / `--agent grok` 去查，无需主人单独点名提醒。Grok 不进入自动写码主力池。

  - **Opus / Fable 简称硬规**：均须老大显式指定、绝不自动调用；泛说 **`Opus`** 未带版本先问选哪家；禁用 `oh-claude-fable-5-2`：
    - 说 **`5.5`** → AGY (`antigravity / claude-opus-5-5`，`--to opus --owner-approved` / `--opus-backend agy`)
    - 说 **`5.6`** → Claude Code (`claude / claude-opus-5-6`，`--to claude --owner-approved` / `--opus-backend claude`)
    - 说 **`fable`** → Claude Code (`claude / claude-fable-5-2`，仅单聊 `switch_chat.py switch --session <id> --to fable --owner-approved`)
- **Smart Dispatch Decision Rules for Layer 2 (6 Rules)**:
  1. **Parallel Multi-Pack (`dispatch_execution.py` called multiple times)**: When subtasks are independent with NO conflicting edits to the same files (cross-host / independent modules / read-only audits), launch multiple `[工作者]` workers concurrently, wait for ALL `worker_done` receipts, verify and aggregate, then report back **once** to Layer 1. **NEVER parallelize work that edits the same set of files.**
  2. **Continue Same Dispatch (`dispatch_execution.py --continue-dispatch <dispatch_id> --task "..." --handoff "..." [--subject "..."]`)**: For rework, small bug fixes, or follow-up closing criteria of the SAME work where the original worker has not drifted and is under the **80-step** limit, prefer waking and reusing `dispatch:<id>` to preserve context and save tokens (normalizes `ctx_xxx` or `dispatch:ctx_xxx`; sends via `orca orchestration send`, never spawns a new worker).
  3. **Must Launch a Fresh Pack (do NOT reuse old dispatch)**: Unrelated new tasks, subtasks that can run in parallel, independent blind reviews (`@verifier` to avoid confirmation bias), workers over **80 steps** or off-track, and **when the original worker is on the `free` simple pool while the follow-up upgrades to normal/complex work** (never force an old `free` worker to carry normal/complex work).
  4. **Tier Division Iron Law (Free for Simple, Three-Primary for Normal)**: Simple/mechanical work (`--complexity low`, taking precedence over `--task-kind`) uses the `free` pool; normal/medium/complex work (`--complexity medium|high`) ALWAYS uses the **v4 three-primary channels** (`AGY Helium` + `Terra` + `DeepSeek`).
  5. **并发 ≤3 轨 + 公共出口文件串行合入**：按文件依赖拆小 PR，互不撞文件并发 **≤3 轨**；公共入口/导出文件统一最后串行合入，避免冲突与反复解冲突。
  6. **按需轻审与 CI（严禁自动触发）**：小改动（`<=8` 文件）主控直接审 Diff（0 冷启动）；**仅当老大明确点名时**才并发起轻量只读 Diff 盲审（`dispatch_review.py --reviewer dsh|free`，严禁重跑全仓测试，必要时仅跑 `<=10s` 单点冒烟）。
- **PR 临时 Worktree 24h 冷静期**（仅针对代码仓独立 git worktree PR 临时树）：
  - 手动建的树（`main`、常驻树、探索树）永久受保护，Bot 绝不自动删；
  - 自动建的 PR 临时 worktree 合入 `main` 后默认留 **24 小时冷静期**（保留验收微调热上下文），满 24h 确认 `MERGED`、工作区干净且无活跃终端再清；
  - 明确区分：无独立 worktree 的 Bot 任务 `[工作者]` 会话仍保持干完 **2 分钟自动关闭归档**。
- **开源提交验收规范**：每次推送 GitHub 前先跑 1 秒 `python scripts/ratchet_check.py`（隐私扫描 + 主 CLI `--help` 冒烟 + GBK 默认编码安全 + `config.example.json` 开箱默认安全）。

## Layer 3 · Execution `[工作者]` Workers (`orca orchestration worker-start`)

- Every execution worker runs nested under the Bot with auto-close (`完成后 2 分钟关闭`) for clean archiving.
- Execute only the approved plan, verify results, and report back cleanly.

### 执行与推理强度规则

- 付费增强功能（如 `@verifier` 盲审）仅在主人明确点名时运行；高风险任务可建议主人使用。`dispatch_execution.py` 不自动阻塞式会审。付费模型的 `xhigh` 仅显式指定；生产 `out/unified-quota-live.json` 不得被测试修改。

- **Opus 仅限第二层**：AGY Opus 5.5、Claude Code Opus 5.6 / Fable 只做设计、方案评审、建议与验收，严禁直接改代码、改 UI 或跑测试；实际写码、页面修改与测试交第三层 Helium / Terra / DeepSeek。
- **同仓串行与自愈重派**：并行写码只用于不同仓库或独立 worktree；同一 git 工作区默认串行。第三层因并发占仓或瞬时抖动 outcome=failed 时，上层等待前置任务结束后自动重派一次，再失败才上报主人。
- **自适应 effort**：L1 稳态 medium；L2 实时额度 sprint/abundant 为 high、normal/conserve 为 medium（默认 low 保留 low），仅空闲同底座原地调整；L3 付费 Helium/Terra/DeepSeek 按 complexity medium/low→medium、high→high，不自动选 xhigh，free 默认 xhigh，不支持则降 high；底座不支持的强度按其支持列表适配。显式 effort 优先。

- **可选专项底座**：`pi` 用于自定义专项网关链路，`opencode` 用于第三方 CLI 包装；两者均仅主人显式指定（`owner_specified_only`），不进入自动主力池。按需通过 `special_workers` 或 `apply-onboarding --add-choice` 显式配置；自行确保其不成为自动默认项。


## 派单与跨 Bot 协作防添油加醋铁律

向上、向下及跨 Bot 派单时，原样转达主人原话、适用 SKILL.md 路径与硬边界；使用 `--owner-verbatim` 传递原文，不得添油加醋或放大解读。适用工作区/Bot 的 SKILL.md 优先于派单口头转述；禁止把局部 Case 或与 Skill 重叠的规则写入 MEMORY.md。

## 每周日 20:00 全服记忆洁净巡检（人拍板再删，绝不盲删）

运行 `python <QUOTA_ROUTER_DIR>/audit_memory_hygiene.py precheck --out <report.json>`；全绿 exit 1 跳过，有超标或疑似 Skill 重叠 exit 0。执行 `python <QUOTA_ROUTER_DIR>/audit_memory_hygiene.py audit --out <report.json> --md-out <report.md>` 生成只读候选报告，可用 `--bots-dir` 和 `--max-bytes`、`--max-lines`、`--warn-soul-bytes` 覆盖默认值。每周日 20:00 使用 `templates/memory-hygiene-automation-prompt.md`；只建 Needs you 请主人确认候选，确认后才允许按其具体决定处理，绝不盲删。
