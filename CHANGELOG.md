# Changelog

All notable changes to **Agent Team Hub** are documented in this file.

## [Unreleased]

### Added
- **`AGENTS.md` shared-block external-change aggregation & multi-version adoption**: Separated single-worktree independent baselines from the Team-level `agents_shared` baseline so external edits to `<!-- SHARED-START --> ... <!-- SHARED-END -->` aggregate under **「★ 主项目共享规范」** instead of flooding every worktree with per-file alerts. Supports consistent disk-version adoption (`accept_only`), multi-version pairwise comparison (`diff_shared_versions`) with one-click adopt-and-sync (`adopt_and_sync`) or load-into-editor, orthogonal independent/shared adoption in any order, lossless CRLF preservation & strict UTF-8 write checks, `os.lstat` symlink guards (refusing out-of-workspace escapes and treating in-workspace symlinks as read-only), mandatory cross-root `expected_workspace_root` guards, and bounded TTL file-hash cache invalidation.
- **Per-worktree Git activity overview & explicit local view mapping**: Replaced the hardcoded `.ai` worktree preview with `/control/worktree-overview` and `/control/worktree-view` (stored locally in `worktree_views`). Worktrees default to pure Git branch/commit/dirty status (using `--no-optional-locks` and `-c core.fsmonitor=false`); operators can explicitly map per-worktree status files, record directories, and optional doc links (with one-click `.ai` preset and copy-to-worktrees) with strict read-only path confinement. Retired `has_ai` detection and fixed `.ai` archive prompt injection from `project_agent.py`.
- **Team inline rename & compact cross-team switcher badge**: Added inline Team rename action in the Web Console alongside cross-team group renaming, and fixed the switcher badge layout so cross-team group tags stay on a single line.
- **Claude Code Desktop local loopback HTTP Hooks (`PostToolUse` + `Stop`)**: Added `/hook/claude/<team_id>` and `/hook/claude/global` loopback HTTP Hook delivery with Bearer `$TEAM_HUB_TOKEN` auth and fail-open `200 {}` semantics, sharing atomic `/desktop/claim` reservation & TTL recovery with the Windows named-pipe idle channel.
- **Marked container-root shared rules & batch insertion**: Automatically includes container-root `AGENTS.md` files containing `<!-- SHARED-START -->` / `<!-- SHARED-END -->` in shared drift detection, and supports creating/inserting shared blocks across unconfigured worktrees with per-worktree insertion positions.
- **Windows silent `pythonw.exe` launcher preference**: Prefers validated sibling `pythonw.exe` for Claude/Codex/ACP MCP servers and Claude/Antigravity hooks on Windows (with `TEAM_HUB_NO_PYTHONW=1` fallback), while keeping `hub.py`, `wait-inbox`, and Codex hooks on console `python.exe`.
- **Codex in-turn Hook soft-steering (`PostToolUse` + `Stop`)**: While a bound Codex session is actively running and its Hooks are observed, incoming team messages are handed off into the active turn via `PostToolUse` (`0.45s` internal single-HTTP timeout, normal `【来自 <member>】` wording) with `Stop` hook fallback for tool-free turns, falling back to `codex queue` when the thread is idle. Both project-level (`HOOK_SCHEMA_VERSION = 5`) and user-level global Codex hooks are supported.
- **Delivery status semantics & cancel safety**: Kept Codex Hook and `codex queue` handoffs truthfully as `accepted` (reserving `delivered` for channels with explicit client acknowledgement, without heuristic rollout text-matching). Only advances `notice_revision` / `roster.seen_revision` after Hook HTTP transmission succeeds (HTTP write errors settle as `unconfirmed` without consuming org-change reminders). Introduced `cancel_requested` so cancel requests during an in-flight `codex queue` call settle truthfully as `accepted` or `canceled`, and switched `CodexRunner` to a per-member 4-worker concurrency pool (additional slow deliveries queue when all 4 workers are busy).
- **Cross-platform launch scripts**: Added Windows `.cmd` wrappers (`Start-Hub.cmd`, `Stop-Hub.cmd`, `Status-Hub.cmd`, `Open-Console.cmd`) and POSIX Shell scripts (`scripts/start-hub.sh`, `scripts/stop-hub.sh`, `scripts/status-hub.sh`, `scripts/open-console.sh`) with per-port PID files and checkout-entry verification.
- **Open-source CI & governance**: Added GitHub Actions CI workflow (`.github/workflows/ci.yml` for `ubuntu-latest` + `windows-latest`), bilingual documentation (`README.md` + `README.en.md`), `SECURITY.md`, `CONTRIBUTING.md`, client compatibility matrix, Issue templates, `.gitattributes`, and sanitized Web Console screenshots.

### Changed
- **Modularized core codebase**: Split `docs_store.py` into `doc_engine/{text_ops,git_ops}.py`, split `hub.py` and `workspace.py` into `server/{config_utils,global_access,http_utils,store,routes_control,routes_clients}.py`, split `console/console.js` into native ES Modules under `console/modules/`, and split the unit test suite by domain under `tests/`.
- **Relaxed default collaboration tone & no model-name injection**: Removed real model-name injection from Hooks, `team_members`, and `team_whoami` (keeping model notes Console-only); updated default role templates in `roles/*.md` to a natural peer collaboration style.

## [0.1.0] - 2026-11-27

### Added
- Initial Apache-2.0 open-source release of **Agent Team Hub**:
  - Local-first loopback router (`127.0.0.1:58767`) using Python 3.11+ standard library and SQLite.
  - Native session integrations for **Antigravity App**, **AGY CLI**, **AGY ACP**, **Claude Code Desktop**, and **Codex Desktop**.
  - **Structured Team** (`structured`) and **Peer Team** (`peer`) modes, plus user-level global cross-project access.
  - Three-column Docs Studio for `AGENTS.md` multi-worktree drift sync, clause similarity search/replace/remove, batch append, revision rollback, and single-file safe Git commits.
  - Security hardening: legacy plugin HTTP port `58766` disabled by default (opt-in loopback + Bearer auth), PID verification in `Stop-Hub.ps1`, strict static whitelist & CSP.
