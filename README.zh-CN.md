<div align="center">

# `wecom-agent-bridge`

**将企业微信智能机器人安全桥接到本地 Claude Code、Codex、Gemini CLI、OpenCode 与 Antigravity — 无需公网 IP，安全优先**

[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![CI](https://github.com/chengdesong/wecom-agent-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/chengdesong/wecom-agent-bridge/actions/workflows/ci.yml)
[![Dependencies: websockets only](https://img.shields.io/badge/dependencies-websockets%20only-0A7EA4)](pyproject.toml)
[![Zero Public IP](https://img.shields.io/badge/network-Zero%20Public%20IP-success)](#架构设计)

[English](README.md) | **简体中文**

</div>

---

`wecom-agent-bridge` 是一个轻量级、安全优先的本地守护进程，通过企业微信智能机器人官方 **WebSocket 长连接**（`wss://openws.work.weixin.qq.com`），将企业微信聊天窗口直接连接到你本机的 AI 编程代理 CLI。

在手机或电脑端企业微信里随时驱动 **Claude Code**、**OpenAI Codex CLI**、**Google Gemini CLI**、**OpenCode**、**Antigravity CLI** 或自定义 CLI —— **不需要公网服务器与备案域名**、**不需要内网穿透（ngrok/frp）**、**不被 WorkBuddy 等单一工具绑定**，更**拒绝 `--yolo` 裸奔风险**。

---

## 为什么选择 `wecom-agent-bridge`？

| 能力对比 | `wecom-agent-bridge` | WorkBuddy / 托管客户端 | 公网 Webhook / 中转服务 | `--yolo` 社区脚本 |
| :--- | :---: | :---: | :---: | :---: |
| **零公网 IP / 免备案 / 免内网穿透** | 支持（主动出站 WSS） | 支持 | 不支持（需公网 HTTPS 或隧道） | 视实现而定 |
| **单聊天内无缝切换多 Agent**（`/backend`） | **6 种后端**（Claude / Codex / Gemini / OpenCode / Antigravity / Custom） | 单一产品生态锁定 | 通常仅单一 Agent | 通常仅单一 Agent |
| **默认只读 + `/exec` → `/confirm` 二次确认** | **强制内置** | 部分支持 / 策略不透明 | 极少实现 | 无（直接 `--yolo` 放行） |
| **硬拦截危险权限参数**（`--yolo`、`--dangerously-*`） | **始终拒绝执行** | 不适用 | 极少校验 | 默认开启 |
| **代码与凭证 100% 留在本机** | **纯本地执行（`0600` 权限）** | 经由云端中转 | 暴露在中转服务器 | 本地运行，常明文存放 |
| **实时流式卡片 + Markdown 代码块安全分片** | **内置** | 支持 | 常见整段延迟回复 | 极少支持 |
| **极简运行依赖** | **仅 1 个依赖（`websockets`）** | 较重桌面端 | Web 服务 + 反向代理 | 依赖繁杂 |
| **防互踢守护进程**（`launchd` / `systemd --user`） | **收到 `disconnected_event` 干净退出 `0`** | 托管 | 不适用 | 无限重连循环互踢 |

---

## 架构设计

### 零公网 IP 出站架构

本机主动向企业微信开放长连接端点发起 TLS WebSocket 连接，无需开放任何入站端口，你的仓库源码始终留在本地工作站。

```mermaid
flowchart LR
    U[企业微信 手机端 / 桌面端] <-->|官方智能机器人 WSS| W[企业微信 OpenWS<br/>wss://openws.work.weixin.qq.com]
    W <-->|主动出站 TLS<br/>无需公网 IP| B[WeComBridgeClient<br/>流式节流 + SecretScrubber 脱敏]
    B --> G[PolicyGate 安全网关<br/>用户白名单 · 工作区别名 · /exec 确认门禁]
    G --> R[Adapter 注册表<br/>validate_command_safety 命令安全校验]
    R --> C1[Claude Code]
    R --> C2[Codex CLI]
    R --> C3[Gemini CLI]
    R --> C4[OpenCode]
    R --> C5[Antigravity CLI]
    R --> C6[Custom CLI]
```

### 安全确认门禁（`/exec` → `/confirm`）

日常对话默认以 **`readonly`（只读）** 模式运行。任何需要改代码或执行写操作的任务，必须先通过 `/exec` 暂存并获取 6 位一次性随机验证码，再由 `/confirm <CODE>` 核验后在 `edit` 模式执行。

```mermaid
sequenceDiagram
    actor User as 白名单企业微信用户
    participant Bridge as wecom-agent-bridge
    participant Gate as PolicyGate (state.json)
    participant CLI as 本地 Agent CLI

    User->>Bridge: "解释一下鉴权模块是怎么工作的"
    Bridge->>Gate: evaluate(readonly)
    Gate-->>Bridge: run_agent (mode=readonly)
    Bridge->>CLI: 以 plan / read-only 参数启动子进程
    CLI-->>Bridge: stream-json 增量文本与工具活动
    Bridge-->>User: 节流流式进度卡片 + 最终回答

    User->>Bridge: /exec 重构鉴权中间件并运行 pytest
    Bridge->>Gate: 暂存 pending_confirm (默认 TTL 300s)
    Gate-->>User: 需要确认 — 请发送 /confirm A7K9P2

    User->>Bridge: /confirm A7K9P2
    Bridge->>Gate: secrets.compare_digest() 校验并立即消费一次性验证码
    Gate-->>Bridge: run_agent (mode=edit, 绑定原后端与工作区)
    Bridge->>CLI: validate_command_safety() 校验通过 -> 以 edit 模式执行
    CLI-->>Bridge: stream-json 实时进度与执行结果
    Bridge-->>User: SecretScrubber 脱敏后的最终 Markdown 回复
```

---

## 支持的 AI 编程代理

执行 `wecom-agent-bridge backends` 可一键检测本机 `PATH` 中已安装的 Agent CLI 及版本信息。

| 后端名称 (`name`) | 厂商 | 默认命令 | `readonly` 只读模式 | `edit` 编辑模式（`/confirm` 后） | 实时流式 | 会话恢复 | 硬拦截危险参数 |
| :--- | :--- | :--- | :--- | :--- | :---: | :--- | :--- |
| **`claude`** (Claude Code) | Anthropic | `claude` | `--permission-mode plan` | `--permission-mode acceptEdits` | 支持 (`stream-json`) | `--resume <id>` | 全局规则 + `--dangerously-skip-permissions` |
| **`codex`** (OpenAI Codex CLI) | OpenAI | `codex` | `exec --sandbox read-only` *（续聊：`-c sandbox_mode="read-only"`）* | `exec --sandbox workspace-write` *（续聊：`-c sandbox_mode="workspace-write"`）* | 支持 (`--json`) | `exec resume <thread_id>` | 全局规则 + `--dangerously-bypass-approvals-and-sandbox`、`--dangerously-bypass-hook-trust`、`danger-full-access` |
| **`gemini`** (Google Gemini CLI) | Google | `gemini` | `--approval-mode plan` | `--approval-mode auto_edit` | 支持 (`-o stream-json`) | `--resume <id>` | 全局规则 + `--yolo`、`-y`、`yolo` |
| **`opencode`** (OpenCode) | OpenCode | `opencode` | `run --format json --agent plan --archived` | `run --format json --auto --archived` | 支持 (`--format json`) | `-s <id>` | 全局安全策略 |
| **`agy`** (Antigravity CLI) | Google | `agy` | `--mode plan` *（附带安全的只读 `allow_permissions` 默认列表）* | `--mode accept-edits` | 支持 (`stream-json`，含首轮瞬断 EOF 重试与受限单轮恢复) | `--conversation <id>` | 全局规则 + `--dangerously-skip-permissions` |
| **`custom`** (自定义 CLI) | 用户自定义 | `backends.custom.binary` | `backends.custom.readonly_args` 模板 | `backends.custom.edit_args` 模板 | 按行输出 | 可选（通过 `{session_id}` 占位符与 JSON 输出） | 全局安全策略 *（占位符替换前预校验）* |

> **全局硬拦截规则**对**所有**后端生效（含 `extra_args` 与 `custom` 模板）：严禁 `--dangerously-skip-permissions`、`--dangerously-bypass-approvals-and-sandbox`、`--yolo`、`danger-full-access`，以及 `--sandbox danger-full-access`、`-s danger-full-access`、`--approval-mode yolo`、`--permission-mode bypassPermissions`、`--mode yolo` 等危险选项组合。

---

## 60 秒快速上手

### 环境准备

- **Python 3.10+**
- 本机至少安装并登录一个受支持的 AI 编程 CLI（`claude`、`codex`、`gemini`、`opencode` 或 `agy`）
- 一个已在企业微信后台开启 **长连接模式** 的 **智能机器人**，并获取其 **Bot ID** 与 **Secret**

### 1. 安装

```bash
# 从 PyPI 安装（发布后）
pip install wecom-agent-bridge

# 或使用 uvx 直接运行
uvx wecom-agent-bridge --help

# 或从源码以可编辑模式安装
git clone https://github.com/chengdesong/wecom-agent-bridge.git
cd wecom-agent-bridge
python3 -m pip install -e .
```

> 安装后同时提供 `wecom-agent-bridge` 与简写命令 `wab`。

### 2. 交互式初始化

```bash
wecom-agent-bridge init
```

向导会自动检测本机已安装的 Agent CLI，引导输入默认后端、企业微信智能机器人 Bot ID、隐藏输入的 Bot Secret、首个允许访问的企业微信 `userid` 以及默认工作区路径，并以 `0600` 权限原子写入 `credentials.json` 与 `config.json`。

### 3. 自检与长连接共存探测

```bash
# 检查 Python 版本、websockets、0600 文件权限、本地 CLI、工作区目录及白名单状态
wecom-agent-bridge doctor

# 验证企业微信 WSS 鉴权，并确认没有其他客户端互踢连接
wecom-agent-bridge probe --duration 10
```

### 4. 启动桥接服务

```bash
# 前台运行（Ctrl+C 安全退出）
wecom-agent-bridge start

# 本次运行临时覆盖默认后端或工作区别名
wecom-agent-bridge start --backend codex --workspace sample-app
```

### 5. 安装为用户级后台守护进程（可选）

```bash
# macOS (launchd LaunchAgent) 或 Linux (systemd --user)
wecom-agent-bridge service install
wecom-agent-bridge service status

# 不再需要时卸载
wecom-agent-bridge service uninstall
```

### 常用运维命令

```bash
wecom-agent-bridge status [--json]
wecom-agent-bridge backends [--json]
wecom-agent-bridge allow-user <wecom_userid>
wecom-agent-bridge remove-user <wecom_userid>
wecom-agent-bridge list-users [--json]
wecom-agent-bridge configure --backend claude --model sonnet --add-workspace app=~/projects/app
```

---

## 聊天指令一览

在企业微信单聊中直接发送（或在已开启的群聊中 `@机器人名 /指令`）：

| 指令 | 说明 | 任务运行中可用？ |
| :--- | :--- | :---: |
| `/help` | 查看全部可用聊天指令 | 是 |
| `/status` | 查看当前空闲/运行状态、活跃后端、Session ID、模型、Agent、工作区、模式及待确认任务剩余时间 | 是 |
| `/backend [name]` | 查看允许的后端列表或切换活跃后端（各后端独立保存各自的 Session ID 与模型覆盖） | 否 |
| `/model [name\|default]` | 查看当前模型、设置当前后端的模型覆盖（如 `claude` 支持 `sonnet`/`opus`/`haiku` 别名），或使用 `default`/`reset`/`clear` 恢复默认 | 否 |
| `/workspace [alias]` | 查看已注册的工作区别名或切换当前工作区（严格白名单，绝不接受聊天中传入任意路径） | 否 |
| `/new [all]` | 清空当前后端保存的会话重新开始；加 `all` 清空所有后端会话 | 否 |
| `/exec <指令>` *（别名 `/run`）* | 暂存一条写模式（`confirmed_mode`，默认 `edit`）任务并返回 6 位一次性验证码（默认有效期 300 秒） | 否 |
| `/confirm <CODE>` | 核验并消费 6 位一次性验证码，以 `edit` 模式执行已绑定的 `/exec` 任务 | 否 |
| `/cancel` | 立即终止当前正在运行的 Agent 子进程（`SIGTERM` → `SIGKILL`），并清除待确认的 `/exec` 任务 | 是 |

> **贴心提示：** 当处于 `readonly` 只读模式时，如果你发送了包含写意图的普通消息（如“修改文件”、“重构”、“提交”、“edit file”等），桥接器仍会安全地以只读模式执行，并在回复末尾附带 `/exec` + `/confirm` 的双语操作提示。

---

## 配置参考

所有本地状态默认存储在 `~/.wecom-agent-bridge/`（目录权限 `0700`，JSON 文件权限 `0600`）：

- `credentials.json` — 企业微信智能机器人 `bot_id` 与 `secret`
- `config.json` — 非敏感桥接配置（每次读取/保存均严格校验）
- `state.json` — 按用户持久化的活跃后端、活跃工作区、各后端会话 ID、模型覆盖及待确认 `/exec` 状态
- `logs/` — 后台守护进程标准输出与错误日志（`bridge.out.log`、`bridge.err.log`）

可通过环境变量 **`WECOM_AGENT_BRIDGE_HOME`** 指定自定义主目录（便于多实例隔离或测试）。

完整字段示例请参见 [`config.example.json`](config.example.json)，核心配置项包括：

- **工作区别名白名单（`workspaces` 与 `default_workspace`）**：将安全别名（匹配 `^[a-zA-Z0-9_-]{1,32}$`）映射到本地目录，例如 `wecom-agent-bridge configure --add-workspace api=~/projects/api --default-workspace api`。聊天侧只能切换预注册别名，杜绝路径穿越。
- **默认拒绝的用户白名单（`allowed_userids`）**：默认为空列表，拒绝所有用户，直到通过 `wecom-agent-bridge allow-user <userid>` 显式授权。
- **群聊与 `@提及` 控制（`allow_group_chat`、`require_mention_in_group`、`bot_mention_names`）**：默认关闭群聊响应（`false`）。如需在群聊中开启，建议同时保持 `@提及` 校验：
  ```bash
  wecom-agent-bridge configure --allow-group-chat --require-mention --mention-name CodeBot
  ```
  即使开启群聊，也仅响应 `allowed_userids` 白名单内成员的消息。
- **流式推送与超时参数**：`heartbeat_interval_sec`（`30`）、`stream_flush_interval_sec`（`1.5`）、`stream_progress_interval_sec`（`15`）、`agent_timeout_sec`（`300`）、`confirm_ttl_sec`（`300`）。
- **单后端高级配置（`backends.<name>`）**：支持配置 `binary`、`default_model`、`extra_args`、`env`、`readonly_args`、`edit_args`（用于 `custom` 模板，支持 `{prompt}`、`{mode}`、`{model}`、`{session_id}`、`{workspace}` 占位符）及 `allow_permissions`（用于 `agy`，须匹配 `^[a-z_]+\(.+\)$`）。

---

## 安全模型

安全边界由架构强制兜底，而非依赖口头约定。完整威胁模型与漏洞披露流程见 [`SECURITY.md`](SECURITY.md)。

1. **默认拒绝（Fail-Closed）访问控制**：`allowed_userids` 为空时拒绝所有请求；群聊默认忽略，开启后默认要求 `@提及` 且仍校验用户白名单。
2. **两阶段写操作确认门禁**：普通消息默认 `readonly`；写操作必须通过 `/exec` 生成 6 位一次性验证码（使用 `secrets.choice` 与无歧义字符集，核验采用 `secrets.compare_digest` 恒定时间比对），绑定 `(backend, workspace, prompt)` 并在执行前立即消费。
3. **危险参数硬拦截**：子进程一律通过 `asyncio.create_subprocess_exec` 启动（零 `shell=True`），执行前经 `validate_command_safety()` 校验全部参数，严禁 `--dangerously-skip-permissions`、`--dangerously-bypass-approvals-and-sandbox`、`--yolo`、`danger-full-access` 及等价危险选项组合。
4. **`0600` 原子化存储**：`credentials.json`、`config.json`、`state.json` 均通过临时文件 + `fsync` + `chmod 0600` + `os.replace` 原子写入 `0700` 目录；若 `credentials.json` 权限过宽，`doctor` 会直接报错。
5. **全链路敏感信息脱敏（`SecretScrubber`）**：自动对流式预览、最终回复和错误日志中的 `bot_id`/`secret` 字面量、PEM 私钥、企业微信 Bot ID、`scode` 与 `extra_identity_context` 参数，以及 Anthropic（`sk-ant-`）、OpenAI（`sk-`）、GitHub（`ghp_`、`github_pat_`）、Google（`AIza`）、AWS（`AKIA`）、Slack（`xoxb-`）等密钥进行 `[REDACTED]` 脱敏。
6. **零互踢退出机制（`disconnected_event`）**：当企业微信下发 `disconnected_event`（说明同一机器人凭证被其他连接接管）时，桥接进程立即以退出码 **`0`** 正常退出，确保 `launchd`（`KeepAlive.SuccessfulExit=False`）与 `systemd`（`Restart=on-failure`）不会重启引发无限互踢；连续 3 次鉴权失败则以退出码 **`2`** 停止。

---

## 常见问题排查

| 现象 | 可能原因 | 解决方法 |
| :--- | :--- | :--- |
| **`Authentication failure (3/3)` / 退出码 `2`** | `bot_id` 或 `secret` 错误，或企业微信智能机器人未启用长连接模式。 | 重新运行 `wecom-agent-bridge init` 填入正确的长连接凭证，再执行 `wecom-agent-bridge probe` 验证。 |
| **`Access denied: your user ID is not authorized`** | 默认拒绝白名单为空，或尚未包含你的企业微信 `userid`。 | 执行 `wecom-agent-bridge allow-user <your_userid>`，并通过 `wecom-agent-bridge list-users` 确认。 |
| **进程收到 `disconnected_event` 自动退出 / `CONFLICT_KICKED`** | 另一台机器或另一个进程正在使用同一智能机器人凭证建立长连接。 | 停用冲突的客户端，执行 `wecom-agent-bridge probe` 确认返回 `COEXIST_OK` 后再重启守护进程。 |
| **`BINARY_NOT_FOUND` 或 `doctor` 提示未找到 CLI** | 目标 Agent CLI 未安装，或不在守护进程的 `PATH` 搜索路径中。 | 安装对应 CLI，或在 `config.json` 中显式设置 `backends.<name>.binary` 绝对路径，然后重跑 `wecom-agent-bridge doctor`。 |
| **`doctor` 报错凭证文件权限不安全** | `credentials.json` 权限宽于 `0600`。 | 执行 `chmod 600 ~/.wecom-agent-bridge/credentials.json` 后重新运行 `wecom-agent-bridge doctor`。 |
| **群聊中机器人完全不回复** | `allow_group_chat` 为 `false`，或 `@机器人名称` 与 `bot_mention_names` 不匹配。 | 运行 `wecom-agent-bridge configure --allow-group-chat --require-mention --mention-name <机器人名>`，并确认发送者在 `allowed_userids` 中。 |

---

## 参与贡献与开源协议

欢迎提交 Issue 与 Pull Request！本地开发环境搭建、新增 `AgentAdapter` 指南、单元测试与 `scripts/pre_commit_guard.py` 安全检查请阅读 [`CONTRIBUTING.md`](CONTRIBUTING.md)。

本项目基于 [MIT License](LICENSE) 开源。
