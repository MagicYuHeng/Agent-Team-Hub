import argparse
import hmac
import json
import logging
import os
import socket
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from claude_worker import ClaudeWorker, WorkerError
from codex_native import CodexRunner, rollout_turn_state
from server.config_utils import REPO_ROOT
from server.http_utils import required_text
from server.routes_clients import (
    handle_acp_request,
    handle_agy_cli_request,
    handle_antigravity_request,
    handle_claude_hook_request,
    handle_desktop_request,
    handle_peer_request,
    handle_project_request,
)
from server.routes_control import handle_control_post
from server.store import TaskStore
from teams import Conflict


CONSOLE_FILES = {
    '/manage': ('index.html', 'text/html'),
    '/manage/console.css': ('console.css', 'text/css'),
    '/manage/console.js': ('console.js', 'text/javascript'),
    '/manage/modules/core.js': ('modules/core.js', 'text/javascript'),
    '/manage/modules/switcher.js': ('modules/switcher.js', 'text/javascript'),
    '/manage/modules/cross_groups.js': ('modules/cross_groups.js', 'text/javascript'),
    '/manage/modules/members.js': ('modules/members.js', 'text/javascript'),
    '/manage/modules/messages.js': ('modules/messages.js', 'text/javascript'),
    '/manage/modules/workspace.js': ('modules/workspace.js', 'text/javascript'),
    '/manage/modules/docs_diff.js': ('modules/docs_diff.js', 'text/javascript'),
    '/manage/modules/docs_studio.js': ('modules/docs_studio.js', 'text/javascript'),
}


class TaskRunner:
    def __init__(self, store, worker):
        self.store = store
        self.worker = worker
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.run, name='task-runner')

    def run(self):
        while not self.stop.is_set():
            task = self.store.claim()
            if task is None:
                if not self.store.has_legacy_claude_tasks():
                    break
                self.stop.wait(5.0)
                continue
            task_id = task['task_id']
            instruction = task['instruction']
            try:
                session_id, result = self.worker.run(instruction)
            except (WorkerError, OSError) as error:
                logging.warning('Claude task %s failed (%s)', task_id, type(error).__name__)
                self.store.finish(task_id, 'failed', str(error))
            else:
                self.store.finish(task_id, 'completed', result, session_id)

    def close(self):
        self.stop.set()
        if self.worker is not None:
            self.worker.close()
        if self.thread.is_alive():
            self.thread.join()


class HubServer(ThreadingHTTPServer):
    allow_reuse_address = False

    def __init__(self, address, store, token, bearer_only=False):
        self.store = store
        self.token = f'Bearer {token}'.encode('ascii')
        self.bearer_only = bool(bearer_only)
        self.members = {}
        self.members_lock = threading.Lock()
        self.workspace_lock = threading.Lock()
        self.tool_tickets = {}
        self.antigravity_proofs = {}
        self.codex_hook_sessions = {}
        self.codex_active_turns = {}
        self.codex_mcp_last_seen = 0.0
        self.claude_hook_dedupe = {}
        self.desktop_claims = {}
        self.desktop_claim_ttl = 15.0
        super().__init__(address, HubHandler)

    def settle_desktop_claim(self, member, instance=None):
        rec = self.desktop_claims.get(member)
        if not rec:
            return False
        if instance is not None and rec['instance'] != instance:
            return False
        try:
            settled = self.store.messages.settle_unconfirmed_desktop_claim(rec['team_id'], member, rec['id'])
        except sqlite3.Error as exc:
            logging.warning('Transient DB error settling desktop claim for %s (%s); retaining for retry.',
                            member, type(exc).__name__)
            return False
        if self.desktop_claims.get(member) is rec:
            self.desktop_claims.pop(member, None)
        return settled

    def expire_desktop_claims(self, now=None):
        now = time.monotonic() if now is None else now
        for member, rec in list(self.desktop_claims.items()):
            owner = self.members.get(member)
            if rec['expires_at'] <= now or not owner or owner[0] != rec['instance']:
                self.settle_desktop_claim(member, rec['instance'])

    def clear_detached_sessions(self, members=(), threads=()):
        member_set = set(members or ())
        thread_set = set(threads or ())
        for m in member_set:
            self.settle_desktop_claim(m)
            self.members.pop(m, None)
        if member_set or thread_set:
            self.tool_tickets = {
                k: v for k, v in self.tool_tickets.items()
                if v[0] not in member_set and v[3] not in thread_set
            }
        for tid in thread_set:
            self.codex_active_turns.pop(tid, None)
            self.codex_hook_sessions.pop(tid, None)

    def note_codex_mcp_heartbeat(self):
        self.codex_mcp_last_seen = time.monotonic()

    def codex_liveness(self):
        now = time.monotonic()
        mcp_alive = self.codex_mcp_last_seen > 0.0 and (now - self.codex_mcp_last_seen) <= 35.0
        active_threads = {tid for tid, exp in self.codex_active_turns.items() if exp > now}
        return {'mcp_alive': mcp_alive, 'active_threads': active_threads}

    def note_codex_hook(self, session_id, event, stop_active=False):
        if not isinstance(session_id, str) or not session_id:
            return
        now = time.monotonic()
        self.codex_hook_sessions[session_id] = now
        if event == 'Stop' and stop_active:
            self.codex_active_turns.pop(session_id, None)
        elif event in ('UserPromptSubmit', 'PreToolUse', 'PostToolUse', 'Stop'):
            self.codex_active_turns[session_id] = now + 180

    def should_defer_codex_to_hook(self, session_id, rollout_path=None):
        if not session_id:
            return False
        now = time.monotonic()
        last_hook = self.codex_hook_sessions.get(session_id)
        if not last_hook or (now - last_hook) > 86400:
            return False
        state = rollout_turn_state(rollout_path) if rollout_path else 'unknown'
        if state == 'idle':
            self.codex_active_turns.pop(session_id, None)
            return False
        if state == 'busy':
            return True
        return self.codex_active_turns.get(session_id, 0) > now

    def server_bind(self):
        if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def expire_members(self):
        now = time.monotonic()
        self.tool_tickets = {key: ticket for key, ticket in self.tool_tickets.items() if ticket[2] > now}
        self.antigravity_proofs = {key: proof for key, proof in self.antigravity_proofs.items() if proof[1] > now}
        self.claude_hook_dedupe = {key: val for key, val in self.claude_hook_dedupe.items() if val[1] > now}
        for name, (instance, last_seen, _) in list(self.members.items()):
            if now - last_seen > 60:
                self.settle_desktop_claim(name, instance)
                self.store.interrupt_member(name, instance)
                del self.members[name]
        self.expire_desktop_claims(now)

    def service_actions(self):
        with self.members_lock:
            self.expire_members()


class HubHandler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(5)
        super().setup()

    def log_message(self, *args):
        pass

    def respond(self, status, body):
        if status == 401 and getattr(self, 'command', None) == 'POST':
            try:
                cl = int(self.headers.get('Content-Length', '0'))
                if 0 < cl <= 4096:
                    self.rfile.read(cl)
            except (ValueError, OSError):
                pass
        payload = json.dumps(body, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(payload)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(payload)

    def authorize(self):
        supplied = self.headers.get('Authorization', '').encode('utf-8')
        if hmac.compare_digest(supplied, self.server.token):
            return True
        self.respond(401, {'error': 'A valid Hub bearer token is required.'})
        return False

    def authorize_console(self, method):
        supplied = self.headers.get('Authorization', '').encode('utf-8')
        if hmac.compare_digest(supplied, self.server.token):
            return True
        if self.server.bearer_only:
            self.respond(401, {'error': 'A valid Hub bearer token is required.'})
            return False
        if not self.path.startswith('/') or self.path.startswith('//'):
            self.respond(401, {'error': 'Invalid console request target.'})
            return False
        if any(k.lower().startswith('x-forwarded-') for k in self.headers.keys()):
            self.respond(401, {'error': 'Forwarded proxy requests require Bearer authentication.'})
            return False
        hosts = self.headers.get_all('Host') or []
        if len(hosts) != 1:
            self.respond(401, {'error': 'A single loopback Host header is required.'})
            return False
        host = hosts[0].strip().lower()
        port = self.server.server_port
        if host not in (f'127.0.0.1:{port}', f'localhost:{port}'):
            self.respond(401, {'error': 'Console access is restricted to direct loopback.'})
            return False
        console_hdrs = self.headers.get_all('X-Team-Hub-Console') or []
        if len(console_hdrs) != 1 or console_hdrs[0].strip() != '1':
            self.respond(401, {'error': 'Console same-origin header or Hub bearer token is required.'})
            return False
        expected_origin = f'http://{host}'
        origins = self.headers.get_all('Origin') or []
        if len(origins) > 1:
            self.respond(401, {'error': 'Multiple Origin headers are not permitted.'})
            return False
        if origins:
            origin = origins[0].strip().lower()
            if origin == 'null' or origin != expected_origin:
                self.respond(401, {'error': 'Cross-origin console requests are rejected.'})
                return False
        elif method == 'POST':
            self.respond(401, {'error': 'Console POST requests require a matching same-origin Origin header.'})
            return False
        fetch_sites = self.headers.get_all('Sec-Fetch-Site') or []
        if len(fetch_sites) > 1:
            self.respond(401, {'error': 'Multiple Sec-Fetch-Site headers are not permitted.'})
            return False
        if fetch_sites and fetch_sites[0].strip().lower() != 'same-origin':
            self.respond(401, {'error': 'Cross-site console requests are rejected.'})
            return False
        if method == 'POST':
            ctype = (self.headers.get('Content-Type') or '').split(';', 1)[0].strip().lower()
            if ctype != 'application/json':
                self.respond(401, {'error': 'Console POST requests must send application/json.'})
                return False
        return True

    def read_json(self, max_bytes=64 * 1024):
        size = int(self.headers.get('Content-Length', '0'))
        if not 0 < size <= max_bytes:
            raise ValueError(f'Request body must be between 1 byte and {max_bytes} bytes.')
        body = json.loads(self.rfile.read(size))
        if not isinstance(body, dict):
            raise ValueError('Expected a JSON object.')
        return body

    def do_GET(self):
        parsed = urlsplit(self.path)
        route = parsed.path
        if route == '/health':
            self.respond(200, {'status': 'ok'})
        elif route in CONSOLE_FILES:
            self.serve_console(route)
        elif route == '/control':
            if not self.authorize_console('GET'):
                return
            query = parse_qs(parsed.query)
            force_refresh = '1' in query.get('force', [])
            with self.server.members_lock:
                self.server.expire_members()
                bindings_snapshot = dict(self.server.members)
                codex_snapshot = self.server.codex_liveness()
            state = self.server.store.console_state(
                bindings_snapshot, self.server.server_port,
                codex_status=codex_snapshot, force_refresh=force_refresh,
            )
            self.respond(200, state)
        elif self.authorize():
            if route == '/inbox':
                self.respond(200, {'message': None})
            else:
                self.respond(404, {'error': 'Unknown endpoint.'})

    def do_POST(self):
        is_control = self.path.startswith('/control/')
        if is_control:
            if not self.authorize_console('POST'):
                return
        elif not self.authorize():
            return
        try:
            if self.path in ('/tasks', '/inbox/ack'):
                self.respond(410, {'error': '请在当前原会话重新绑定 Team Hub。'})
            elif is_control and handle_control_post(self):
                return
            elif self.path.startswith('/antigravity/'):
                self.antigravity_request()
            elif self.path.startswith('/acp/'):
                self.acp_request()
            elif self.path.startswith('/agy-cli/'):
                self.agy_cli_request()
            elif self.path.startswith('/desktop/'):
                self.desktop_request()
            elif self.path.startswith('/hook/claude/'):
                handle_claude_hook_request(self)
            elif self.path.startswith('/project/'):
                self.project_request()
            else:
                self.respond(404, {'error': 'Unknown endpoint.'})
        except Conflict as error:
            self.respond(409, {'error': str(error)})
        except (ValueError, UnicodeError, OSError) as error:
            self.respond(400, {'error': str(error)})
        except sqlite3.Error as error:
            logging.warning('Transient database error on %s (%s)', self.path, type(error).__name__)
            self.respond(500, {'error': '本机数据库暂时繁忙，请稍后重试。'})

    def serve_console(self, route=None):
        filename, content_type = CONSOLE_FILES[route or self.path]
        path = REPO_ROOT / 'console' / filename
        content = path.read_bytes()
        self.send_response(200)
        self.send_header('Content-Type', f'{content_type}; charset=utf-8')
        self.send_header('Content-Length', str(len(content)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy',
                         "default-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
        self.end_headers()
        self.wfile.write(content)

    def peer_request(self, action, team, member, body):
        handle_peer_request(self, action, team, member, body)

    def antigravity_request(self):
        handle_antigravity_request(self)

    def acp_request(self):
        handle_acp_request(self)

    def agy_cli_request(self):
        handle_agy_cli_request(self)

    def desktop_request(self):
        handle_desktop_request(self)

    def project_request(self):
        handle_project_request(self)


def main():
    parser = argparse.ArgumentParser(description='Run the local Antigravity to Claude team Hub.')
    parser.add_argument('--workspace', type=Path, default=None)
    parser.add_argument('--port', type=int, default=58767)
    parser.add_argument('--database', type=Path, default=Path('.team-hub/team.db'))
    parser.add_argument('--bearer-only', action='store_true',
                        help='Require Bearer token on /control console routes even on loopback.')
    args = parser.parse_args()
    token = os.environ.get('TEAM_HUB_TOKEN', '')
    if len(token) < 32 or not all(33 <= ord(char) <= 126 for char in token):
        parser.error('Set TEAM_HUB_TOKEN to at least 32 printable ASCII characters without spaces.')
    if args.workspace is not None:
        if not args.workspace.is_dir():
            parser.error('--workspace must point to an existing directory.')
        worker_workspace = args.workspace.resolve()
    else:
        default_fixtures = REPO_ROOT / 'fixtures'
        worker_workspace = default_fixtures.resolve() if default_fixtures.is_dir() else None
    bearer_only = bool(args.bearer_only or os.environ.get('TEAM_HUB_CONSOLE_AUTH', '').strip().lower() == 'bearer')
    args.database.parent.mkdir(parents=True, exist_ok=True)
    store = TaskStore(args.database)
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')
    with HubServer(('127.0.0.1', args.port), store, token, bearer_only=bearer_only) as server:
        store.recover()
        runner = None
        if store.has_legacy_claude_tasks() and worker_workspace is not None:
            runner = TaskRunner(store, ClaudeWorker(worker_workspace))
            runner.thread.start()
        codex_runner = CodexRunner(store, server.members_lock, server=server)
        codex_runner.thread.start()
        logging.info('Team Hub listening at http://127.0.0.1:%s', server.server_port)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            codex_runner.close()
            if runner is not None:
                runner.close()


if __name__ == '__main__':
    main()
