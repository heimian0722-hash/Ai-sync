# Ai Sync

轻量级跨平台（Windows / macOS / Linux x86_64 & ARM64）AI 数据与开发环境同步工具，支持局域网 / Tailscale 点对点直连传输以及离线 `.zip` 数据包导出 / 导入恢复。

## 支持同步内容

### 核心会话与状态
- **Antigravity**：`conversations/*.db`（SQLite WAL 在线热备份）、`brain/`、`annotations/*.pbtxt`（标题 / 置顶 / 分组）、`chapter_titles/`、`media_cas/`、`conversation_summaries.db`（行级增量合并或镜像覆盖，打包自动过滤已删除/孤儿会话）
- **T3 Code (`~/.t3`)**：`userdata/statev2.sqlite`（SQLite WAL 在线热备份）、`userdata/settings.json`、`keybindings.json`、`service.env`、`userdata/attachments/`、`userdata/providers/`、`userdata/themes/`、`userdata/secrets/`（自动跳过 `runtime/`、`tools/`、`caches/`、`logs/` 等跨平台二进制与日志膨胀）

### 可选换机部署项
- 全局规则：`~/.gemini/GEMINI.md`、`~/.gemini/config/rules/`
- Skills：`~/.gemini/config/skills/`、`~/.agents/skills/`
- MCP 配置：`~/.gemini/antigravity/mcp_config.json`、`~/.gemini/config/mcp_config.json`（跨平台导入自动重写用户主目录路径与 Windows/POSIX 启动命令）
- 插件目录与启停状态：`~/.gemini/config/plugins/`（跳过 `node_modules`/`.git`/`__pycache__`）+ `plugins-manifest.txt`
- 环境配置：`~/.gemini/antigravity/scripts/`、`~/.gemini/config/hooks.json`、`~/.codex/config.toml`、`~/.codex/auth.json`、`~/.gitconfig`
- SSH 密钥与配置：`~/.ssh/`（POSIX 下自动修复 `700`/`600` 权限）

## 跨平台目录说明

| 平台 / 工具 | Antigravity 默认目录 | T3 Code 默认目录 |
| :--- | :--- | :--- |
| Windows | `%USERPROFILE%\.gemini\antigravity` | `%USERPROFILE%\.t3` |
| macOS | `~/.gemini/antigravity` 或 `~/.gemini/antigravity-cli` | `~/.t3` |
| Linux (x86_64 / ARM64) | `~/.gemini/antigravity-cli` 或 `~/.gemini/antigravity` | `~/.t3`（支持 `T3CODE_HOME`） |

## 打包构建

- **Windows**：`powershell -ExecutionPolicy Bypass -File .\build.ps1` -> `dist\AiSync.exe`
- **macOS**：`chmod +x build_mac.sh && ./build_mac.sh` -> `dist/AiSync.app`
- **Linux (x86_64 / ARM64)**：`chmod +x build_linux.sh && ./build_linux.sh` -> `dist/AiSync`
- **直接源码运行**：`python3 app.py`
