"""User-level cross-project client access (~/.claude.json, ~/.codex/*) and dynamic client launch descriptors."""

import sys
import tomllib
from pathlib import Path

from server.config_utils import (
    AGENT,
    CLAUDE_HTTP_HOOK_EVENTS,
    SOURCE,
    allowed_hub_executables,
    assert_safe_hub_mcp_entry,
    claude_http_hook_url,
    command,
    console_python_executable,
    encode_json,
    hooks_file_semantically_matches,
    http_hooks_file_semantically_matches,
    is_exact_hub_hook_command,
    is_exact_hub_http_hook,
    is_exact_hub_http_hook_group,
    is_exact_hub_mcp_entry,
    mcp_config,
    read_json,
    register_hooks,
    register_http_hooks,
    try_console_python_executable,
    try_windowless_python_executable,
    windowless_python_executable,
    write_file,
)
from teams import Conflict


CODEX_GLOBAL_HOOK_EVENTS = {
    'PreToolUse': '^mcp__team_hub__team_(send|members|whoami)$',
    'PostToolUse': '.*',
    'Stop': None,
}


def _backup_once(path):
    if not path.is_file():
        return
    bak = path.with_name(path.name + '.before-team-hub.bak')
    if not bak.exists():
        try:
            bak.write_bytes(path.read_bytes())
        except OSError:
            pass


def acp_mcp_descriptor(port, route, *, python_exe=None):
    return {
        'name': 'team-hub',
        'type': 'stdio',
        'command': python_exe if python_exe is not None else windowless_python_executable(),
        'args': [str(AGENT), 'route-mcp', str(port)],
        'env': {'TEAM_HUB_ROUTE': route},
    }


def agy_cli_wait_command(port, route, *, python_exe=None):
    exe = python_exe if python_exe is not None else console_python_executable()
    return command([exe, str(AGENT), 'wait-inbox', str(port), route])


def _expected_global_entries(port, *, installing=True):
    desktop = SOURCE / 'probes' / 'desktop_inbox.py'
    if installing:
        mcp_py = windowless_python_executable()
        hook_py = console_python_executable()
    else:
        mcp_py = try_windowless_python_executable() or sys.executable
        hook_py = try_console_python_executable() or sys.executable
    claude_entry = {'type': 'stdio', 'command': mcp_py, 'args': [str(desktop), str(port)]}
    codex_launch = [mcp_py, str(AGENT), 'mcp', str(port)]
    codex_hook_cmd = command([hook_py, str(AGENT), 'hook', 'codex', 'global', str(port)])
    return claude_entry, codex_launch, codex_hook_cmd


def global_access_status(port=58767, home_dir=None):
    try:
        home = Path(home_dir) if home_dir is not None else Path.home()
    except RuntimeError:
        return {
            'claude_mcp': False,
            'claude_mcp_preferred': False,
            'claude_steer_hook': False,
            'codex_mcp': False,
            'codex_mcp_preferred': False,
            'codex_ticket_hook': False,
            'codex_steer_hook': False,
            'antigravity_plugin': False,
            'any_configured': False,
            'using_preferred_python': False,
            'ready': False,
        }

    desktop = SOURCE / 'probes' / 'desktop_inbox.py'
    allowed = allowed_hub_executables()
    preferred_mcp_py = try_windowless_python_executable()
    preferred_hook_py = try_console_python_executable()

    claude_path = home / '.claude.json'
    claude_mcp = False
    claude_mcp_owned = False
    claude_mcp_preferred = False
    if claude_path.is_file():
        try:
            data = read_json(claude_path.read_bytes())
            servers = data.get('mcpServers') or {}
            entry = servers.get('team-hub')
            claude_mcp_owned = is_exact_hub_mcp_entry(
                entry, desktop, expected_args_tail=[str(port)], expected_command=allowed, allow_missing=True,
            )
            claude_mcp = is_exact_hub_mcp_entry(
                entry, desktop, expected_args_tail=[str(port)], expected_command=allowed, allow_missing=False,
            )
            claude_mcp_preferred = bool(
                preferred_mcp_py
                and is_exact_hub_mcp_entry(
                    entry, desktop, expected_args_tail=[str(port)], expected_command=preferred_mcp_py, allow_missing=False,
                )
            )
        except (OSError, ValueError):
            pass

    claude_settings_path = home / '.claude' / 'settings.json'
    claude_steer_hook = False
    claude_steer_hook_owned = False
    if claude_settings_path.is_file():
        try:
            cs_data = read_json(claude_settings_path.read_bytes())
            cs_hooks = cs_data.get('hooks') if isinstance(cs_data.get('hooks'), dict) else {}
            expected_claude_url = claude_http_hook_url(port, 'global')

            def _has_claude_http_ready(event_name, expected_matcher):
                groups = cs_hooks.get(event_name)
                if not isinstance(groups, list):
                    return False
                return any(
                    is_exact_hub_http_hook_group(g, expected_claude_url, expected_matcher, require_auth=True)
                    for g in groups
                )

            def _has_claude_http_owned(event_name):
                groups = cs_hooks.get(event_name)
                if not isinstance(groups, list):
                    return False
                return any(
                    isinstance(g, dict)
                    and isinstance(g.get('hooks'), list)
                    and len(g['hooks']) == 1
                    and is_exact_hub_http_hook(g['hooks'][0], expected_claude_url, require_auth=False)
                    for g in groups
                )

            has_post_ready = _has_claude_http_ready('PostToolUse', '.*')
            has_stop_ready = _has_claude_http_ready('Stop', None)
            claude_steer_hook_owned = bool(_has_claude_http_owned('PostToolUse') or _has_claude_http_owned('Stop'))
            claude_steer_hook = bool(has_post_ready and has_stop_ready)
        except (OSError, ValueError):
            pass

    codex_cfg_path = home / '.codex' / 'config.toml'
    codex_mcp = False
    codex_mcp_owned = False
    codex_mcp_preferred = False
    if codex_cfg_path.is_file():
        try:
            parsed = tomllib.loads(codex_cfg_path.read_text(encoding='utf-8-sig'))
            entry = (parsed.get('mcp_servers') or {}).get('team_hub')
            codex_mcp_owned = is_exact_hub_mcp_entry(
                entry, AGENT, expected_args_tail=['mcp', str(port)], expected_command=allowed, allow_missing=True,
            )
            codex_mcp = is_exact_hub_mcp_entry(
                entry, AGENT, expected_args_tail=['mcp', str(port)], expected_command=allowed, allow_missing=False,
            )
            codex_mcp_preferred = bool(
                preferred_mcp_py
                and is_exact_hub_mcp_entry(
                    entry, AGENT, expected_args_tail=['mcp', str(port)], expected_command=preferred_mcp_py, allow_missing=False,
                )
            )
        except (OSError, ValueError):
            pass

    codex_hooks_path = home / '.codex' / 'hooks.json'
    codex_ticket_hook = False
    codex_steer_hook = False
    codex_ticket_hook_owned = False
    codex_steer_hook_owned = False
    if codex_hooks_path.is_file():
        try:
            hdata = read_json(codex_hooks_path.read_bytes())
            hooks_map = hdata.get('hooks') or {}

            def _has_cmd(event_name, expected_matcher, expected_exec, *, allow_missing):
                if expected_exec is None:
                    return False
                groups = hooks_map.get(event_name) or []
                return any(
                    isinstance(g, dict)
                    and len(g.get('hooks', [])) == 1
                    and isinstance(g['hooks'][0], dict)
                    and is_exact_hub_hook_command(
                        g['hooks'][0].get('command'),
                        AGENT,
                        'codex',
                        'global',
                        port=port,
                        expected_command=expected_exec,
                        allow_missing=allow_missing,
                    )
                    and (expected_matcher is None or g.get('matcher') == expected_matcher)
                    for g in groups
                )

            codex_ticket_hook_owned = _has_cmd(
                'PreToolUse', '^mcp__team_hub__team_(send|members|whoami)$', allowed, allow_missing=True,
            )
            codex_steer_hook_owned = (
                _has_cmd('PostToolUse', '.*', allowed, allow_missing=True)
                or _has_cmd('Stop', None, allowed, allow_missing=True)
            )
            codex_ticket_hook = _has_cmd(
                'PreToolUse', '^mcp__team_hub__team_(send|members|whoami)$', preferred_hook_py, allow_missing=False,
            )
            codex_steer_hook = (
                _has_cmd('PostToolUse', '.*', preferred_hook_py, allow_missing=False)
                and _has_cmd('Stop', None, preferred_hook_py, allow_missing=False)
            )
        except (OSError, ValueError):
            pass

    ag_plugin = home / '.gemini' / 'config' / 'plugins' / 'mcp-aux-relay-plugin' / 'plugin.json'
    any_configured = bool(
        claude_mcp_owned or claude_steer_hook_owned or codex_mcp_owned or codex_ticket_hook_owned or codex_steer_hook_owned
    )
    using_preferred_python = bool(
        claude_mcp_preferred and codex_mcp_preferred and codex_ticket_hook and codex_steer_hook
    )
    return {
        'claude_mcp': claude_mcp,
        'claude_mcp_preferred': claude_mcp_preferred,
        'claude_steer_hook': claude_steer_hook,
        'codex_mcp': codex_mcp,
        'codex_mcp_preferred': codex_mcp_preferred,
        'codex_ticket_hook': codex_ticket_hook,
        'codex_steer_hook': codex_steer_hook,
        'antigravity_plugin': ag_plugin.is_file(),
        'any_configured': any_configured,
        'using_preferred_python': using_preferred_python,
        'ready': bool(
            claude_mcp and claude_steer_hook and codex_mcp and codex_ticket_hook and codex_steer_hook and using_preferred_python
        ),
    }


def configure_global_access(action, port=58767, home_dir=None):
    if action not in ('install', 'remove'):
        raise ValueError('请选择有效的全局接入操作。')
    installing = action == 'install'
    home = Path(home_dir) if home_dir is not None else Path.home()
    claude_entry, codex_launch, codex_hook_cmd = _expected_global_entries(port, installing=installing)
    allowed = allowed_hub_executables()
    desktop = SOURCE / 'probes' / 'desktop_inbox.py'

    # 1. Claude user-level ~/.claude.json (MCP only, zero hooks)
    claude_path = home / '.claude.json'
    claude_raw = claude_path.read_bytes() if claude_path.is_file() else None
    claude_data = read_json(claude_raw)
    servers = claude_data.setdefault('mcpServers', {})
    if 'team-hub' in servers:
        existing_mcp = servers['team-hub']
        assert_safe_hub_mcp_entry(
            existing_mcp,
            desktop,
            expected_args_tail=[str(port)],
            expected_command=allowed,
        )
        if existing_mcp != claude_entry:
            is_hub = is_exact_hub_mcp_entry(
                existing_mcp,
                desktop,
                expected_args_tail=[str(port)],
                expected_command=allowed,
            )
            if not is_hub:
                raise Conflict('用户级 ~/.claude.json 已有其他同名 team-hub MCP 配置，请先检查。')
    if installing:
        servers['team-hub'] = claude_entry
    else:
        servers.pop('team-hub', None)
    claude_after = encode_json(claude_data) if (claude_raw is not None or installing) else None

    # 1b. Claude user-level ~/.claude/settings.json (local HTTP Hooks for mid-turn steer + Stop catch-all)
    claude_settings_path = home / '.claude' / 'settings.json'
    claude_settings_raw = claude_settings_path.read_bytes() if claude_settings_path.is_file() else None
    if installing and http_hooks_file_semantically_matches(
        claude_settings_raw,
        CLAUDE_HTTP_HOOK_EVENTS,
        port,
        'global',
    ):
        claude_settings_after = claude_settings_raw
    else:
        claude_settings_data = read_json(claude_settings_raw)
        mutated = register_http_hooks(
            claude_settings_data,
            CLAUDE_HTTP_HOOK_EVENTS,
            port,
            'global',
            installing,
        )
        if claude_settings_raw is None and not installing:
            claude_settings_after = None
        elif not installing and not mutated:
            # Preserve unmanaged pre-existing ~/.claude/settings.json verbatim (including empty {} / {"hooks": {}}).
            claude_settings_after = claude_settings_raw
        elif claude_settings_raw is not None and not installing and not claude_settings_data:
            bak_path = claude_settings_path.with_name(claude_settings_path.name + '.before-team-hub.bak')
            if bak_path.is_file():
                try:
                    bak_raw = bak_path.read_bytes()
                    bak_obj = read_json(bak_raw)
                    bak_clean = {k: v for k, v in bak_obj.items() if not (k == 'hooks' and v == {})}
                    claude_settings_after = bak_raw if not bak_clean else encode_json({})
                except (OSError, ValueError):
                    claude_settings_after = encode_json({})
            else:
                claude_settings_after = None
        elif claude_settings_raw is not None and read_json(claude_settings_raw) == claude_settings_data:
            claude_settings_after = claude_settings_raw
        else:
            claude_settings_after = encode_json(claude_settings_data) if claude_settings_data else None

    # 2. Codex user-level ~/.codex/config.toml (MCP only)
    codex_cfg_path = home / '.codex' / 'config.toml'
    codex_cfg_raw = codex_cfg_path.read_bytes() if codex_cfg_path.is_file() else None
    codex_cfg_after = mcp_config(
        codex_cfg_raw,
        codex_launch,
        installing,
        allow_replace=True,
        expected_commands=allowed,
    )

    # 3. Codex user-level ~/.codex/hooks.json (keeps console python.exe; byte-passthrough if already semantically matching)
    codex_hooks_path = home / '.codex' / 'hooks.json'
    codex_hooks_raw = codex_hooks_path.read_bytes() if codex_hooks_path.is_file() else None
    codex_hook_owner_cmds = (console_python_executable(),) if installing else allowed
    if installing and hooks_file_semantically_matches(
        codex_hooks_raw,
        CODEX_GLOBAL_HOOK_EVENTS,
        codex_hook_cmd,
        'codex',
        'global',
        port,
        expected_command=codex_hook_owner_cmds,
    ):
        codex_hooks_after = codex_hooks_raw
    else:
        codex_hooks_data = read_json(codex_hooks_raw)
        register_hooks(
            codex_hooks_data,
            CODEX_GLOBAL_HOOK_EVENTS,
            codex_hook_cmd,
            installing,
            product='codex',
            team_id='global',
            port=port,
            expected_command=codex_hook_owner_cmds,
        )
        codex_hooks_after = encode_json(codex_hooks_data) if codex_hooks_data else None

    plan = [
        (claude_path, claude_raw, claude_after),
        (claude_settings_path, claude_settings_raw, claude_settings_after),
        (codex_cfg_path, codex_cfg_raw, codex_cfg_after),
        (codex_hooks_path, codex_hooks_raw, codex_hooks_after),
    ]
    written = []
    try:
        for path, before, after in plan:
            if before != after:
                _backup_once(path)
                write_file(path, after)
                written.append((path, before, after))
    except (OSError, ValueError):
        for path, before, after in reversed(written):
            if (path.read_bytes() if path.is_file() else None) == after:
                write_file(path, before)
        raise

    return {'updated': True, 'global_access': global_access_status(port, home_dir=home)}
