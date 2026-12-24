"""Tests for cross-team discussion groups, solo members, passwordless same-origin console auth, caching, and lifecycle guards."""

import http.client
import json
import sqlite3
import tempfile
import threading
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from hub import HubServer, TaskStore
from tests._helpers import HubTestCase, TOKEN


def _raw_http(port, method, path, headers=None, body=None):
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=4)
    try:
        hdrs = dict(headers or {})
        raw = body.encode('utf-8') if isinstance(body, str) else body
        conn.request(method, path, body=raw, headers=hdrs)
        res = conn.getresponse()
        data = res.read().decode('utf-8', errors='replace')
        return res.status, json.loads(data) if data.strip().startswith('{') else data, dict(res.getheaders())
    finally:
        conn.close()


class CrossGroupsAndConsoleTest(HubTestCase):
    def test_sqlite_partial_index_upgrade_and_query_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'legacy.db'
            # Simulate an older team_messages table without the new columns.
            conn = sqlite3.connect(db_path)
            conn.executescript("""
                CREATE TABLE team_messages (
                    id TEXT PRIMARY KEY, team_id INTEGER NOT NULL,
                    sender TEXT NOT NULL, sender_name TEXT NOT NULL, recipient TEXT NOT NULL,
                    body TEXT NOT NULL, notice_revision INTEGER, delivered TEXT
                );
            """)
            conn.commit()
            conn.close()

            # First upgrade init + second restart init must both succeed cleanly.
            store1 = TaskStore(db_path)
            store2 = TaskStore(db_path)
            with store2.connect() as db:
                cols = {r['name'] for r in db.execute('PRAGMA table_info(team_messages)')}
                self.assertTrue({'mode', 'sender_team_id', 'group_id', 'sender_team_name', 'group_name', 'request_to'} <= cols)
                plan = [
                    r['detail']
                    for r in db.execute(
                        'EXPLAIN QUERY PLAN SELECT id FROM team_messages WHERE group_id=? ORDER BY rowid DESC LIMIT 50',
                        (1,),
                    ).fetchall()
                ]
                self.assertTrue(any('group_messages_idx' in line for line in plan), plan)
                self.assertFalse(any('TEMP B-TREE' in line for line in plan), plan)
            del store1, store2

    def test_console_same_origin_auth_security_matrix_and_bearer_only(self):
        port = self.server.server_port

        # 1. Direct loopback GET /control with X-Team-Hub-Console: 1 passes on both 127.0.0.1 and localhost.
        for host in (f'127.0.0.1:{port}', f'localhost:{port}'):
            st, data, hdrs = _raw_http(port, 'GET', '/control', {
                'Host': host,
                'X-Team-Hub-Console': '1',
                'Sec-Fetch-Site': 'same-origin',
            })
            self.assertEqual(st, 200, host)
            self.assertIn('teams', data)
            self.assertNotIn('Access-Control-Allow-Origin', hdrs)

        # 2. Direct loopback POST /control/cross-group with exact matching Origin + JSON passes.
        st, created, _ = _raw_http(port, 'POST', '/control/cross-group', {
            'Host': f'localhost:{port}',
            'Origin': f'http://localhost:{port}',
            'Sec-Fetch-Site': 'same-origin',
            'X-Team-Hub-Console': '1',
            'Content-Type': 'application/json',
        }, json.dumps({'action': 'create', 'name': '同源验收组'}))
        self.assertEqual(st, 200)
        self.assertIn('group_id', created)

        # 3. Negative matrix: every forbidden pattern must return 401.
        bad_cases = [
            ('missing_console_header_get', 'GET', '/control', {'Host': f'127.0.0.1:{port}'}, None),
            ('cross_origin_get', 'GET', '/control', {
                'Host': f'127.0.0.1:{port}', 'Origin': 'http://evil.example', 'X-Team-Hub-Console': '1',
            }, None),
            ('null_origin_post', 'POST', '/control/cross-group', {
                'Host': f'127.0.0.1:{port}', 'Origin': 'null', 'X-Team-Hub-Console': '1',
                'Content-Type': 'application/json',
            }, '{}'),
            ('cross_alias_origin_post', 'POST', '/control/cross-group', {
                'Host': f'127.0.0.1:{port}', 'Origin': f'http://localhost:{port}', 'X-Team-Hub-Console': '1',
                'Content-Type': 'application/json',
            }, '{}'),
            ('adjacent_port_origin', 'POST', '/control/cross-group', {
                'Host': f'127.0.0.1:{port}', 'Origin': f'http://127.0.0.1:{port + 1}', 'X-Team-Hub-Console': '1',
                'Content-Type': 'application/json',
            }, '{}'),
            ('missing_origin_post', 'POST', '/control/cross-group', {
                'Host': f'127.0.0.1:{port}', 'X-Team-Hub-Console': '1', 'Content-Type': 'application/json',
            }, '{}'),
            ('non_json_post', 'POST', '/control/cross-group', {
                'Host': f'127.0.0.1:{port}', 'Origin': f'http://127.0.0.1:{port}', 'X-Team-Hub-Console': '1',
                'Content-Type': 'text/plain',
            }, '{}'),
            ('cross_site_fetch_metadata', 'GET', '/control', {
                'Host': f'127.0.0.1:{port}', 'X-Team-Hub-Console': '1', 'Sec-Fetch-Site': 'cross-site',
            }, None),
            ('none_fetch_metadata_post', 'POST', '/control/cross-group', {
                'Host': f'127.0.0.1:{port}', 'Origin': f'http://127.0.0.1:{port}', 'X-Team-Hub-Console': '1',
                'Sec-Fetch-Site': 'none', 'Content-Type': 'application/json',
            }, '{}'),
            ('forwarded_proxy_header', 'GET', '/control', {
                'Host': f'127.0.0.1:{port}', 'X-Team-Hub-Console': '1', 'X-Forwarded-For': '127.0.0.1',
            }, None),
            ('dns_rebinding_host', 'GET', '/control', {
                'Host': f'attacker.local:{port}', 'X-Team-Hub-Console': '1',
            }, None),
            ('client_route_rejects_console_header', 'POST', '/agy-cli/poll', {
                'Host': f'127.0.0.1:{port}', 'Origin': f'http://127.0.0.1:{port}', 'X-Team-Hub-Console': '1',
                'Content-Type': 'application/json',
            }, '{}'),
        ]
        for label, method, path, hdrs, body in bad_cases:
            st, _, _ = _raw_http(port, method, path, hdrs, body)
            self.assertEqual(st, 401, label)

        # 4. Duplicate conflicting headers rejected via raw socket.
        import socket
        with socket.create_connection(('127.0.0.1', port), timeout=4) as sock:
            sock.sendall(
                f'GET /control HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n'
                f'Origin: http://127.0.0.1:{port}\r\nOrigin: http://evil.test\r\n'
                f'X-Team-Hub-Console: 1\r\nConnection: close\r\n\r\n'.encode('ascii')
            )
            resp = sock.recv(512).decode('ascii', errors='replace')
            self.assertTrue(resp.startswith('HTTP/1.0 401'), resp)

        # 5. bearer_only server rejects passwordless console header and accepts Bearer.
        with tempfile.TemporaryDirectory() as tmp:
            b_store = TaskStore(Path(tmp) / 'b.db')
            b_srv = HubServer(('127.0.0.1', 0), b_store, TOKEN, bearer_only=True)
            t = threading.Thread(target=b_srv.serve_forever, daemon=True)
            t.start()
            try:
                bp = b_srv.server_port
                st1, _, _ = _raw_http(bp, 'GET', '/control', {
                    'Host': f'127.0.0.1:{bp}', 'X-Team-Hub-Console': '1',
                })
                self.assertEqual(st1, 401)
                st2, _, _ = _raw_http(bp, 'GET', '/control', {
                    'Host': f'127.0.0.1:{bp}', 'Authorization': f'Bearer {TOKEN}',
                })
                self.assertEqual(st2, 200)
            finally:
                b_srv.shutdown()
                b_srv.server_close()
                t.join(timeout=2)

    def test_cross_group_addressing_revocation_idempotency_and_solo_lifecycle(self):
        # Create two peer teams, including names with '/' and Unicode + same member names.
        t_a = self.api('/control/team', {'action': 'create', 'mode': 'peer', 'name': 'CLI / 托管组'})['team_id']
        t_b = self.api('/control/team', {'action': 'create', 'mode': 'peer', 'name': '业务A / 核心'})['team_id']
        t_c = self.api('/control/team', {'action': 'create', 'mode': 'peer', 'name': '业务B'})['team_id']

        # Disallow direct creation of empty solo team via /control/team.
        self.api('/control/team', {'action': 'create', 'mode': 'solo', 'name': '空单人'}, status=400)

        m_a1 = self.api('/control/team', {
            'action': 'member', 'team_id': t_a, 'name': '队长', 'product': 'agy_cli',
        })['member']
        m_a_slash = self.api('/control/team', {
            'action': 'member', 'team_id': t_a, 'name': '前端 / 同学', 'product': 'agy_cli',
        })['member']
        m_b1 = self.api('/control/team', {
            'action': 'member', 'team_id': t_b, 'name': '队长', 'product': 'agy_cli',
        })['member']
        m_c1 = self.api('/control/team', {
            'action': 'member', 'team_id': t_c, 'name': '队长', 'product': 'agy_cli',
        })['member']
        m_b_unchecked = self.api('/control/team', {
            'action': 'member', 'team_id': t_b, 'name': '内部队员', 'product': 'agy_cli',
        })['member']

        # Bind AGY CLI routes for m_a1, m_b1, m_c1.
        def bind_cli(tid, mid):
            code = self.api('/control/agy-cli', {'team_id': tid, 'member': mid})['code']
            return self.api('/agy-cli/bind', {'code': code, 'session_id': str(uuid.uuid4())})['route']

        route_a1 = bind_cli(t_a, m_a1)
        route_b1 = bind_cli(t_b, m_b1)
        route_c1 = bind_cli(t_c, m_c1)

        # Create cross-team group 1 and add teams + solo member.
        g1 = self.api('/control/cross-group', {'action': 'create', 'name': 'CLI需求对齐群', 'note': '对齐接口'})['group_id']
        self.api('/control/cross-group', {'action': 'add_team', 'group_id': g1, 'team_id': t_a, 'members': [m_a1]})
        self.api('/control/cross-group', {'action': 'add_team', 'group_id': g1, 'team_id': t_b, 'members': [m_b1]})
        self.api('/control/cross-group', {'action': 'add_team', 'group_id': g1, 'team_id': t_c, 'members': [m_c1]})

        solo = self.api('/control/cross-group', {
            'action': 'add_solo_member', 'group_id': g1, 'name': '外部架构顾问', 'product': 'codex',
        })
        solo_tid, solo_mid = solo['team_id'], solo['member']

        # Verify solo team does not pollute main teams list, cannot be removed via remove_member, and binds Codex.
        state = self.api('/control')
        self.assertFalse(any(t['id'] == solo_tid for t in state['teams']))
        self.assertTrue(any(s['team_id'] == solo_tid for s in state['solo_teams']))
        self.api('/control/team', {'action': 'remove_member', 'team_id': solo_tid, 'member': solo_mid}, status=409)

        # Bind solo member to a fake Codex thread and verify unbind/archive cleans codex_bindings.
        with tempfile.TemporaryDirectory() as tmp:
            rollout = Path(tmp) / 'rollout.jsonl'
            rollout.write_text('{"type":"session_meta","payload":{}}\n', encoding='utf-8')
            solo_tid_uuid = str(uuid.uuid4())
            self.store.bind_codex(solo_mid, solo_tid_uuid, rollout)

            # Verify whitelisted roster projection on client /agy-cli/roster (no thread_id/worktree leaked).
            roster_a1 = self.api('/agy-cli/roster', {'route': route_a1})
            self.assertIn('cross_groups', roster_a1)
            cg_teams = {t['team_id']: t for t in roster_a1['cross_groups'][0]['teams']}
            self.assertNotIn(t_a, cg_teams)  # Does not duplicate own team
            self.assertEqual(len(cg_teams[t_b]['members']), 1)  # Only checked m_b1, not m_b_unchecked
            solo_proj = cg_teams[solo_tid]['members'][0]
            self.assertEqual(solo_proj['address'], f't:{solo_tid}/{solo_mid}')
            self.assertNotIn('thread_id', solo_proj)
            self.assertNotIn('worktree', solo_proj)

            # Preserve intra-team literal name containing '/'.
            self.api('/agy-cli/send', {'route': route_a1, 'to': '前端 / 同学', 'text': '队内斜杠名测试'}, status=202)
            # Unchecked external member cannot be messaged even with stable address.
            self.api('/agy-cli/send', {'route': route_a1, 'to': f't:{t_b}/{m_b_unchecked}', 'text': '越权'}, status=409)
            # Test display full name with '/' inside team name!
            sent = self.api('/agy-cli/send', {
                'route': route_a1, 'to': '业务A / 核心 / 队长', 'text': '你好，对齐一下接口', 'request_id': 'req-cross-1',
            }, status=202)
            # Idempotent retry survives even after renaming target member!
            self.api('/control/team', {
                'action': 'member', 'team_id': t_b, 'member': m_b1, 'name': '新名字队长', 'product': 'agy_cli',
            })
            retry = self.api('/agy-cli/send', {
                'route': route_a1, 'to': '业务A / 核心 / 队长', 'text': '你好，对齐一下接口', 'request_id': 'req-cross-1',
            }, status=202)
            self.assertEqual(retry['task_id'], sent['task_id'])
            # Different mode with same request_id must be rejected as conflict.
            self.api('/agy-cli/send', {
                'route': route_a1, 'to': '业务A / 核心 / 队长', 'text': '你好，对齐一下接口',
                'request_id': 'req-cross-1', 'mode': 'queue',
            }, status=409)

            # Deliver to m_b1: prompt has historical snapshot & stable reply address, and does NOT advance seen_revision!
            with self.store.connect() as db:
                db.execute('UPDATE teams SET revision=5 WHERE id=?', (t_b,))
                db.execute('UPDATE roster SET seen_revision=1 WHERE team_id=? AND member=?', (t_b, m_b1))
            polled = self.api('/agy-cli/poll', {'route': route_b1})
            delivery = polled['delivery']
            self.assertIsNotNone(delivery)
            self.assertIn('CLI需求对齐群', delivery['prompt'])
            self.assertIn('CLI / 托管组 / 队长', delivery['prompt'])
            self.assertIn(f't:{t_a}/{m_a1}', delivery['prompt'])
            self.assertNotIn('当前团队组织有变化', delivery['prompt'])
            self.api('/agy-cli/received', {'route': route_b1, 'id': delivery['id'], 'revision': delivery['revision']})
            with self.store.connect() as db:
                seen = db.execute('SELECT seen_revision FROM roster WHERE team_id=? AND member=?', (t_b, m_b1)).fetchone()[0]
                self.assertEqual(seen, 1)  # Cross-team receipt did not swallow intra-team org change notice!

            # Operator group message also does NOT advance seen_revision.
            self.api('/control/message/send', {
                'group_id': g1, 'to': f't:{t_b}/{m_b1}', 'text': '操作者跨队通知',
            }, status=202)
            op_del = self.api('/agy-cli/poll', {'route': route_b1})['delivery']
            self.assertIn('CLI需求对齐群', op_del['prompt'])
            self.api('/agy-cli/received', {'route': route_b1, 'id': op_del['id'], 'revision': op_del['revision']})
            with self.store.connect() as db:
                seen2 = db.execute('SELECT seen_revision FROM roster WHERE team_id=? AND member=?', (t_b, m_b1)).fetchone()[0]
                self.assertEqual(seen2, 1)

            # Reply back using stable address after rename!
            self.api('/agy-cli/send', {'route': route_b1, 'to': f't:{t_a}/{m_a1}', 'text': '收到，已对齐'}, status=202)
            back = self.api('/agy-cli/poll', {'route': route_a1})['delivery']
            self.assertIsNotNone(back)
            self.assertIn('收到，已对齐', back['prompt'])
            self.api('/agy-cli/received', {'route': route_a1, 'id': back['id'], 'revision': back['revision']})

            # Revocation cancels pending cross-group messages atomically.
            self.api('/agy-cli/send', {'route': route_a1, 'to': f't:{t_c}/{m_c1}', 'text': '将被撤权取消的消息'}, status=202)
            self.api('/control/cross-group', {
                'action': 'toggle_member', 'group_id': g1, 'team_id': t_c, 'member': m_c1, 'selected': False,
            })
            self.assertIsNone(self.api('/agy-cli/poll', {'route': route_c1})['delivery'])

            # CAS expected_revision check on set_members.
            cur_rev = self.api('/control')['cross_groups'][0]['revision']
            self.api('/control/cross-group', {
                'action': 'set_members', 'group_id': g1, 'team_id': t_c,
                'members': [m_c1], 'expected_revision': cur_rev - 1,
            }, status=409)

            # Solo member shared across 2 groups survives archiving group 1, then archives + releases codex_bindings when group 2 archives.
            g2 = self.api('/control/cross-group', {'action': 'create', 'name': '第二讨论组'})['group_id']
            self.api('/control/cross-group', {'action': 'add_team', 'group_id': g2, 'team_id': solo_tid})
            self.api('/control/cross-group', {'action': 'archive', 'group_id': g1})
            self.assertTrue(self.store.is_codex_binding(solo_mid, solo_tid_uuid))
            self.api('/control/cross-group', {'action': 'archive', 'group_id': g2})
            self.assertFalse(self.store.is_codex_binding(solo_mid))

    def test_unbind_member_cancels_pending_and_allows_product_switch(self):
        tid = self.api('/control/team', {'action': 'create', 'mode': 'peer', 'name': '解绑测试队'})['team_id']
        m1 = self.api('/control/team', {'action': 'member', 'team_id': tid, 'name': '队员1', 'product': 'agy_cli'})['member']
        code = self.api('/control/agy-cli', {'team_id': tid, 'member': m1})['code']
        route = self.api('/agy-cli/bind', {'code': code, 'session_id': str(uuid.uuid4())})['route']
        self.api('/control/message/send', {'team_id': tid, 'to': '队员1', 'text': '旧会话未读'}, status=202)

        # Cannot switch product while bound.
        self.api('/control/team', {'action': 'member', 'team_id': tid, 'member': m1, 'name': '队员1', 'product': 'codex'}, status=409)

        # Unbind cancels queued message, invalidates old route, and allows switching product.
        self.api('/control/team', {'action': 'unbind_member', 'team_id': tid, 'member': m1})
        self.assertFalse(self.api('/agy-cli/poll', {'route': route})['bound'])
        self.api('/control/team', {'action': 'member', 'team_id': tid, 'member': m1, 'name': '队员1', 'product': 'codex'})
        with self.store.connect() as db:
            st = db.execute('SELECT delivered FROM team_messages WHERE team_id=? AND recipient=?', (tid, m1)).fetchone()[0]
            self.assertEqual(st, 'canceled')

    def test_concurrent_control_baseline_init_and_worktree_cache_generation(self):
        import subprocess
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / 'repo'
            repo.mkdir()
            git_env = {'GIT_AUTHOR_NAME': 'T', 'GIT_AUTHOR_EMAIL': 't@e.com',
                       'GIT_COMMITTER_NAME': 'T', 'GIT_COMMITTER_EMAIL': 't@e.com', 'PATH': ''}
            import os
            git_env['PATH'] = os.environ.get('PATH', '')
            subprocess.run(['git', '-C', str(repo), 'init', '-b', 'main'], check=True, capture_output=True)
            (repo / 'AGENTS.md').write_text('# Rules\ninitial\n', encoding='utf-8')
            subprocess.run(['git', '-C', str(repo), 'add', 'AGENTS.md'], check=True, capture_output=True)
            subprocess.run(['git', '-C', str(repo), 'commit', '-m', 'init'], check=True, capture_output=True, env=git_env)

            tid = self.api('/control/team', {'action': 'create', 'name': '并发缓存队', 'workspace': str(repo)})['team_id']

            # 1. Two concurrent GET /control on first baseline must create exactly 1 initial revision.
            barrier = threading.Barrier(2)
            results = []
            def worker():
                barrier.wait()
                results.append(self.api('/control'))
            th1 = threading.Thread(target=worker)
            th2 = threading.Thread(target=worker)
            th1.start(); th2.start(); th1.join(); th2.join()
            self.assertEqual(len(results), 2)
            with self.store.connect() as db:
                rev_cnt = db.execute(
                    "SELECT COUNT(*) FROM doc_revisions WHERE team_id=? AND doc_key='agents' AND source='initial'",
                    (tid,),
                ).fetchone()[0]
                self.assertEqual(rev_cnt, 1)

            # 2. Cached worktrees avoid re-spawning discover_worktrees on subsequent /control polls,
            #    yet external edit to AGENTS.md is still detected immediately!
            with patch('server.store.discover_worktrees', side_effect=AssertionError('should hit cache')):
                (repo / 'AGENTS.md').write_text('# Rules\nexternally edited\n', encoding='utf-8')
                ctrl = self.api('/control')
                self.assertEqual(len(ctrl['alerts']), 1)

            # 3. Generation guard rejects stale slow read from polluting cache after invalidation.
            self.store.invalidate_team_cache()
            entered = threading.Event()
            release = threading.Event()
            def slow_discover(ws):
                entered.set()
                release.wait(timeout=4)
                return [{'path': str(repo), 'relative': '', 'branch': 'stale', 'is_root': True}]

            with patch('server.store.discover_worktrees', side_effect=slow_discover):
                t_slow = threading.Thread(target=lambda: self.store.get_cached_worktrees(tid, str(repo)))
                t_slow.start()
                self.assertTrue(entered.wait(timeout=3))
                self.store.invalidate_team_cache(tid)
                release.set()
                t_slow.join(timeout=3)
            with self.store._cache_lock:
                self.assertNotIn((tid, str(repo)), self.store._worktree_cache)

    def test_codex_observed_dedupe_config_ownership_and_task_runner_idle(self):
        from server.config_utils import mcp_config
        from teams import Conflict

        # 1. Empty DB reports no legacy Claude tasks (so TaskRunner is not started).
        self.assertFalse(self.store.has_legacy_claude_tasks())
        self.store.submit('legacy-req-1', 'old task', recipient='claude', connected=True, team_id=1)
        self.assertTrue(self.store.has_legacy_claude_tasks())

        # 2. mcp_config allows format-only whitespace differences but preserves Conflict on user extra fields.
        entry = ['C:/Dev/Python311/python.exe', 'D:/Repo/project_agent.py', 'mcp', '58767']
        installed = mcp_config(None, entry, True)
        reformatted = installed.replace(b'\n', b'\r\n').replace(b' = ', b'  =  ')
        # Format-only diff succeeds without allow_replace=True.
        updated = mcp_config(reformatted, entry, True, allow_replace=False)
        self.assertIsNotNone(updated)
        # User-added custom key inside managed block MUST still raise Conflict!
        tampered = installed.replace(b'# END Team Hub project MCP', b'timeout = 99\n# END Team Hub project MCP')
        with self.assertRaises(Conflict):
            mcp_config(tampered, entry, True, allow_replace=False)

        # 3. Codex project hook deduplication only activates when global hook is BOTH configured (with codex_mcp) AND observed on this port/version.
        from workspace import HOOK_SCHEMA_VERSION
        tid, ws = self.team('HookDedupeTeam')
        port = self.server.server_port
        fake_global = {'codex_mcp': True, 'codex_ticket_hook': True, 'codex_steer_hook': True}
        with patch('workspace.global_access_status', return_value=fake_global):
            # Not yet observed -> project .codex/hooks.json keeps all 5 events!
            self.api('/control/project', {'team_id': tid, 'action': 'install'})
            h1 = json.loads((ws / '.codex' / 'hooks.json').read_text(encoding='utf-8'))['hooks']
            self.assertEqual(set(h1.keys()), {'SessionStart', 'UserPromptSubmit', 'PreToolUse', 'PostToolUse', 'Stop'})

            # Wrong port/version observation does NOT trigger dedupe.
            with self.store.connect() as db:
                db.execute("INSERT INTO project_hook_events VALUES (0, 'codex_global', 1.0, '99999:1:PreToolUse')")
            self.api('/control/project', {'team_id': tid, 'action': 'sync'})
            h_wrong = json.loads((ws / '.codex' / 'hooks.json').read_text(encoding='utf-8'))['hooks']
            self.assertEqual(set(h_wrong.keys()), {'SessionStart', 'UserPromptSubmit', 'PreToolUse', 'PostToolUse', 'Stop'})

            # Matching port + schema version observation -> safely dedupes to 2 events!
            with self.store.connect() as db:
                db.execute(
                    "INSERT OR REPLACE INTO project_hook_events VALUES (0, 'codex_global', 2.0, ?)",
                    (f'{port}:{HOOK_SCHEMA_VERSION}:PreToolUse',),
                )
            self.api('/control/project', {'team_id': tid, 'action': 'sync'})
            h2 = json.loads((ws / '.codex' / 'hooks.json').read_text(encoding='utf-8'))['hooks']
            self.assertEqual(set(h2.keys()), {'SessionStart', 'UserPromptSubmit'})

            # If restoring any project fails during global-access remove, abort removal (409) with structured failed_teams and do NOT call configure_global_access!
            with patch.object(self.store.projects, 'change', side_effect=Conflict('磁盘冲突')), \
                 patch('server.routes_control.configure_global_access') as mock_cfg:
                err_resp = self.api('/control/global-access', {'action': 'remove'}, status=409)
                self.assertIn('HookDedupeTeam', err_resp['error'])
                self.assertTrue(err_resp.get('retryable'))
                self.assertEqual(len(err_resp.get('failed_teams', [])), 1)
                self.assertEqual(err_resp['failed_teams'][0]['team_id'], tid)
                self.assertEqual(err_resp['failed_teams'][0]['name'], 'HookDedupeTeam')
                mock_cfg.assert_not_called()

            # Normal removal restores full 5 project events first!
            with patch('server.routes_control.configure_global_access', return_value={'updated': True}) as mock_cfg:
                self.api('/control/global-access', {'action': 'remove'})
                mock_cfg.assert_called_once()
            h3 = json.loads((ws / '.codex' / 'hooks.json').read_text(encoding='utf-8'))['hooks']
            self.assertEqual(set(h3.keys()), {'SessionStart', 'UserPromptSubmit', 'PreToolUse', 'PostToolUse', 'Stop'})

        # 4. Projects.change('sync') rejects third-party executable inside managed TOML block (cannot bypass ownership).
        toml_path = ws / '.codex' / 'config.toml'
        toml_path.write_text(
            '# BEGIN Team Hub project MCP\n[mcp_servers.team_hub]\n'
            'command = "C:/Other/evil.exe"\nargs = ["other.py"]\n# END Team Hub project MCP\n',
            encoding='utf-8',
        )
        self.api('/control/project', {'team_id': tid, 'action': 'sync'}, status=409)

    def test_post_review_regressions_snapshot_consistency_locks_unicode_and_solo(self):
        # 1. Baseline & initial revision always share identical content_hash even if file changes after digest cache.
        tid, ws = self.team('SnapshotTeam')
        ag = ws / 'AGENTS.md'
        ag.write_text('# V1\noriginal content\n', encoding='utf-8')
        # Pre-populate file_hash_cache with stale digest to prove missing-baseline path ignores digest-only cache!
        st = ag.stat()
        self.store._file_hash_cache[str(ag)] = ((st.st_mtime_ns, st.st_size), 'stale-fake-digest')
        self.api('/control')
        with self.store.connect() as db:
            b = db.execute("SELECT content_hash FROM doc_baselines WHERE team_id=? AND doc_key='agents'", (tid,)).fetchone()
            r = db.execute("SELECT content_hash FROM doc_revisions WHERE team_id=? AND doc_key='agents' AND source='initial'", (tid,)).fetchone()
            self.assertIsNotNone(b)
            self.assertIsNotNone(r)
            self.assertEqual(b['content_hash'], r['content_hash'])
            self.assertNotEqual(b['content_hash'], 'stale-fake-digest')

        # 2. archive_check detects submitting blocker BEFORE removing project Hooks.
        m = self.member(tid, '忙碌队员', 'agy_cli')
        self.api('/control/message/send', {'team_id': tid, 'to': '忙碌队员', 'text': '正在发送'}, status=202)
        with self.store.connect() as db:
            db.execute("UPDATE team_messages SET delivered='submitting' WHERE team_id=? AND recipient=?", (tid, m))
        self.api('/control/team', {'action': 'archive_check', 'team_id': tid}, status=409)

        # 3. workspace_lock does NOT block client /agy-cli/poll under members_lock during slow /control/project sync.
        self.api('/control/project', {'team_id': tid, 'action': 'install'})
        entered = threading.Event()
        release = threading.Event()
        orig_change = self.store.projects.change
        def slow_change(*args, **kwargs):
            entered.set()
            release.wait(timeout=4)
            return orig_change(*args, **kwargs)

        with patch.object(self.store.projects, 'change', side_effect=slow_change):
            t_sync = threading.Thread(target=lambda: self.api('/control/project', {'team_id': tid, 'action': 'sync'}))
            t_sync.start()
            self.assertTrue(entered.wait(timeout=3))
            # While /control/project holds workspace_lock, client /agy-cli/poll returns immediately without blocking!
            poll_resp = self.api('/agy-cli/poll', {'route': 'nonexistent-route'})
            self.assertFalse(poll_resp['bound'])
            release.set()
            t_sync.join(timeout=4)

        # 4. solo add_team rejects members=[], AGY CLI poll reports mode='solo', and Unicode casefold (Straße/STRASSE) resolves cleanly.
        t_uni = self.api('/control/team', {'action': 'create', 'mode': 'peer', 'name': 'Straße / Team'})['team_id']
        m_uni = self.api('/control/team', {'action': 'member', 'team_id': t_uni, 'name': '队长', 'product': 'agy_cli'})['member']
        g = self.api('/control/cross-group', {'action': 'create', 'name': 'Unicode与Solo组'})['group_id']
        self.api('/control/cross-group', {'action': 'add_team', 'group_id': g, 'team_id': t_uni, 'members': [m_uni]})
        solo = self.api('/control/cross-group', {'action': 'add_solo_member', 'group_id': g, 'name': '单人顾问', 'product': 'agy_cli'})
        solo_tid, solo_mid = solo['team_id'], solo['member']
        g2 = self.api('/control/cross-group', {'action': 'create', 'name': '第二组'})['group_id']
        self.api('/control/cross-group', {'action': 'add_team', 'group_id': g2, 'team_id': solo_tid, 'members': []}, status=409)

        code = self.api('/control/agy-cli', {'team_id': solo_tid, 'member': solo_mid})['code']
        solo_route = self.api('/agy-cli/bind', {'code': code, 'session_id': str(uuid.uuid4())})['route']
        solo_poll = self.api('/agy-cli/poll', {'route': solo_route})
        self.assertEqual(solo_poll['mode'], 'solo')
        # Send from solo using uppercase STRASSE (casefold length expansion!) to 'Straße / Team / 队长'
        self.api('/agy-cli/send', {'route': solo_route, 'to': 'STRASSE / TEAM / 队长', 'text': 'Unicode折叠匹配测试'}, status=202)

    def test_round2_concurrency_and_exact_ownership_regressions(self):
        import sys
        from server.config_utils import AGENT, register_hooks
        from teams import Conflict
        from workspace import HOOK_SCHEMA_VERSION, discover_worktrees

        # 1. P1.1: Unbind vs old route/ticket send are serialized under members_lock; old credentials never enqueue after unbind.
        tid, ws = self.team('RaceTeam')
        m_sender = self.member(tid, '发件人', 'agy_cli')
        m_recv = self.member(tid, '收件人', 'agy_cli')
        m_codex = self.member(tid, 'Codex队员', 'codex')
        code = self.api('/control/agy-cli', {'team_id': tid, 'member': m_sender})['code']
        route = self.api('/agy-cli/bind', {'code': code, 'session_id': str(uuid.uuid4())})['route']

        # Verify messages.send executes while members_lock is held (zero TOCTOU window between auth and enqueue).
        lock_held_during_send = []
        orig_send = self.store.messages.send
        def checked_send(*args, **kwargs):
            lock_held_during_send.append(self.server.members_lock.locked())
            return orig_send(*args, **kwargs)

        with patch.object(self.store.messages, 'send', side_effect=checked_send):
            self.api('/agy-cli/send', {'route': route, 'to': '收件人', 'text': '锁内发信'}, status=202)
        self.assertEqual(lock_held_during_send, [True])

        # Barrier race between unbind_member and old-route send: if unbind wins, send gets 409 and enqueues 0 new rows.
        barrier = threading.Barrier(2)
        send_status = {}
        def racer_unbind():
            barrier.wait(timeout=4)
            self.api('/control/team', {'action': 'unbind_member', 'team_id': tid, 'member': m_sender})
        def racer_send():
            barrier.wait(timeout=4)
            code_http, _, _ = _raw_http(
                self.server.server_port,
                'POST',
                '/agy-cli/send',
                headers={'Authorization': f'Bearer {TOKEN}', 'Content-Type': 'application/json'},
                body=json.dumps({'route': route, 'to': '收件人', 'text': '竞态旧route'}),
            )
            send_status['code'] = code_http

        t1 = threading.Thread(target=racer_unbind)
        t2 = threading.Thread(target=racer_send)
        t1.start()
        t2.start()
        t1.join(timeout=5)
        t2.join(timeout=5)
        self.assertIn(send_status.get('code'), (202, 409))
        # After unbind has completed, old route MUST always return 409 and never enqueue.
        with self.store.connect() as db:
            before_cnt = db.execute('SELECT COUNT(*) FROM team_messages WHERE team_id=?', (tid,)).fetchone()[0]
        self.api('/agy-cli/send', {'route': route, 'to': '收件人', 'text': '解绑后必拒'}, status=409)
        with self.store.connect() as db:
            after_cnt = db.execute('SELECT COUNT(*) FROM team_messages WHERE team_id=?', (tid,)).fetchone()[0]
        self.assertEqual(before_cnt, after_cnt)

        # Codex ticket issued before unbind MUST also be rejected after unbind_member clears tool_tickets/binding.
        codex_tid = str(uuid.uuid4())
        with self.store.connect() as db:
            db.execute('INSERT INTO codex_bindings(member,thread_id,rollout) VALUES (?,?,?)', (m_codex, codex_tid, ''))
        ticket = self.api('/project/ticket', {'session_id': codex_tid, 'tool': 'send', 'scope': 'global'})['ticket']
        self.api('/control/team', {'action': 'unbind_member', 'team_id': tid, 'member': m_codex})
        self.api('/project/tool', {'ticket': ticket, 'to': '收件人', 'text': '旧票据必拒'}, status=409)

        # 2. P1.2: Deploy and archive share workspace_lock -> members_lock ordering AND Projects.change rolls back if archived directly.
        tid_arch, ws_arch = self.team('DeployArchiveRace')
        entered_wt = threading.Event()
        release_wt = threading.Event()
        def slow_wt(root):
            entered_wt.set()
            release_wt.wait(timeout=4)
            return discover_worktrees(root)

        archive_result = {}
        with patch('workspace.discover_worktrees', side_effect=slow_wt):
            t_inst = threading.Thread(target=lambda: self.api('/control/project', {'team_id': tid_arch, 'action': 'install'}))
            t_inst.start()
            self.assertTrue(entered_wt.wait(timeout=3))
            def try_archive():
                archive_result['resp'] = self.api('/control/team', {'action': 'archive', 'team_id': tid_arch}, status=409)
            t_arch = threading.Thread(target=try_archive)
            t_arch.start()
            # Give archive thread time to hit workspace_lock; it must NOT finish while install holds workspace_lock.
            t_arch.join(timeout=0.15)
            self.assertTrue(t_arch.is_alive())
            release_wt.set()
            t_inst.join(timeout=5)
            t_arch.join(timeout=5)
        with self.store.connect() as db:
            row = db.execute('SELECT archived FROM teams WHERE id=?', (tid_arch,)).fetchone()
            dep = db.execute('SELECT 1 FROM project_deployments WHERE team_id=?', (tid_arch,)).fetchone()
        self.assertEqual(row['archived'], 0)
        self.assertIsNotNone(dep)

        # Direct Projects.change() defense-in-depth: if Team is archived in DB mid-install, rollback written files & raise Conflict!
        tid_direct, ws_direct = self.team('DirectRollbackTeam')
        def archive_mid_scan(root):
            with self.store.connect() as db:
                db.execute('UPDATE teams SET archived=1 WHERE id=?', (tid_direct,))
                db.commit()
            return discover_worktrees(root)
        with patch('workspace.discover_worktrees', side_effect=archive_mid_scan):
            with self.assertRaises(Conflict):
                self.store.projects.change(tid_direct, 'install', self.server.server_port)
        self.assertFalse((ws_direct / '.codex' / 'hooks.json').exists())
        with self.store.connect() as db:
            self.assertIsNone(db.execute('SELECT 1 FROM project_deployments WHERE team_id=?', (tid_direct,)).fetchone())

        # 3. P1.3: Global-access remove restores all 5 project events even when an in-flight /project/ticket writes codex_global mid-sync!
        tid_g, ws_g = self.team('GlobalRemoveRaceTeam')
        m_g = self.member(tid_g, '全局队员', 'codex')
        g_thread = str(uuid.uuid4())
        with self.store.connect() as db:
            db.execute('INSERT INTO codex_bindings(member,thread_id,rollout) VALUES (?,?,?)', (m_g, g_thread, ''))
        port = self.server.server_port
        fake_global = {'codex_mcp': True, 'codex_ticket_hook': True, 'codex_steer_hook': True}
        with patch('workspace.global_access_status', return_value=fake_global):
            with self.store.connect() as db:
                db.execute(
                    "INSERT OR REPLACE INTO project_hook_events VALUES (0, 'codex_global', 1.0, ?)",
                    (f'{port}:{HOOK_SCHEMA_VERSION}:PreToolUse',),
                )
            self.api('/control/project', {'team_id': tid_g, 'action': 'install'})
            h_deduped = json.loads((ws_g / '.codex' / 'hooks.json').read_text(encoding='utf-8'))['hooks']
            self.assertEqual(set(h_deduped.keys()), {'SessionStart', 'UserPromptSubmit'})

            # Inject a live /project/ticket call right inside discover_worktrees during /control/global-access remove!
            def fire_global_ticket_mid_scan(root):
                self.api('/project/ticket', {'session_id': g_thread, 'tool': 'roster', 'scope': 'global'})
                return discover_worktrees(root)
            with patch('workspace.discover_worktrees', side_effect=fire_global_ticket_mid_scan), \
                 patch('server.routes_control.configure_global_access', return_value={'updated': True}) as mock_cfg:
                self.api('/control/global-access', {'action': 'remove'})
                mock_cfg.assert_called_once()
            h_restored = json.loads((ws_g / '.codex' / 'hooks.json').read_text(encoding='utf-8'))['hooks']
            self.assertEqual(set(h_restored.keys()), {'SessionStart', 'UserPromptSubmit', 'PreToolUse', 'PostToolUse', 'Stop'})

        # 4. P1.4: TOML ownership rejects same AGENT with different executable, different mode (route-mcp), different port,
        #          or relative script/executable paths even when Hub runs from repo root CWD;
        #          register_hooks preserves another checkout's or relative-script hook of the same product & team_id.
        toml_path = ws_g / '.codex' / 'config.toml'
        for bad_cmd, bad_args in (
            ('C:/OtherPython/python.exe', [str(AGENT), 'mcp', str(port)]),
            (sys.executable, [str(AGENT), 'route-mcp', str(port)]),
            (sys.executable, [str(AGENT), 'mcp', '65432']),
            (sys.executable, ['project_agent.py', 'mcp', str(port)]),
            ('python', [str(AGENT), 'mcp', str(port)]),
        ):
            toml_path.write_text(
                '# BEGIN Team Hub project MCP\n[mcp_servers.team_hub]\n'
                f'command = {json.dumps(bad_cmd)}\nargs = {json.dumps(bad_args)}\n# END Team Hub project MCP\n',
                encoding='utf-8',
            )
            self.api('/control/project', {'team_id': tid_g, 'action': 'sync'}, status=409)

        # Cross-checkout and relative-path isolation in register_hooks:
        # neither another checkout's hook nor a worktree-local relative 'project_agent.py' hook may be deleted.
        other_cmd = f'"{sys.executable}" D:/OtherCheckout/project_agent.py hook codex global {port}'
        rel_cmd = f'"{sys.executable}" project_agent.py hook codex global {port}'
        this_cmd = f'"{sys.executable}" {str(AGENT).replace(chr(92), "/")} hook codex global {port}'
        settings = {
            'hooks': {
                'PreToolUse': [
                    {'matcher': '.*', 'hooks': [{'type': 'command', 'command': other_cmd, 'timeout': 4}]},
                    {'matcher': '.*', 'hooks': [{'type': 'command', 'command': rel_cmd, 'timeout': 4}]},
                ]
            }
        }
        register_hooks(
            settings,
            {'PreToolUse': '^mcp__team_hub__team_(send|members|whoami)$'},
            this_cmd,
            True,
            product='codex',
            team_id='global',
            port=port,
            expected_command=sys.executable,
        )
        cmds_after_install = [g['hooks'][0]['command'] for g in settings['hooks']['PreToolUse']]
        self.assertIn(other_cmd, cmds_after_install)
        self.assertIn(rel_cmd, cmds_after_install)
        self.assertIn(this_cmd, cmds_after_install)
        register_hooks(
            settings,
            {'PreToolUse': '^mcp__team_hub__team_(send|members|whoami)$'},
            this_cmd,
            False,
            product='codex',
            team_id='global',
            port=port,
            expected_command=sys.executable,
        )
        cmds_after_remove = [g['hooks'][0]['command'] for g in settings['hooks']['PreToolUse']]
        self.assertEqual(cmds_after_remove, [other_cmd, rel_cmd])

    def test_team_rename_and_switcher_single_line_badge_assets(self):
        # 1. Structured and peer teams can be renamed, updating both /control teams and cross-group views; solo rejects 409.
        tid_s, _ = self.team('Old-Structured')
        tid_p = self.api('/control/team', {'action': 'create', 'mode': 'peer', 'name': 'Old-Peer'})['team_id']
        gid = self.api('/control/cross-group', {'action': 'create', 'name': 'Rename-Group'})['group_id']
        self.api('/control/cross-group', {'action': 'add_team', 'group_id': gid, 'team_id': tid_s})
        solo = self.api('/control/cross-group', {
            'action': 'add_solo_member', 'group_id': gid, 'name': 'solo-x', 'product': 'antigravity',
        })

        self.api('/control/team', {'action': 'rename', 'team_id': tid_s, 'name': 'New-Structured'})
        self.api('/control/team', {'action': 'rename', 'team_id': tid_p, 'name': 'New-Peer'})
        self.api('/control/team', {'action': 'rename', 'team_id': solo['team_id'], 'name': 'Blocked'}, 409)

        ctrl = self.api('/control')
        by_id = {t['id']: t['name'] for t in ctrl['teams']}
        self.assertEqual(by_id[tid_s], 'New-Structured')
        self.assertEqual(by_id[tid_p], 'New-Peer')
        grp = next(g for g in ctrl['cross_groups'] if g['id'] == gid)
        self.assertIn('New-Structured', [t['name'] for t in grp['teams']])

        # 2. Console assets expose Team rename dialog/button and enforce single-line switcher pill badges.
        from urllib.request import urlopen
        html = urlopen(f'http://127.0.0.1:{self.server.server_port}/manage', timeout=5).read().decode('utf-8')
        css = urlopen(f'http://127.0.0.1:{self.server.server_port}/manage/console.css', timeout=5).read().decode('utf-8')
        self.assertIn('id="team-rename-btn"', html)
        self.assertIn('id="rename-team-dialog"', html)
        self.assertIn('.switcher-trigger .tag-soft', css)
        self.assertIn('white-space: nowrap;', css)


if __name__ == '__main__':
    unittest.main()
