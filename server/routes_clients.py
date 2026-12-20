"""Client runtime HTTP route handlers (/antigravity/*, /acp/*, /agy-cli/*, /desktop/*, /project/*)."""

import hashlib
import secrets
import time
import uuid

from server.config_utils import console_python_executable, windowless_python_executable
from server.global_access import acp_mcp_descriptor, agy_cli_wait_command
from server.http_utils import required_text
from teams import Conflict, display_worktree, is_non_structured, team_mode
from workspace import HOOK_SCHEMA_VERSION


def _exec_peer_in_lock(handler, action, team, member, body):
    """Execute write and lightweight peer actions atomically under members_lock.

    Keeping route/binding/ticket verification and send/received persistence in the
    same short members_lock critical section as unbind_member/remove_member/archive
    prevents stale credentials from enqueuing or acking after revocation.
    """
    store = handler.server.store
    team_id = team['id']
    if action in ('send', 'dispatch'):
        name = required_text(body, 'to', 120)
        instruction = required_text(body, 'instruction' if action == 'dispatch' else 'text', 12000)
        request_id = body.get('request_id')
        if request_id is not None:
            request_id = required_text(body, 'request_id', 128)
        response = store.messages.send(team_id, member, name, instruction, request_id, mode=body.get('mode', 'auto'))
        return (202, response)
    if action == 'whoami':
        with store.connect() as db:
            identity = store.teams.member_identity(db, team, member)
        if not identity:
            raise Conflict('当前会话对应的成员已移出 Team。')
        identity.pop('worktree_raw', None)
        return (200, identity)
    if action == 'received':
        ok = store.messages.received(team_id, member, required_text(body, 'id', 128), body.get('revision'))
        return (200 if ok else 409, {'accepted': ok})
    return (404, {'error': 'Unknown member operation.'})


def _snapshot_for_roster(handler, team, member):
    """Capture an authorized point-in-time snapshot under members_lock for lock-free roster reads."""
    handler.server.expire_members()
    return (team, member, dict(handler.server.members), handler.server.codex_liveness())


def handle_peer_roster(handler, team, member, bindings_snapshot, codex_snapshot):
    """Serve read-only roster outside members_lock using the point-in-time snapshot captured at auth."""
    store = handler.server.store
    team_id = team['id']
    non_struct = is_non_structured(team)
    with store.connect() as db:
        roster = store.teams.roster(
            db, team, bindings_snapshot,
            codex_status=codex_snapshot,
            check_rollout_disk=True,
        )
        if non_struct:
            rows = [
                {'name': slot['name'], 'product': slot['product'],
                 'note': slot.get('note', ''), 'online': slot['online']}
                for slot in roster
            ]
        else:
            fields = ('name', 'product', 'role', 'role_revision', 'worktree', 'responsibility', 'online')
            rows = [{key: (display_worktree(slot[key]) if key == 'worktree' else slot[key]) for key in fields}
                    for slot in roster]
        cross_groups = store.cross_groups.member_groups_for_roster(
            db, team_id, member, bindings_snapshot,
            codex_status=codex_snapshot,
            check_rollout_disk=True,
        )
    payload = {'team': team['name'], 'mode': team_mode(team), 'members': rows}
    if cross_groups:
        payload['cross_groups'] = cross_groups
    handler.respond(200, payload)


def handle_peer_request(handler, action, team, member, body):
    if action == 'roster':
        with handler.server.members_lock:
            roster_req = _snapshot_for_roster(handler, team, member)
        handle_peer_roster(handler, *roster_req)
        return
    with handler.server.members_lock:
        peer_response = _exec_peer_in_lock(handler, action, team, member, body)
    handler.respond(*peer_response)


def handle_antigravity_request(handler):
    action = handler.path.split('/')[-1]
    body = handler.read_json()
    store = handler.server.store
    with handler.server.members_lock:
        if action == 'open':
            conversation_id = str(uuid.UUID(required_text(body, 'conversation_id', 36)))
            proof = secrets.token_urlsafe(24)
            handler.server.antigravity_proofs[proof] = (conversation_id, time.monotonic() + 300)
            handler.respond(200, {'proof': proof})
            return
        if action in ('bind', 'poll', 'restore'):
            instance = str(uuid.UUID(required_text(body, 'instance', 36)))
            if action in ('bind', 'restore'):
                key = body.get('proof')
                proof = handler.server.antigravity_proofs.get(key) if isinstance(key, str) else None
                conversation_id = proof[0] if proof and proof[1] > time.monotonic() else None
                if action == 'restore':
                    result = (store.teams.restore_antigravity(instance, conversation_id) if conversation_id else
                              {'bound': False})
                    if result['bound']:
                        handler.server.antigravity_proofs.pop(key, None)
                    handler.respond(200, result)
                    return
                if key is not None and not conversation_id:
                    existing = store.teams.antigravity_window(instance=instance)
                    conversation_id = existing['conversation_id'] if existing else None
                    if not conversation_id:
                        raise Conflict('侧栏验证已过期。请关闭侧栏，从原聊天重新打开。')
            if action == 'bind':
                code = required_text(body, 'code', 10).strip().lower()
                result = store.teams.bind_antigravity(instance, code, conversation_id)
                if conversation_id:
                    handler.server.antigravity_proofs.pop(key, None)
                handler.respond(200, result)
                return
            team = store.teams.antigravity_window(instance=instance)
            if not team:
                handler.respond(200, {'bound': False})
                return
            non_struct = is_non_structured(team)
            handler.respond(200, {'bound': True, 'team': team['name'], 'mode': team_mode(team),
                                  'name': team['alias'],
                                  'label': team['label'], 'route': team['route'], 'active': True,
                                  'role': 'peer' if non_struct else team['roles']['antigravity'],
                                  'hook_observed': False if non_struct else store.projects.observed(team['id'], 'antigravity'),
                                  'delivery': store.messages.next(team['id'], team['member']),
                                  'message': store.inbox(team['id']) if team['captain'] == team['member'] else None})
            return
        route = required_text(body, 'route', 48)
        team = store.teams.antigravity_window(route=route) or store.teams.agy_cli_member(route=route)
        if not team:
            raise Conflict('这个 Antigravity 会话的绑定已失效。')
        if action == 'ack':
            ref = required_text(body, 'ref', 12)
            if team['captain'] != team['member'] or not store.acknowledge_reference(team['id'], ref):
                raise Conflict('该旧结果不属于此窗口。')
            handler.respond(200, {'acknowledged': True})
            return
        if action == 'roster':
            roster_req = _snapshot_for_roster(handler, team, team['member'])
            peer_response = None
        else:
            roster_req = None
            peer_response = _exec_peer_in_lock(handler, action, team, team['member'], body)
    if roster_req is not None:
        handle_peer_roster(handler, *roster_req)
    else:
        handler.respond(*peer_response)


def _acp_poll_payload(handler, route=None, instance=None):
    store = handler.server.store
    team = store.teams.acp_member(route=route, instance=instance, touch=True)
    if not team:
        return {'bound': False}
    return {
        'bound': True,
        'team': team['name'],
        'mode': team_mode(team),
        'name': team['alias'],
        'label': team['label'],
        'route': team['route'],
        'delivery': store.messages.next(team['id'], team['member']),
    }


def handle_acp_request(handler):
    action = handler.path.split('/')[-1]
    body = handler.read_json()
    store = handler.server.store
    port = handler.server.server_port
    with handler.server.members_lock:
        if action == 'bind':
            session_id = required_text(body, 'session_id', 128)
            instance = required_text(body, 'instance', 64)
            code = required_text(body, 'code', 10).strip().lower()
            label = body.get('label')
            mcp_py = windowless_python_executable()
            result = store.teams.bind_acp(session_id, instance, code, label)
            result['mcp'] = acp_mcp_descriptor(port, result['route'], python_exe=mcp_py)
            handler.respond(200, result)
            return
        if action == 'restore':
            session_id = required_text(body, 'session_id', 128)
            instance = required_text(body, 'instance', 64)
            mcp_py = windowless_python_executable()
            result = store.teams.restore_acp(session_id, instance)
            if result.get('bound') and result.get('route'):
                result['mcp'] = acp_mcp_descriptor(port, result['route'], python_exe=mcp_py)
            handler.respond(200, result)
            return
        if action == 'unbind':
            route = required_text(body, 'route', 48)
            handler.respond(200, store.teams.unbind_acp(route))
            return
        if action == 'poll':
            if isinstance(body.get('routes'), list):
                routes = body['routes']
                if len(routes) > 50 or any(not isinstance(r, str) or not 1 <= len(r) <= 48 for r in routes):
                    raise ValueError('routes 必须是最多 50 条有效 route 字符串的列表。')
                handler.respond(200, {'results': {r: _acp_poll_payload(handler, route=r) for r in routes}})
                return
            if body.get('route'):
                handler.respond(200, _acp_poll_payload(handler, route=required_text(body, 'route', 48)))
                return
            if body.get('instance'):
                handler.respond(200, _acp_poll_payload(handler, instance=required_text(body, 'instance', 64)))
                return
            raise ValueError('请提供 route、routes 或 instance。')
        route = required_text(body, 'route', 48)
        team = store.teams.acp_member(route=route, touch=True)
        if not team:
            raise Conflict('这个 AGY ACP 会话的绑定已失效。')
        acp_ctx_req = None
        roster_req = None
        peer_response = None
        if action == 'context':
            paths = body.get('paths')
            if paths is not None and (not isinstance(paths, list) or len(paths) > 20):
                raise ValueError('paths 格式不正确。')
            acp_ctx_req = (team, team['member'], team['session_id'], body.get('event', 'prompt'), paths)
        elif action == 'roster':
            roster_req = _snapshot_for_roster(handler, team, team['member'])
        else:
            peer_response = _exec_peer_in_lock(handler, action, team, team['member'], body)
    if acp_ctx_req is not None:
        ctx = store.projects.acp_context(
            acp_ctx_req[0], acp_ctx_req[1], acp_ctx_req[2], event=acp_ctx_req[3], paths=acp_ctx_req[4],
        )
        handler.respond(200, ctx)
    elif roster_req is not None:
        handle_peer_roster(handler, *roster_req)
    else:
        handler.respond(*peer_response)


def handle_agy_cli_request(handler):
    action = handler.path.split('/')[-1]
    body = handler.read_json()
    store = handler.server.store
    port = handler.server.server_port
    with handler.server.members_lock:
        if action == 'bind':
            code = required_text(body, 'code', 10).strip().lower()
            session_id = body.get('session_id')
            if session_id is not None and (not isinstance(session_id, str) or len(session_id) > 128):
                raise ValueError('session_id 格式不正确。')
            console_py = console_python_executable()
            result = store.teams.bind_agy_cli(code, session_id=session_id, label=body.get('label'))
            result['wait_command'] = agy_cli_wait_command(port, result['route'], python_exe=console_py)
            result['instruction'] = (
                '请立即用 IsDaemon=true（不要设置 NotificationTimeoutSeconds）在后台运行 wait_command 启动静默收件监听；'
                '后续每次被队友消息唤醒时，先在第一步立即用 IsDaemon=true 重新挂起同一条 wait_command（可与首步工具调用并行），再处理消息。'
            )
            handler.respond(200, result)
            return
        if action == 'restore':
            session_id = body.get('session_id')
            if not isinstance(session_id, str) or not session_id.strip() or len(session_id) > 128:
                handler.respond(200, {'bound': False})
                return
            console_py = console_python_executable()
            result = store.teams.restore_agy_cli(session_id)
            if result.get('bound') and result.get('route'):
                result['wait_command'] = agy_cli_wait_command(port, result['route'], python_exe=console_py)
                result['instruction'] = (
                    '已自动恢复绑定。请立即用 IsDaemon=true（不要设置 NotificationTimeoutSeconds）在后台运行 wait_command 恢复静默收件监听；'
                    '后续每次被队友消息唤醒时，先在第一步立即用 IsDaemon=true 重新挂起同一条 wait_command，再处理消息。'
                )
            handler.respond(200, result)
            return
        if action == 'heartbeat':
            route = body.get('route')
            if not isinstance(route, str) or not route.strip() or len(route) > 48:
                handler.respond(200, {'bound': False})
                return
            team = store.teams.agy_cli_member(route=route.strip(), touch=True)
            handler.respond(200, {'bound': bool(team)})
            return
        if action == 'stop-inbox':
            session_id = body.get('session_id')
            if not isinstance(session_id, str) or not session_id.strip() or len(session_id) > 128:
                handler.respond(200, {'delivery': None})
                return
            team = store.teams.agy_cli_member(session_id=session_id.strip(), touch=True)
            if not team:
                handler.respond(200, {'delivery': None})
                return
            delivery = store.messages.claim_hook_handoff(team['id'], team['member'])
            if delivery:
                try:
                    handler.respond(200, {'delivery': delivery})
                except OSError:
                    store.messages.finalize_codex_hook(team['id'], team['member'], delivery['id'], delivery['revision'], 'unconfirmed')
                    raise
                store.messages.finalize_codex_hook(team['id'], team['member'], delivery['id'], delivery['revision'], 'accepted')
            else:
                handler.respond(200, {'delivery': None})
            return
        if action == 'poll':
            route = body.get('route')
            session_id = body.get('session_id')
            team = (store.teams.agy_cli_member(route=route, touch=True) if isinstance(route, str) and route
                    else store.teams.agy_cli_member(session_id=session_id, touch=True) if isinstance(session_id, str) and session_id
                    else None)
            if not team:
                handler.respond(200, {'bound': False})
                return
            delivery = store.messages.next(team['id'], team['member'])
            if delivery and body.get('accept') is True:
                store.messages.received(team['id'], team['member'], delivery['id'], delivery['revision'])
            handler.respond(200, {
                'bound': True,
                'team': team['name'],
                'mode': team_mode(team),
                'name': team['alias'],
                'label': team['label'],
                'route': team['route'],
                'delivery': delivery,
            })
            return
        route = required_text(body, 'route', 48)
        team = store.teams.agy_cli_member(route=route, touch=True)
        if not team:
            raise Conflict('这个 AGY CLI 会话的绑定已失效。')
        if action == 'roster':
            roster_req = _snapshot_for_roster(handler, team, team['member'])
            peer_response = None
        else:
            roster_req = None
            peer_response = _exec_peer_in_lock(handler, action, team, team['member'], body)
    if roster_req is not None:
        handle_peer_roster(handler, *roster_req)
    else:
        handler.respond(*peer_response)


def handle_desktop_request(handler):
    action = handler.path.split('/')[-1]
    body = handler.read_json()
    instance = str(uuid.UUID(required_text(body, 'instance', 36)))
    server = handler.server
    store = server.store
    if action == 'restore':
        session_id = str(uuid.UUID(required_text(body, 'session_id', 36)))
        with server.members_lock:
            server.expire_members()
            if any(owner == instance for owner, _, _ in server.members.values()):
                raise Conflict('这个会话已经绑定另一个成员。')
            restored = store.teams.restore_desktop(instance, session_id)
            if not restored.get('bound'):
                handler.respond(200, {'bound': False})
                return
            member = restored['member']
            previous = server.members.get(member)
            if previous and previous[0] != instance:
                server.settle_desktop_claim(member, previous[0])
                store.interrupt_member(member, previous[0])
            server.members[member] = (instance, time.monotonic(), True)
            handler.respond(200, restored)
            return
    member = required_text(body, 'member', 48)
    roster_req = None
    peer_response = None
    with server.members_lock:
        server.expire_members()
        binding = server.members.get(member)
        team = store.teams.member_team(member)
        if not team or store.is_codex_binding(member):
            raise Conflict('请选择未绑定其他产品的 Claude Code 成员。')
        if action == 'bind':
            if any(name != member and owner == instance for name, (owner, _, _) in server.members.items()):
                raise Conflict('这个会话已经绑定另一个成员。')
            raw_session = body.get('session_id')
            session_id = str(uuid.UUID(required_text(body, 'session_id', 36))) if raw_session is not None else None
            store.teams.bind(member, instance, body.get('code'), session_id)
            if binding and binding[0] != instance:
                server.settle_desktop_claim(member, binding[0])
                store.interrupt_member(member, binding[0])
            server.members[member] = (instance, time.monotonic(), True)
            handler.respond(200, {'bound': True, 'member': member, 'team': team['name']})
            return
        if not binding or binding[0] != instance:
            raise Conflict('当前 Desktop 绑定已失效。')
        server.members[member] = (instance, time.monotonic(), True)
        if action == 'poll':
            task = store.claim(member, instance) if body.get('ready') is True else None
            message = store.inbox(team['id']) if team['captain'] == member else None
            handler.respond(200, {'task': dict(task) if task else None, 'message': message,
                                  'delivery': store.messages.next(team['id'], member)})
            return
        if action == 'claim':
            raw_id = body.get('id')
            msg_id = required_text(body, 'id', 128) if raw_id is not None else None
            raw_cid = body.get('claim_id')
            claim_id = required_text(body, 'claim_id', 64) if raw_cid is not None else str(uuid.uuid4())
            existing = server.desktop_claims.get(member)
            if existing is not None:
                if (
                    existing['instance'] == instance
                    and existing['claim_id'] == claim_id
                    and (msg_id is None or existing['id'] == msg_id)
                ):
                    cur_state = store.messages.message_delivery_state(existing['team_id'], member, existing['id'])
                    if cur_state == 'submitting':
                        existing['expires_at'] = time.monotonic() + float(getattr(server, 'desktop_claim_ttl', 15.0))
                        handler.respond(200, {'delivery': existing['delivery'], 'claim_id': claim_id})
                        return
                    if cur_state == 'cancel_requested':
                        server.settle_desktop_claim(member, instance)
                    else:
                        server.desktop_claims.pop(member, None)
                    handler.respond(200, {'delivery': None, 'claim_id': claim_id})
                    return
                server.settle_desktop_claim(member)
                if member in server.desktop_claims:
                    raise Conflict('上一条管道预留暂未完成结算，请稍后重试。')
            delivery = store.messages.claim_desktop_pipe(team['id'], member, message_id=msg_id)
            if delivery:
                server.desktop_claims[member] = {
                    'id': delivery['id'],
                    'team_id': team['id'],
                    'instance': instance,
                    'claim_id': claim_id,
                    'revision': delivery['revision'],
                    'delivery': delivery,
                    'expires_at': time.monotonic() + float(getattr(server, 'desktop_claim_ttl', 15.0)),
                }
            handler.respond(200, {'delivery': delivery, 'claim_id': claim_id})
            return
        if action == 'release':
            msg_id = required_text(body, 'id', 128)
            rev = body.get('revision', 0)
            if type(rev) is not int or rev < 0:
                raise ValueError('Invalid message revision.')
            outcome = body.get('outcome', 'failed')
            if outcome not in ('failed', 'unconfirmed'):
                raise ValueError('Expected failed or unconfirmed.')
            raw_cid = body.get('claim_id')
            claim_id = required_text(body, 'claim_id', 64) if raw_cid is not None else None
            active = server.desktop_claims.get(member)
            if (
                not active
                or active['instance'] != instance
                or active['id'] != msg_id
                or active['team_id'] != team['id']
                or (claim_id is not None and active['claim_id'] != claim_id)
                or (claim_id is None and active['claim_id'] is not None)
            ):
                handler.respond(409, {'error': '当前管道预留已失效或不属于此尝试。'})
                return
            state = store.messages.finish_desktop_pipe(team['id'], member, msg_id, rev, outcome)
            if state not in ('submitting', 'cancel_requested') and server.desktop_claims.get(member) is active:
                server.desktop_claims.pop(member, None)
            handler.respond(200, {'status': state})
            return
        if action == 'received':
            msg_id = required_text(body, 'id', 128)
            raw_cid = body.get('claim_id')
            claim_id = required_text(body, 'claim_id', 64) if raw_cid is not None else None
            active = server.desktop_claims.get(member)
            matched_active = None
            if active is not None and active['id'] == msg_id:
                if active['instance'] != instance or (active['claim_id'] is not None and claim_id != active['claim_id']):
                    handler.respond(409, {'accepted': False, 'error': '旧回执与当前管道预留不匹配。'})
                    return
                matched_active = active
            elif claim_id is not None:
                # Client sent a claim_id for a reservation that already expired or never belonged to this claim.
                cur_state = store.messages.message_delivery_state(team['id'], member, msg_id)
                if cur_state != 'accepted':
                    handler.respond(409, {'accepted': False, 'error': '该次管道预留已过期或已结算。'})
                    return
            ok = store.messages.received(team['id'], member, msg_id, body.get('revision'))
            if matched_active is not None and server.desktop_claims.get(member) is matched_active:
                if ok:
                    server.desktop_claims.pop(member, None)
                else:
                    cur_state = store.messages.message_delivery_state(team['id'], member, msg_id)
                    if cur_state not in ('submitting', 'cancel_requested'):
                        server.desktop_claims.pop(member, None)
            handler.respond(200 if ok else 409, {'accepted': ok})
            return
        if action == 'complete':
            task_id = required_text(body, 'task_id', 36)
            status = body.get('status')
            if status not in ('completed', 'interrupted'):
                raise ValueError('Expected completed or interrupted.')
            result = required_text(body, 'result', 12000)
            if not store.finish_member(member, instance, task_id, status, result):
                raise Conflict('这个旧任务不属于此会话。')
            handler.respond(200, {'accepted': True})
            return
        if action == 'ack':
            if team['captain'] != member or not store.acknowledge(
                    body.get('task_id'), body.get('message_id'), team['id']):
                raise Conflict('该旧结果不属于此窗口。')
            handler.respond(200, {'acknowledged': True})
            return
        if action == 'roster':
            roster_req = _snapshot_for_roster(handler, team, member)
        else:
            peer_response = _exec_peer_in_lock(handler, action, team, member, body)
    if roster_req is not None:
        handle_peer_roster(handler, *roster_req)
    elif peer_response is not None:
        handler.respond(*peer_response)


def handle_claude_hook_request(handler):
    """Handle Claude Code / Claude Desktop local HTTP Hooks (PostToolUse + Stop).

    Routes:
      POST /hook/claude/global    (user-level ~/.claude/settings.json)
      POST /hook/claude/<team_id> (project-level .claude/settings.local.json)

    Always fails open with HTTP 200 {} for unbound sessions, large payloads,
    cross-team mismatches, or stop_hook_active loops.
    """
    scope = handler.path[len('/hook/claude/'):]
    is_global = (scope == 'global')
    if not is_global:
        if not scope.isdigit():
            handler.respond(200, {})
            return
        scoped_team_id = int(scope)
    else:
        scoped_team_id = None

    try:
        content_len = int(handler.headers.get('Content-Length', '0') or '0')
    except ValueError:
        handler.close_connection = True
        handler.respond(200, {})
        return
    if content_len <= 0 or content_len > 8 * 1024 * 1024:
        # Never block Claude on oversized tool_response bodies (e.g., huge Read output).
        handler.close_connection = True
        handler.respond(200, {})
        return
    try:
        body = handler.read_json(max_bytes=8 * 1024 * 1024)
    except (ValueError, UnicodeError, OSError):
        handler.respond(200, {})
        return

    event = body.get('hook_event_name') or body.get('event')
    if event not in ('PostToolUse', 'Stop'):
        handler.respond(200, {})
        return
    raw_session = body.get('session_id')
    if not isinstance(raw_session, str) or not raw_session.strip():
        handler.respond(200, {})
        return
    try:
        session_id = str(uuid.UUID(raw_session.strip()))
    except ValueError:
        handler.respond(200, {})
        return

    stop_active = bool(body.get('stop_hook_active'))
    tool_use_id = body.get('tool_use_id')
    tool_use_id = tool_use_id.strip() if isinstance(tool_use_id, str) and tool_use_id.strip() else None
    last_msg = body.get('last_assistant_message')
    stop_msg_hash = (
        hashlib.sha256(last_msg.encode('utf-8', errors='replace')).hexdigest()[:16]
        if isinstance(last_msg, str) and last_msg.strip()
        else None
    )
    cwd = body.get('cwd')
    paths = [cwd] if isinstance(cwd, str) and cwd.strip() else []
    server = handler.server
    store = server.store

    with server.members_lock:
        server.expire_members()
        with store.connect() as db:
            deployed = None
            if not is_global:
                if not paths:
                    handler.respond(200, {})
                    return
                deployed = store.projects.deployed_team(db, scoped_team_id, paths)
                if not deployed:
                    handler.respond(200, {})
                    return
            row = db.execute(
                'SELECT name FROM member_controls WHERE claude_session_id=?',
                (session_id,),
            ).fetchone()
            if not row:
                handler.respond(200, {})
                return
            member = row[0]
            team = store.teams.member_team(member, db)
            is_codex = db.execute('SELECT 1 FROM codex_bindings WHERE member=?', (member,)).fetchone() is not None
            if not team or is_codex:
                handler.respond(200, {})
                return
            if deployed is not None and deployed['id'] != team['id']:
                handler.respond(200, {})
                return
            if event == 'Stop' and stop_active:
                handler.respond(200, {})
                return
            now_wall = time.time()
            if is_global:
                db.execute(
                    '''INSERT INTO project_hook_events VALUES (?,?,?,?)
                       ON CONFLICT(team_id,product) DO UPDATE SET last_seen=excluded.last_seen,event=excluded.event''',
                    (0, f'claude_global:{event}', now_wall, f'{server.server_port}:{HOOK_SCHEMA_VERSION}:{event}'),
                )
            if not is_non_structured(team):
                db.execute(
                    '''INSERT INTO project_hook_events VALUES (?,?,?,?)
                       ON CONFLICT(team_id,product) DO UPDATE SET last_seen=excluded.last_seen,event=excluded.event''',
                    (team['id'], 'claude', now_wall, event),
                )

        # Deduplicate dual-scope (global + project) firings for the same host event so one event claims at most one message.
        now_mono = time.monotonic()
        dedupe = server.claude_hook_dedupe
        for k in [k for k, v in dedupe.items() if v[1] <= now_mono]:
            dedupe.pop(k, None)
        if event == 'PostToolUse' and tool_use_id:
            tu_key = ('tu', session_id, tool_use_id)
            if tu_key in dedupe:
                handler.respond(200, {})
                return
        if event == 'Stop' and stop_msg_hash:
            sm_key = ('stop_msg', session_id, stop_msg_hash)
            prev = dedupe.get(sm_key)
            if prev and prev[0] != scope:
                handler.respond(200, {})
                return
        scope_key = ('scope', session_id, event)
        prev_scope = dedupe.get(scope_key)
        if prev_scope and prev_scope[0] != scope:
            handler.respond(200, {})
            return

        delivery = store.messages.claim_hook_handoff(team['id'], member, modes=('auto', 'steer'))
        if not delivery:
            handler.respond(200, {})
            return

        if event == 'PostToolUse' and tool_use_id:
            dedupe[('tu', session_id, tool_use_id)] = (scope, now_mono + 60.0)
        if event == 'Stop' and stop_msg_hash:
            dedupe[('stop_msg', session_id, stop_msg_hash)] = (scope, now_mono + 5.0)
        dedupe[scope_key] = (scope, now_mono + 1.5)

        if event == 'PostToolUse':
            payload = {
                'hookSpecificOutput': {
                    'hookEventName': 'PostToolUse',
                    'additionalContext': delivery['prompt'],
                }
            }
        else:
            payload = {
                'decision': 'block',
                'reason': delivery['prompt'],
            }
        try:
            handler.respond(200, payload)
        except OSError:
            store.messages.finalize_codex_hook(team['id'], member, delivery['id'], delivery['revision'], 'unconfirmed')
            raise
        store.messages.finalize_codex_hook(team['id'], member, delivery['id'], delivery['revision'], 'accepted')

    try:
        from probes.desktop_member import trace
        trace('peer_hook_delivered', session=session_id[:8], member=member,
              msg_id=delivery['id'], hook_event=event, scope=scope)
    except Exception:
        pass


def handle_project_request(handler):
    action = handler.path.split('/')[-1]
    body = handler.read_json()
    server = handler.server
    store = server.store
    if action == 'context':
        product = body.get('product')
        session_id = body.get('session_id')
        event = body.get('event')
        if product == 'codex' and isinstance(session_id, str) and session_id:
            with server.members_lock:
                server.note_codex_hook(session_id, event or 'UserPromptSubmit')
        ctx = store.projects.context(
            body.get('team_id'), product, session_id, event, body.get('paths'),
        )
        handler.respond(200, ctx)
        return
    with server.members_lock:
        if action == 'heartbeat':
            if body.get('product', 'codex') == 'codex':
                server.note_codex_mcp_heartbeat()
            handler.respond(200, {'ok': True})
            return
        if action == 'inbox':
            session_id = body.get('session_id')
            event = body.get('event')
            if not isinstance(session_id, str) or not session_id.strip() or len(session_id) > 64:
                handler.respond(200, {'delivery': None})
                return
            if event not in ('PostToolUse', 'Stop'):
                handler.respond(200, {'delivery': None})
                return
            stop_active = bool(body.get('stop_hook_active'))
            with store.connect() as db:
                deployed = None
                if body.get('scope') != 'global':
                    deployed = store.projects.deployed_team(db, body.get('team_id'), body.get('paths'))
                    if not deployed:
                        handler.respond(200, {'delivery': None})
                        return
                row = db.execute('SELECT member FROM codex_bindings WHERE thread_id=?', (session_id,)).fetchone()
                if not row:
                    handler.respond(200, {'delivery': None})
                    return
                member = row[0]
                team = store.teams.member_team(member, db)
                if not team:
                    handler.respond(200, {'delivery': None})
                    return
                if deployed is not None and deployed['id'] != team['id']:
                    handler.respond(200, {'delivery': None})
                    return
                if body.get('scope') == 'global':
                    db.execute('''INSERT INTO project_hook_events VALUES (?,?,?,?)
                                  ON CONFLICT(team_id,product) DO UPDATE SET last_seen=excluded.last_seen,event=excluded.event''',
                               (0, 'codex_global', time.time(), f'{server.server_port}:{HOOK_SCHEMA_VERSION}:{event}'))
                if not is_non_structured(team):
                    db.execute('''INSERT INTO project_hook_events VALUES (?,?,?,?)
                                  ON CONFLICT(team_id,product) DO UPDATE SET last_seen=excluded.last_seen,event=excluded.event''',
                               (team['id'], 'codex', time.time(), event))
            if event == 'Stop' and stop_active:
                server.note_codex_hook(session_id, 'Stop', stop_active=True)
                handler.respond(200, {'delivery': None})
                return
            delivery = store.messages.claim_codex_hook(team['id'], member)
            if delivery:
                server.note_codex_hook(session_id, event, stop_active=False)
                try:
                    handler.respond(200, {'delivery': delivery})
                except OSError:
                    store.messages.finalize_codex_hook(team['id'], member, delivery['id'], delivery['revision'], 'unconfirmed')
                    raise
                store.messages.finalize_codex_hook(team['id'], member, delivery['id'], delivery['revision'], 'accepted')
            else:
                server.note_codex_hook(session_id, event, stop_active=(event == 'Stop'))
                handler.respond(200, {'delivery': None})
            return
        tickets = server.tool_tickets
        if action == 'ticket':
            session_id = required_text(body, 'session_id', 36)
            tool = required_text(body, 'tool', 20)
            if tool not in ('send', 'roster', 'whoami'):
                raise ValueError('未知 Team 工具。')
            with store.connect() as db:
                deployed = None
                if body.get('scope') != 'global':
                    deployed = store.projects.deployed_team(db, body.get('team_id'), body.get('paths'))
                    if not deployed:
                        raise Conflict('当前项目尚未部署 Team Hub Hook。')
                row = db.execute('SELECT member FROM codex_bindings WHERE thread_id=?', (session_id,)).fetchone()
                member_team = store.teams.member_team(row[0], db) if row else None
                if not row or not member_team:
                    raise Conflict('请先在管理台绑定此 Codex 聊天。')
                if deployed is not None and deployed['id'] != member_team['id']:
                    raise Conflict('当前聊天的绑定 Team 与项目部署 Team 不一致。')
                if body.get('scope') == 'global':
                    db.execute('''INSERT INTO project_hook_events VALUES (?,?,?,?)
                                  ON CONFLICT(team_id,product) DO UPDATE SET last_seen=excluded.last_seen,event=excluded.event''',
                               (0, 'codex_global', time.time(), f'{server.server_port}:{HOOK_SCHEMA_VERSION}:PreToolUse'))
            server.note_codex_hook(session_id, 'PreToolUse')
            key = uuid.uuid4().hex
            tickets[key] = (row[0], tool, time.monotonic() + 15, session_id)
            handler.respond(200, {'ticket': key})
            return
        if action == 'tool':
            ticket = tickets.pop(required_text(body, 'ticket', 32), None)
            if ticket is None or ticket[2] <= time.monotonic() or not store.is_codex_binding(ticket[0], ticket[3]):
                raise Conflict('请确认项目 Hook 已启用、并绑定此 Codex 聊天。')
            team = store.teams.member_team(ticket[0])
            if not team:
                raise Conflict('此成员当前没有 Team。')
            if ticket[1] == 'roster':
                roster_req = _snapshot_for_roster(handler, team, ticket[0])
                peer_response = None
            else:
                roster_req = None
                peer_response = _exec_peer_in_lock(handler, ticket[1], team, ticket[0], body)
        else:
            handler.respond(404, {'error': 'Unknown project operation.'})
            return
    if roster_req is not None:
        handle_peer_roster(handler, *roster_req)
    else:
        handler.respond(*peer_response)
