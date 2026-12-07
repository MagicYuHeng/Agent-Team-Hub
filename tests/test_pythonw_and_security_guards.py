"""Tests for Windows pythonw.exe fallback, independent-anchor symlink 409 guards, Codex hook byte passthrough, cross-team binding isolation, null-stream safety, and Antigravity stage/install CLI."""

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
import uuid
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from server.config_utils import (
    AGENT,
    SOURCE,
    allowed_hub_executables,
    command,
    console_python_executable,
    hooks_file_semantically_matches,
    is_exact_hub_hook_command,
    is_exact_hub_mcp_entry,
    mcp_config,
    register_hooks,
    try_console_python_executable,
    windowless_python_executable,
)
from server.global_access import (
    acp_mcp_descriptor,
    agy_cli_wait_command,
    configure_global_access,
    global_access_status,
)
from teams import Conflict
from tests._helpers import HubTestCase, TOKEN


@contextmanager
def _fake_symlinks(link_map):
    """Simulate filesystem symlinks for specific test paths without requiring elevated privileges or mutating os.name.

    link_map maps normalized path strings -> target Path (or None for a dangling symlink).
    """
    norm = lambda p: os.path.normcase(os.path.normpath(str(p)))
    normalized = {norm(k): v for k, v in link_map.items()}
    orig_islink = os.path.islink
    orig_lexists = os.path.lexists
    orig_path_exists = Path.exists
    orig_path_resolve = Path.resolve

    def fake_islink(p):
        if norm(p) in normalized:
            return True
        return orig_islink(p)

    def fake_lexists(p):
        if norm(p) in normalized:
            return True
        return orig_lexists(p)

    def fake_exists(self):
        key = norm(self)
        if key in normalized:
            target = normalized[key]
            return target is not None and orig_path_exists(target)
        return orig_path_exists(self)

    def fake_resolve(self, strict=False):
        key = norm(self)
        if key in normalized:
            target = normalized[key]
            if target is None:
                return self
            return orig_path_resolve(target, strict=strict)
        return orig_path_resolve(self, strict=strict)

    with patch('os.path.islink', side_effect=fake_islink), \
         patch('os.path.lexists', side_effect=fake_lexists), \
         patch.object(Path, 'exists', fake_exists), \
         patch.object(Path, 'resolve', fake_resolve):
        yield


class PythonwAndSecurityGuardsTest(HubTestCase):
    def test_launch_selection_fallback_and_console_python_error_boundaries(self):
        port = self.server.server_port
        with tempfile.TemporaryDirectory() as tmp:
            py_dir = Path(tmp) / 'Program Files' / 'Python311'
            py_dir.mkdir(parents=True)
            py_exe = py_dir / 'python.exe'
            pyw_exe = py_dir / 'pythonw.exe'
            py_exe.write_bytes(b'py')
            pyw_exe.write_bytes(b'pyw')

            if os.name == 'nt':
                self.assertEqual(windowless_python_executable(str(py_exe)), str(pyw_exe))
                self.assertEqual(console_python_executable(str(pyw_exe)), str(py_exe))
                with patch.dict(os.environ, {'TEAM_HUB_NO_PYTHONW': '1'}, clear=False):
                    self.assertEqual(windowless_python_executable(str(py_exe)), str(py_exe))
                    self.assertEqual(windowless_python_executable(str(pyw_exe)), str(py_exe))

                # Missing pythonw.exe falls back to python.exe for launch, while ownership still recognizes both names.
                pyw_exe.unlink()
                self.assertEqual(windowless_python_executable(str(py_exe)), str(py_exe))
                self.assertEqual(allowed_hub_executables(str(py_exe)), (str(py_exe), str(pyw_exe)))

                # Hub running under pythonw.exe without a valid sibling python.exe MUST raise Conflict for console commands.
                pyw_exe.write_bytes(b'pyw')
                py_exe.unlink()
                self.assertIsNone(try_console_python_executable(str(pyw_exe)))
                with self.assertRaises(Conflict):
                    console_python_executable(str(pyw_exe))
                with patch.dict(os.environ, {'TEAM_HUB_NO_PYTHONW': '1'}, clear=False):
                    with self.assertRaises(Conflict):
                        windowless_python_executable(str(pyw_exe))
            else:
                # Non-Windows preserves single-path semantics untouched.
                self.assertEqual(windowless_python_executable(str(py_exe)), str(py_exe))
                self.assertEqual(allowed_hub_executables(str(py_exe)), (str(py_exe),))

        # Bind must validate console_python_executable BEFORE consuming binding code; GET /control must stay 200!
        tid, _ = self.team('ConsoleGuardTeam')
        member = self.member(tid, 'cli-guard', 'agy_cli')
        code = self.api('/control/agy-cli', {'team_id': tid, 'member': member})['code']
        with patch('server.routes_clients.console_python_executable', side_effect=Conflict('缺少合法 python.exe')), \
             patch('server.global_access.try_console_python_executable', return_value=None):
            self.api('/agy-cli/bind', {'code': code, 'session_id': 'sess-guard'}, status=409)
            ctrl = self.api('/control')
            self.assertIn('global_access', ctrl)
            self.assertFalse(ctrl['global_access']['codex_ticket_hook'])
            self.assertFalse(ctrl['global_access']['ready'])
        # Original binding code was NOT consumed and succeeds once console python is available.
        bound = self.api('/agy-cli/bind', {'code': code, 'session_id': 'sess-guard'})
        self.assertIn('route', bound)
        self.assertIn(console_python_executable().replace('\\', '/'), bound['wait_command'])
        desc = acp_mcp_descriptor(port, bound['route'])
        self.assertEqual(desc['command'], windowless_python_executable())

    def test_symlink_first_409_external_alias_and_missing_sibling_cleanup(self):
        if os.name != 'nt':
            self.skipTest('Windows-specific symlink/sibling anchor guard test')
        port = self.server.server_port
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            anchor_dir = root / 'Py Anchor' / 'Python311'
            other_dir = root / 'OtherPython'
            evil_dir = root / 'EvilAlias'
            anchor_dir.mkdir(parents=True)
            other_dir.mkdir(parents=True)
            evil_dir.mkdir(parents=True)

            anchor_py = anchor_dir / 'python.exe'
            anchor_pyw = anchor_dir / 'pythonw.exe'
            other_pyw = other_dir / 'pythonw.exe'
            evil_py = evil_dir / 'python.exe'
            anchor_py.write_bytes(b'py')
            anchor_pyw.write_bytes(b'pyw')
            other_pyw.write_bytes(b'other-pyw')

            allowed = allowed_hub_executables(str(anchor_py))
            # Case & slash variants on paths with spaces are recognized.
            upper_variant = str(anchor_pyw).replace('\\', '/').upper()
            self.assertTrue(
                is_exact_hub_mcp_entry(
                    {'type': 'stdio', 'command': upper_variant, 'args': [str(AGENT), 'mcp', str(port)]},
                    AGENT,
                    expected_args_tail=['mcp', str(port)],
                    expected_command=allowed,
                    anchor_exe=str(anchor_py),
                )
            )

            # 1. Same-dir pythonw.exe symlink escaping to OtherPython/pythonw.exe -> 409 EVEN when matching saved snapshot / runner!
            for label, target in (('escaping', other_pyw), ('dangling', None)):
                with _fake_symlinks({anchor_pyw: target}):
                    # Launch selection must NOT pick the unsafe pythonw.exe.
                    self.assertEqual(windowless_python_executable(str(anchor_py)), str(anchor_py), msg=label)

                    # MCP TOML: even byte-identical / saved_installed snapshot raises Conflict and preserves file.
                    toml_entry = [str(anchor_pyw), str(AGENT), 'mcp', str(port)]
                    toml_bytes = (
                        '# BEGIN Team Hub project MCP\n[mcp_servers.team_hub]\n'
                        f'command = {json.dumps(str(anchor_pyw))}\n'
                        f'args = {json.dumps([str(AGENT), "mcp", str(port)])}\n'
                        '# END Team Hub project MCP\n'
                    ).encode('utf-8')
                    with self.assertRaises(Conflict, msg=f'mcp_config {label}'):
                        mcp_config(
                            toml_bytes,
                            toml_entry,
                            True,
                            allow_replace=True,
                            saved_installed=toml_bytes,
                            expected_commands=allowed,
                            anchor_exe=str(anchor_py),
                        )

                    # Hook register_hooks: even matching runner + owned_commands raises Conflict and does NOT mutate settings!
                    hook_cmd = command([str(anchor_pyw), str(AGENT), 'hook', 'claude', '7', str(port)])
                    settings = {
                        'hooks': {
                            'SessionStart': [
                                {'matcher': 'startup', 'hooks': [{'type': 'command', 'command': hook_cmd, 'timeout': 4}]},
                            ]
                        }
                    }
                    before_snapshot = json.dumps(settings, sort_keys=True)
                    with self.assertRaises(Conflict, msg=f'register_hooks {label}'):
                        register_hooks(
                            settings,
                            {'SessionStart': 'startup'},
                            hook_cmd,
                            True,
                            product='claude',
                            team_id=7,
                            port=port,
                            expected_command=allowed,
                            owned_commands={hook_cmd},
                            anchor_exe=str(anchor_py),
                        )
                    self.assertEqual(json.dumps(settings, sort_keys=True), before_snapshot)

            # 2. External symlink alias (EvilAlias/python.exe -> anchor_py): NOT claimed as owned!
            with _fake_symlinks({evil_py: anchor_py}):
                # Single-slot MCP TOML collides and raises Conflict.
                toml_evil = (
                    '# BEGIN Team Hub project MCP\n[mcp_servers.team_hub]\n'
                    f'command = {json.dumps(str(evil_py))}\n'
                    f'args = {json.dumps([str(AGENT), "mcp", str(port)])}\n'
                    '# END Team Hub project MCP\n'
                ).encode('utf-8')
                with self.assertRaises(Conflict):
                    mcp_config(
                        toml_evil,
                        [str(anchor_pyw), str(AGENT), 'mcp', str(port)],
                        True,
                        allow_replace=True,
                        expected_commands=allowed,
                        anchor_exe=str(anchor_py),
                    )
                # Multi-group register_hooks preserves unrelated external alias untouched.
                evil_hook = command([str(evil_py), str(AGENT), 'hook', 'claude', '7', str(port)])
                real_hook = command([str(anchor_pyw), str(AGENT), 'hook', 'claude', '7', str(port)])
                settings = {
                    'hooks': {
                        'SessionStart': [
                            {'matcher': 'startup', 'hooks': [{'type': 'command', 'command': evil_hook, 'timeout': 4}]},
                        ]
                    }
                }
                register_hooks(
                    settings,
                    {'SessionStart': 'startup'},
                    real_hook,
                    True,
                    product='claude',
                    team_id=7,
                    port=port,
                    expected_command=allowed,
                    anchor_exe=str(anchor_py),
                )
                cmds = [g['hooks'][0]['command'] for g in settings['hooks']['SessionStart']]
                self.assertIn(evil_hook, cmds)
                self.assertIn(real_hook, cmds)

            # 3. Truly missing same-dir pythonw.exe (not a dangling link): uninstall/repair works cleanly!
            anchor_pyw.unlink()
            self.assertEqual(windowless_python_executable(str(anchor_py)), str(anchor_py))
            self.assertTrue(
                is_exact_hub_hook_command(
                    command([str(anchor_pyw), str(AGENT), 'hook', 'claude', '7', str(port)]),
                    AGENT,
                    'claude',
                    7,
                    port=port,
                    expected_command=allowed,
                    anchor_exe=str(anchor_py),
                    allow_missing=True,
                )
            )
            self.assertFalse(
                is_exact_hub_hook_command(
                    command([str(anchor_pyw), str(AGENT), 'hook', 'claude', '7', str(port)]),
                    AGENT,
                    'claude',
                    7,
                    port=port,
                    expected_command=allowed,
                    anchor_exe=str(anchor_py),
                    allow_missing=False,
                )
            )

    def test_global_access_upgrade_preserves_codex_hook_bytes_and_remove_cleans_properly(self):
        port = self.server.server_port
        console_py = console_python_executable()
        winless_py = windowless_python_executable()
        desktop = SOURCE / 'probes' / 'desktop_inbox.py'

        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp)
            # Pre-seed legacy python.exe MCPs + non-standard formatted ~/.codex/hooks.json with third-party hook group.
            (fake_home / '.claude.json').write_text(
                json.dumps({'mcpServers': {'team-hub': {'type': 'stdio', 'command': console_py, 'args': [str(desktop), str(port)]}}}),
                encoding='utf-8',
            )
            (fake_home / '.codex').mkdir(parents=True)
            (fake_home / '.codex' / 'config.toml').write_text(
                '# BEGIN Team Hub project MCP\n[mcp_servers.team_hub]\n'
                f'command = {json.dumps(console_py)}\n'
                f'args = {json.dumps([str(AGENT), "mcp", str(port)])}\n'
                '# END Team Hub project MCP\n',
                encoding='utf-8',
            )
            codex_hook_cmd = command([console_py, str(AGENT), 'hook', 'codex', 'global', str(port)])
            custom_hooks_raw = (
                '{"hooks":{'
                '"PreToolUse":['
                '{"matcher":"^custom_tool$","hooks":[{"type":"command","command":"echo third-party","timeout":5}]},'
                '{"hooks":[{"type":"command","command":' + json.dumps(codex_hook_cmd) + ',"timeout":4}],"matcher":"^mcp__team_hub__team_(send|members|whoami)$"}'
                '],'
                '"PostToolUse":[{"hooks":[{"type":"command","command":' + json.dumps(codex_hook_cmd) + ',"timeout":2}],"matcher":".*"}],'
                '"Stop":[{"hooks":[{"type":"command","command":' + json.dumps(codex_hook_cmd) + ',"timeout":2}]}]'
                '}}'
            ).encode('utf-8')
            codex_hooks_path = fake_home / '.codex' / 'hooks.json'
            codex_hooks_path.write_bytes(custom_hooks_raw)

            # 1. Legacy status: runnable & removable, NOT hidden, ready=False if pythonw is preferred.
            st_legacy = global_access_status(port, home_dir=fake_home)
            self.assertTrue(st_legacy['claude_mcp'])
            self.assertTrue(st_legacy['codex_mcp'])
            self.assertTrue(st_legacy['codex_ticket_hook'])
            self.assertTrue(st_legacy['codex_steer_hook'])
            self.assertTrue(st_legacy['any_configured'])
            if os.name == 'nt' and winless_py != console_py:
                self.assertFalse(st_legacy['claude_mcp_preferred'])
                self.assertFalse(st_legacy['codex_mcp_preferred'])
                self.assertFalse(st_legacy['using_preferred_python'])
                self.assertFalse(st_legacy['ready'])

            # 2. Direct remove on legacy config without upgrading succeeds cleanly and preserves third-party hook!
            configure_global_access('remove', port, home_dir=fake_home)
            after_rm_hooks = json.loads(codex_hooks_path.read_text(encoding='utf-8'))['hooks']
            self.assertEqual(list(after_rm_hooks.keys()), ['PreToolUse'])
            self.assertEqual(after_rm_hooks['PreToolUse'][0]['hooks'][0]['command'], 'echo third-party')

            # 3. Re-seed legacy MCP + non-standard hooks -> install upgrades MCPs to pythonw while leaving ~/.codex/hooks.json bytes IDENTICAL!
            (fake_home / '.claude.json').write_text(
                json.dumps({'mcpServers': {'team-hub': {'type': 'stdio', 'command': console_py, 'args': [str(desktop), str(port)]}}}),
                encoding='utf-8',
            )
            (fake_home / '.codex' / 'config.toml').write_text(
                '# BEGIN Team Hub project MCP\n[mcp_servers.team_hub]\n'
                f'command = {json.dumps(console_py)}\n'
                f'args = {json.dumps([str(AGENT), "mcp", str(port)])}\n'
                '# END Team Hub project MCP\n',
                encoding='utf-8',
            )
            codex_hooks_path.write_bytes(custom_hooks_raw)

            res = configure_global_access('install', port, home_dir=fake_home)
            self.assertTrue(res['global_access']['ready'])
            self.assertEqual(codex_hooks_path.read_bytes(), custom_hooks_raw)
            claude_after = json.loads((fake_home / '.claude.json').read_text(encoding='utf-8'))
            self.assertEqual(claude_after['mcpServers']['team-hub']['command'], winless_py)
            codex_after = tomllib.loads((fake_home / '.codex' / 'config.toml').read_text(encoding='utf-8'))
            self.assertEqual(codex_after['mcp_servers']['team_hub']['command'], winless_py)

            # 4. Explicit remove after upgrade cleans up all Hub entries and preserves third-party hook!
            configure_global_access('remove', port, home_dir=fake_home)
            st_end = global_access_status(port, home_dir=fake_home)
            self.assertFalse(st_end['any_configured'])
            after_rm2 = json.loads(codex_hooks_path.read_text(encoding='utf-8'))['hooks']
            self.assertEqual(after_rm2['PreToolUse'][0]['hooks'][0]['command'], 'echo third-party')

    def test_project_sync_passthrough_codex_hooks_and_upgrades_mcp_and_claude_ag_hooks(self):
        port = self.server.server_port
        console_py = console_python_executable()
        winless_py = windowless_python_executable()
        tid, ws = self.team('ProjectSyncPassthroughTeam')

        # Deploy initially, then rewrite project .codex/hooks.json with non-standard formatting + third-party group,
        # and downgrade .mcp.json & .agents/hooks.json to legacy python.exe to simulate pre-upgrade project.
        self.api('/control/project', {'team_id': tid, 'action': 'install'})
        codex_hooks_path = ws / '.codex' / 'hooks.json'
        orig_codex_cmd = command([console_py, str(AGENT), 'hook', 'codex', str(tid), str(port)])
        custom_proj_codex = (
            '{"hooks":{'
            '"SessionStart":[{"matcher":"custom","hooks":[{"type":"command","command":"echo custom-start","timeout":4}]},'
            '{"hooks":[{"type":"command","command":' + json.dumps(orig_codex_cmd) + ',"timeout":4}],"matcher":"startup|resume|compact|clear|fork"}],'
            '"UserPromptSubmit":[{"hooks":[{"type":"command","command":' + json.dumps(orig_codex_cmd) + ',"timeout":4}]}],'
            '"PreToolUse":[{"hooks":[{"type":"command","command":' + json.dumps(orig_codex_cmd) + ',"timeout":4}],"matcher":"^mcp__team_hub__team_(send|members|whoami)$"}],'
            '"PostToolUse":[{"hooks":[{"type":"command","command":' + json.dumps(orig_codex_cmd) + ',"timeout":2}],"matcher":".*"}],'
            '"Stop":[{"hooks":[{"type":"command","command":' + json.dumps(orig_codex_cmd) + ',"timeout":2}]}]'
            '}}'
        ).encode('utf-8')
        codex_hooks_path.write_bytes(custom_proj_codex)

        # Downgrade .mcp.json and .codex/config.toml to legacy console_py.
        desktop = SOURCE / 'probes' / 'desktop_inbox.py'
        (ws / '.mcp.json').write_text(
            json.dumps({'mcpServers': {'team-hub': {'type': 'stdio', 'command': console_py, 'args': [str(desktop), str(port)]}}}),
            encoding='utf-8',
        )
        (ws / '.codex' / 'config.toml').write_text(
            '# BEGIN Team Hub project MCP\n[mcp_servers.team_hub]\n'
            f'command = {json.dumps(console_py)}\n'
            f'args = {json.dumps([str(AGENT), "mcp", str(port)])}\n'
            '# END Team Hub project MCP\n',
            encoding='utf-8',
        )

        # Project sync upgrades MCP + Claude/AGY hooks to windowless_py AND preserves .codex/hooks.json bytes verbatim!
        self.api('/control/project', {'team_id': tid, 'action': 'sync'})
        self.assertEqual(codex_hooks_path.read_bytes(), custom_proj_codex)
        self.assertEqual(json.loads((ws / '.mcp.json').read_text(encoding='utf-8'))['mcpServers']['team-hub']['command'], winless_py)
        self.assertEqual(
            tomllib.loads((ws / '.codex' / 'config.toml').read_text(encoding='utf-8'))['mcp_servers']['team_hub']['command'],
            winless_py,
        )
        ag_hooks = json.loads((ws / '.agents' / 'hooks.json').read_text(encoding='utf-8'))['team-hub']
        self.assertIn(winless_py.replace('\\', '/'), ag_hooks['SessionStart'][0]['command'])
        cl_hooks = json.loads((ws / '.claude' / 'settings.local.json').read_text(encoding='utf-8'))['hooks']
        self.assertIn(winless_py.replace('\\', '/'), cl_hooks['SessionStart'][0]['hooks'][0]['command'])

        # Remove cleans Hub hooks from .codex/hooks.json while preserving third-party hook group.
        self.api('/control/project', {'team_id': tid, 'action': 'remove'})
        remaining = json.loads(codex_hooks_path.read_text(encoding='utf-8'))['hooks']
        self.assertEqual(list(remaining.keys()), ['SessionStart'])
        self.assertEqual(remaining['SessionStart'][0]['hooks'][0]['command'], 'echo custom-start')

    def test_cross_team_project_hook_binding_isolation(self):
        tid_a, ws_a = self.team('IsolationTeamA')
        tid_b, _ = self.team('IsolationTeamB')
        self.api('/control/project', {'team_id': tid_a, 'action': 'install'})
        m_b = self.member(tid_b, 'codex-b', 'codex')
        m_sender = self.member(tid_b, 'sender-b', 'antigravity')
        thread_b = str(uuid.uuid4())
        with self.store.connect() as db:
            db.execute('INSERT INTO codex_bindings(member,thread_id,rollout) VALUES (?,?,?)', (m_b, thread_b, ''))
        # Enqueue a message for m_b in Team B.
        self.store.messages.send(tid_b, m_sender, 'codex-b', 'SECRET-B-MSG', None)

        # Calling /project/inbox with Team A's deployed workspace + Team B's Codex session must return None and NOT record hook event.
        inbox_res = self.api('/project/inbox', {
            'team_id': tid_a,
            'paths': [str(ws_a)],
            'session_id': thread_b,
            'event': 'PostToolUse',
        })
        self.assertIsNone(inbox_res.get('delivery'))
        self.assertFalse(self.store.projects.observed(tid_a, 'codex'))

        # Calling /project/ticket across teams must reject with 409.
        self.api('/project/ticket', {
            'team_id': tid_a,
            'paths': [str(ws_a)],
            'session_id': thread_b,
            'tool': 'roster',
        }, status=409)

    def test_null_stdio_guards_and_real_pythonw_positive_io(self):
        # 1. Null-stream unit checks for all 3 entrypoints.
        import project_agent
        import probes.desktop_inbox as desktop_inbox
        import importlib.util

        stop_path = SOURCE / 'integrations' / 'antigravity' / 'package' / 'cli_stop_hook.py'
        spec = importlib.util.spec_from_file_location('cli_stop_hook_testmod', stop_path)
        stop_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(stop_mod)

        with patch.object(sys, 'stdin', None), patch.object(sys, 'stdout', None):
            self.assertEqual(project_agent.main(['hook', 'claude', '1', '58767']), 0)
            self.assertEqual(project_agent.main(['mcp', '58767']), 1)
            self.assertEqual(desktop_inbox.main(), 1)
            self.assertEqual(stop_mod.main(), 0)

        # 2. Real positive I/O using generated windowless_python_executable() launcher!
        py_winless = windowless_python_executable()
        port = self.server.server_port
        env = {**os.environ, 'TEAM_HUB_TOKEN': TOKEN, 'TEAM_HUB_URL': f'http://127.0.0.1:{port}'}
        mcp_requests = (
            json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2024-11-05'}}) + '\n'
            + json.dumps({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list', 'params': {}}) + '\n'
        )
        creationflags = getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0

        # 2a. Codex MCP, ACP route-mcp, and Claude Desktop MCP
        tid, ws = self.team('RealPythonwIoTeam')
        self.api('/control/project', {'team_id': tid, 'action': 'install'})
        m_acp = self.member(tid, 'acp-io', 'agy_acp')
        acp_code = self.api('/control/acp', {'team_id': tid, 'member': m_acp})['code']
        acp_route = self.api('/acp/bind', {'code': acp_code, 'session_id': str(uuid.uuid4()), 'instance': 'inst-1'})['route']

        for label, argv, extra_env in (
            ('codex-mcp', [py_winless, str(AGENT), 'mcp', str(port)], {}),
            ('acp-route-mcp', [py_winless, str(AGENT), 'route-mcp', str(port)], {'TEAM_HUB_ROUTE': acp_route}),
            ('claude-mcp', [py_winless, str(SOURCE / 'probes' / 'desktop_inbox.py'), str(port)], {}),
        ):
            proc = subprocess.run(
                argv,
                input=mcp_requests,
                capture_output=True,
                text=True,
                encoding='utf-8',
                env={**env, **extra_env},
                timeout=10,
                creationflags=creationflags,
            )
            self.assertEqual(proc.returncode, 0, msg=f'{label} stderr={proc.stderr}')
            lines = [json.loads(ln) for ln in proc.stdout.splitlines() if ln.strip()]
            self.assertGreaterEqual(len(lines), 2, msg=f'{label} stdout={proc.stdout!r}')
            self.assertIn('protocolVersion', lines[0]['result'], msg=label)
            self.assertTrue(len(lines[1]['result']['tools']) > 0, msg=label)

        # 2b. Claude & Antigravity project hooks with real bound members -> non-empty role context JSON.
        m_cl = self.member(tid, 'claude-io', 'claude', role='worker')
        m_ag = self.member(tid, 'ag-io', 'antigravity', role='reviewer')
        m_cli = self.member(tid, 'cli-io', 'agy_cli', role='worker')
        cl_sess = str(uuid.uuid4())
        cli_sess = str(uuid.uuid4())
        cli_code = self.api('/control/agy-cli', {'team_id': tid, 'member': m_cli})['code']
        self.api('/agy-cli/bind', {'code': cli_code, 'session_id': cli_sess})
        with self.store.connect() as db:
            db.execute('INSERT OR REPLACE INTO member_controls(name,claude_session_id) VALUES (?,?)', (m_cl, cl_sess))

        for product, payload in (
            ('claude', {'hook_event_name': 'SessionStart', 'session_id': cl_sess, 'cwd': str(ws)}),
            ('antigravity', {'hookEventName': 'PreInvocation', 'conversationId': cli_sess, 'workspacePaths': [str(ws)]}),
        ):
            proc = subprocess.run(
                [py_winless, str(AGENT), 'hook', product, str(tid), str(port)],
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                encoding='utf-8',
                env=env,
                timeout=10,
                creationflags=creationflags,
            )
            self.assertEqual(proc.returncode, 0, msg=f'{product} stderr={proc.stderr}')
            parsed = json.loads(proc.stdout)
            self.assertTrue(bool(parsed), msg=f'{product} empty output')

        # 2c. Antigravity cli_stop_hook.py: both no-message ({}) and unread-message (decision=='continue' + reason).
        stop_payload = json.dumps({'conversationId': cli_sess, 'terminationReason': 'NO_TOOL_CALL'})

        p_empty = subprocess.run(
            [py_winless, str(stop_path)],
            input=stop_payload,
            capture_output=True,
            text=True,
            encoding='utf-8',
            env=env,
            timeout=10,
            creationflags=creationflags,
        )
        self.assertEqual(p_empty.returncode, 0, msg=p_empty.stderr)
        self.assertEqual(json.loads(p_empty.stdout), {})

        self.store.messages.send(tid, m_ag, 'cli-io', 'PYTHONW-STOP-MSG-OK', None)
        p_msg = subprocess.run(
            [py_winless, str(stop_path)],
            input=stop_payload,
            capture_output=True,
            text=True,
            encoding='utf-8',
            env=env,
            timeout=10,
            creationflags=creationflags,
        )
        self.assertEqual(p_msg.returncode, 0, msg=p_msg.stderr)
        msg_out = json.loads(p_msg.stdout)
        self.assertEqual(msg_out.get('decision'), 'continue')
        self.assertIn('PYTHONW-STOP-MSG-OK', msg_out.get('reason', ''))

    def test_antigravity_stage_and_install_cli_standalone(self):
        if shutil.which('node') is None:
            self.skipTest('node is required for stage.py build.mjs')
        stage_py = SOURCE / 'integrations' / 'antigravity' / 'stage.py'
        install_py = SOURCE / 'integrations' / 'antigravity' / 'install.py'
        package_dir = SOURCE / 'integrations' / 'antigravity' / 'package'
        creationflags = getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Minimal mock esbuild dependency directory so stage.py runs completely offline in any CI.
            deps = root / 'deps'
            (deps / 'node_modules' / 'esbuild').mkdir(parents=True)
            (deps / 'package.json').write_text('{"name":"mock-deps"}\n', encoding='utf-8')
            (deps / 'node_modules' / 'esbuild' / 'index.js').write_text(
                'module.exports = { build: async () => ({ outputFiles: [{ text: "/* bind_team_window */" }] }) };\n',
                encoding='utf-8',
            )

            # Fake Python directory with spaces + sibling pythonw.exe.
            py_dir = root / 'Python With Spaces'
            py_dir.mkdir()
            fake_py = py_dir / 'python.exe'
            fake_pyw = py_dir / 'pythonw.exe'
            fake_py.write_bytes(b'py')
            fake_pyw.write_bytes(b'pyw')

            installed = root / 'mcp-aux-relay-plugin'
            (installed / 'dist').mkdir(parents=True)
            (installed / 'dist' / 'app.html').write_text('<html>old</html>', encoding='utf-8')
            shutil.copyfile(package_dir / 'mcp_server.py', installed / 'mcp_server.py')
            shutil.copyfile(package_dir / 'plugin.json', installed / 'plugin.json')
            (installed / 'relay_config.json').write_text('{"hub_url":"http://127.0.0.1:58767"}\n', encoding='utf-8')
            orig_mcp_cfg = json.dumps({
                'mcpServers': {'relay': {'command': str(fake_py), 'args': ['${PLUGIN_ROOT}/mcp_server.py']}}
            }, indent=2) + '\n'
            (installed / 'mcp_config.json').write_text(orig_mcp_cfg, encoding='utf-8')

            # 1. Absolute python.exe (with spaces) + valid sibling pythonw.exe -> candidate hooks.json uses pythonw.exe!
            cand1 = root / 'cand1'
            p1 = subprocess.run(
                [sys.executable, str(stage_py), str(installed), str(cand1), '--dependencies', str(deps)],
                capture_output=True, text=True, encoding='utf-8', timeout=20, creationflags=creationflags,
            )
            self.assertEqual(p1.returncode, 0, msg=p1.stderr)
            hooks1 = json.loads((cand1 / 'hooks.json').read_text(encoding='utf-8'))
            cmd1 = hooks1['team-hub-cli-stop']['Stop'][0]['command']
            if os.name == 'nt':
                self.assertIn(str(fake_pyw).replace('\\', '/'), cmd1)
            else:
                self.assertIn(str(fake_py), cmd1)

            # 2. install.py updates the 5 runtime files and preserves installed mcp_config.json verbatim!
            backup = root / 'backup1'
            pi = subprocess.run(
                [sys.executable, str(install_py), str(cand1), str(installed), str(backup)],
                capture_output=True, text=True, encoding='utf-8', timeout=20, creationflags=creationflags,
            )
            self.assertEqual(pi.returncode, 0, msg=pi.stderr)
            self.assertEqual((installed / 'mcp_config.json').read_text(encoding='utf-8'), orig_mcp_cfg)
            self.assertTrue((installed / 'hooks.json').is_file())
            self.assertTrue((installed / 'cli_stop_hook.py').is_file())

            # 3. Missing sibling pythonw.exe -> keeps original python.exe.
            fake_pyw.unlink()
            cand2 = root / 'cand2'
            p2 = subprocess.run(
                [sys.executable, str(stage_py), str(installed), str(cand2), '--dependencies', str(deps)],
                capture_output=True, text=True, encoding='utf-8', timeout=20, creationflags=creationflags,
            )
            self.assertEqual(p2.returncode, 0, msg=p2.stderr)
            cmd2 = json.loads((cand2 / 'hooks.json').read_text(encoding='utf-8'))['team-hub-cli-stop']['Stop'][0]['command']
            self.assertIn(str(fake_py).replace('\\', '/') if os.name == 'nt' else str(fake_py), cmd2)
            self.assertNotIn('pythonw.exe', cmd2)

            # 4. Relative 'python' in mcp_config.json -> stays 'python'.
            (installed / 'mcp_config.json').write_text(
                json.dumps({'mcpServers': {'relay': {'command': 'python', 'args': ['${PLUGIN_ROOT}/mcp_server.py']}}}),
                encoding='utf-8',
            )
            cand3 = root / 'cand3'
            p3 = subprocess.run(
                [sys.executable, str(stage_py), str(installed), str(cand3), '--dependencies', str(deps)],
                capture_output=True, text=True, encoding='utf-8', timeout=20, creationflags=creationflags,
            )
            self.assertEqual(p3.returncode, 0, msg=p3.stderr)
            cmd3 = json.loads((cand3 / 'hooks.json').read_text(encoding='utf-8'))['team-hub-cli-stop']['Stop'][0]['command']
            self.assertEqual(cmd3, 'python ./cli_stop_hook.py')

    def test_post_review_p1_regressions_double_sync_empty_baseline_and_acp_prebind(self):
        port = self.server.server_port

        # P1.1: External-dir Python hook using same AGENT/product/team/port must survive 1st sync, 2nd sync, AND remove!
        tid1, ws1 = self.team('DoubleSyncKeepExternal')
        self.api('/control/project', {'team_id': tid1, 'action': 'install'})
        cl_path = ws1 / '.claude' / 'settings.local.json'
        cl_data = json.loads(cl_path.read_text(encoding='utf-8'))
        ext_cmd = command(['C:/OtherPython/python.exe', str(AGENT), 'hook', 'claude', str(tid1), str(port)])
        cl_data['hooks']['SessionStart'].append({
            'matcher': 'startup|resume|compact|clear|fork',
            'hooks': [{'type': 'command', 'command': ext_cmd, 'timeout': 4}],
        })
        cl_path.write_text(json.dumps(cl_data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')

        for step in ('sync-1', 'sync-2'):
            self.api('/control/project', {'team_id': tid1, 'action': 'sync'})
            cmds = [g['hooks'][0]['command'] for g in json.loads(cl_path.read_text(encoding='utf-8'))['hooks']['SessionStart']]
            self.assertIn(ext_cmd, cmds, msg=f'External hook dropped during {step}')
        self.api('/control/project', {'team_id': tid1, 'action': 'remove'})
        self.assertTrue(cl_path.is_file())
        cmds_after_rm = [g['hooks'][0]['command'] for g in json.loads(cl_path.read_text(encoding='utf-8'))['hooks']['SessionStart']]
        self.assertEqual(cmds_after_rm, [ext_cmd])

        # P1.2: Pre-existing non-standard empty JSON {"hooks":  {}} must be preserved byte-for-byte on remove when no new
        #       user hooks were added, while post-install third-party entries on top of it must ALSO be preserved on remove!
        tid2, ws2 = self.team('EmptyBaselineTeam')
        cl2 = ws2 / '.claude' / 'settings.local.json'
        cl2.parent.mkdir(parents=True, exist_ok=True)
        empty_raw = b'{"hooks":  {}}'
        cl2.write_bytes(empty_raw)
        self.api('/control/project', {'team_id': tid2, 'action': 'install'})
        self.api('/control/project', {'team_id': tid2, 'action': 'remove'})
        self.assertTrue(cl2.is_file())
        self.assertEqual(cl2.read_bytes(), empty_raw)

        # Now install again on top of {"hooks":  {}}, add a third-party hook, sync, and remove -> third-party hook survives!
        self.api('/control/project', {'team_id': tid2, 'action': 'install'})
        d2 = json.loads(cl2.read_text(encoding='utf-8'))
        d2['hooks']['SessionStart'].append({'matcher': 'custom', 'hooks': [{'type': 'command', 'command': 'echo keep-me', 'timeout': 4}]})
        cl2.write_text(json.dumps(d2, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        self.api('/control/project', {'team_id': tid2, 'action': 'sync'})
        self.api('/control/project', {'team_id': tid2, 'action': 'remove'})
        self.assertTrue(cl2.is_file())
        d2_after = json.loads(cl2.read_text(encoding='utf-8'))
        self.assertEqual(d2_after['hooks']['SessionStart'][0]['hooks'][0]['command'], 'echo keep-me')

        # Same empty-container baseline protection for .mcp.json ({"mcpServers":  {}}, with extra key, and post-install third-party MCP)!
        mcp2 = ws2 / '.mcp.json'
        mcp_empty_raw = b'{ "mcpServers":  {} }'
        mcp2.write_bytes(mcp_empty_raw)
        self.api('/control/project', {'team_id': tid2, 'action': 'install'})
        self.api('/control/project', {'team_id': tid2, 'action': 'remove'})
        self.assertTrue(mcp2.is_file())
        self.assertEqual(mcp2.read_bytes(), mcp_empty_raw)

        mcp_extra_raw = b'{ "mcpServers":  {}, "userSetting": true }'
        mcp2.write_bytes(mcp_extra_raw)
        self.api('/control/project', {'team_id': tid2, 'action': 'install'})
        self.api('/control/project', {'team_id': tid2, 'action': 'remove'})
        self.assertEqual(mcp2.read_bytes(), mcp_extra_raw)

        mcp2.write_bytes(mcp_empty_raw)
        self.api('/control/project', {'team_id': tid2, 'action': 'install'})
        m2_data = json.loads(mcp2.read_text(encoding='utf-8'))
        m2_data['mcpServers']['other-mcp'] = {'type': 'stdio', 'command': 'node', 'args': ['other.js']}
        mcp2.write_text(json.dumps(m2_data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        self.api('/control/project', {'team_id': tid2, 'action': 'sync'})
        self.api('/control/project', {'team_id': tid2, 'action': 'remove'})
        self.assertTrue(mcp2.is_file())
        m2_after = json.loads(mcp2.read_text(encoding='utf-8'))
        self.assertEqual(list(m2_after['mcpServers'].keys()), ['other-mcp'])

        # P1.3: ACP bind & restore pre-resolve launcher ONCE before mutating DB; Conflict leaves code & DB untouched and retryable!
        tid3, _ = self.team('AcpPrebindTeam')
        m_acp = self.member(tid3, 'acp-prebind', 'agy_acp')
        acp_code = self.api('/control/acp', {'team_id': tid3, 'member': m_acp})['code']
        acp_sess = str(uuid.uuid4())
        acp_inst = str(uuid.uuid4())
        with patch('server.routes_clients.windowless_python_executable', side_effect=Conflict('缺少合法 python.exe')):
            self.api('/acp/bind', {'code': acp_code, 'session_id': acp_sess, 'instance': acp_inst}, status=409)
        with self.store.connect() as db:
            row = db.execute('SELECT code, route, instance FROM acp_members WHERE member=?', (m_acp,)).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row['code'], acp_code)
            self.assertIsNone(row['route'])
            self.assertIsNone(row['instance'])
        # Single-lookup guarantee: windowless_python_executable called once and passed directly to acp_mcp_descriptor!
        bound = self.api('/acp/bind', {'code': acp_code, 'session_id': acp_sess, 'instance': acp_inst})
        self.assertTrue(bound.get('route'))
        self.assertEqual(bound['mcp']['command'], windowless_python_executable())
        with patch('server.routes_clients.windowless_python_executable', side_effect=Conflict('缺少合法 python.exe')):
            self.api('/acp/restore', {'session_id': acp_sess, 'instance': acp_inst}, status=409)
        restored = self.api('/acp/restore', {'session_id': acp_sess, 'instance': acp_inst})
        self.assertTrue(restored.get('bound'))
        self.assertEqual(restored['mcp']['command'], windowless_python_executable())


if __name__ == '__main__':
    unittest.main()
