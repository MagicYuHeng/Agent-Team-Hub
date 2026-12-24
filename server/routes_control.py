"""Control-plane HTTP route handlers (/control/*)."""

from codex_native import locate_thread
from docs_store import detect_git_identity
from server.global_access import configure_global_access
from server.http_utils import required_text
from teams import Conflict, is_non_structured, team_mode


def _handle_cross_group(handler, body):
    server = handler.server
    store = server.store
    action = body.get('action')
    cg = store.cross_groups
    with server.members_lock:
        if action == 'create':
            return cg.create(body.get('name'), body.get('note', ''))
        if action == 'rename':
            return cg.rename(body.get('group_id'), body.get('name'), body.get('note'))
        if action == 'archive':
            result = cg.archive(body.get('group_id'))
            server.clear_detached_sessions(result.pop('detached_members', ()), result.pop('detached_threads', ()))
            return result
        if action == 'add_team':
            return cg.add_team(body.get('group_id'), body.get('team_id'), body.get('members'))
        if action == 'remove_team':
            result = cg.remove_team(body.get('group_id'), body.get('team_id'))
            server.clear_detached_sessions(result.pop('detached_members', ()), result.pop('detached_threads', ()))
            return result
        if action == 'toggle_member':
            return cg.toggle_member(
                body.get('group_id'), body.get('team_id'), body.get('member'), body.get('selected'),
            )
        if action == 'set_members':
            return cg.set_members(
                body.get('group_id'), body.get('team_id'), body.get('members'),
                expected_revision=body.get('expected_revision'),
            )
        if action == 'add_solo_member':
            return cg.add_solo_member(body.get('group_id'), body.get('name'), body.get('product'))
    raise ValueError('未知跨队讨论组操作。')


def handle_control_doc(handler, body):
    team_id = body.get('team_id')
    if type(team_id) is not int:
        raise ValueError('请选择 Team。')
    action = body.get('action')
    docs = handler.server.store.docs
    write_actions = {
        'save', 'reset', 'rollback', 'accept_external', 'accept_shared_external',
        'save_shared', 'batch_remove', 'batch_replace', 'batch_append',
    }

    def run_doc_action():
        with handler.server.store.connect() as db:
            doc_team = handler.server.store.teams.get(db, team_id)
        if doc_team and is_non_structured(doc_team):
            raise Conflict('无分工或单人 Team 不管理工作区规范文档。')
        exp_ws = body.get('expected_workspace_root')
        if action == 'get':
            return docs.get_doc(team_id, required_text(body, 'doc_key', 32), body.get('worktree', '') or '')
        if action == 'revision':
            rev_id = body.get('revision_id')
            if type(rev_id) is not int:
                raise ValueError('请选择历史版本。')
            return docs.get_revision(team_id, rev_id)
        if action == 'save':
            return docs.save_doc(
                team_id,
                required_text(body, 'doc_key', 32),
                body.get('content', ''),
                worktree=body.get('worktree', '') or '',
                sync_worktrees=body.get('sync_worktrees'),
                sync_mode=body.get('sync_mode', 'shared_if_marked'),
                content_scope=body.get('content_scope', 'full') or 'full',
                auto_commit=bool(body.get('auto_commit') or body.get('commit_worktrees')),
                commit_worktrees=body.get('commit_worktrees'),
                note=str(body.get('note', '') or '')[:120],
                expected_workspace_root=exp_ws,
            )
        if action == 'reset':
            return docs.reset_default(
                team_id, required_text(body, 'doc_key', 32), expected_workspace_root=exp_ws,
            )
        if action == 'rollback':
            rev_id = body.get('revision_id')
            if type(rev_id) is not int:
                raise ValueError('请选择历史版本。')
            return docs.rollback(
                team_id, rev_id, auto_commit=bool(body.get('auto_commit')),
                expected_workspace_root=exp_ws,
            )
        if action == 'accept_external':
            return docs.accept_external(
                team_id,
                required_text(body, 'doc_key', 32),
                body.get('worktree', '') or '',
                expected_state=body.get('expected_state'),
                expected_workspace_root=exp_ws,
            )
        if action == 'accept_shared_external':
            return docs.accept_shared_external(
                team_id,
                body.get('mode', ''),
                body.get('chosen_hash', ''),
                body.get('expected_state'),
                commit_worktrees=body.get('commit_worktrees') or [],
                note=str(body.get('note', '') or '')[:120],
            )
        if action == 'diff_shared_versions':
            return docs.diff_shared_versions(
                team_id,
                body.get('left_hash', ''),
                body.get('right_hash', ''),
            )
        if action == 'agents_overview':
            return docs.agents_overview(team_id)
        if action == 'save_shared':
            return docs.save_shared_block(
                team_id,
                body.get('content', ''),
                body.get('target_worktrees') or [],
                commit_worktrees=body.get('commit_worktrees') or [],
                note=str(body.get('note', '') or '')[:120],
                insert_targets=body.get('insert_targets') or [],
                expected_workspace_root=exp_ws,
            )
        if action == 'search_similar':
            return docs.find_similar_clauses(
                team_id,
                body.get('query', ''),
                min_score=body.get('min_score', 0.55),
                source_worktree=body.get('source_worktree'),
            )
        if action == 'batch_remove':
            return docs.batch_remove_clauses(
                team_id,
                body.get('items') or [],
                commit_worktrees=body.get('commit_worktrees') or [],
                note=str(body.get('note', '') or '')[:120],
                expected_workspace_root=exp_ws,
            )
        if action == 'batch_replace':
            return docs.batch_replace_clauses(
                team_id,
                body.get('items') or [],
                body.get('replacement', ''),
                commit_worktrees=body.get('commit_worktrees') or [],
                note=str(body.get('note', '') or '')[:120],
                expected_workspace_root=exp_ws,
            )
        if action == 'preview_append':
            return docs.preview_batch_append(
                team_id,
                body.get('text', ''),
                body.get('worktrees') or [],
                position=body.get('position', 'before_shared') or 'before_shared',
                section_heading=body.get('section_heading', '') or '',
            )
        if action == 'batch_append':
            return docs.batch_append(
                team_id,
                body.get('text', ''),
                body.get('worktrees') or [],
                position=body.get('position', 'before_shared') or 'before_shared',
                section_heading=body.get('section_heading', '') or '',
                commit_worktrees=body.get('commit_worktrees') or [],
                note=str(body.get('note', '') or '')[:120],
                expected_workspace_root=exp_ws,
            )
        raise ValueError('未知文档操作。')

    if action in write_actions:
        with handler.server.workspace_lock:
            return run_doc_action()
    return run_doc_action()


def handle_control_post(handler):
    path = handler.path
    server = handler.server
    store = server.store
    if path == '/control/pause':
        body = handler.read_json()
        member = required_text(body, 'member', 48)
        if type(body.get('paused')) is not bool:
            raise ValueError('Expected a boolean paused value.')
        found = store.set_paused(member, body['paused'])
        handler.respond(200 if found else 404, {'updated': found})
        return True
    if path == '/control/team':
        body = handler.read_json()
        action = body.get('action')
        # Strict global lock order: workspace_lock -> members_lock (prevents deploy/archive/workspace races).
        if action in ('workspace', 'archive', 'archive_check'):
            with server.workspace_lock:
                with server.members_lock:
                    server.expire_members()
                    result = store.teams.edit(action, body)
                    detached_members = result.pop('detached_members', ()) if isinstance(result, dict) else ()
                    detached_threads = result.pop('detached_threads', ()) if isinstance(result, dict) else ()
                    server.clear_detached_sessions(detached_members, detached_threads)
        else:
            with server.members_lock:
                server.expire_members()
                result = store.teams.edit(action, body)
                detached_members = result.pop('detached_members', ()) if isinstance(result, dict) else ()
                detached_threads = result.pop('detached_threads', ()) if isinstance(result, dict) else ()
                server.clear_detached_sessions(detached_members, detached_threads)
        if action in ('create', 'workspace', 'archive', 'rename'):
            store.invalidate_team_cache(body.get('team_id'))
        handler.respond(200, result)
        return True
    if path == '/control/cross-group':
        body = handler.read_json()
        result = _handle_cross_group(handler, body)
        handler.respond(200, result)
        return True
    if path == '/control/project':
        body = handler.read_json()
        with server.workspace_lock:
            result = store.projects.change(body.get('team_id'), body.get('action'), server.server_port)
        store.invalidate_team_cache(body.get('team_id'))
        handler.respond(200, result)
        return True
    if path == '/control/global-access':
        body = handler.read_json()
        action = body.get('action')
        with server.workspace_lock:
            if action == 'remove':
                # Force-restore all 5 project Codex hook events before removing user-level global hooks;
                # never rely on deleting observation rows as control flow (in-flight global hooks can re-write them).
                with store.connect() as db:
                    deployed_rows = db.execute(
                        """SELECT d.team_id, t.name FROM project_deployments d
                           JOIN teams t ON t.id=d.team_id
                           WHERE t.archived=0 AND COALESCE(t.mode,'structured')='structured'""",
                    ).fetchall()
                failures = []
                for row in deployed_rows:
                    try:
                        store.projects.change(
                            row['team_id'], 'sync', server.server_port,
                            force_project_codex_hooks=True,
                            force_project_claude_hooks=True,
                        )
                    except (Conflict, OSError, ValueError) as exc:
                        failures.append({
                            'team_id': row['team_id'],
                            'name': row['name'],
                            'error': str(exc),
                        })
                if failures:
                    summary = '；'.join(f"{item['name']}（{item['error']}）" for item in failures)
                    handler.respond(409, {
                        'error': '恢复项目级 Hook 失败，已中止移除全局接入：' + summary,
                        'failed_teams': failures,
                        'retryable': True,
                    })
                    return True
            result = configure_global_access(action, server.server_port)
            if action == 'remove':
                with store.connect() as db:
                    db.execute("DELETE FROM project_hook_events WHERE team_id=0 AND (product='codex_global' OR product LIKE 'claude_global%')")
                    db.commit()
        store.invalidate_global_access_cache()
        store.invalidate_team_cache()
        handler.respond(200, result)
        return True
    if path == '/control/worktrees':
        body = handler.read_json()
        team_id = body.get('team_id')
        if type(team_id) is not int:
            raise ValueError('请选择 Team。')
        force = body.get('force') is True
        with store.connect() as db:
            team = store.teams.get(db, team_id)
            if not team:
                raise Conflict('该 Team 不可用。')
            raw_wt = store.get_cached_worktrees(team_id, team['workspace'] or '', force_refresh=force)
            worktrees = store.projects.worktree_status(db, team, worktrees=raw_wt)
        handler.respond(200, {'worktrees': worktrees})
        return True
    if path == '/control/worktree-overview':
        body = handler.read_json()
        team_id = body.get('team_id')
        if type(team_id) is not int:
            raise ValueError('请选择 Team。')
        result = store.docs.get_worktree_overview(
            team_id,
            body.get('worktree', '') or '',
            sort=body.get('sort', 'mtime') or 'mtime',
            read_target=body.get('read_target'),
            commit_sha=body.get('commit_sha'),
        )
        handler.respond(200, result)
        return True
    if path == '/control/worktree-view':
        body = handler.read_json()
        team_id = body.get('team_id')
        if type(team_id) is not int:
            raise ValueError('请选择 Team。')
        action = (body.get('action') or 'save').strip()
        if action == 'save':
            result = store.docs.save_worktree_view(
                team_id,
                body.get('worktree', '') or '',
                {
                    'mode': body.get('mode', 'none'),
                    'status_file': body.get('status_file', ''),
                    'records_dirs': body.get('records_dirs') or [],
                    'doc_links': body.get('doc_links') or [],
                },
                copy_to=body.get('copy_to'),
            )
        elif action == 'reset':
            result = store.docs.reset_worktree_view(team_id, body.get('worktree', '') or '')
        else:
            raise ValueError('未知工作树视图配置操作。')
        handler.respond(200, result)
        return True
    if path == '/control/message/cancel':
        body = handler.read_json()
        team_id = body.get('team_id')
        if type(team_id) is not int:
            raise ValueError('请选择 Team。')
        result = store.messages.cancel(team_id, required_text(body, 'id', 128))
        handler.respond(200, result)
        return True
    if path == '/control/message/send':
        body = handler.read_json()
        team_id = body.get('team_id')
        group_id = body.get('group_id')
        if team_id is not None and type(team_id) is not int:
            raise ValueError('请选择 Team。')
        if team_id is None and group_id is None:
            raise ValueError('请选择 Team。')
        result = store.messages.send_operator(
            team_id, required_text(body, 'to', 120), required_text(body, 'text', 12000),
            mode=body.get('mode', 'auto'), group_id=group_id,
        )
        handler.respond(202, result)
        return True
    if path == '/control/git-identity/detect':
        body = handler.read_json()
        team_id = body.get('team_id')
        workspace = None
        if type(team_id) is int:
            with store.connect() as db:
                team = store.teams.get(db, team_id)
                workspace = team['workspace'] if team else None
        handler.respond(200, detect_git_identity(workspace))
        return True
    if path == '/control/doc':
        body = handler.read_json()
        result = handle_control_doc(handler, body)
        if body.get('action') in ('save', 'reset', 'rollback', 'accept_external', 'accept_shared_external',
                                  'save_shared', 'batch_remove', 'batch_replace', 'batch_append'):
            store.invalidate_team_cache(body.get('team_id'))
        handler.respond(200, result)
        return True
    if path == '/control/antigravity':
        body = handler.read_json()
        with server.members_lock:
            code = store.teams.prepare_antigravity(
                body.get('team_id'), required_text(body, 'member', 48), body.get('label', ''))
        handler.respond(200, {'code': code})
        return True
    if path == '/control/acp':
        body = handler.read_json()
        with server.members_lock:
            code = store.teams.prepare_acp(
                body.get('team_id'), required_text(body, 'member', 48), body.get('label', ''))
        handler.respond(200, {'code': code})
        return True
    if path == '/control/agy-cli':
        body = handler.read_json()
        with server.members_lock:
            code = store.teams.prepare_agy_cli(
                body.get('team_id'), required_text(body, 'member', 48), body.get('label', ''))
        handler.respond(200, {'code': code})
        return True
    if path == '/control/rebind':
        member = required_text(handler.read_json(), 'member', 48)
        with server.members_lock:
            code = store.teams.prepare_binding(member)
        handler.respond(200, {'code': code})
        return True
    if path == '/control/codex-bind':
        body = handler.read_json()
        member = required_text(body, 'member', 48)
        thread, rollout_path = locate_thread(required_text(body, 'thread_id', 36))
        with server.members_lock:
            store.bind_codex(member, thread, rollout_path)
            server.members.pop(member, None)
        handler.respond(200, {'bound': True, 'thread_id': thread})
        return True
    return False
