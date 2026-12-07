<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/logo-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="docs/logo-light.svg" />
    <img src="docs/logo-light.svg" alt="Orca Lite logo" width="64" height="64" />
  </picture>
</p>

<h1 align="center">Orca Lite</h1>

<p align="center">
  <strong>离线、零依赖的 Claude Code 与 Codex Agentic Web IDE。</strong>
</p>

<p align="center">
  <a href="README.md">English</a> | 简体中文
</p>

在隔离内网 Linux、WSL 和 macOS 主机上并行运行原生 Claude Code 与 Codex 会话，集成 Git Worktree 管理、Diff 审阅、文件/图片浏览与伴生 Shell 终端。后端仅依赖 Python 3.8+ 标准库，前端采用免构建原生 ES 模块。灵感来自 [stablyai/orca](https://github.com/stablyai/orca)。

| 暗色主题（Dark） | 亮色主题（Light） |
| :---: | :---: |
| ![Orca Lite 暗色主题](docs/screenshot-dark.png) | ![Orca Lite 亮色主题](docs/screenshot-light.png) |

## 核心特性

- **原生 Claude Code 与 Codex 会话**：直连 Claude Code（`stream-json`）与 Codex（`codex app-server` JSON-RPC 2.0，自动回退 `codex exec`），不做 Prompt 包装。支持流式 Markdown、离线 KaTeX/Mermaid、图片附件、交互式审批、FIFO 追问队列与回合中 Steer、Rewind、Fork、本地历史导入，以及 `tmux`/PTY 伴生 Shell。
- **多仓库 Git Worktree 工作台**：三栏布局（`Single` / `Split 2` / `Grid 4`）统一管理多仓库与多 Worktree，集成 Diff / Stage / Commit 审阅、Worktree 内代码高亮与在线编辑、`@file` 引用，以及任意宿主机路径的只读跳转查看（通过聊天链接或 `Files` 输入框直达简洁目录列表与离线图片预览）。
- **跨会话协同编排（`orca-ctl`）**：聊天会话默认在 `PATH` 中注入 `orca-ctl`，支持注册仓库、跨仓库/Worktree 并行派发子会话、查询兄弟会话进度以及跨会话跳转卡片。
- **动态发现，零硬编码预设**：直接从本机已安装的 `claude` / `codex`、本地配置与网关环境变量探测模型、推理强度、`/` 命令与 `$` 技能。
- **完全离线、零外部依赖**：纯 Python 3.8+ 标准库后端（`orca_lite/`）搭配本地打包的前端依赖（`static/vendor/`），无需 `node`、`npm`、`pip`、`docker`、`sudo` 或外网访问。

## 快速上手

运行环境要求：Python 3.8+、`git`，以及至少一个受支持的工具（`claude`、`codex` 或 POSIX Shell）。

```bash
git clone https://github.com/dengwentai/orca-lite.git
cd orca-lite
python3 orca_lite.py --host 127.0.0.1 --port 8765
```

在离线环境中直接拷贝 `orca-lite` 目录并运行 `python3 orca_lite.py`，浏览器打开 `http://127.0.0.1:8765` 输入终端打印的 Token 解锁即可。

### 从 `orca-web` 升级迁移

启动 `orca_lite.py` 前移动原 SQLite 数据目录即可保留既有仓库与历史会话：

```bash
mv ~/.orca-web ~/.orca-lite
```

### 鉴权与内网网关

共享主机上优先使用环境变量 `ORCA_LITE_TOKEN` 或 `0600` 权限的 `--token-file`，避免 `--token` 暴露在进程列表中：

```bash
export ORCA_LITE_TOKEN="$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
python3 orca_lite.py --host 127.0.0.1 --port 18765
```

子会话自动继承宿主机 LLM 网关环境变量（`ANTHROPIC_BASE_URL`、`ANTHROPIC_AUTH_TOKEN`、`OPENAI_BASE_URL`、`OPENAI_API_KEY`），不做中间代理。点击左下角 **Env** 可核验继承的 URL 与脱敏凭据。

## 跨会话协同编排（`orca-ctl`）

聊天会话默认注入 `orca-ctl`，按需加载 [`skills/orca-ctl/SKILL.md`](skills/orca-ctl/SKILL.md)，并支持在输入框直接使用 `/ctl <指令>`：

```bash
# 在当前仓库新建 worktree 并派发给 Codex 并行处理
orca-ctl dispatch --new-worktree fix-auth --agent codex --prompt "修复 token 比较逻辑并补充单元测试"

# 查看其他会话（或通过 $ORCA_LITE_PARENT_SESSION_ID 查看父会话）的最近轮次
orca-ctl status <session_id>
```

## 目录结构

```text
orca-lite/
├── orca_lite.py          # CLI 启动入口
├── orca_lite/            # 纯 Python 3.8+ 标准库后端（HTTP/WS、SQLite、Git、文件、PTY）
│   └── chat/             # 原生 Claude Code 与 Codex 适配器、动态发现与历史导入
├── static/               # 免构建离线前端（ES 模块、分域样式表、本地第三方库）
├── bin/orca-ctl          # Agent 跨会话命令行工具
├── skills/orca-ctl/      # orca-ctl 按需说明文档
├── scripts/check.py      # 静态卫生与模块边界门禁
└── tests/                # 标准库单元测试集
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

- 默认仅绑定 `127.0.0.1`，全接口采用恒定时间 Token 校验与 `HttpOnly; SameSite=Strict` Cookie。
- 校验 `Origin` 阻止跨端口 CSWSH / CSRF，拦截非 JSON 的 `POST` / `PUT` / `PATCH` 请求。
- 文件写入（`PUT`）严格限制在已注册 Worktree 内部；任意宿主机路径浏览（`/api/fs/*`）严格只读，图片原字节输出强制携带 `X-Content-Type-Options: nosniff` 与 `Content-Security-Policy: default-src 'none'; sandbox`。
- 以 `0700` / `0600` 仅属主权限创建 `~/.orca-lite` 与 `orca.db`，**Env** 面板自动脱敏网关与代理凭据。

## 开发与验证

```bash
python3 scripts/check.py
python3 -W default -m unittest discover -s tests -v
python3 orca_lite.py --host 127.0.0.1 --port 18765 --db "$(mktemp -u)" --no-tmux
```
