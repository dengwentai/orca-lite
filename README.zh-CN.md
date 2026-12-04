<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/logo-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="docs/logo-light.svg" />
    <img src="docs/logo-light.svg" alt="Orca Lite logo" width="64" height="64" />
  </picture>
</p>

<h1 align="center">Orca Lite</h1>

<p align="center">
  <strong>离线、零依赖的原生 Claude Code 与 Codex CLI Web Agent IDE。</strong>
</p>

<p align="center">
  <a href="README.md">English</a> | 简体中文
</p>

用于在隔离内网 Linux、WSL 和 macOS 环境中并行驱动原生 Claude Code 与 Codex CLI 会话，并集成 Git Worktree、Diff 审阅、代码浏览与伴生 Shell 终端。后端仅使用 Python 3.8+ 标准库，前端采用免构建的原生 ES 模块。灵感来自 [stablyai/orca](https://github.com/stablyai/orca)。

| 暗色主题（Dark） | 亮色主题（Light） |
| :---: | :---: |
| ![Orca Lite 暗色主题](docs/screenshot-dark.png) | ![Orca Lite 亮色主题](docs/screenshot-light.png) |

## 核心特性

- **原生 Agent 协议直连，不做 Prompt 包装**
  - **Claude Code（`2.1.x`）**：直连双向 `--input-format stream-json --output-format stream-json` 协议，支持流式 Markdown、图片附件（粘贴、拖拽、文件选择、灯箱预览）、可折叠思考过程与 `Worked for Xs` 耗时汇总、可展开工具卡片（`Read` / `Edit` / `Bash`）、交互式审批与问答卡片、两档权限模式（`Full Access` / `Read Only`）、回合中 **Steer**、确认式 **Rewind**（`--resume-session-at`）、回合末 **Fork**（`--fork-session`），以及动态模型与推理强度切换。
  - **Codex CLI（`0.172.x`）**：直连 `codex app-server` JSON-RPC 2.0（自动兼容回退到 `codex exec --json`），支持流式输出、`localImage` / `--image` 附件、工具与子 Agent 卡片、交互式审批、回合中 **Steer**（`turn/steer`）、确认式 **Rewind**（`thread/revert`）、回合末 **Fork**（`thread/fork`），以及动态 `model/list` 与推理强度切换。
  - **伴生 Shell 终端**：在聊天与代码查看标签页旁直接打开 `Shell`（`bash` / `zsh` / `fish`）或 `+ Custom` 自定义命令终端，自动优先使用 `tmux` 持久化，无 `tmux` 时回退到直连 PTY。
- **100% 动态发现，零硬编码模型或命令**：直接探测本机已安装的 `claude` / `codex` CLI、`~/.claude/settings.json`、`~/.codex/config.toml` 与网关环境变量，动态加载模型列表、推理强度、`/` 斜杠命令与 `$` 技能；同时支持手输内网自定义模型 ID。
- **三栏 Worktree IDE 布局**：支持多仓库与多 Git Worktree 管理、`Single` / `Split 2` / `Grid 4` 分屏、可横向滚动的标签栏、离线语法高亮代码浏览器（支持选中行发送 `@file:L10-L24` 到对话、在线保存并在 >512 KB 时自动只读保护），以及右侧 Unified Diff / Stage / Commit 面板。
- **清晰的会话历史与后台提醒**：按首条提示词自动生成标题，支持侧边栏内联重命名与直接关闭，自动折叠已完成回合的中间工具步骤，提供左侧回合锚点导航条，对后台完成的会话弹出未读 `Done` 提醒，并支持导入本地 `~/.claude/projects/` 与 `~/.codex/sessions/` 既有历史对话。
- **完全离线的 KaTeX 与 Mermaid**：支持行内与块级 LaTeX 公式（`$...$`、`$$...$$`、`\(...\)`、`\[...\]`）且不会误解析 `$4/$20` 类价格文本；支持离线渲染 `mermaid` 图表，跟随 Dark/Light 主题同步并支持源码/图表切换。
- **零外部运行时依赖**：纯 Python 3.8+ 标准库后端（`orca_lite/`）搭配本地打包的 `xterm.js`、`KaTeX` 与 `Mermaid`（`static/vendor/`）。无需 `node`、`npm`、`pip`、`docker`、`sudo` 或外网 CDN。

## 快速上手

运行环境要求：Python 3.8+、`git`，以及至少一个已安装的 CLI（`claude`、`codex` 或 POSIX Shell）。

```bash
git clone https://github.com/dengwentai/orca-lite.git
cd orca-lite
python3 orca_lite.py --host 127.0.0.1 --port 8765
```

在离线环境中，直接打包拷贝 `orca-lite` 目录（例如 `tar -czf orca-lite.tar.gz orca-lite`）并运行 `python3 orca_lite.py`。随后在浏览器打开 `http://127.0.0.1:8765`，输入终端打印的 Token 解锁即可。

### 从 `orca-web` 升级迁移

会话历史和仓库配置保存在 SQLite 中。启动 `orca_lite.py` 前移动默认数据目录即可无缝保留所有既有数据：

```bash
mv ~/.orca-web ~/.orca-lite
```

### 共享主机安全鉴权配置

在多用户共享主机（如 Citrix Linux）上，避免通过命令行 `--token` 传参（会暴露在 `/proc/<pid>/cmdline` 中），推荐使用环境变量或 `0600` 权限文件：

```bash
export ORCA_LITE_TOKEN="$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
python3 orca_lite.py --host 127.0.0.1 --port 18765
```

或者使用文件：

```bash
python3 orca_lite.py --host 127.0.0.1 --port 18765 --token-file ~/.orca-lite/token
```

### 内网 LLM 网关环境变量

启动 `orca_lite.py` 前在 `~/.bashrc`、`~/.zshrc` 或 `config.fish` 中配置好网关环境变量，子会话会自动继承，中间不做 API 转发：

```bash
export ANTHROPIC_BASE_URL="http://<internal-gateway>/anthropic"
export ANTHROPIC_AUTH_TOKEN="<internal-token>"
export CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1

export OPENAI_BASE_URL="http://<internal-gateway>/v1"
export OPENAI_API_KEY="<internal-key>"
```

点击左下角 **Env** 可随时检查当前继承的网关地址，敏感 Token 与代理口令均会自动脱敏。

## 跨会话协同编排（`orca-ctl`）

左下角全局 **orca-ctl** 开关开启时（默认开启），所有聊天会话都会在 `PATH` 中注入 `orca-ctl`，支持跨仓库、跨 Worktree 派发子会话和查询进度。Agent 按需读取 [`skills/orca-ctl/SKILL.md`](skills/orca-ctl/SKILL.md)，用户也可以在输入框直接使用 `/ctl <指令>`。

```bash
# 在当前仓库新建一个 worktree 并派发给 Codex 并行修复
orca-ctl dispatch --new-worktree fix-auth --agent codex --prompt "修复 token 比较逻辑并补充单元测试"

# 查看另一个会话（或通过 $ORCA_LITE_PARENT_SESSION_ID 查看父会话）的最近对话轮次
orca-ctl status <session_id> --tail 16
```

## 项目架构

全仓保持单主状态与无环分层依赖，并由 `scripts/check.py` 静态强制守护：

```text
orca-lite/
├── orca_lite.py                # CLI 启动入口
├── bin/orca-ctl                # Agent 跨会话协同命令行工具
├── skills/orca-ctl/SKILL.md    # orca-ctl 按需说明文档
├── orca_lite/                  # 纯 Python 3.8+ 标准库后端
│   ├── __init__.py             # __version__ 单一真源
│   ├── models.py               # 领域数据结构、枚举与校验
│   ├── store.py                # SQLite 表结构、自动迁移与 CRUD
│   ├── attachments.py          # 附件磁盘读写、克隆与清理
│   ├── websocket.py            # RFC 6455 WebSocket 与 EventHub
│   ├── file_service.py         # 沙箱化文件浏览与编辑服务
│   ├── git_service.py          # Git 封装与 Unified Diff 解析
│   ├── pty_manager.py          # tmux 与直连 PTY 终端会话管理
│   ├── ctl.py                  # orca-ctl HTTP 客户端
│   ├── app.py                  # OrcaApp 组合根与业务编排
│   ├── server.py               # HTTP、静态 ETag、鉴权与 WS 传输层
│   └── chat/                   # 原生 Agent 协议层
│       ├── process.py          # 子进程管道与 JSON-RPC 生命周期
│       ├── common.py           # 工具摘要、Diff 与问答/待办格式化
│       ├── codex_items.py      # 纯 Codex 事件与子 Agent 卡片状态归约
│       ├── claude_adapter.py   # Claude Code stream-json 适配器
│       ├── codex_adapter.py    # Codex app-server 适配器
│       ├── codex_exec.py       # Codex exec 回退适配与线程 Fork
│       ├── discovery.py        # CLI 能力、模型与斜杠命令动态探测
│       ├── transcripts.py      # 本地 Claude/Codex JSONL 历史导入
│       └── session.py          # ChatSession 与 ChatManager
├── static/                     # 免构建离线前端
│   ├── index.html              # 单页主骨架
│   ├── icons.svg               # 离线 SVG 图标精灵表
│   ├── css/                    # 7 个按域拆分的样式表（base / layout / chat_* / markdown / inspector / modals）
│   ├── vendor/                 # 本地打包的 xterm.js、KaTeX、Mermaid
│   └── *.js                    # 无环原生 ES 模块（app / store / sidebar / workspace_stage / inspector / chat_* / modals / notifications）
├── scripts/check.py            # 静态卫生与模块边界门禁
└── tests/                      # 按领域拆分的标准库单元测试集（81 项）
```

## CLI 参数参考

| 参数 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `--host` | `127.0.0.1` | 监听地址 |
| `--port` | `8765` | 监听端口（传 `0` 分配随机空闲端口） |
| `--token` | 启动自动生成 | 指定鉴权 Token（共享主机优先使用 `ORCA_LITE_TOKEN` 或 `--token-file`） |
| `--token-file` | 无 | 从文件读取鉴权 Token |
| `--no-auth` | `false` | 关闭 Token 鉴权（仅限单人隔离虚拟机） |
| `--db` | `~/.orca-lite/orca.db` | SQLite 数据库路径（`0600` 权限，自动迁移） |
| `--no-tmux` | `false` | 强制 Shell 标签使用直连 PTY，忽略本机 `tmux` |

## 安全机制

- 默认仅绑定 `127.0.0.1` 回环地址。
- 全接口采用恒定时间 Token 比对，登录 Cookie 启用 `HttpOnly; SameSite=Strict`。
- 校验 `Origin` 阻止跨端口 CSWSH / CSRF，并拦截非 JSON 的 `POST` / `PUT` / `PATCH` 请求。
- 自动以 `0700` / `0600` 仅属主权限创建 `~/.orca-lite` 与 `orca.db`。
- `/api/health` 与 **Env** 面板自动脱敏网关 Token 与代理 URL 中的凭据。

## 开发与验证

运行静态卫生与架构边界门禁（Python 3.8 语法、仅标准库导入、零注释、离线约束、CSS 变量校验、DOM ID 对齐、无环依赖 DAG 与单文件行数上限）：

```bash
python3 scripts/check.py
```

运行全量单元测试（开启所有警告）：

```bash
python3 -W default -m unittest discover -s tests -v
```

本地调试建议使用临时端口与独立数据库，避免污染日常使用的 `~/.orca-lite/orca.db`：

```bash
python3 orca_lite.py --host 127.0.0.1 --port 18765 --db /tmp/orca-lite-dev.db --no-tmux
```
