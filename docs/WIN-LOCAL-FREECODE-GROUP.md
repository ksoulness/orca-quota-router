# 可选扩展（Windows 高级用户）：本机 FreeCode 桌面端 relay 桥与路由组（默认关闭）

> **适用范围**：本扩展为**可选扩展**，仅限 **Windows 本机装有 FreeCode 桌面端且自建本地网关的高级用户**。
> 默认开源模板 `config.example.json` 中 `freecode.enabled: false`、`execution_routing.prefer_freecode_first: false`，普通开箱用户无需配置。

> ⚠️ **这个组只能建在 Windows 本机 Magpie（`127.0.0.1:<LOCAL_MAGPIE_PORT>`）的 `providers.json` 里。**
> **不要**在上游 Magpie（`<UPSTREAM_MAGPIE_HOST>:<PORT>`）建同款组 —— 它的第一腿依赖本机
> FreeCode 桌面客户端（`freecode.exe` 的 local relay，端口/key 每次重启轮换），远端主机没有这个客户端，
> 建了只会 not served / 403。上游只需保留 `group/deepseek-v4-1-flash`（wb2api）这一腿做兜底目标。

## 1. 组是什么

`group/freecode-ds-fb`（显示名 **fcwb-DeepSeek**）是 Win 本机 Magpie 的一个路由组，把「FreeCode 桌面端
免费通道」和「自建 wb2api 账号池」串成一条：

| 序号 | 成员 | 通道 |
| --- | --- | --- |
| 1 | `freecode-desktop/deepseek-4.1-flash` | **FreeCode 桌面端**：本机 Magpie 自定义 provider → `127.0.0.1:18080` 桥（可通过 `FREECODE_BRIDGE_PORT` 覆盖） → `freecode.exe` local relay（`~/.freecode/native/desktop/config/opencode/opencode.json` 的 `relayOrigin`/`relayKey`） → FreeCode Cloud |
| 2 | `nas/group/deepseek-v4-1-flash` | **兜底**：远程 linux Magpie → `wb2api/cn:deepseek-v4.1-flash`（自建 wb2api 账号池，`nas/group/deepseek-v4-1-flash` 组本身只有这一条） |

- `routing=order`（先用第一腿，不能答才落到第二腿）+ `stays=session`（同一会话粘性）。
- 组元数据：`context 1M`（聚合取 nas 成员）、`max_output 128k`、`reasoning_levels low/high/max`、`tool_call true`。
  ⚠️ freecode 腿本身是 **200k 上下文、无 reasoning**（组里的 1M / reasoning 来自 nas 腿）——别拿它硬塞 1M。
- Orca/DSH 里的模型 id：`["magpie","group/freecode-ds-fb"]`（显示 `fcwb-DeepSeek · routing group`）。
- `config.json` 的 `diy.layers.router.choices.dsh.model` 与 `diy.layers.execution.choices.dsh.model` 都指向它
  （第一层主聊天 & 第三层 `--choice dsh` 主力），`effort: high`（2026-12-28 调整）。

## 2. 依赖链

```
DSH / Orca chat model ["magpie","group/freecode-ds-fb"]
  └─ Win 本机 Magpie  127.0.0.1:<LOCAL_MAGPIE_PORT>  (/v1)
       └─ group/freecode-ds-fb   routing=order · stays=session
            ├─ freecode-desktop/deepseek-4.1-flash
            │     └─ http://127.0.0.1:18080   freecode_desktop_bridge.py（仅回环，可用 FREECODE_BRIDGE_PORT 覆盖）
            │           └─ FreeCode Desktop relay  ← opencode.json relayOrigin / relayKey（重启会轮换）
            │                 └─ FreeCode Cloud
            └─ nas/group/deepseek-v4-1-flash → 上游 Magpie <UPSTREAM_MAGPIE_HOST>:<PORT>
                  └─ wb2api/cn:deepseek-v4.1-flash（自建 wb2api 账号池）
```

## 3. 桥（必须常驻）

FreeCode 桌面 relay 只讲 Anthropic `POST /v1/messages`；其网关还会拒掉不带「引擎身份头」的请求
（403 `FreeCode hit an unexpected error`）。桌面端又没有 OpenAI 兼容口（`/v1/chat/completions` 404）。
所以本机起一个只回环的小桥：

- `freecode_desktop_bridge.py`（默认 `127.0.0.1:18080`，可通过 `FREECODE_BRIDGE_PORT` 覆盖，见本仓 `docs/win-freecode-bridge/`）：
  - `POST /v1/messages` → 转发桌面 relay；`GET /v1/models` 回一条 `deepseek-4.1-flash`；`GET /health`。
  - 每次请求按 `opencode.json` 的 mtime 现读 `relayOrigin` / `relayKey` → 桌面重启（换端口换 key）不用改配置。
  - 补身份头：`user-agent: opencode/latest/<engineVersion>/desktop`（读
    `%LOCALAPPDATA%\Programs\freecode\resources\engine\version.json`）、`x-freecode-conversation`、
    `x-freecode-conversation-created-at`（与 `dsh-freecode-connect` 同一套）；`x-api-key` 用 `relayKey`。
  - **丢弃客户端带来的 `authorization` / `x-api-key`**（Magpie 会带 `authorization: Bearer <dummy>`，直传会 401）。
  - SSE 流式 chunked 透传。
- 常驻：`freecode-desktop-bridge-daemon.py`（幂等：端口已听就退） + `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`
  键 `FreeCodeDesktopBridge` → `pythonw.exe <...>\freecode-desktop-bridge-daemon.py`。

## 4. 建组与接线（Win 本机 Magpie CLI）

```powershell
magpie provider add freecode-desktop url=http://127.0.0.1:18080/v1 anthropic=http://127.0.0.1:18080 key=freecode-desktop-bridge models=deepseek-4.1-flash
magpie model api freecode-desktop/deepseek-4.1-flash anthropic
magpie group add fcwb-DeepSeek models=freecode-desktop/deepseek-4.1-flash,nas/group/deepseek-v4-1-flash routing=order stays=session
```

- DSH 下拉可见性由 `%USERPROFILE%\.config\magpie\settings.json` 的 `pickedModels.dsh` 打勾 `group/freecode-ds-fb`；
  改完要重启 Orca（或换新卷）才刷新下拉。
- `freecode-desktop` 的 key 是占位（`freecode-desktop-bridge`）；真正的 relayKey 由桥注入。

## 5. 历史（别回退）

- 曾用第三方插件 `github:LuckerYan/magpie-plugin-freecode`（其 `freecode` provider，独立登录）做这条腿：
  12-28 起 403 `desktop_client_required`（"Open the latest Freecode Desktop app and sign in to continue."），
  已 `magpie plugin off github:LuckerYan/magpie-plugin-freecode`。**不要回退到它**，官方桌面端这条路才稳。
- `freecode` 插件还有 `freecode/muse-ember`、`freecode/gemini-neon` 两个模型（同一插件），同样随插件 off。

## 6. 验证

- `magpie group freecode-ds-fb` → 两条腿；
- Orca DSH 聊天选 `["magpie","group/freecode-ds-fb"]` 发 `Reply with exactly PONG` → 回 `PONG`，
  `usage.jsonl` 记 `provider=freecode-desktop, served=free, 200`（约 2–4s）；
- 回落：把组首腿临时换成死组（或桌面端没开）→ 请求仍 200，`provider=nas, served=deepseek-v4.1-flash`。
- 注意：Magpie 对失败成员有 ~3 分钟冷却，期间会直接落 nas，冷却后再试首腿。
