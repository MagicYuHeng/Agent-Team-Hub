# Security & Privacy Policy

English | 中文见下方

## Trust Boundary & Network Model

- **Loopback-only Hub routing**: Agent Team Hub's own HTTP server binds exclusively to `127.0.0.1` (default port `58767`) and makes zero outbound cloud requests for Hub message routing or console serving. Note that once a message is injected into a native client (Antigravity, Claude Code, Codex, etc.), that host processes it under its own model/network policy; additionally, if legacy queued rows exist in the historical `tasks` table, `TaskRunner` (`hub.py` / `claude_worker.py`) may invoke the local `claude` CLI.
- **Loopback console access & bearer token (`TEAM_HUB_TOKEN`)**: All client runtime endpoints (`/antigravity/*`, `/agy-cli/*`, `/acp/*`, `/desktop/*`, `/project/*`, `/hook/claude/*`) always require `Authorization: Bearer <TEAM_HUB_TOKEN>` (minimum 32 printable ASCII characters). For dedicated single-user local loopback use, control-plane console routes (`/control`, `/control/*`) accept either a valid Bearer token or strict direct loopback same-origin requests (`Host` in `127.0.0.1:<port>` / `localhost:<port>`, `X-Team-Hub-Console: 1`, exact same-origin `Origin` matching `Host` on POST with `application/json`, `Sec-Fetch-Site: same-origin` when present, rejecting `X-Forwarded-*` and duplicate headers, with zero CORS). This assumes a dedicated trusted local OS user and does not isolate across untrusted local OS users; pass `--bearer-only` or set `TEAM_HUB_CONSOLE_AUTH=bearer` on shared hosts or proxied/containerized setups to require Bearer auth on console routes too.
- **Claude local HTTP Hooks (`/hook/claude/*`) data & failure boundary**: Claude Code / Claude Desktop sends `PostToolUse` and `Stop` hook JSON payloads (which may contain tool inputs/responses up to an 8 MiB Hub request cap) exclusively over loopback `127.0.0.1` with `Authorization: Bearer $TEAM_HUB_TOKEN` (requiring `TEAM_HUB_TOKEN` in the Claude client environment and `allowedEnvVars: ["TEAM_HUB_TOKEN"]`). Missing or invalid Bearer tokens are rejected with `401`. Authorized calls fail open with HTTP `200 {}` on unbound sessions, oversized payloads (> 8 MiB), cross-team mismatches, duplicate dual-scope firings, or `stop_hook_active=true` loops so local Hub errors or offline states never block Claude turns.
- **Static console hardening**: The web console is served only from an explicit file whitelist (`CONSOLE_FILES` in `hub.py`) with `Cache-Control: no-store`, `X-Content-Type-Options: nosniff`, and `Content-Security-Policy: default-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'`. Non-whitelisted files (including `console/package.json`) are never served.
- **Worktree view & Docs Studio path confinement**: `/control/worktree-overview` inspects a worktree without writing repository files or executing Hub-level repository plugins/manifests, confines all configured relative paths inside the worktree root (rejecting traversal, `.git` internals, and non-allowlisted reads), caps file previews/listings, and invokes local `git` with `--no-optional-locks`, `-c core.fsmonitor=false`, and `-c core.untrackedCache=false` (plus `--no-ext-diff --no-textconv` for `git show`) so index refreshes and fsmonitor hooks are skipped; standard local Git config (such as custom clean filters on tracked files) remains within the trusted local workspace boundary. `/control/worktree-view` (`save`/`reset`) writes only Hub's local SQLite `worktree_views` table and never modifies repository files. Docs Studio `AGENTS.md` reads and writes verify `os.lstat` / resolved symlink boundaries inside the Team workspace root (refusing out-of-workspace symlink escapes on read/write and treating in-workspace symlinks as read-only to avoid clobbering links) and require a matching `expected_workspace_root` on write actions so stale Console tabs cannot write across a workspace switch.
- **Antigravity plugin legacy HTTP port (`58766`)**: Disabled by default. Only enabled if `RELAY_ENABLE_LEGACY_HTTP=1` is explicitly set, in which case it binds to `127.0.0.1` with mandatory `Bearer TEAM_HUB_TOKEN` authentication and a 64 KiB body cap.

## Local Data Storage

- All teams, member bindings, message queues, and managed document revisions are stored **in plaintext** inside local SQLite (`.team-hub/team.db`).
- Do **not** commit `.team-hub/` or `.env` files into any Git repository.

## Files Agent Team Hub May Create, Modify, or Restore

Agent Team Hub writes, updates, or restores local files during explicit management actions (**Deploy/Sync/Remove Hooks**, **Configure/Remove Global Access**, **Archive Team**, **Docs Studio save/sync/rollback/reset**, and **plugin installation/upgrade**):

| Scope | Path | Triggering Operations & Behavior |
| :--- | :--- | :--- |
| Hub runtime | `<repo>/.team-hub/` | Created by launch scripts / `hub.py`: SQLite DB, per-port PID/log files, and optional `.env` (Unix `chmod 600`) |
| Structured Team workspace (per worktree) | `.team-hub/project.json`, `.claude/settings.local.json`, `.mcp.json`, `.codex/hooks.json`, `.codex/config.toml`, `.agents/hooks.json`, `.git/info/exclude` | Written/updated on **Deploy / Sync Hooks** (`.claude/settings.local.json` merges both `SessionStart`/`UserPromptSubmit` command hooks and `PostToolUse`/`Stop` loopback HTTP hooks); restored/cleaned on **Remove Hooks** or **Archive Team** |
| Structured Team role overrides | `<workspace>/.team-hub/roles/*.md` | Created/updated on Docs Studio **Save / Rollback** for role rules; deleted on **Reset to Default** |
| Project `AGENTS.md` (opt-in only) | `<worktree>/AGENTS.md` | Modified only when you explicitly click **Save**, **Sync**, **Create/Insert Shared Block**, **Batch Append/Replace/Remove**, or **Rollback** in Docs Studio (never deleted by Remove Hooks or Archive Team) |
| Global cross-project access (opt-in) | `~/.claude.json`, `~/.claude/settings.json`, `~/.codex/config.toml`, `~/.codex/hooks.json` | Merged on **Configure Global Access** (backed up once to `*.before-team-hub.bak`; adds Claude stdio MCP + `PostToolUse`/`Stop` loopback HTTP hooks and Codex MCP + verification/steer hooks; never injects `SessionStart` or `UserPromptSubmit`); managed entries removed on **Remove Global Access** while preserving unrelated user keys and pre-existing empty files |
| Antigravity / AGY CLI plugin (opt-in) | `~/.gemini/config/plugins/mcp-aux-relay-plugin/` | Installed/upgraded via `stage.py` / `install.py` (directory name retained for historical compatibility) |

## Uninstalling & Cleanup

1. Stop the Hub (`Stop-Hub.ps1` / `Stop-Hub.cmd` / `scripts/stop-hub.sh`).
2. For each structured team, click **Remove Hooks** in the Workspace tab before archiving (restores backed-up managed files and cleans `.git/info/exclude`).
3. If you enabled global cross-project access, click **Remove Global Access** in a Peer team (removes managed entries from `~/.claude.json`, `~/.claude/settings.json`, `~/.codex/config.toml`, and `~/.codex/hooks.json`, or restore the `*.before-team-hub.bak` files).
4. Optionally remove `~/.gemini/config/plugins/mcp-aux-relay-plugin/`, `<repo>/.team-hub/`, and the `TEAM_HUB_TOKEN` environment variable.

## Reporting a Vulnerability

Do **not** post unpatched vulnerabilities or secret tokens in public issues. If **GitHub Private Vulnerability Reporting** is enabled on this repository's Security tab, please submit a private report there; otherwise contact the repository maintainer privately through GitHub profile channels before public disclosure. Include reproduction steps, affected OS/client versions, and impact.

---

## 安全与隐私说明（中文）

- **纯本机回环路由**：Hub 自身 HTTP 服务仅绑定 `127.0.0.1`（默认端口 `58767`），路由转发与管理台服务本身不向云端上传数据。消息注入各原生客户端后遵循对应客户端自身的网络与模型策略；若历史 `tasks` 表中存在旧版派单任务，`TaskRunner`（`hub.py` / `claude_worker.py`）仍可能调用本机 `claude` CLI。
- **本机全权信任域与管理台鉴权**：所有客户端运行时接口（`/antigravity/*`、`/agy-cli/*`、`/acp/*`、`/desktop/*`、`/project/*`、`/hook/claude/*`）始终强制要求 `Bearer TEAM_HUB_TOKEN`。Claude 本地 HTTP Hook 会经 `127.0.0.1` 将 `PostToolUse`/`Stop` 事件载荷（含工具结果，单次上限 8 MiB）连同客户端环境中的 `Bearer $TEAM_HUB_TOKEN` 发往本机 Hub；无效令牌返回 `401`，未绑定会话、超限载荷、跨 Team 不匹配、双源重复触发或 `stop_hook_active=true` 循环一律以 `200 {}` 静默放行，不阻塞 Claude 正常回合。面向专用单用户本机回环场景，控制面接口（`/control`、`/control/*`）默认同时接受有效 Bearer 令牌或严格同源回环请求（单一本机 `Host`、`X-Team-Hub-Console: 1`、POST 要求与 `Host` 精确同源的 `Origin` 与 JSON、拒绝 `X-Forwarded-*` 与重复头、禁用 CORS）；该默认模式假设可信单用户环境、不提供同机跨 OS 用户隔离，在共享主机或代理转发环境可通过 `--bearer-only` 或 `TEAM_HUB_CONSOLE_AUTH=bearer` 强制要求管理台亦使用 Bearer 令牌。Antigravity 插件的旧版 `58766` 辅助 HTTP 端口默认已关闭。
- **本地明文存储**：团队配置、消息队列与受管文档历史明文存放在 `.team-hub/team.db`，切勿将 `.team-hub/` 提交到版本库。
- **受管文件与完整卸载**：上述表格列出了部署/同步/撤销 Hook、配置/移除全局接入、归档 Team、Docs Studio 保存/回滚/恢复默认及插件安装升级涉及的全部文件；撤销 Hook、移除全局接入并删除 `.team-hub/` 与插件目录即可干净卸载，撤销 Hook 或归档 Team 绝不会删除你的 `AGENTS.md`。`/control/worktree-overview` 仅在工作树边界内读取已配置的允许文件，Hub 自身不执行仓库声明/插件脚本，并向本机 `git` 传入 `--no-optional-locks`、`-c core.fsmonitor=false` 与 `-c core.untrackedCache=false`（`git show` 额外传入 `--no-ext-diff --no-textconv`）以跳过索引刷新与 fsmonitor 钩子（工作区本身的 Git 配置如自定义 clean filter 仍属可信本机工作区边界）；`/control/worktree-view`（`save`/`reset`）仅修改 Hub 本机 SQLite `worktree_views` 表，不改动仓库文件。Docs Studio 读写 `AGENTS.md` 时校验 `os.lstat` 与工作区边界（越界符号链接拒绝读写，工作区内符号链接仅只读查看、拒绝写入以防覆盖链接本身）并强制校验 `expected_workspace_root` 以防换根后误写。
- **漏洞反馈**：切勿在公开 Issue 中披露未修复的漏洞或泄露令牌。若仓库 Security 页已启用 **GitHub Private Vulnerability Reporting**，请优先通过该私有渠道提交；否则请先私下联系仓库维护者协调修复后再公开。
