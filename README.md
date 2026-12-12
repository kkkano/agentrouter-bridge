# agentrouter-bridge

在 Windows 的 Codex CLI 里直连使用 AgentRouter 上的 Gemini 4 Neon 和 Carbon。Codex 仍负责当前目录、对话和工具权限；本机纯标准库 Python 代理把 Codex 的 Responses API 请求直接翻译为 Gemini 原生 `/v1beta` 流式请求发往 AgentRouter，再把 SSE 事件流实时转回 Responses 事件，不再依赖 OpenCode 子进程。

## 准备环境

- Windows 和 PowerShell 5.1 或 7
- Python 3.12+，并且 `python.exe` 在 PATH 中（仅使用标准库，无需安装额外依赖）
- Codex CLI，并且 `codex.exe` 在 PATH 中
- AgentRouter API Key，并且令牌可以调用 `gemini-4-neon` 和 `gemini-4-carbon`

## 启动

从要使用的项目目录运行启动脚本。把下面的路径换成实际克隆路径。

```powershell
& 'C:\path\to\agentrouter-bridge\codex-gemini.ps1'
& 'C:\path\to\agentrouter-bridge\codex-gemini.ps1' -m gemini-4-carbon
```

首次运行时在提示里输入 AgentRouter API Key。脚本也接受当前进程中的 `AGENTROUTER_API_KEY`。默认模型是 Neon。Carbon 的最高推理档是 `high`，Neon 支持 `xhigh`。

在仓库目录运行一次命令行验证。

```powershell
.\codex-gemini.ps1 exec --ephemeral --skip-git-repo-check --sandbox read-only "只回复 OK。"
```

如果当前终端设置了 `HTTPS_PROXY`，请求会使用该代理。否则启动脚本读取 Windows 当前用户的系统代理。

## 能力和边界

- 支持流式文本以及 Codex 附带的 PNG、JPEG 和 WebP 图片。
- Codex 负责加载项目规则、Skill、MCP 和斜杠命令。Gemini 能看到 Codex 放进请求的上下文和转接支持的工具定义。
- 支持普通函数和自定义工具。Gemini 返回的调用仍交由 Codex 按原有权限执行。命名空间工具和托管网页搜索尚未接入。
- Gemini 工具调用的原始调用对象与思考签名持久化保存在 `%LOCALAPPDATA%\agentrouter-bridge\calls.sqlite3`（保留最近 5000 条），退出启动脚本后仍可恢复带有工具调用历史的 Codex 会话。
- 模型请求与其中的上下文会发送到 AgentRouter。模型用量以 AgentRouter 为准。

## 实现

```mermaid
flowchart LR
    C["Codex CLI"] <-->|"Responses 请求和 SSE 事件"| P["本机 Python 直连代理"]
    P <-->|"Gemini 原生 /v1beta SSE"| G["AgentRouter"]
```

- [codex-gemini.ps1](codex-gemini.ps1) 取得密钥，读取系统代理并转交 CLI 参数。
- [bin/codex-gemini.py](bin/codex-gemini.py) 创建本机 HTTP 服务，隔离密钥并生成临时访问令牌，启动 Codex。
- [bin/codex_gemini_stream.py](bin/codex_gemini_stream.py) 转换消息、图片、推理档位、工具参数与流式事件，直连 AgentRouter Gemini 原生接口，并通过 SQLite 持久化原始 Gemini 调用和思考签名。
