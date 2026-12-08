# Codex Gemini Bridge

在 Windows 的 Codex CLI 里使用 AgentRouter 上的 Gemini 4 Neon 和 Carbon。Codex 仍负责当前目录、对话和工具权限。OpenCode 用 Gemini 原生协议发出模型请求，本机 Python 转接程序把结果转换成 Codex 能处理的 Responses 事件。

## 准备环境

- Windows 和 PowerShell 5.1 或 7
- Python 3.12，并且 `python.exe` 在 PATH 中
- Codex CLI 和 OpenCode v2。验证使用 Codex 0.174.0 与 OpenCode 2.4.5
- AgentRouter API Key，并且令牌可以调用 `gemini-4-neon` 和 `gemini-4-carbon`

OpenCode 支持在 PATH 中提供官方独立版 `opencode.exe`，也支持通过 Windows npm 包 `@opencode/cli` 安装。Python 转接只使用标准库，OpenCode 插件随项目提供。

## 启动

从要使用的项目目录运行启动脚本。把下面的路径换成实际克隆路径。

```powershell
& 'C:\path\to\codex-gemini-bridge\codex-gemini.ps1'
& 'C:\path\to\codex-gemini-bridge\codex-gemini.ps1' -m gemini-4-carbon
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
- Gemini 工具调用的思考签名保存在转接进程内。退出启动脚本后，带有工具调用历史的对话需要重新开会话。
- 模型请求与其中的上下文会发送到 AgentRouter。模型用量以 AgentRouter 为准。

## 实现

```mermaid
flowchart LR
    C["Codex CLI"] <-->|"Responses 请求和 SSE 事件"| P["本机 Python 转接"]
    P <-->|"请求 JSON 和 Gemini 流式事件"| O["OpenCode v2 与本机插件"]
    O <-->|"Gemini 原生 API"| G["AgentRouter"]
```

- [codex-gemini.ps1](codex-gemini.ps1) 取得密钥，读取代理并转交 CLI 参数。
- [bin/codex-gemini.py](bin/codex-gemini.py) 创建本机 HTTP 服务，生成临时访问令牌并启动 Codex。
- [bin/codex_gemini_stream.py](bin/codex_gemini_stream.py) 转换消息、图片、工具参数和流式事件。工具结果回传时附带原始 Gemini 调用和思考签名。
- [bin/codex-gemini-plugin/server.js](bin/codex-gemini-plugin/server.js) 在 OpenCode 的请求与响应钩子中接入上述转换。每次请求使用一对临时文件交换请求和事件。
- [opencode-gemini.json](opencode-gemini.json) 配置 AgentRouter 的 Gemini 原生接口、模型和推理档位。
