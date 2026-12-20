"""Deploy Team Hub hooks/MCP across a workspace and its Git worktrees, and resolve dynamic member context."""

import json
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from server.config_utils import (
    AGENT,
    CLAUDE_HTTP_HOOK_EVENTS,
    CODEX_BLOCK,
    NO_WINDOW,
    REPO_ROOT,
    SOURCE,
    allowed_hub_executables,
    assert_safe_hub_hook_command,
    assert_safe_hub_mcp_entry,
    command,
    console_python_executable,
    encode_json,
    hooks_file_semantically_matches,
    is_exact_hub_hook_command,
    is_exact_hub_mcp_entry,
    is_managed_hook,
    mcp_config,
    read_json,
    register_hooks,
    register_http_hooks,
    try_console_python_executable,
    try_windowless_python_executable,
    windowless_python_executable,
    write_file,
)
from server.global_access import (
    _backup_once,
    _expected_global_entries,
    acp_mcp_descriptor,
    agy_cli_wait_command,
    configure_global_access,
    global_access_status,
)
from teams import Conflict, PRODUCT_ROLES, is_non_structured, team_mode


PROFILE = '.team-hub/project.json'
CODEX_CONFIG = '.codex/config.toml'
CLAUDE_PROJECT = '.mcp.json'
EXCLUDE_BLOCK = ('# BEGIN Team Hub managed', '# END Team Hub managed')
EXCLUDE_PATTERNS = (
    '.team-hub/',
    '.agents/hooks.json',
    '.claude/settings.local.json',
    '.mcp.json',
    '.codex/hooks.json',
    '.codex/config.toml',
)
HOOK_SCHEMA_VERSION = 5
MANAGED_FILES = (
    PROFILE,
    '.claude/settings.local.json',
    '.codex/hooks.json',
    '.agents/hooks.json',
    CLAUDE_PROJECT,
    CODEX_CONFIG,
)


def project_file(root, relative):
    path = root / relative
    if path.resolve() != path or not path.is_relative_to(root):
        raise Conflict(f'配置路径指向工作区外或经过链接：{relative}')
    return path


def sync_git_exclude(root, installing):
    try:
        proc = subprocess.run(
            ['git', '-C', str(root), 'rev-parse', '--path-format=absolute', '--git-common-dir'],
            capture_output=True, text=True, encoding='utf-8', timeout=4, creationflags=NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if proc.returncode != 0 or not proc.stdout.strip():
        return False
    exclude_path = Path(proc.stdout.strip()) / 'info' / 'exclude'
    original = exclude_path.read_text(encoding='utf-8', errors='replace') if exclude_path.is_file() else ''
    start, end = EXCLUDE_BLOCK
    text = original
    if start in text and end in text:
        before, rest = text.split(start, 1)
        _, after = rest.split(end, 1)
        text = before.rstrip('\r\n') + ('\n' if before.strip() and after.strip() else '') + after.lstrip('\r\n')
    if installing:
        block = '\n'.join([start, *EXCLUDE_PATTERNS, end]) + '\n'
        text = text.rstrip('\r\n') + ('\n\n' if text.strip() else '') + block
    elif text and not text.endswith('\n'):
        text += '\n'
    if text != original:
        write_file(exclude_path, text.encode('utf-8'))
    return True


def discover_worktrees(workspace):
    if not workspace:
        return []
    root = Path(workspace)
    if not root.is_dir():
        return []
    root = root.resolve()
    found = {}

    def record(wt_path, branch=''):
        try:
            resolved = wt_path.resolve()
        except OSError:
            return
        if not resolved.is_dir() or not resolved.is_relative_to(root):
            return
        rel = '' if resolved == root else resolved.relative_to(root).as_posix()
        found[rel] = {
            'path': str(resolved),
            'relative': rel,
            'branch': branch,
            'is_root': rel == '',
            'has_ai': (resolved / '.ai' / 'CURRENT.md').is_file(),
        }

    try:
        proc = subprocess.run(
            ['git', '-C', str(root), 'worktree', 'list', '--porcelain'],
            capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=4, creationflags=NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        proc = None

    if proc and proc.returncode == 0 and proc.stdout.strip():
        blocks = proc.stdout.strip().split('\n\n')
        for block in blocks:
            wt_line = None
            branch = ''
            skip = False
            for raw in block.splitlines():
                line = raw.strip()
                if line.startswith('worktree '):
                    wt_line = line[9:].strip()
                elif line.startswith('branch '):
                    ref = line[7:].strip()
                    branch = ref.removeprefix('refs/heads/')
                elif line == 'detached':
                    branch = '(detached)'
                elif line in ('bare',) or line.startswith('prunable'):
                    skip = True
            if wt_line and not skip:
                record(Path(wt_line), branch)

    if '' not in found:
        record(root, '')

    return sorted(found.values(), key=lambda item: (0 if item['is_root'] else 1, item['relative'].casefold()))


def _read_role_file(workspace, filename):
    candidates = []
    if workspace:
        candidates.append(Path(workspace) / '.team-hub' / 'roles' / filename)
    candidates.append(SOURCE / 'roles' / filename)
    for path in candidates:
        if path.is_file():
            try:
                return path.read_text(encoding='utf-8').strip()
            except OSError:
                continue
    return ''


def load_role_bundle(workspace, role):
    parts = [part.strip() for part in (role or '').split('+') if part.strip()]
    sections = []
    for part in parts:
        text = _read_role_file(workspace, f'{part}.md')
        if text:
            sections.append(text)
    if len(parts) > 1:
        sections.append('组合分工说明：默认以首位角色立场为主，收到明确协助或攻坚委托时按对应角色执行。')
    return '\n\n'.join(sections)


def load_team_rules(workspace):
    return _read_role_file(workspace, 'team_rules.md')


def _rel_with_prefix(prefix, relative):
    return f'{prefix}/{relative}' if prefix else relative


def _detect_has_ai(root, paths, member_worktree=''):
    for raw in paths or ():
        if isinstance(raw, str) and raw and Path(raw).is_absolute():
            try:
                current = Path(raw).resolve()
            except OSError:
                continue
            if not current.is_relative_to(root):
                continue
            cursor = current if current.is_dir() else current.parent
            while cursor.is_relative_to(root):
                if (cursor / '.ai' / 'CURRENT.md').is_file():
                    return True
                if cursor == root:
                    break
                cursor = cursor.parent
    if member_worktree:
        candidate = root / member_worktree / '.ai' / 'CURRENT.md'
        if candidate.is_file():
            return True
    return (root / '.ai' / 'CURRENT.md').is_file()


def _hook_commands_from_json(raw_bytes):
    if not raw_bytes:
        return set()
    try:
        parsed = read_json(raw_bytes)
    except ValueError:
        return set()
    hooks = parsed.get('hooks')
    if not isinstance(hooks, dict):
        return set()
    cmds = set()
    for groups in hooks.values():
        if not isinstance(groups, list):
            continue
        for group in groups:
            if not isinstance(group, dict):
                continue
            entries = group.get('hooks')
            if isinstance(entries, list) and len(entries) == 1 and isinstance(entries[0], dict):
                cmd = entries[0].get('command')
                if isinstance(cmd, str) and cmd:
                    cmds.add(cmd)
    return cmds


class Projects:
    def __init__(self, store):
        self.store = store
        self.injected = {}
        with store.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS project_deployments (
                    team_id INTEGER PRIMARY KEY, workspace TEXT NOT NULL UNIQUE, port INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS project_hook_events (
                    team_id INTEGER NOT NULL, product TEXT NOT NULL,
                    last_seen REAL NOT NULL, event TEXT NOT NULL, PRIMARY KEY (team_id, product)
                );
                CREATE TABLE IF NOT EXISTS project_files (
                    team_id INTEGER NOT NULL, relative TEXT NOT NULL, before BLOB, installed BLOB,
                    PRIMARY KEY(team_id,relative)
                );
            """)

    @staticmethod
    def status(db, team_id):
        return {'deployed': bool(db.execute('SELECT 1 FROM project_deployments WHERE team_id=?',
                                            (team_id,)).fetchone()),
                'observed': {row['product']: row['event'] for row in db.execute(
                    'SELECT product,event FROM project_hook_events WHERE team_id=?', (team_id,))}}

    def worktree_status(self, db, team, worktrees=None):
        workspace = team.get('workspace') if isinstance(team, dict) else team['workspace']
        if not workspace:
            return []
        team_id = team['id']
        discovered = [dict(item) for item in (discover_worktrees(workspace) if worktrees is None else worktrees)]
        rows = {row['relative']: row['installed'] for row in db.execute(
            'SELECT relative,installed FROM project_files WHERE team_id=?', (team_id,))}
        for item in discovered:
            key = _rel_with_prefix(item['relative'], PROFILE)
            installed_profile = rows.get(key)
            profile_path = Path(item['path']) / PROFILE
            version = 0
            if profile_path.is_file():
                try:
                    data = read_json(profile_path.read_bytes())
                    if data.get('team_id') == team_id:
                        version = int(data.get('version', 1))
                except (OSError, ValueError):
                    version = 0
            item['deployed'] = bool(installed_profile is not None and version > 0)
            item['up_to_date'] = bool(item['deployed'] and version >= HOOK_SCHEMA_VERSION)
        return discovered

    def observed(self, team_id, product):
        with self.store.connect() as db:
            return db.execute('SELECT 1 FROM project_hook_events WHERE team_id=? AND product=?',
                              (team_id, product)).fetchone() is not None

    def deployed_team(self, db, team_id, paths):
        if type(team_id) is not int or not isinstance(paths, list) or len(paths) > 20:
            return None
        row = db.execute('SELECT workspace FROM project_deployments WHERE team_id=?', (team_id,)).fetchone()
        if row and any(isinstance(path, str) and path and Path(path).is_absolute()
                       and Path(path).resolve().is_relative_to(Path(row['workspace'])) for path in paths):
            return self.store.teams.get(db, team_id)
        return None

    def _bound_member(self, db, team_id, product, session):
        if not isinstance(session, str) or not session.strip():
            return None
        session = session.strip()
        if product == 'codex':
            row = db.execute('''SELECT r.member FROM codex_bindings c JOIN roster r
                ON r.member=c.member WHERE c.thread_id=? AND r.team_id=?''',
                             (session, team_id)).fetchone()
        elif product == 'claude':
            row = db.execute('''SELECT r.member FROM member_controls m JOIN roster r
                ON r.member=m.name WHERE m.claude_session_id=? AND r.team_id=?''',
                             (session, team_id)).fetchone()
        elif product == 'antigravity':
            row = db.execute('''SELECT member FROM antigravity_members
                WHERE team_id=? AND conversation_id=?''',
                             (team_id, session)).fetchone()
            if not row:
                row = db.execute('''SELECT member FROM agy_cli_members
                    WHERE team_id=? AND session_id=?''',
                                 (team_id, session)).fetchone()
        else:
            row = None
        return row['member'] if row else None

    def context(self, team_id, product, session, event, paths):
        if type(team_id) is not int or product not in PRODUCT_ROLES:
            raise ValueError('无效的项目 Hook 请求。')
        with self.store.connect() as db:
            cli_delivery = None
            if product == 'antigravity' and isinstance(session, str) and session.strip():
                cli_row = self.store.teams.agy_cli_member(session_id=session.strip(), touch=True)
                if cli_row:
                    pending = self.store.messages.next_in_connection(db, cli_row['id'], cli_row['member'])
                    if pending:
                        self.store.messages.received_in_connection(
                            db, cli_row['id'], cli_row['member'], pending['id'], pending['revision'], 'accepted',
                        )
                        cli_delivery = pending['prompt']
            team = self.deployed_team(db, team_id, paths)
            if not team or is_non_structured(team):
                return {'cli_delivery': cli_delivery} if cli_delivery else {}
            if event in ('startup', 'resume', 'compact', 'clear', 'fork',
                         'SessionStart', 'UserPromptSubmit', 'PreInvocation'):
                db.execute('''INSERT INTO project_hook_events VALUES (?,?,?,?)
                    ON CONFLICT(team_id,product) DO UPDATE SET last_seen=excluded.last_seen,event=excluded.event''',
                           (team_id, product, time.time(), event))
            member = self._bound_member(db, team_id, product, session)
            if not member:
                return {'cli_delivery': cli_delivery} if cli_delivery else {}
            identity = self.store.teams.member_identity(db, team, member)
            if not identity:
                return {'cli_delivery': cli_delivery} if cli_delivery else {}
        cache_key = (team_id, product, session.strip())
        version_sig = (member, identity['role_revision'], identity['name'])
        if event in ('UserPromptSubmit', 'PreInvocation'):
            if self.injected.get(cache_key) == version_sig:
                return {'cli_delivery': cli_delivery} if cli_delivery else {}
            mode = 'refresh' if cache_key in self.injected else 'full'
        else:
            mode = 'full'
        self.injected[cache_key] = version_sig
        root = Path(team['workspace']).resolve()
        out = identity | {
            'profile': load_role_bundle(root, identity['role']),
            'team_rules': load_team_rules(root),
            'has_ai': _detect_has_ai(root, paths, identity.get('worktree_raw', '')),
            'mode': mode,
        }
        if cli_delivery:
            out['cli_delivery'] = cli_delivery
        return out

    def acp_context(self, team, member, session_id, event='prompt', paths=None):
        if not team or is_non_structured(team):
            return {}
        team_id = team['id']
        event = event if event in ('startup', 'prompt', 'refresh') else 'prompt'
        with self.store.connect() as db:
            db.execute('''INSERT INTO project_hook_events VALUES (?,?,?,?)
                ON CONFLICT(team_id,product) DO UPDATE SET last_seen=excluded.last_seen,event=excluded.event''',
                       (team_id, 'agy_acp', time.time(), event))
            identity = self.store.teams.member_identity(db, team, member)
            if not identity or 'role' not in identity:
                return {}
        cache_key = (team_id, 'agy_acp', str(session_id or member))
        version_sig = (member, identity['role_revision'], identity['name'])
        if event == 'prompt':
            if self.injected.get(cache_key) == version_sig:
                return {}
            mode = 'refresh' if cache_key in self.injected else 'full'
        else:
            mode = 'full'
        self.injected[cache_key] = version_sig
        workspace = team.get('workspace') or ''
        root = Path(workspace).resolve() if workspace and Path(workspace).is_dir() else None
        payload = identity | {
            'profile': load_role_bundle(root, identity['role']) if root else '',
            'team_rules': load_team_rules(root) if root else '',
            'has_ai': _detect_has_ai(root, paths or [], identity.get('worktree_raw', '')) if root else False,
            'mode': mode,
        }
        from project_agent import format_context
        return {
            'mode': mode,
            'role_revision': identity['role_revision'],
            'text': format_context(payload),
        }

    def change(self, team_id, action, port, force_project_codex_hooks=False, force_project_claude_hooks=False):
        if type(team_id) is not int or action not in ('install', 'sync', 'remove'):
            raise ValueError('请选择 Team 和操作。')
        installing = action in ('install', 'sync')
        syncing = action == 'sync'
        with self.store.connect() as db:
            team = self.store.teams.get(db, team_id)
            if team and is_non_structured(team):
                raise Conflict('无分工或单人 Team 不部署工作区 Hook。')
            if not team or not team['workspace']:
                raise Conflict('请先保存工作区。')
            root = Path(team['workspace'])
            if not root.is_dir() or root.resolve() != root:
                raise Conflict('工作区路径已移动或更改，请更新管理台。')
            previous = db.execute('SELECT * FROM project_deployments WHERE team_id=?', (team_id,)).fetchone()
            if action == 'install' and previous:
                return {'updated': True}
            if action == 'remove' and not previous:
                return {'updated': True}
            if db.execute('SELECT 1 FROM project_deployments WHERE workspace=? AND team_id<>?',
                          (str(root), team_id)).fetchone():
                raise Conflict('该目录已部署另一个 Team 的 Hook，请选择独立的工作树。')
            if previous:
                port = previous['port']
            saved_rows = {
                row['relative']: (row['before'], row['installed'])
                for row in db.execute('SELECT relative,before,installed FROM project_files WHERE team_id=?', (team_id,))
            }
            if installing:
                targets = discover_worktrees(root)
                target_prefixes = [item['relative'] for item in targets]
            else:
                prefixes = {''}
                for rel in saved_rows:
                    for managed in MANAGED_FILES:
                        if rel == managed:
                            prefixes.add('')
                        elif rel.endswith('/' + managed):
                            prefixes.add(rel[:-(len(managed) + 1)])
                target_prefixes = sorted(prefixes, key=lambda p: (0 if p == '' else 1, p.casefold()))

            written = []
            try:
                active_keys = set()
                for prefix in target_prefixes:
                    wt_root = (root / prefix) if prefix else root
                    if not wt_root.is_dir():
                        continue
                    wt_root = wt_root.resolve()
                    global_codex_dedupe = False
                    if installing and not force_project_codex_hooks:
                        ga = global_access_status(port)
                        expected_prefix = f'{port}:{HOOK_SCHEMA_VERSION}:'
                        obs_row = db.execute(
                            "SELECT event FROM project_hook_events WHERE team_id=0 AND product='codex_global'",
                        ).fetchone()
                        observed_global = bool(
                            obs_row
                            and isinstance(obs_row['event'], str)
                            and obs_row['event'].startswith(expected_prefix)
                        )
                        global_codex_dedupe = bool(
                            ga.get('codex_mcp')
                            and ga.get('codex_ticket_hook')
                            and ga.get('codex_steer_hook')
                            and observed_global
                        )
                    saved_wt_installed = {
                        rel[len(prefix) + 1:] if (prefix and rel.startswith(prefix + '/')) else rel: vals[1]
                        for rel, vals in saved_rows.items()
                        if (not prefix and '/' not in rel or rel in MANAGED_FILES)
                        or (prefix and rel.startswith(prefix + '/'))
                    }
                    saved_wt_before = {
                        rel[len(prefix) + 1:] if (prefix and rel.startswith(prefix + '/')) else rel: vals[0]
                        for rel, vals in saved_rows.items()
                        if (not prefix and '/' not in rel or rel in MANAGED_FILES)
                        or (prefix and rel.startswith(prefix + '/'))
                    }
                    changes = self.changes(
                        wt_root, team, port, installing,
                        allow_replace=(syncing or not installing),
                        dedupe_codex_global=global_codex_dedupe,
                        saved_installed=saved_wt_installed,
                        saved_before=saved_wt_before,
                    )
                    for path, before, after in changes:
                        relative = path.relative_to(root).as_posix()
                        active_keys.add(relative)
                        saved = saved_rows.get(relative)
                        if not installing and saved and before == saved[1]:
                            if saved[0] is None:
                                if after is None:
                                    after = None
                            elif path.name.endswith('.json'):
                                try:
                                    before_obj = read_json(saved[0])
                                    empty_key = (
                                        'mcpServers' if path.name == '.mcp.json'
                                        else 'hooks' if path.name in ('settings.local.json', 'hooks.json') and path.parent.name != '.agents'
                                        else None
                                    )
                                    if empty_key and before_obj.get(empty_key) == {}:
                                        before_obj = {k: v for k, v in before_obj.items() if k != empty_key}
                                    after_obj = read_json(after) if after is not None else {}
                                    if after_obj == before_obj:
                                        after = saved[0]
                                except ValueError:
                                    pass
                            else:
                                after = saved[0]
                        if before != after:
                            if (path.read_bytes() if path.is_file() else None) != before:
                                raise Conflict(f'文件在部署期间被修改：{path}')
                            write_file(path, after)
                            written.append((path, before, after))
                        if installing:
                            if saved is not None:
                                db.execute('UPDATE project_files SET installed=? WHERE team_id=? AND relative=?',
                                           (after, team_id, relative))
                            elif before != after or after is not None:
                                db.execute('INSERT INTO project_files VALUES (?,?,?,?)',
                                           (team_id, relative, before, after))
                # Re-verify Team lifecycle and workspace atomically before committing deployment rows.
                live_team = db.execute(
                    'SELECT archived, mode, workspace FROM teams WHERE id=?',
                    (team_id,),
                ).fetchone()
                if not live_team or live_team['archived']:
                    raise Conflict('Team 已在部署期间归档，已回滚工作区变更。')
                if installing and (is_non_structured(live_team) or live_team['workspace'] != str(root)):
                    raise Conflict('Team 工作区或模式已在部署期间变更，已回滚工作区变更。')
                if installing:
                    if syncing:
                        for old_rel in set(saved_rows) - active_keys:
                            if not (root / old_rel).exists():
                                db.execute('DELETE FROM project_files WHERE team_id=? AND relative=?',
                                           (team_id, old_rel))
                    db.execute('INSERT OR IGNORE INTO project_deployments VALUES (?,?,?)',
                               (team_id, str(root), port))
                    sync_git_exclude(root, True)
                else:
                    db.execute('DELETE FROM project_deployments WHERE team_id=?', (team_id,))
                    db.execute('DELETE FROM project_hook_events WHERE team_id=?', (team_id,))
                    db.execute('DELETE FROM project_files WHERE team_id=?', (team_id,))
                    sync_git_exclude(root, False)
                db.commit()
            except (OSError, ValueError, sqlite3.Error):
                db.rollback()
                for path, before, after in reversed(written):
                    if (path.read_bytes() if path.is_file() else None) == after:
                        write_file(path, before)
                raise
        return {'updated': True}

    def changes(
        self,
        root,
        team,
        port,
        installing,
        allow_replace=False,
        dedupe_codex_global=False,
        dedupe_claude_global=False,
        saved_installed=None,
        saved_before=None,
    ):
        if installing:
            windowless_py = windowless_python_executable()
            codex_hook_py = console_python_executable()
        else:
            windowless_py = try_windowless_python_executable() or sys.executable
            codex_hook_py = try_console_python_executable() or sys.executable
        allowed = allowed_hub_executables()
        launch = [windowless_py, str(AGENT), 'mcp', str(port)]
        hook_for = lambda py_exe, name: command([py_exe, str(AGENT), 'hook', name, str(team['id']), str(port)])
        saved_installed = saved_installed or {}
        saved_before = saved_before or {}
        current = {}
        for relative in MANAGED_FILES:
            path = project_file(root, relative)
            current[relative] = path.read_bytes() if path.is_file() else None
        profile = read_json(current[PROFILE])
        if profile and profile.get('team_id') != team['id']:
            raise Conflict(f'该工作树已配置另一个 Team：{root}')
        new = {PROFILE: encode_json({
            'team_id': team['id'], 'port': port, 'version': HOOK_SCHEMA_VERSION
        }) if installing else None}
        codex_events = {
            'SessionStart': 'startup|resume|compact|clear|fork',
            'UserPromptSubmit': None,
        }
        codex_deduped_events = {
            'PreToolUse': '^mcp__team_hub__team_(send|members|whoami)$',
            'PostToolUse': '.*',
            'Stop': None,
        }
        if not dedupe_codex_global:
            codex_events = codex_events | codex_deduped_events
        for path, product, events, hook_py, owner_cmds in (
            ('.claude/settings.local.json', 'claude', {
                'SessionStart': 'startup|resume|compact|clear|fork',
                'UserPromptSubmit': None,
            }, windowless_py, allowed),
            ('.codex/hooks.json', 'codex', codex_events, codex_hook_py, (codex_hook_py,) if installing else allowed),
        ):
            runner = hook_for(hook_py, product)
            if path == '.codex/hooks.json' and installing and hooks_file_semantically_matches(
                current[path],
                events,
                runner,
                product,
                team['id'],
                port,
                expected_command=owner_cmds,
                forbidden_events=codex_deduped_events.keys() if dedupe_codex_global else None,
            ):
                new[path] = current[path]
                continue
            settings = read_json(current[path])
            owned_cmds = set()
            if allow_replace and saved_installed.get(path) is not None and current[path] == saved_installed.get(path):
                diff_cmds = _hook_commands_from_json(saved_installed.get(path)) - _hook_commands_from_json(saved_before.get(path))
                owned_cmds = {
                    c for c in diff_cmds
                    if is_exact_hub_hook_command(c, AGENT, product, team['id'], port=port, expected_command=owner_cmds)
                }
            register_hooks(
                settings,
                events,
                runner,
                installing,
                product=product,
                team_id=team['id'],
                port=port,
                expected_command=owner_cmds,
                owned_commands=owned_cmds,
            )
            if path == '.claude/settings.local.json':
                register_http_hooks(
                    settings,
                    CLAUDE_HTTP_HOOK_EVENTS,
                    port,
                    str(team['id']),
                    installing=installing,
                )
            if path == '.codex/hooks.json' and installing and dedupe_codex_global:
                register_hooks(
                    settings,
                    codex_deduped_events,
                    runner,
                    False,
                    product=product,
                    team_id=team['id'],
                    port=port,
                    expected_command=owner_cmds,
                    owned_commands=owned_cmds,
                )
            new[path] = encode_json(settings) if settings else None
        path = '.agents/hooks.json'
        settings = read_json(current[path])
        ag_handler = [{'type': 'command', 'command': hook_for(windowless_py, 'antigravity'), 'timeout': 4}]
        managed = {'SessionStart': ag_handler, 'PreInvocation': ag_handler}
        if 'team-hub' in settings:
            existing_ag = settings['team-hub']
            ag_cmds = [
                h.get('command') for group in (existing_ag.values() if isinstance(existing_ag, dict) else [])
                for h in (group if isinstance(group, list) else []) if isinstance(h, dict)
            ]
            for c in ag_cmds:
                assert_safe_hub_hook_command(c, AGENT, 'antigravity', team['id'], port=port, expected_command=allowed)
            if existing_ag != managed:
                exact_owner = (
                    isinstance(existing_ag, dict)
                    and set(existing_ag.keys()) <= {'SessionStart', 'PreInvocation'}
                    and bool(ag_cmds)
                    and all(
                        is_exact_hub_hook_command(
                            c, AGENT, 'antigravity', team['id'], port=port, expected_command=allowed,
                        )
                        for c in ag_cmds
                    )
                    and all(
                        set(h.keys()) <= {'type', 'command', 'timeout'}
                        for group in existing_ag.values() if isinstance(group, list)
                        for h in group if isinstance(h, dict)
                    )
                )
                snapshot_match = bool(
                    allow_replace and saved_installed.get(path) is not None and current[path] == saved_installed.get(path)
                )
                if not (exact_owner or snapshot_match):
                    raise Conflict(f'Antigravity 已有同名 Hook 或配置段已被修改：{root}')
        if installing:
            settings['team-hub'] = managed
        else:
            settings.pop('team-hub', None)
        new[path] = encode_json(settings) if settings else None
        settings = read_json(current[CLAUDE_PROJECT])
        servers = settings.setdefault('mcpServers', {})
        desktop = SOURCE / 'probes' / 'desktop_inbox.py'
        managed = {'type': 'stdio', 'command': windowless_py, 'args': [str(desktop), str(port)]}
        if 'team-hub' in servers:
            existing_mcp = servers['team-hub']
            assert_safe_hub_mcp_entry(
                existing_mcp,
                desktop,
                expected_args_tail=[str(port)],
                expected_command=allowed,
            )
            if existing_mcp != managed:
                is_exact = is_exact_hub_mcp_entry(
                    existing_mcp,
                    desktop,
                    expected_args_tail=[str(port)],
                    expected_command=allowed,
                )
                snapshot_match = bool(
                    allow_replace and saved_installed.get(CLAUDE_PROJECT) is not None
                    and current[CLAUDE_PROJECT] == saved_installed.get(CLAUDE_PROJECT)
                )
                if not (is_exact or snapshot_match):
                    raise Conflict(f'Claude Code 已有同名 MCP 服务或配置段已被修改：{root}')
        if installing:
            existing = any(key != 'team-hub' and isinstance(value, dict) and port == 58767
                           and len(value.get('args', [])) == 1
                           and Path(value['args'][0]) == desktop
                           for key, value in servers.items())
            if not existing:
                servers['team-hub'] = managed
        else:
            servers.pop('team-hub', None)
        if not servers:
            settings.pop('mcpServers', None)
        new[CLAUDE_PROJECT] = encode_json(settings) if settings else None
        new[CODEX_CONFIG] = mcp_config(
            current[CODEX_CONFIG],
            launch,
            installing,
            allow_replace=allow_replace,
            saved_installed=saved_installed.get(CODEX_CONFIG),
            expected_commands=allowed,
        )
        return [(project_file(root, path), current[path], new[path]) for path in MANAGED_FILES]
