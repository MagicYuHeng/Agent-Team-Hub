"""Shared leaf utilities for repository root anchoring, atomic file writes, and Hook/MCP config encoding."""

import json
import os
import shlex
import subprocess
import sys
import tomllib
import uuid
from pathlib import Path

from teams import Conflict


REPO_ROOT = Path(__file__).resolve().parent.parent
SOURCE = REPO_ROOT
AGENT = REPO_ROOT / 'project_agent.py'
CODEX_BLOCK = ('# BEGIN Team Hub project MCP', '# END Team Hub project MCP')
NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


def _is_truthy_env(name):
    return os.environ.get(name, '').strip().lower() in ('1', 'true', 'yes', 'on')


def _norm_win_path(path_value):
    return os.path.normcase(os.path.normpath(str(path_value)))


def _is_safe_windows_target(candidate, expected_name, anchor_exe, *, allow_missing):
    if os.name != 'nt':
        return False
    if not candidate.is_absolute() or not anchor_exe.is_absolute():
        return False
    if candidate.name.lower() != expected_name.lower():
        return False
    if _norm_win_path(candidate.parent) != _norm_win_path(anchor_exe.parent):
        return False
    if os.path.islink(candidate):
        if not candidate.exists():
            return False
        try:
            resolved_cand = candidate.resolve()
            resolved_anchor = anchor_exe.resolve()
        except OSError:
            return False
        return (
            resolved_cand.name.lower() == expected_name.lower()
            and _norm_win_path(resolved_cand.parent) == _norm_win_path(resolved_anchor.parent)
        )
    if not os.path.lexists(candidate):
        return bool(allow_missing)
    return candidate.is_file()


def try_console_python_executable(python_exe=None):
    """Return a safe console Python executable, or None if running under pythonw.exe without a valid sibling python.exe."""
    exe = str(python_exe or sys.executable)
    if os.name != 'nt':
        return exe
    exe_path = Path(exe)
    if not exe_path.is_absolute():
        return exe
    if exe_path.name.lower() == 'pythonw.exe':
        sibling = exe_path.with_name('python.exe')
        if _is_safe_windows_target(sibling, 'python.exe', exe_path, allow_missing=False):
            return str(sibling)
        return None
    return str(exe_path)


def console_python_executable(python_exe=None):
    resolved = try_console_python_executable(python_exe)
    if resolved is None:
        raise Conflict(
            '当前运行在无控制台 pythonw.exe 下且同目录缺少合法 python.exe，无法生成控制台命令或回退到 python.exe；请改用 python.exe 启动 Team Hub。'
        )
    return resolved


def try_windowless_python_executable(python_exe=None):
    """Non-raising preferred windowless executable lookup for read-only status probes."""
    exe = str(python_exe or sys.executable)
    if _is_truthy_env('TEAM_HUB_NO_PYTHONW'):
        return try_console_python_executable(exe)
    if os.name != 'nt':
        return exe
    exe_path = Path(exe)
    if not exe_path.is_absolute() or exe_path.name.lower() not in ('python.exe', 'pythonw.exe'):
        return exe
    if exe_path.name.lower() == 'pythonw.exe':
        return str(exe_path) if _is_safe_windows_target(exe_path, 'pythonw.exe', exe_path, allow_missing=False) else None
    sibling = exe_path.with_name('pythonw.exe')
    if _is_safe_windows_target(sibling, 'pythonw.exe', exe_path, allow_missing=False):
        return str(sibling)
    return str(exe_path)


def windowless_python_executable(python_exe=None):
    exe = str(python_exe or sys.executable)
    if _is_truthy_env('TEAM_HUB_NO_PYTHONW'):
        return console_python_executable(exe)
    resolved = try_windowless_python_executable(exe)
    return resolved if resolved is not None else exe


def allowed_hub_executables(python_exe=None):
    """Canonical Hub-owned executable paths for this interpreter directory (allows cleanup even if pythonw.exe was removed)."""
    exe = str(python_exe or sys.executable)
    if os.name != 'nt':
        return (exe,)
    exe_path = Path(exe)
    if not exe_path.is_absolute() or exe_path.name.lower() not in ('python.exe', 'pythonw.exe'):
        return (exe,)
    return (str(exe_path.with_name('python.exe')), str(exe_path.with_name('pythonw.exe')))


def _same_script_path(raw_arg, expected_script):
    if not isinstance(raw_arg, str) or not raw_arg.strip():
        return False
    try:
        raw_path = Path(raw_arg)
        exp_path = Path(expected_script)
        if not raw_path.is_absolute() or not exp_path.is_absolute():
            return False
        return raw_path.resolve() == exp_path.resolve()
    except OSError:
        return False


def _same_executable_path(raw_cmd, expected_cmd, anchor_exe=None, *, allow_missing=True):
    if not isinstance(raw_cmd, str) or not raw_cmd.strip():
        return False
    try:
        raw_path = Path(raw_cmd)
        exp_path = Path(expected_cmd)
        if not raw_path.is_absolute() or not exp_path.is_absolute():
            return False
        if os.name != 'nt':
            if raw_cmd == expected_cmd:
                return True
            return raw_path.resolve() == exp_path.resolve()
        if _norm_win_path(raw_path) != _norm_win_path(exp_path):
            return False
        anchor = Path(anchor_exe or sys.executable)
        if (
            exp_path.name.lower() in ('python.exe', 'pythonw.exe')
            and anchor.is_absolute()
            and _norm_win_path(exp_path.parent) == _norm_win_path(anchor.parent)
        ):
            return _is_safe_windows_target(raw_path, exp_path.name.lower(), anchor, allow_missing=allow_missing)
        if os.path.islink(raw_path) and not raw_path.exists():
            return False
        if not os.path.lexists(raw_path):
            return bool(allow_missing)
        return raw_path.is_file()
    except OSError:
        return False


def _iter_expected_commands(expected_command):
    if expected_command is None:
        return ()
    if isinstance(expected_command, str):
        return (expected_command,)
    if isinstance(expected_command, (tuple, list, set, frozenset)):
        return tuple(c for c in expected_command if isinstance(c, str) and c.strip())
    return ()


def _matches_expected_command(raw_cmd, expected_command, anchor_exe=None, *, allow_missing=True):
    candidates = _iter_expected_commands(expected_command)
    if not candidates:
        return False
    return any(
        _same_executable_path(raw_cmd, exp, anchor_exe=anchor_exe, allow_missing=allow_missing)
        for exp in candidates
    )


def _is_unsafe_windows_candidate_executable(raw_cmd, expected_command=None, anchor_exe=None):
    """Detect a Windows same-directory Hub Python candidate (python.exe/pythonw.exe) that is a dangling or escaping symlink."""
    if os.name != 'nt' or not isinstance(raw_cmd, str) or not raw_cmd.strip():
        return False
    try:
        raw_path = Path(raw_cmd)
        anchor = Path(anchor_exe or sys.executable)
        if not raw_path.is_absolute() or not anchor.is_absolute():
            return False
        norm_raw = _norm_win_path(raw_path)
        candidate_pool = list(allowed_hub_executables(str(anchor)))
        for exp in _iter_expected_commands(expected_command):
            if exp not in candidate_pool:
                candidate_pool.append(exp)
        for exp in candidate_pool:
            exp_path = Path(exp)
            if not exp_path.is_absolute():
                continue
            if _norm_win_path(exp_path) != norm_raw:
                continue
            if (
                exp_path.name.lower() in ('python.exe', 'pythonw.exe')
                and _norm_win_path(exp_path.parent) == _norm_win_path(anchor.parent)
            ):
                return not _is_safe_windows_target(raw_path, exp_path.name.lower(), anchor, allow_missing=True)
            if os.path.islink(raw_path) and not raw_path.exists():
                return True
        return False
    except OSError:
        return False


def assert_safe_hub_mcp_entry(entry, expected_script, expected_args_tail=None, expected_command=None, anchor_exe=None):
    if not isinstance(entry, dict):
        return
    args = entry.get('args')
    if not isinstance(args, list) or not args:
        return
    if not _same_script_path(args[0], expected_script):
        return
    if expected_args_tail is not None and list(args[1:]) != list(expected_args_tail):
        return
    if _is_unsafe_windows_candidate_executable(entry.get('command'), expected_command, anchor_exe=anchor_exe):
        raise Conflict('检测到指向外部或悬空符号链接的 Team Hub Python 入口，已拒绝修改配置。')


def assert_safe_hub_hook_command(cmd, expected_script, product, team_id, port=None, expected_command=None, anchor_exe=None):
    if not isinstance(cmd, str) or not cmd.strip():
        return
    try:
        tokens = shlex.split(cmd, posix=(os.name != 'nt'))
    except ValueError:
        return
    cleaned = [t.strip('"').strip("'") for t in tokens]
    if len(cleaned) != 6:
        return
    if not _same_script_path(cleaned[1], expected_script):
        return
    if cleaned[2:5] != ['hook', str(product), str(team_id)]:
        return
    if port is not None and cleaned[5] != str(port):
        return
    if _is_unsafe_windows_candidate_executable(cleaned[0], expected_command, anchor_exe=anchor_exe):
        raise Conflict('检测到指向外部或悬空符号链接的 Team Hub Hook 入口，已拒绝修改配置。')


def is_exact_hub_mcp_entry(
    entry,
    expected_script,
    expected_args_tail=None,
    expected_command=None,
    anchor_exe=None,
    *,
    allow_missing=True,
):
    """Verify an MCP server dict strictly belongs to this Team Hub checkout, executable, mode, and port."""
    if not isinstance(entry, dict):
        return False
    allowed_keys = {'type', 'command', 'args'}
    if any(k not in allowed_keys for k in entry):
        return False
    if 'type' in entry and entry.get('type') != 'stdio':
        return False
    if expected_command is not None and not _matches_expected_command(
        entry.get('command'),
        expected_command,
        anchor_exe=anchor_exe,
        allow_missing=allow_missing,
    ):
        return False
    args = entry.get('args')
    if not isinstance(args, list) or not args:
        return False
    if not _same_script_path(args[0], expected_script):
        return False
    if expected_args_tail is not None and list(args[1:]) != list(expected_args_tail):
        return False
    return True


def is_exact_hub_hook_command(
    cmd,
    expected_script,
    product,
    team_id,
    port=None,
    expected_command=None,
    anchor_exe=None,
    *,
    allow_missing=True,
):
    """Verify a hook command string strictly invokes this checkout's project_agent.py with exact executable/scope/port."""
    if not isinstance(cmd, str) or not cmd.strip():
        return False
    try:
        tokens = shlex.split(cmd, posix=(os.name != 'nt'))
    except ValueError:
        return False
    cleaned = [t.strip('"').strip("'") for t in tokens]
    if len(cleaned) != 6:
        return False
    if expected_command is not None and not _matches_expected_command(
        cleaned[0],
        expected_command,
        anchor_exe=anchor_exe,
        allow_missing=allow_missing,
    ):
        return False
    if not _same_script_path(cleaned[1], expected_script):
        return False
    if cleaned[2:5] != ['hook', str(product), str(team_id)]:
        return False
    if port is not None and cleaned[5] != str(port):
        return False
    return True


def write_file(path, content):
    if content is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f'.{path.name}.{uuid.uuid4().hex}.tmp')
    try:
        temporary.write_bytes(content)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def read_json(data):
    parsed = json.loads(data.decode('utf-8-sig')) if data else {}
    if not isinstance(parsed, dict):
        raise ValueError('项目配置应为 JSON 对象。')
    return parsed


def encode_json(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + '\n').encode('utf-8')


def command(args):
    if os.name == 'nt':
        # Use forward slashes so Windows Git Bash (used by Claude hooks), cmd, and PowerShell all run cleanly.
        normalized = [arg.replace('\\', '/') if isinstance(arg, str) else arg for arg in args]
        return subprocess.list2cmdline(normalized)
    return shlex.join(args)


def is_managed_hook(cmd, product, team_id, port=None, expected_script=AGENT, expected_command=None):
    return is_exact_hub_hook_command(
        cmd,
        expected_script,
        product,
        team_id,
        port=port,
        expected_command=expected_command,
    )


def hooks_file_semantically_matches(
    raw_bytes,
    events,
    runner,
    product,
    team_id,
    port,
    expected_command=None,
    expected_script=AGENT,
    forbidden_events=None,
    anchor_exe=None,
):
    """Return True when raw_bytes already encodes the exact managed Hook groups with no unsafe symlinks or stale entries."""
    if not raw_bytes:
        return False
    settings = read_json(raw_bytes)
    hooks = settings.get('hooks')
    if not isinstance(hooks, dict):
        return False
    all_events = set(events.keys()) | set(forbidden_events or ())
    for event in all_events:
        groups = hooks.get(event)
        if not isinstance(groups, list):
            continue
        for group in groups:
            if not isinstance(group, dict):
                continue
            for entry in (group.get('hooks') if isinstance(group.get('hooks'), list) else ()):
                if isinstance(entry, dict):
                    assert_safe_hub_hook_command(
                        entry.get('command'),
                        expected_script,
                        product,
                        team_id,
                        port=port,
                        expected_command=expected_command,
                        anchor_exe=anchor_exe,
                    )
    for event, match in events.items():
        groups = hooks.get(event)
        if not isinstance(groups, list):
            return False
        timeout = 2 if event in ('PostToolUse', 'Stop') else 4
        expected_group = {'hooks': [{'type': 'command', 'command': runner, 'timeout': timeout}]} | (
            {'matcher': match} if match else {}
        )
        hub_groups = []
        for group in groups:
            if not isinstance(group, dict):
                continue
            entries = group.get('hooks')
            if isinstance(entries, list) and len(entries) == 1 and isinstance(entries[0], dict):
                cmd = entries[0].get('command')
                if cmd == runner or is_exact_hub_hook_command(
                    cmd,
                    expected_script,
                    product,
                    team_id,
                    port=port,
                    expected_command=expected_command,
                    anchor_exe=anchor_exe,
                ):
                    hub_groups.append(group)
        if len(hub_groups) != 1 or hub_groups[0] != expected_group:
            return False
    for event in (forbidden_events or ()):
        groups = hooks.get(event)
        if not isinstance(groups, list):
            continue
        for group in groups:
            if not isinstance(group, dict):
                continue
            entries = group.get('hooks')
            if isinstance(entries, list) and len(entries) == 1 and isinstance(entries[0], dict):
                cmd = entries[0].get('command')
                if cmd == runner or is_exact_hub_hook_command(
                    cmd,
                    expected_script,
                    product,
                    team_id,
                    port=port,
                    expected_command=expected_command,
                    anchor_exe=anchor_exe,
                ):
                    return False
    return True


def register_hooks(
    settings,
    events,
    runner,
    installing,
    product=None,
    team_id=None,
    port=None,
    expected_script=AGENT,
    expected_command=None,
    owned_commands=None,
    anchor_exe=None,
):
    hooks = settings.get('hooks')
    if isinstance(hooks, dict) and product and team_id is not None:
        # Reject same-directory dangling/escaping symlink candidates BEFORE any runner/owned_commands shortcut.
        for event in events:
            groups = hooks.get(event)
            if not isinstance(groups, list):
                continue
            for group in groups:
                if not isinstance(group, dict):
                    continue
                for entry in (group.get('hooks') if isinstance(group.get('hooks'), list) else ()):
                    if isinstance(entry, dict):
                        assert_safe_hub_hook_command(
                            entry.get('command'),
                            expected_script,
                            product,
                            team_id,
                            port=port,
                            expected_command=expected_command,
                            anchor_exe=anchor_exe,
                        )
    hooks = settings.setdefault('hooks', {})
    owned = set(owned_commands or ())
    # When uninstalling or syncing, clean only events strictly owned by this checkout/port/executable or saved snapshot.
    for event, match in events.items():
        groups = hooks.get(event, [])
        groups = [group for group in groups if not (
            len(group.get('hooks', [])) == 1
            and (
                group['hooks'][0].get('command') == runner
                or (owned and group['hooks'][0].get('command') in owned)
                or (
                    product and team_id is not None
                    and is_exact_hub_hook_command(
                        group['hooks'][0].get('command'),
                        expected_script,
                        product,
                        team_id,
                        port=port,
                        expected_command=expected_command,
                        anchor_exe=anchor_exe,
                    )
                )
            )
        )]
        if installing:
            timeout = 2 if event in ('PostToolUse', 'Stop') else 4
            handler = {'type': 'command', 'command': runner, 'timeout': timeout}
            groups.append({'hooks': [handler]} | ({'matcher': match} if match else {}))
        if groups:
            hooks[event] = groups
        else:
            hooks.pop(event, None)
    if not hooks:
        settings.pop('hooks', None)


CLAUDE_HTTP_HOOK_EVENTS = {
    'PostToolUse': '.*',
    'Stop': None,
}


def claude_http_hook_url(port, scope='global'):
    return f'http://127.0.0.1:{port}/hook/claude/{scope}'


def claude_http_hook_handler(port, scope='global'):
    return {
        'type': 'http',
        'url': claude_http_hook_url(port, scope),
        'timeout': 2,
        'headers': {'Authorization': 'Bearer $TEAM_HUB_TOKEN'},
        'allowedEnvVars': ['TEAM_HUB_TOKEN'],
    }


def is_exact_hub_http_hook(entry, expected_url, *, require_auth=False):
    if not isinstance(entry, dict):
        return False
    if entry.get('type') != 'http' or entry.get('url') != expected_url:
        return False
    allowed_keys = {'type', 'url', 'timeout', 'headers', 'allowedEnvVars'}
    if any(k not in allowed_keys for k in entry):
        return False
    if 'timeout' in entry:
        timeout = entry.get('timeout')
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
            return False
    headers = entry.get('headers')
    if require_auth:
        if not isinstance(headers, dict) or headers != {'Authorization': 'Bearer $TEAM_HUB_TOKEN'}:
            return False
    elif 'headers' in entry and headers is not None:
        if not isinstance(headers, dict) or headers != {'Authorization': 'Bearer $TEAM_HUB_TOKEN'}:
            return False
    allowed_env = entry.get('allowedEnvVars')
    if require_auth:
        if not isinstance(allowed_env, list) or allowed_env != ['TEAM_HUB_TOKEN']:
            return False
    elif 'allowedEnvVars' in entry and allowed_env is not None:
        if not isinstance(allowed_env, list) or allowed_env != ['TEAM_HUB_TOKEN']:
            return False
    return True


def is_exact_hub_http_hook_group(group, expected_url, expected_matcher=None, *, require_auth=False):
    if not isinstance(group, dict):
        return False
    hooks_list = group.get('hooks')
    if not isinstance(hooks_list, list) or len(hooks_list) != 1:
        return False
    if not is_exact_hub_http_hook(hooks_list[0], expected_url, require_auth=require_auth):
        return False
    matcher = group.get('matcher')
    if expected_matcher is None:
        if require_auth:
            if 'matcher' in group and matcher not in (None, ''):
                return False
        elif matcher is not None and not isinstance(matcher, str):
            return False
        return True
    return isinstance(matcher, str) and matcher == expected_matcher


def http_hooks_file_semantically_matches(raw_bytes, events, port, scope, forbidden_events=None):
    """Return True when raw_bytes already contains exact managed Claude HTTP hook groups with no stale entries."""
    if not raw_bytes:
        return False
    try:
        settings = read_json(raw_bytes)
    except ValueError:
        return False
    hooks = settings.get('hooks')
    if not isinstance(hooks, dict):
        return False
    expected_url = claude_http_hook_url(port, scope)
    expected_handler = claude_http_hook_handler(port, scope)
    for event, match in events.items():
        groups = hooks.get(event)
        if not isinstance(groups, list):
            return False
        expected_group = {'hooks': [expected_handler]} | ({'matcher': match} if match else {})
        hub_groups = [
            g for g in groups
            if isinstance(g, dict)
            and isinstance(g.get('hooks'), list)
            and len(g['hooks']) == 1
            and is_exact_hub_http_hook(g['hooks'][0], expected_url, require_auth=False)
        ]
        if len(hub_groups) != 1 or hub_groups[0] != expected_group:
            return False
    for event in (forbidden_events or ()):
        groups = hooks.get(event)
        if not isinstance(groups, list):
            continue
        if any(
            isinstance(g, dict)
            and isinstance(g.get('hooks'), list)
            and len(g['hooks']) == 1
            and is_exact_hub_http_hook(g['hooks'][0], expected_url, require_auth=False)
            for g in groups
        ):
            return False
    return True


def register_http_hooks(settings, events, port, scope, installing):
    """Install or strictly remove only this Team Hub instance's exact Claude HTTP hook entries."""
    expected_url = claude_http_hook_url(port, scope)
    expected_handler = claude_http_hook_handler(port, scope)
    hooks = settings.get('hooks')
    if not isinstance(hooks, dict):
        if not installing:
            return False
        hooks = settings.setdefault('hooks', {})
    removed_any = False
    for event, match in events.items():
        groups = hooks.get(event, [])
        if not isinstance(groups, list):
            if not installing:
                continue
            groups = []
        kept = [
            group for group in groups
            if not (
                isinstance(group, dict)
                and isinstance(group.get('hooks'), list)
                and len(group['hooks']) == 1
                and is_exact_hub_http_hook(group['hooks'][0], expected_url, require_auth=False)
            )
        ]
        if len(kept) != len(groups):
            removed_any = True
        if installing:
            kept.append({'hooks': [dict(expected_handler)]} | ({'matcher': match} if match else {}))
        if kept:
            hooks[event] = kept
        else:
            hooks.pop(event, None)
    if not hooks:
        settings.pop('hooks', None)
    return removed_any or installing


def mcp_config(
    data,
    entry,
    installing,
    allow_replace=False,
    saved_installed=None,
    expected_commands=None,
    anchor_exe=None,
):
    original = data.decode('utf-8-sig') if data else ''
    start, end = CODEX_BLOCK
    if (start in original) != (end in original) or original.count(start) > 1 or original.count(end) > 1:
        raise Conflict('Codex 的 Team Hub 配置标记不完整，请检查 .codex/config.toml。')
    text = original
    block = (f'{start}\n[mcp_servers.team_hub]\n'
             f'command = {json.dumps(entry[0], ensure_ascii=False)}\n'
             f'args = {json.dumps(entry[1:], ensure_ascii=False)}\n{end}')
    owner_commands = expected_commands if expected_commands is not None else entry[0]
    if start in original:
        before, rest = original.split(start, 1)
        if end not in rest:
            raise Conflict('Codex 的 Team Hub 配置标记顺序有误。')
        inside, after = rest.split(end, 1)
        try:
            actual_parsed = tomllib.loads(inside)
        except ValueError:
            actual_parsed = None
        # Unsafe symlink check takes precedence over byte-identical, format-only, and saved snapshot shortcuts.
        if isinstance(actual_parsed, dict) and isinstance(actual_parsed.get('mcp_servers'), dict):
            existing_server = actual_parsed['mcp_servers'].get('team_hub')
            if isinstance(existing_server, dict):
                assert_safe_hub_mcp_entry(
                    existing_server,
                    entry[1],
                    expected_args_tail=entry[2:],
                    expected_command=owner_commands,
                    anchor_exe=anchor_exe,
                )
        if start + inside + end != block:
            expected_parsed = tomllib.loads(block)
            format_only_same = actual_parsed == expected_parsed
            exact_hub_owner = False
            if allow_replace and isinstance(actual_parsed, dict) and set(actual_parsed.keys()) == {'mcp_servers'}:
                servers = actual_parsed.get('mcp_servers')
                if isinstance(servers, dict) and set(servers.keys()) == {'team_hub'}:
                    exact_hub_owner = is_exact_hub_mcp_entry(
                        servers['team_hub'],
                        entry[1],
                        expected_args_tail=entry[2:],
                        expected_command=owner_commands,
                        anchor_exe=anchor_exe,
                    )
            snapshot_match = bool(allow_replace and saved_installed is not None and data == saved_installed)
            if not (format_only_same or exact_hub_owner or snapshot_match):
                raise Conflict('Codex 的 Team Hub 配置段已被修改，需先检查。')
        text = before + after.lstrip('\r\n')
    parsed = tomllib.loads(text)
    if installing:
        if 'team_hub' in parsed.get('mcp_servers', {}):
            raise Conflict('Codex 已经定义了名为 team_hub 的 MCP 服务。')
        text = text.rstrip() + ('\n\n' if text.strip() else '') + block + '\n'
        tomllib.loads(text)
    return text.encode('utf-8') if text.strip() else None
