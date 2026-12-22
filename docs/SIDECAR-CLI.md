# 原地切模型、队列清理与旁路 CLI 说明

本项目的核心体验优势之一是 **不重开聊天、不改 Bot 默认配置、在同一会话内直接原地跨 Agent/跨模型切换**，以及 **0-Token 清理卡住的失败排队卡片**。

---

## 1. 工作原理

`switch_chat.py` 与 `manage_queues.py` 通过 `resolve_chat_model_cli()` 自动选择执行通道：

1. **优先官方 `orca` CLI**：当宿主机官方 `orca` 已原生内置 `orca chat model` / `orca chat queue` / `orca chat stop` 时，直接调用官方 `orca`。
2. **自动回退旁路 CLI（Sidecar CLI）**：若当前 Orca 版本尚未合入 PR #67731（或仅支持部分 RPC），在 `config.json -> chat_switch.sidecar_cli` 填入单文件打包的旁路 CLI 路径（如 `orca-pr67731.cjs`），由 `node <sidecar_cli>` 直连本机 Orca daemon RPC 完成操作，**无需修改官方 `orca.exe`**。

---

## 2. 支持的 4 个核心单聊控制命令

| 命令 | 底层 RPC / 作用 | 是否消耗 LLM Token |
| :--- | :--- | :---: |
| `chat model --session <id> --json` | 探测指定聊天的真实 `agent` / `model` / `effort`（支持 `antigravity`、`codex`、`claude`、`dsh`、`pi`） | 0 Token |
| `chat model --session <id> --agent <ag> --model <m> --effort <e>` | 在原会话内原地切模型/跨 Agent（同 Agent 只改配置；跨 Agent 附带一条极简交接提示触发激活） | 仅跨 Agent 1 条极简消息 |
| `chat queue --session <id> [--clear-failed] --json` | 读取 `agentSession.history` 中的 `.page.queuedMessages` 并调用 `agentSession.queuedMessageDelete` 清理失败卡片 | **0 Token** |
| `chat stop --session <id>` | 调用 `agentSession.cancel` 优雅停止卡死的运行中聊天 | **0 Token** |
| `chat rename --session <id> --name "<title>"` | 同步更新侧边栏聊天标题（如 `0.🧭主控：分析与规划，Neon` ↔ `Sol`） | **0 Token** |

---

## 3. 真实模型优先分类（避免“套皮误判”）

部分场景下 `codex` 或 `pi` 会通过远端网关转发调用 DeepSeek / 免费池模型。`scan_model_chats.py` 中的 `classify_family(agent, model)` **永远优先按实际 `model` ID 归类，而不是盲信 `agent` 名称**：

- 含 `group/lite` 或 `lite` → `lite`（免费顺序池）
- 含 `group/free` 或 `free` → `free`（免费轮询池）
- 含 `deepseek` → `dsh`（DeepSeek Flash）
- 含 `claude / opus / sonnet / haiku` → `claude`
- 含 `gemini / neon / helium / carbon` → `gemini`
- 含 `gpt / sol / astra / codex / o1/o3/o4` → `gpt`

---

## 4. 无旁路 CLI 时的自动降级

如果未配置 `sidecar_cli` 且官方 `orca` 暂不支持 `chat model`：
- `continue_branch.py --mode new-branch` 会自动降级为新建同名续接分支，并保留旧聊天作为审计上下文（绝不声称已删除）。
- `config.json -> chat_switch.fallback_to_new_branch` 控制是否允许该降级（默认 `true`）。
