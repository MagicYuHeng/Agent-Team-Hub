import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import uuid
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from hub import HubServer, TaskStore
from integrations.antigravity.team_relay import handle as handle_antigravity_tool, open_result
from probes.desktop_member import DesktopMember, hub_token as desktop_hub_token
from project_agent import request as agent_request

try:
    from tests._helpers import HubTestCase, TOKEN
except ImportError:
    from _helpers import HubTestCase, TOKEN

class DocsAndWorktreesTest(HubTestCase):
    def test_multi_worktree_discovery_sync_and_removal(self):
        repo = self.root / 'multi-repo'
        repo.mkdir()
        git_env = os.environ | {
            'GIT_AUTHOR_NAME': 'Test', 'GIT_AUTHOR_EMAIL': 'test@example.com',
            'GIT_COMMITTER_NAME': 'Test', 'GIT_COMMITTER_EMAIL': 'test@example.com',
        }
        subprocess.run(['git', '-C', str(repo), 'init', '-b', 'main'], check=True, capture_output=True)
        (repo / 'README.md').write_text('hello\n', encoding='utf-8')
        subprocess.run(['git', '-C', str(repo), 'add', 'README.md'], check=True, capture_output=True)
        subprocess.run(['git', '-C', str(repo), 'commit', '-m', 'init'], check=True, capture_output=True, env=git_env)
        wt_next = repo / 'next'
        subprocess.run(['git', '-C', str(repo), 'worktree', 'add', '-b', 'next', str(wt_next)],
                       check=True, capture_output=True)
        (wt_next / '.ai').mkdir()
        (wt_next / '.ai' / 'CURRENT.md').write_text('# Next\n', encoding='utf-8')

        team = self.api('/control/team', {'action': 'create', 'name': 'WTTeam', 'workspace': str(repo)})['team_id']
        listed = self.api('/control/worktrees', {'team_id': team})['worktrees']
        self.assertEqual([w['relative'] for w in listed], ['', 'next'])
        # Default worktree view is pure Git activity with zero implicit .ai auto-discovery (has_ai retired).
        self.assertNotIn('has_ai', listed[1])
        self.assertEqual(listed[1]['view']['mode'], 'none')
        self.assertFalse(listed[1]['view']['configured'])
        self.assertEqual(listed[1]['branch'], 'next')

        # Install deploys consistently across root and child worktree.
        self.api('/control/project', {'team_id': team, 'action': 'install'})
        self.assertTrue((repo / '.codex' / 'hooks.json').is_file())
        self.assertTrue((wt_next / '.codex' / 'hooks.json').is_file())
        self.assertTrue((wt_next / '.mcp.json').is_file())
        synced = self.api('/control/worktrees', {'team_id': team})['worktrees']
        self.assertTrue(all(w['deployed'] and w['up_to_date'] for w in synced))

        # Add a second worktree and sync incrementally.
        wt_voice = repo / 'voice-pipeline'
        subprocess.run(['git', '-C', str(repo), 'worktree', 'add', '-b', 'voice', str(wt_voice)],
                       check=True, capture_output=True)
        before_sync = {w['relative']: w for w in self.api('/control/worktrees', {'team_id': team, 'force': True})['worktrees']}
        self.assertFalse(before_sync['voice-pipeline']['deployed'])
        self.api('/control/project', {'team_id': team, 'action': 'sync'})
        after_sync = {w['relative']: w for w in self.api('/control/worktrees', {'team_id': team})['worktrees']}
        self.assertTrue(after_sync['voice-pipeline']['deployed'])
        self.assertTrue((wt_voice / '.claude' / 'settings.local.json').is_file())

        # Remove cleans all deployed worktrees cleanly.
        self.api('/control/project', {'team_id': team, 'action': 'remove'})
        for wt in (repo, wt_next, wt_voice):
            self.assertFalse((wt / '.codex' / 'hooks.json').exists())
            self.assertFalse((wt / '.mcp.json').exists())

    def test_docs_history_external_alerts_git_sync_ai_preview_and_message_controls(self):
        repo = self.root / 'docs-repo'
        repo.mkdir()
        git_env = os.environ | {
            'GIT_AUTHOR_NAME': 'Test', 'GIT_AUTHOR_EMAIL': 'test@example.com',
            'GIT_COMMITTER_NAME': 'Test', 'GIT_COMMITTER_EMAIL': 'test@example.com',
        }
        subprocess.run(['git', '-C', str(repo), 'init', '-b', 'main'], check=True, capture_output=True)
        root_agents = '# Root\n\n<!-- SHARED-START -->\nshared v1\n<!-- SHARED-END -->\n\nRoot tail\n'
        (repo / 'AGENTS.md').write_text(root_agents, encoding='utf-8')
        subprocess.run(['git', '-C', str(repo), 'add', 'AGENTS.md'], check=True, capture_output=True)
        subprocess.run(['git', '-C', str(repo), 'commit', '-m', 'init'], check=True, capture_output=True, env=git_env)
        wt_next = repo / 'next'
        subprocess.run(['git', '-C', str(repo), 'worktree', 'add', '-b', 'next', str(wt_next)],
                       check=True, capture_output=True)
        (wt_next / 'AGENTS.md').write_text('# Next\n\n<!-- SHARED-START -->\nshared v1\n<!-- SHARED-END -->\n\nNext tail\n', encoding='utf-8')
        subprocess.run(['git', '-C', str(wt_next), 'commit', '--only', '-m', 'next agents', '--', 'AGENTS.md'],
                       check=True, capture_output=True, env=git_env)
        (wt_next / '.ai' / 'handoffs' / 'next').mkdir(parents=True)
        (wt_next / '.ai' / 'CURRENT.md').write_text(
            '# Current\nbranch: next\nwork_commit: 12345678\n\n## Open memos\n- MEM-099\n', encoding='utf-8')
        (wt_next / '.ai' / 'handoffs' / 'next' / '20261125T000000Z__agent__1234567__sample.md').write_text(
            '# Sample Log\nagent: antigravity\nmodel: gemini-4-neon\nwork_commit: 12345678\n', encoding='utf-8')

        team = self.api('/control/team', {'action': 'create', 'name': 'DocsTeam', 'workspace': str(repo)})['team_id']
        worker = self.member(team, 'worker1', 'claude', '测试职责', role='worker', model='deepseek-v4-flash', worktree='')
        cc_bind = self.desktop(worker, session_id=str(uuid.uuid4()))

        # Root worktree displays clear unbounded label in roster & whoami.
        me = self.api('/desktop/whoami', cc_bind)
        self.assertEqual(me['worktree'], '项目内不限（注意避免多线写入冲突）')
        roster_me = self.api('/desktop/roster', cc_bind)['members'][0]
        self.assertEqual(roster_me['worktree'], '项目内不限（注意避免多线写入冲突）')

        # Deploy hooks -> writes .git/info/exclude so Hub files are ignored cleanly.
        self.api('/control/project', {'team_id': team, 'action': 'install'})
        exclude_text = (repo / '.git' / 'info' / 'exclude').read_text(encoding='utf-8')
        self.assertIn('# BEGIN Team Hub managed', exclude_text)
        status_next = subprocess.run(['git', '-C', str(wt_next), 'status', '--short'],
                                     capture_output=True, text=True, check=True).stdout
        self.assertNotIn('.codex/', status_next)
        self.assertNotIn('.mcp.json', status_next)

        # Operator test message & cancel queued message.
        sent = self.api('/control/message/send', {'team_id': team, 'to': 'worker1', 'text': '测试连通'}, 202)
        self.api('/control/message/cancel', {'team_id': team, 'id': sent['id']})
        self.api('/control/message/cancel', {'team_id': team, 'id': sent['id']}, 409)
        self.assertIsNone(self.api('/desktop/poll', cc_bind)['delivery'])

        # Worktree overview defaults to pure Git activity even when .ai/ exists; explicit mapping unlocks status/records.
        default_ov = self.api('/control/worktree-overview', {'team_id': team, 'worktree': 'next'})
        self.assertTrue(default_ov['git']['is_git'])
        self.assertEqual(default_ov['git']['branch'], 'next')
        self.assertGreaterEqual(len(default_ov['git']['commits']), 1)
        self.assertIsNone(default_ov['status_doc'])
        self.assertEqual(default_ov['record_groups'], [])

        self.api('/control/worktree-view', {
            'action': 'save',
            'team_id': team,
            'worktree': 'next',
            'mode': 'status_and_records',
            'status_file': '.ai/CURRENT.md',
            'records_dirs': ['交接日志 | .ai/handoffs'],
            'doc_links': ['工作区规范 | AGENTS.md'],
        })
        ov = self.api('/control/worktree-overview', {'team_id': team, 'worktree': 'next'})
        self.assertEqual(ov['status_doc']['meta']['branch'], 'next')
        self.assertIn('# Current', ov['status_doc']['content'])
        self.assertEqual(len(ov['record_groups']), 1)
        self.assertEqual(len(ov['record_groups'][0]['entries']), 1)
        rec = ov['record_groups'][0]['entries'][0]
        rec_detail = self.api('/control/worktree-overview', {
            'team_id': team,
            'worktree': 'next',
            'read_target': {'kind': 'record', 'dir_path': '.ai/handoffs', 'entry': rec['entry']},
        })
        self.assertIn('# Sample Log', rec_detail['selected_doc']['content'])
        link_detail = self.api('/control/worktree-overview', {
            'team_id': team,
            'worktree': 'next',
            'read_target': {'kind': 'link', 'path': 'AGENTS.md'},
        })
        self.assertIn('# Next', link_detail['selected_doc']['content'])

        # Set Team git identity & baseline AGENTS.md via /control.
        self.api('/control/team', {
            'action': 'git_identity', 'team_id': team,
            'git_author_name': 'Test Author', 'git_author_email': 'author@example.com',
        })
        self.assertEqual(self.api('/control')['alerts'], [])

        # External modification to next/AGENTS.md independent zone triggers single-tree alert in /control!
        (wt_next / 'AGENTS.md').write_text(
            '# Next External Independent\n\n<!-- SHARED-START -->\nshared v1\n<!-- SHARED-END -->\n\nNext tail\n',
            encoding='utf-8',
        )
        alerts = self.api('/control')['alerts']
        self.assertEqual(len(alerts), 1)
        self.assertEqual((alerts[0]['team_name'], alerts[0]['doc_key'], alerts[0]['target']),
                         ('DocsTeam', 'agents', 'next'))
        ext_doc = self.api('/control/doc', {'team_id': team, 'action': 'get', 'doc_key': 'agents', 'worktree': 'next'})
        ws_root = ext_doc['workspace_root']
        self.assertTrue(ext_doc['external_changed'])
        self.assertIsNotNone(ext_doc['external_diff'])
        self.assertGreaterEqual(ext_doc['external_diff']['added'], 1)
        self.assertGreaterEqual(ext_doc['external_diff']['removed'], 1)
        # Accept external change clears alert and saves external revision.
        self.api('/control/doc', {
            'team_id': team, 'action': 'accept_external', 'doc_key': 'agents', 'worktree': 'next',
            'expected_state': ext_doc['expected_state'],
        })
        self.assertEqual(self.api('/control')['alerts'], [])

        # Save AGENTS.md with shared-section multi-worktree sync + safe single-file git commit!
        (wt_next / 'unrelated.txt').write_text('dirty file must not be committed\n', encoding='utf-8')
        saved = self.api('/control/doc', {
            'team_id': team, 'action': 'save', 'doc_key': 'agents', 'worktree': '',
            'content': '# Root\n\n<!-- SHARED-START -->\nshared v2\n<!-- SHARED-END -->\n\nRoot tail\n',
            'sync_worktrees': ['next'], 'auto_commit': True, 'commit_worktrees': ['', 'next'],
            'expected_workspace_root': ws_root,
        })
        self.assertEqual(saved['commits']['.']['status'], 'committed')
        self.assertEqual(saved['commits']['next']['status'], 'committed')
        # Verify next/AGENTS.md kept its local header & tail while updating shared block!
        next_text = (wt_next / 'AGENTS.md').read_text(encoding='utf-8')
        self.assertIn('# Next External Independent', next_text)
        self.assertIn('shared v2', next_text)
        self.assertIn('Next tail', next_text)
        # Verify unrelated.txt was NOT included in the AGENTS.md commit.
        committed_files = subprocess.run(['git', '-C', str(wt_next), 'show', '--name-only', '--format=', 'HEAD'],
                                         capture_output=True, text=True, check=True).stdout.strip().splitlines()
        self.assertEqual(committed_files, ['AGENTS.md'])

        # Role profile edit, history rollback, and reset to default (AGENTS.md rejects reset).
        self.api('/control/doc', {'team_id': team, 'action': 'reset', 'doc_key': 'agents', 'expected_workspace_root': ws_root}, 409)
        self.api('/control/doc', {'team_id': team, 'action': 'save', 'doc_key': 'worker', 'content': 'custom worker v1', 'expected_workspace_root': ws_root})
        self.api('/control/doc', {'team_id': team, 'action': 'save', 'doc_key': 'worker', 'content': 'custom worker v2', 'expected_workspace_root': ws_root})
        doc_state = self.api('/control/doc', {'team_id': team, 'action': 'get', 'doc_key': 'worker'})
        self.assertTrue(doc_state['is_override'])
        self.assertGreaterEqual(len(doc_state['revisions']), 2)
        first_rev_id = doc_state['revisions'][-1]['id']
        self.api('/control/doc', {'team_id': team, 'action': 'rollback', 'revision_id': first_rev_id, 'expected_workspace_root': ws_root})
        self.assertEqual(self.api('/control/doc', {'team_id': team, 'action': 'get', 'doc_key': 'worker'})['content'].strip(),
                         'custom worker v1')
        self.api('/control/doc', {'team_id': team, 'action': 'reset', 'doc_key': 'worker', 'expected_workspace_root': ws_root})
        reset_state = self.api('/control/doc', {'team_id': team, 'action': 'get', 'doc_key': 'worker'})
        self.assertFalse(reset_state['is_override'])
        self.assertIn('分工说明：Worker', reset_state['content'])

        # Removing project hooks also cleans .git/info/exclude.
        self.api('/control/project', {'team_id': team, 'action': 'remove'})
        self.assertNotIn('# BEGIN Team Hub managed', (repo / '.git' / 'info' / 'exclude').read_text(encoding='utf-8'))

    def test_agents_grouping_shared_block_similar_search_and_batch_ops(self):
        repo = self.root / 'agents-group-repo'
        repo.mkdir()
        git = lambda *args, cwd=repo: subprocess.run(
            ['git', '-C', str(cwd), *args], capture_output=True, text=True, check=True)
        git('init', '-b', 'main')
        git('config', 'user.name', 'Test User')
        git('config', 'user.email', 'test@example.com')
        (repo / 'AGENTS.md').write_text('# Container Root\n\n仅负责工作树路由。\n', encoding='utf-8')
        git('add', 'AGENTS.md')
        git('commit', '-m', 'init root')

        wt_next = repo / 'next'
        wt_stable = repo / 'stable'
        wt_gw = repo / 'gateway'
        git('worktree', 'add', '-b', 'next', str(wt_next))
        git('worktree', 'add', '-b', 'stable', str(wt_stable))
        git('worktree', 'add', '-b', 'gateway', str(wt_gw))

        (wt_next / 'AGENTS.md').write_text(
            '# Next\n\n- 本工作树密钥存放于./local/(位置A)，禁止提交。\n\n'
            '<!-- SHARED-START -->\n## 协作与交接\n\n- 共享规则 v1。\n<!-- SHARED-END -->\n\nNext tail\n',
            encoding='utf-8',
        )
        (wt_stable / 'AGENTS.md').write_text(
            '# Stable\n\n- 本工作树密钥存放于./local/(位置B)，禁止提交。\n'
            '- 本工作树密钥存放于./local/(位置B)，禁止提交。\n\n'
            '<!-- SHARED-START -->\n## 协作与交接\n\n- 共享规则 旧版。\n<!-- SHARED-END -->\n\nStable tail\n',
            encoding='utf-8',
        )
        (wt_gw / 'AGENTS.md').write_text('# Gateway\n\n仅用于本地假网关测试。\n', encoding='utf-8')
        for wt in (wt_next, wt_stable, wt_gw):
            git('add', 'AGENTS.md', cwd=wt)
            git('commit', '-m', 'init agents', cwd=wt)

        team = self.api('/control/team', {'action': 'create', 'name': 'GroupTeam', 'workspace': str(repo)})['team_id']
        self.api('/control/team', {
            'action': 'git_identity', 'team_id': team,
            'git_author_name': 'Test Author', 'git_author_email': 'author@example.com',
        })

        # 1. Overview classifies root / shared / standalone and detects drift.
        ov = self.api('/control/doc', {'team_id': team, 'action': 'agents_overview'})
        ws_root = ov['workspace_root']
        by_rel = {w['relative']: w for w in ov['worktrees']}
        self.assertEqual(by_rel['']['group'], 'root')
        self.assertEqual(by_rel['next']['group'], 'shared')
        self.assertEqual(by_rel['stable']['group'], 'shared')
        self.assertEqual(by_rel['gateway']['group'], 'standalone')
        self.assertEqual(ov['shared_group']['canonical_worktree'], 'next')
        self.assertEqual(ov['shared_group']['drifted_count'], 1)
        self.assertIn('共享规则 旧版', by_rel['stable']['drift_diff'])
        self.assertEqual(by_rel['stable']['drift_inline']['added'], 1)
        self.assertEqual(by_rel['stable']['drift_inline']['removed'], 1)
        self.assertTrue(any(r['type'] == 'del' and any(s['type'] == 'emph' for s in r['segments'])
                            for r in by_rel['stable']['drift_inline']['rows']))

        # 2. Save shared block to next+stable, selectively committing ONLY next; refuse standalone gateway.
        self.api('/control/doc', {
            'team_id': team, 'action': 'save_shared',
            'content': '## 协作与交接\n\n- 共享规则 v2 统一版。',
            'target_worktrees': ['gateway'],
            'expected_workspace_root': ws_root,
        }, 409)
        next_head_before = git('rev-parse', 'HEAD', cwd=wt_next).stdout.strip()
        stable_head_before = git('rev-parse', 'HEAD', cwd=wt_stable).stdout.strip()
        saved = self.api('/control/doc', {
            'team_id': team, 'action': 'save_shared',
            'content': '## 协作与交接\n\n- 共享规则 v2 统一版。',
            'target_worktrees': ['next', 'stable'],
            'commit_worktrees': ['next'],
            'expected_workspace_root': ws_root,
        })
        self.assertIn('next', saved['commits'])
        self.assertEqual(saved['commits']['next']['status'], 'committed')
        self.assertNotIn('stable', saved['commits'])
        self.assertNotEqual(git('rev-parse', 'HEAD', cwd=wt_next).stdout.strip(), next_head_before)
        self.assertEqual(git('rev-parse', 'HEAD', cwd=wt_stable).stdout.strip(), stable_head_before)
        # Headers & tails preserved in both worktrees.
        self.assertIn('Stable tail', (wt_stable / 'AGENTS.md').read_text(encoding='utf-8'))
        self.assertIn('共享规则 v2 统一版', (wt_stable / 'AGENTS.md').read_text(encoding='utf-8'))
        self.assertEqual(self.api('/control/doc', {'team_id': team, 'action': 'agents_overview'})['shared_group']['drifted_count'], 0)

        # 3. Local dual-track similar search finds (位置B) & duplicate line from (位置A) query.
        found = self.api('/control/doc', {
            'team_id': team, 'action': 'search_similar',
            'query': '本工作树密钥存放于./local/(位置A)，禁止提交。',
            'min_score': 0.55,
            'source_worktree': 'next',
        })
        matched_wts = [m['worktree'] for m in found['matches']]
        self.assertEqual(matched_wts.count('next'), 1)
        self.assertEqual(matched_wts.count('stable'), 2)
        self.assertNotIn('gateway', matched_wts)
        self.assertTrue(all(m['recommended'] for m in found['matches']))
        stable_match = next(m for m in found['matches'] if m['worktree'] == 'stable')
        self.assertTrue(any(seg['type'] == 'diff' for seg in stable_match['diff_segments']))

        # 4. Batch remove matched constraints and commit ONLY stable.
        rem = self.api('/control/doc', {
            'team_id': team, 'action': 'batch_remove',
            'items': [{
                'worktree': m['worktree'],
                'start_offset': m['start_offset'],
                'end_offset': m['end_offset'],
                'expected_text': m['text'],
            } for m in found['matches']],
            'commit_worktrees': ['stable'],
            'expected_workspace_root': ws_root,
        })
        self.assertEqual(rem['removed_count'], 3)
        self.assertEqual(rem['commits']['stable']['status'], 'committed')
        self.assertNotIn('next', rem['commits'])
        self.assertNotIn('位置B', (wt_stable / 'AGENTS.md').read_text(encoding='utf-8'))
        self.assertNotIn('位置A', (wt_next / 'AGENTS.md').read_text(encoding='utf-8'))
        # Next had uncommitted removal -> commit it cleanly via git to test clean append commit next.
        git('commit', '--only', '-m', 'clean next', '--', 'AGENTS.md', cwd=wt_next)

        # 5. Batch append preview deduplication & section insertion with selective commit.
        dup_preview = self.api('/control/doc', {
            'team_id': team, 'action': 'preview_append',
            'text': '- 共享规则 v2 统一版。',
            'worktrees': ['next', 'stable'],
            'position': 'section',
            'section_heading': '协作与交接',
        })
        self.assertTrue(all(p['duplicate'] and not p['default_apply'] for p in dup_preview['previews']))

        new_clause = '- 新增全组验收前必须运行回归测试。'
        ok_preview = self.api('/control/doc', {
            'team_id': team, 'action': 'preview_append',
            'text': new_clause,
            'worktrees': ['next', 'stable'],
            'position': 'section',
            'section_heading': '协作与交接',
        })
        self.assertTrue(all((not p['duplicate']) and p['default_apply'] for p in ok_preview['previews']))
        appended = self.api('/control/doc', {
            'team_id': team, 'action': 'batch_append',
            'text': new_clause,
            'worktrees': ['next', 'stable'],
            'position': 'section',
            'section_heading': '协作与交接',
            'commit_worktrees': ['next'],
            'expected_workspace_root': ws_root,
        })
        self.assertEqual(appended['commits']['next']['status'], 'committed')
        self.assertNotIn('stable', appended['commits'])
        self.assertIn(new_clause, (wt_next / 'AGENTS.md').read_text(encoding='utf-8'))
        self.assertIn(new_clause, (wt_stable / 'AGENTS.md').read_text(encoding='utf-8'))

        # 6. Independent-only read & save preserves shared block untouched without exposing SHARED markers.
        next_doc = self.api('/control/doc', {'team_id': team, 'action': 'get', 'doc_key': 'agents', 'worktree': 'next'})
        self.assertTrue(next_doc['has_shared_markers'])
        self.assertNotIn('<!-- SHARED-START -->', next_doc['independent_content'])
        self.assertIn('# Next', next_doc['independent_content'])
        self.assertIn('Next tail', next_doc['independent_content'])
        self.api('/control/doc', {
            'team_id': team, 'action': 'save', 'doc_key': 'agents', 'worktree': 'next',
            'content': '# Next 精简独立块\n\n仅编辑独立内容。\n',
            'content_scope': 'independent',
            'expected_workspace_root': ws_root,
        })
        rebuilt = (wt_next / 'AGENTS.md').read_text(encoding='utf-8')
        self.assertIn('# Next 精简独立块', rebuilt)
        self.assertIn('共享规则 v2 统一版', rebuilt)
        self.assertIn(new_clause, rebuilt)

        # 7. Batch replace matched clause across worktrees with selective single-file commit.
        found_rep = self.api('/control/doc', {
            'team_id': team, 'action': 'search_similar',
            'query': new_clause, 'min_score': 0.75,
        })
        self.assertEqual(len(found_rep['matches']), 2)
        rep_clause = '- 已升级为统一回归门禁检查。'
        rep_res = self.api('/control/doc', {
            'team_id': team, 'action': 'batch_replace',
            'items': [{
                'worktree': m['worktree'],
                'start_offset': m['start_offset'],
                'end_offset': m['end_offset'],
                'expected_text': m['text'],
            } for m in found_rep['matches']],
            'replacement': rep_clause,
            'commit_worktrees': ['stable'],
            'expected_workspace_root': ws_root,
        })
        self.assertEqual(rep_res['replaced_count'], 2)
        self.assertEqual(rep_res['commits']['stable']['status'], 'committed')
        self.assertNotIn('next', rep_res['commits'])
        self.assertIn(rep_clause, (wt_next / 'AGENTS.md').read_text(encoding='utf-8'))
        self.assertIn(rep_clause, (wt_stable / 'AGENTS.md').read_text(encoding='utf-8'))
        self.assertNotIn(new_clause, (wt_stable / 'AGENTS.md').read_text(encoding='utf-8'))

        # 8. Clear git identity -> any write+commit must be blocked BEFORE touching disk (zero phantom external alert!).
        self.api('/control/team', {
            'action': 'git_identity', 'team_id': team,
            'git_author_name': '', 'git_author_email': '',
        })
        self.assertEqual(self.api('/control')['alerts'], [])
        before_next = (wt_next / 'AGENTS.md').read_text(encoding='utf-8')
        before_stable = (wt_stable / 'AGENTS.md').read_text(encoding='utf-8')
        self.api('/control/doc', {
            'team_id': team, 'action': 'save', 'doc_key': 'agents', 'worktree': 'next',
            'content': '# Blocked save\n', 'auto_commit': True, 'commit_worktrees': ['next'],
            'expected_workspace_root': ws_root,
        }, 409)
        self.api('/control/doc', {
            'team_id': team, 'action': 'save_shared',
            'content': '## Blocked shared\n', 'target_worktrees': ['next', 'stable'], 'commit_worktrees': ['next'],
            'expected_workspace_root': ws_root,
        }, 409)
        found_blk = self.api('/control/doc', {
            'team_id': team, 'action': 'search_similar', 'query': rep_clause, 'min_score': 0.75,
        })
        blk_items = [{
            'worktree': m['worktree'], 'start_offset': m['start_offset'],
            'end_offset': m['end_offset'], 'expected_text': m['text'],
        } for m in found_blk['matches']]
        self.api('/control/doc', {
            'team_id': team, 'action': 'batch_remove', 'items': blk_items, 'commit_worktrees': ['next'],
            'expected_workspace_root': ws_root,
        }, 409)
        self.api('/control/doc', {
            'team_id': team, 'action': 'batch_replace', 'items': blk_items,
            'replacement': '- blocked replacement', 'commit_worktrees': ['stable'],
            'expected_workspace_root': ws_root,
        }, 409)
        self.api('/control/doc', {
            'team_id': team, 'action': 'batch_append', 'text': '- blocked append',
            'worktrees': ['next'], 'position': 'end', 'commit_worktrees': ['next'],
            'expected_workspace_root': ws_root,
        }, 409)
        self.assertEqual((wt_next / 'AGENTS.md').read_text(encoding='utf-8'), before_next)
        self.assertEqual((wt_stable / 'AGENTS.md').read_text(encoding='utf-8'), before_stable)
        self.assertEqual(self.api('/control')['alerts'], [])

    def test_console_static_module_whitelist_and_security_headers(self):
        from urllib.error import HTTPError
        from urllib.request import Request, urlopen
        from hub import CONSOLE_FILES

        expected_csp = "default-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
        base_url = f'http://127.0.0.1:{self.server.server_port}'
        # Positive: every whitelisted static route is publicly readable with strict headers.
        for path, (_fname, mime) in CONSOLE_FILES.items():
            req = Request(f'{base_url}{path}', method='GET')
            with urlopen(req, timeout=4) as res:
                self.assertEqual(res.status, 200, path)
                self.assertEqual(res.headers.get('Content-Type'), f'{mime}; charset=utf-8', path)
                self.assertEqual(res.headers.get('Cache-Control'), 'no-store', path)
                self.assertEqual(res.headers.get('X-Content-Type-Options'), 'nosniff', path)
                self.assertEqual(res.headers.get('Content-Security-Policy'), expected_csp, path)
                body = res.read()
                self.assertGreater(len(body), 0, path)

        # Negative: console/package.json and unknown paths must never be served publicly.
        for bad_path in ('/manage/package.json', '/manage/modules/unknown.js', '/manage/../hub.py'):
            req = Request(f'{base_url}{bad_path}', method='GET')
            with self.assertRaises(HTTPError) as ctx:
                urlopen(req, timeout=4)
            self.assertIn(ctx.exception.code, (401, 404), bad_path)

        # Unauthenticated API endpoints still require Bearer auth.
        for api_path, method in (('/control', 'GET'), ('/control/team', 'POST')):
            req = Request(f'{base_url}{api_path}', data=(b'{}' if method == 'POST' else None), method=method)
            with self.assertRaises(HTTPError) as ctx:
                urlopen(req, timeout=4)
            self.assertEqual(ctx.exception.code, 401, api_path)

    def test_root_shared_participation_and_batch_insert_positions(self):
        repo = self.root / 'root-shared-repo'
        repo.mkdir()
        git = lambda *args, cwd=repo: subprocess.run(
            ['git', '-C', str(cwd), *args], capture_output=True, text=True, check=True)
        git('init', '-b', 'main')
        git('config', 'user.name', 'Test User')
        git('config', 'user.email', 'test@example.com')

        root_orig = (
            '# Container Root\n\n'
            '## 简介\n\n顶层说明。\n\n'
            '## 目录路由\n\n- feat: 功能分支。\n'
        )
        (repo / 'AGENTS.md').write_text(root_orig, encoding='utf-8')
        git('add', 'AGENTS.md')
        git('commit', '-m', 'init root agents')

        wt_feat = repo / 'feat'
        wt_blank = repo / 'blank'
        wt_extra = repo / 'extra'
        git('worktree', 'add', '-b', 'feat', str(wt_feat))
        git('worktree', 'add', '-b', 'blank', str(wt_blank))
        git('worktree', 'add', '-b', 'extra', str(wt_extra))

        feat_orig = (
            '# Feat\n\n'
            '## 本地开发\n\n- 仅限本地调试。\n\n'
            '## 尾注\n\n保留尾注。\n'
        )
        (wt_feat / 'AGENTS.md').write_text(feat_orig, encoding='utf-8')
        git('add', 'AGENTS.md', cwd=wt_feat)
        git('commit', '-m', 'init feat agents', cwd=wt_feat)

        # blank has no AGENTS.md initially; remove inherited tracked file from worktree working copy.
        (wt_blank / 'AGENTS.md').unlink()
        git('rm', 'AGENTS.md', cwd=wt_blank)
        git('commit', '-m', 'remove blank agents', cwd=wt_blank)

        extra_orig = '# Extra\n\n独立工作树说明。\n'
        (wt_extra / 'AGENTS.md').write_text(extra_orig, encoding='utf-8')
        git('add', 'AGENTS.md', cwd=wt_extra)
        git('commit', '-m', 'init extra agents', cwd=wt_extra)

        team = self.api('/control/team', {'action': 'create', 'name': 'RootSharedTeam', 'workspace': str(repo)})['team_id']

        # 1. Initially zero shared worktrees; root is 'root', others are 'standalone'.
        ov0 = self.api('/control/doc', {'team_id': team, 'action': 'agents_overview'})
        ws_root = ov0['workspace_root']
        self.assertEqual(ov0['shared_group']['count'], 0)
        by_rel0 = {w['relative']: w for w in ov0['worktrees']}
        self.assertEqual(by_rel0['']['group'], 'root')
        self.assertEqual(by_rel0['feat']['group'], 'standalone')
        self.assertFalse(by_rel0['blank']['exists'])

        # 2. Pre-validation guards: no accidental overwrite, no nested markers, atomic batch check, git identity check.
        self.api('/control/doc', {
            'team_id': team, 'action': 'save_shared',
            'content': '## 共享规则\n\n- v1', 'target_worktrees': [''],
            'expected_workspace_root': ws_root,
        }, 409)
        self.api('/control/doc', {
            'team_id': team, 'action': 'save_shared',
            'content': '<!-- SHARED-START -->\n- bad\n<!-- SHARED-END -->',
            'insert_targets': [{'worktree': '', 'position': 'end'}],
            'expected_workspace_root': ws_root,
        }, 400)
        self.api('/control/doc', {
            'team_id': team, 'action': 'save_shared',
            'content': '## 共享规则\n\n- v1',
            'insert_targets': [
                {'worktree': '', 'position': 'end'},
                {'worktree': 'feat', 'position': 'before_section', 'section_heading': '不存在的小节'},
            ],
            'expected_workspace_root': ws_root,
        }, 409)
        self.assertEqual((repo / 'AGENTS.md').read_text(encoding='utf-8'), root_orig)
        self.assertEqual((wt_feat / 'AGENTS.md').read_text(encoding='utf-8'), feat_orig)

        # Missing git identity blocks commit-enabled insert before touching disk.
        self.api('/control/doc', {
            'team_id': team, 'action': 'save_shared',
            'content': '## 共享规则\n\n- v1',
            'insert_targets': [{'worktree': '', 'position': 'end'}],
            'commit_worktrees': [''],
            'expected_workspace_root': ws_root,
        }, 409)
        self.assertEqual((repo / 'AGENTS.md').read_text(encoding='utf-8'), root_orig)

        # Configure Team git identity, then create shared block across root + feat + blank with per-worktree positions.
        self.api('/control/team', {
            'action': 'git_identity', 'team_id': team,
            'git_author_name': 'Test Author', 'git_author_email': 'author@example.com',
        })
        created = self.api('/control/doc', {
            'team_id': team, 'action': 'save_shared',
            'content': '## 共享规则\n\n- 统一约束 v1。',
            'target_worktrees': [],
            'insert_targets': [
                {'worktree': '', 'position': 'before_section', 'section_heading': '目录路由'},
                {'worktree': 'feat', 'position': 'after_section', 'section_heading': '本地开发'},
                {'worktree': 'blank', 'position': 'end'},
            ],
            'commit_worktrees': [''],
            'expected_workspace_root': ws_root,
        })
        self.assertEqual(created['inserted'], ['', 'feat', 'blank'])
        self.assertEqual(created['commits']['.']['status'], 'committed')

        root_after = (repo / 'AGENTS.md').read_text(encoding='utf-8')
        self.assertLess(root_after.index('<!-- SHARED-START -->'), root_after.index('## 目录路由'))
        self.assertLess(root_after.index('顶层说明。'), root_after.index('<!-- SHARED-START -->'))
        self.assertIn('- 统一约束 v1。', root_after)

        feat_after = (wt_feat / 'AGENTS.md').read_text(encoding='utf-8')
        self.assertLess(feat_after.index('仅限本地调试。'), feat_after.index('<!-- SHARED-START -->'))
        self.assertLess(feat_after.index('<!-- SHARED-END -->'), feat_after.index('## 尾注'))

        blank_after = (wt_blank / 'AGENTS.md').read_text(encoding='utf-8')
        self.assertEqual(blank_after, '<!-- SHARED-START -->\n## 共享规则\n\n- 统一约束 v1。\n<!-- SHARED-END -->\n')

        # 3. Root now participates in shared group with canonical_label='总工作区'; extra remains standalone.
        ov1 = self.api('/control/doc', {'team_id': team, 'action': 'agents_overview'})
        by_rel1 = {w['relative']: w for w in ov1['worktrees']}
        self.assertEqual(by_rel1['']['group'], 'shared')
        self.assertEqual(by_rel1['feat']['group'], 'shared')
        self.assertEqual(by_rel1['blank']['group'], 'shared')
        self.assertEqual(by_rel1['extra']['group'], 'standalone')
        self.assertEqual(ov1['shared_group']['count'], 3)
        self.assertEqual(ov1['shared_group']['drifted_count'], 0)
        self.assertEqual(ov1['shared_group']['canonical_worktree'], '')
        self.assertEqual(ov1['shared_group']['canonical_label'], '总工作区')

        # 4. Mixed update: replace root+feat while inserting at 'start' of extra; reject duplicate insert on extra.
        mixed = self.api('/control/doc', {
            'team_id': team, 'action': 'save_shared',
            'content': '## 共享规则\n\n- 统一约束 v2。',
            'target_worktrees': ['', 'feat'],
            'insert_targets': [{'worktree': 'extra', 'position': 'start'}],
            'expected_workspace_root': ws_root,
        })
        self.assertEqual(mixed['inserted'], ['extra'])
        extra_after = (wt_extra / 'AGENTS.md').read_text(encoding='utf-8')
        self.assertTrue(extra_after.startswith('<!-- SHARED-START -->\n## 共享规则\n\n- 统一约束 v2。\n<!-- SHARED-END -->\n\n# Extra'))
        self.assertIn('- 统一约束 v2。', (repo / 'AGENTS.md').read_text(encoding='utf-8'))

        # Duplicate insert on already-marked worktree is rejected with 409.
        self.api('/control/doc', {
            'team_id': team, 'action': 'save_shared',
            'content': '## 共享规则\n\n- v3',
            'insert_targets': [{'worktree': 'extra', 'position': 'end'}],
            'expected_workspace_root': ws_root,
        }, 409)

        # 5. Drift detection still works cleanly when root is canonical (blank remained at v1 -> drifted).
        ov2 = self.api('/control/doc', {'team_id': team, 'action': 'agents_overview'})
        by_rel2 = {w['relative']: w for w in ov2['worktrees']}
        self.assertEqual(by_rel2['blank']['shared_status'], 'drifted')
        self.assertIn('总工作区 (基准共享块)', by_rel2['blank']['drift_diff'])

        # 6. Independent edit on root preserves its shared block; rollback restores pre-shared root and returns to 'root'.
        root_doc = self.api('/control/doc', {'team_id': team, 'action': 'get', 'doc_key': 'agents', 'worktree': ''})
        self.assertTrue(root_doc['has_shared_markers'])
        self.api('/control/doc', {
            'team_id': team, 'action': 'save', 'doc_key': 'agents', 'worktree': '',
            'content': '# Container Root Updated\n\n独立改动。\n', 'content_scope': 'independent',
            'expected_workspace_root': ws_root,
        })
        root_ind = (repo / 'AGENTS.md').read_text(encoding='utf-8')
        self.assertIn('# Container Root Updated', root_ind)
        self.assertIn('- 统一约束 v2。', root_ind)

        # Rollback root to the very first baseline revision (before shared block existed).
        root_revs = self.api('/control/doc', {'team_id': team, 'action': 'get', 'doc_key': 'agents', 'worktree': ''})['revisions']
        initial_rev = root_revs[-1]['id']
        self.api('/control/doc', {'team_id': team, 'action': 'rollback', 'revision_id': initial_rev, 'expected_workspace_root': ws_root})
        self.assertEqual((repo / 'AGENTS.md').read_text(encoding='utf-8'), root_orig)
        ov3 = self.api('/control/doc', {'team_id': team, 'action': 'agents_overview'})
        self.assertEqual({w['relative']: w for w in ov3['worktrees']}['']['group'], 'root')

    def test_shared_marker_validation_and_batch_write_race_and_rollback(self):
        from unittest.mock import patch
        import docs_store as ds_mod

        repo = self.root / 'shared-guards-repo'
        repo.mkdir()
        git = lambda cwd, *args: subprocess.run(
            ['git', *args], cwd=cwd, check=True, capture_output=True, text=True, encoding='utf-8',
        )
        git(repo, 'init')
        git(repo, 'config', 'user.name', 'Test User')
        git(repo, 'config', 'user.email', 'test@example.com')

        root_valid = '# Root\n\n<!-- SHARED-START -->\n- 原始共享。\n<!-- SHARED-END -->\n'
        (repo / 'AGENTS.md').write_text(root_valid, encoding='utf-8')
        git(repo, 'add', 'AGENTS.md')
        git(repo, 'commit', '-m', 'init')

        wt_clean = repo / 'wt-clean'
        wt_bad = repo / 'wt-bad'
        git(repo, 'worktree', 'add', '-b', 'clean', str(wt_clean))
        git(repo, 'worktree', 'add', '-b', 'bad', str(wt_bad))

        clean_orig = '# Clean\n\n独立正文。\n'
        (wt_clean / 'AGENTS.md').write_text(clean_orig, encoding='utf-8')

        team = self.api('/control/team', {'action': 'create', 'name': 'Guard-Team', 'workspace': str(repo)})['team_id']
        ws_root = os.path.normcase(str(repo.resolve()))

        # 1. Malformed markers (single START, orphan END, reversed, duplicate, nested, inline)
        #    must all report shared_marker_state='invalid' and fail with 409 leaving the entire batch untouched.
        malformed_cases = [
            ('single_start', '# Bad\n<!-- SHARED-START -->\n重要独立正文不能被吃掉。\n'),
            ('orphan_end', '# Bad\n<!-- SHARED-END -->\n重要独立正文。\n'),
            ('reversed', '# Bad\n<!-- SHARED-END -->\n正文。\n<!-- SHARED-START -->\n'),
            ('duplicate', '# Bad\n<!-- SHARED-START -->\na\n<!-- SHARED-END -->\n中段。\n<!-- SHARED-START -->\nb\n<!-- SHARED-END -->\n'),
            ('nested', '# Bad\n<!-- SHARED-START -->\n<!-- SHARED-START -->\na\n<!-- SHARED-END -->\n<!-- SHARED-END -->\n'),
            ('inline', '# Bad\n前缀 <!-- SHARED-START -->\na\n<!-- SHARED-END -->\n'),
        ]
        for case_name, bad_content in malformed_cases:
            (wt_bad / 'AGENTS.md').write_text(bad_content, encoding='utf-8')
            ov = self.api('/control/doc', {'team_id': team, 'action': 'agents_overview'})
            by_rel = {w['relative']: w for w in ov['worktrees']}
            self.assertEqual(by_rel['wt-bad']['shared_marker_state'], 'invalid', case_name)
            self.assertFalse(by_rel['wt-bad']['has_shared'], case_name)

            # Insert batch containing one valid target + one invalid target must 409 and touch NEITHER file.
            self.api('/control/doc', {
                'team_id': team,
                'action': 'save_shared',
                'content': '- 新共享规则。',
                'target_worktrees': [''],
                'insert_targets': [
                    {'worktree': 'wt-clean', 'position': 'end'},
                    {'worktree': 'wt-bad', 'position': 'end'},
                ],
                'expected_workspace_root': ws_root,
            }, 409)
            self.assertEqual((repo / 'AGENTS.md').read_text(encoding='utf-8'), root_valid, case_name)
            self.assertEqual((wt_clean / 'AGENTS.md').read_text(encoding='utf-8'), clean_orig, case_name)
            self.assertEqual((wt_bad / 'AGENTS.md').read_text(encoding='utf-8'), bad_content, case_name)

            # Replace targeting malformed file must also 409 and leave files untouched.
            self.api('/control/doc', {
                'team_id': team,
                'action': 'save_shared',
                'content': '- 新共享规则。',
                'target_worktrees': ['', 'wt-bad'],
                'expected_workspace_root': ws_root,
            }, 409)
            self.assertEqual((wt_bad / 'AGENTS.md').read_text(encoding='utf-8'), bad_content, case_name)

        # 2. Normalized path deduplication: '.' and '' refer to the same root target -> overlap rejected (400).
        self.api('/control/doc', {
            'team_id': team,
            'action': 'save_shared',
            'content': '- 规则。',
            'target_worktrees': ['.'],
            'insert_targets': [{'worktree': '', 'position': 'end'}],
            'expected_workspace_root': ws_root,
        }, 400)

        # 3. Controlled mid-batch external edit on file #2 right as file #1 is written ->
        #    409 Conflict, file #1 rolled back to exact original bytes, file #2's external edit preserved, zero stray revisions!
        bad_clean_orig = '# Second\n\n第二树原始正文。\n'
        (wt_bad / 'AGENTS.md').write_text(bad_clean_orig, encoding='utf-8')
        bad_doc = self.api('/control/doc', {'team_id': team, 'action': 'get', 'doc_key': 'agents', 'worktree': 'wt-bad'})
        if bad_doc['external_changed']:
            self.api('/control/doc', {
                'team_id': team, 'action': 'accept_external', 'doc_key': 'agents', 'worktree': 'wt-bad',
                'expected_state': bad_doc['expected_state'],
            })
        with self.store.connect() as db:
            db.execute("DELETE FROM doc_revisions WHERE team_id=? AND target IN ('wt-clean','wt-bad')", (team,))
            db.commit()
        ext_edit_text = '# Second\n\n外部刚刚手工编辑的独立约束！\n'
        real_write_file = ds_mod.write_file

        def inject_external_edit_on_first(path, data):
            real_write_file(path, data)
            if Path(path).resolve() == (wt_clean / 'AGENTS.md').resolve() and data != clean_orig.encode('utf-8'):
                (wt_bad / 'AGENTS.md').write_text(ext_edit_text, encoding='utf-8')

        with patch.object(ds_mod, 'write_file', side_effect=inject_external_edit_on_first):
            self.api('/control/doc', {
                'team_id': team,
                'action': 'save_shared',
                'content': '- 竞态测试规则。',
                'insert_targets': [
                    {'worktree': 'wt-clean', 'position': 'end'},
                    {'worktree': 'wt-bad', 'position': 'end'},
                ],
                'expected_workspace_root': ws_root,
            }, 409)
        self.assertEqual((wt_clean / 'AGENTS.md').read_text(encoding='utf-8'), clean_orig)
        self.assertEqual((wt_bad / 'AGENTS.md').read_text(encoding='utf-8'), ext_edit_text)
        with self.store.connect() as db:
            revs = db.execute("SELECT target FROM doc_revisions WHERE team_id=? AND doc_key='agents' AND target IN ('wt-clean','wt-bad')", (team,)).fetchall()
            self.assertEqual(revs, [])

        # 4. Controlled OSError on second file write -> rolls back first file cleanly (even when first was newly created).
        (wt_clean / 'AGENTS.md').unlink()
        (wt_bad / 'AGENTS.md').write_text(bad_clean_orig, encoding='utf-8')

        def fail_second_write(path, data):
            if Path(path).resolve() == (wt_bad / 'AGENTS.md').resolve():
                raise OSError('simulated disk full on second file')
            real_write_file(path, data)

        with patch.object(ds_mod, 'write_file', side_effect=fail_second_write):
            with self.assertRaises(OSError):
                self.store.docs.save_shared_block(
                    team, '- 失败回滚规则。', [],
                    insert_targets=[
                        {'worktree': 'wt-clean', 'position': 'end'},
                        {'worktree': 'wt-bad', 'position': 'end'},
                    ],
                    expected_workspace_root=ws_root,
                )
        self.assertFalse((wt_clean / 'AGENTS.md').exists())
        self.assertEqual((wt_bad / 'AGENTS.md').read_text(encoding='utf-8'), bad_clean_orig)
        with self.store.connect() as db:
            revs = db.execute("SELECT target FROM doc_revisions WHERE team_id=? AND doc_key='agents' AND target IN ('wt-clean','wt-bad')", (team,)).fetchall()
            self.assertEqual(revs, [])

        # 5. If rollback of file #1 ALSO fails with OSError, DB persists file #1's revision so disk & history never diverge.
        (wt_clean / 'AGENTS.md').write_text(clean_orig, encoding='utf-8')
        write_calls = {'clean': 0}

        def fail_second_and_rollback(path, data):
            if Path(path).resolve() == (wt_bad / 'AGENTS.md').resolve():
                raise OSError('disk error on second file')
            if Path(path).resolve() == (wt_clean / 'AGENTS.md').resolve():
                write_calls['clean'] += 1
                if write_calls['clean'] == 2:
                    raise OSError('rollback also failed')
            real_write_file(path, data)

        with patch.object(ds_mod, 'write_file', side_effect=fail_second_and_rollback):
            with self.assertRaises(OSError):
                self.store.docs.save_shared_block(
                    team, '- 部分保留规则。', [],
                    insert_targets=[
                        {'worktree': 'wt-clean', 'position': 'end'},
                        {'worktree': 'wt-bad', 'position': 'end'},
                    ],
                    expected_workspace_root=ws_root,
                )
        self.assertIn('- 部分保留规则。', (wt_clean / 'AGENTS.md').read_text(encoding='utf-8'))
        with self.store.connect() as db:
            clean_revs = db.execute(
                "SELECT source, content FROM doc_revisions WHERE team_id=? AND doc_key='agents' AND target='wt-clean' ORDER BY id ASC",
                (team,),
            ).fetchall()
            self.assertGreaterEqual(len(clean_revs), 1)
            self.assertEqual(clean_revs[-1]['source'], 'hub')
            self.assertIn('- 部分保留规则。', clean_revs[-1]['content'])

        # 6. DB-phase failure during _record_revision_with_id -> rolls back disk files to before_bytes with 0 stray revisions.
        with self.store.connect() as db:
            db.execute("DELETE FROM doc_revisions WHERE team_id=?", (team,))
            db.execute("DELETE FROM doc_baselines WHERE team_id=?", (team,))
            db.commit()
        (wt_clean / 'AGENTS.md').unlink()
        (wt_bad / 'AGENTS.md').write_text(bad_clean_orig, encoding='utf-8')
        self.api('/control/doc', {'team_id': team, 'action': 'agents_overview'})
        with self.store.connect() as db:
            db.execute("DELETE FROM doc_revisions WHERE team_id=? AND target IN ('wt-clean','wt-bad')", (team,))
            db.commit()
        with patch.object(self.store.docs, '_record_revision_with_id', side_effect=sqlite3.OperationalError('db locked on revision')):
            with self.assertRaises(sqlite3.OperationalError):
                self.store.docs.save_shared_block(
                    team, '- 修订失败回滚规则。', [],
                    insert_targets=[
                        {'worktree': 'wt-clean', 'position': 'end'},
                        {'worktree': 'wt-bad', 'position': 'end'},
                    ],
                    expected_workspace_root=ws_root,
                )
        self.assertFalse((wt_clean / 'AGENTS.md').exists())
        self.assertEqual((wt_bad / 'AGENTS.md').read_text(encoding='utf-8'), bad_clean_orig)
        with self.store.connect() as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM doc_revisions WHERE team_id=? AND target IN ('wt-clean','wt-bad')", (team,)).fetchone()[0],
                0,
            )

        # 7. DB-phase failure during db.commit() -> rolls back files still matching after_bytes,
        #    and does NOT overwrite a file modified externally after our write (reporting Conflict).
        (wt_clean / 'AGENTS.md').write_text(clean_orig, encoding='utf-8')
        (wt_bad / 'AGENTS.md').write_text(bad_clean_orig, encoding='utf-8')
        self.api('/control/doc', {'team_id': team, 'action': 'agents_overview'})
        with self.store.connect() as db:
            db.execute("DELETE FROM doc_revisions WHERE team_id=? AND target IN ('wt-clean','wt-bad')", (team,))
            db.commit()
        external_after_write = '# Bad External After Write\n\n不能被回滚覆盖！\n'
        orig_connect = self.store.connect

        from contextlib import contextmanager

        class _FailCommitConn:
            def __init__(self, inner, inject_ext=False):
                self._inner = inner
                self._inject_ext = inject_ext

            def commit(self):
                if self._inject_ext:
                    (wt_bad / 'AGENTS.md').write_text(external_after_write, encoding='utf-8')
                raise sqlite3.OperationalError('simulated commit failure')

            def __getattr__(self, name):
                return getattr(self._inner, name)

        @contextmanager
        def fail_commit_connect(inject_ext=False):
            with orig_connect() as raw_db:
                yield _FailCommitConn(raw_db, inject_ext=inject_ext)

        # 7a. Plain commit failure rolls back BOTH files cleanly and leaves 0 revisions.
        with patch.object(self.store, 'connect', side_effect=lambda: fail_commit_connect(False)):
            with self.assertRaises(sqlite3.OperationalError):
                self.store.docs.save_shared_block(
                    team, '- 提交失败回滚规则。', [],
                    insert_targets=[
                        {'worktree': 'wt-clean', 'position': 'end'},
                        {'worktree': 'wt-bad', 'position': 'end'},
                    ],
                    expected_workspace_root=ws_root,
                )
        self.assertEqual((wt_clean / 'AGENTS.md').read_text(encoding='utf-8'), clean_orig)
        self.assertEqual((wt_bad / 'AGENTS.md').read_text(encoding='utf-8'), bad_clean_orig)
        with self.store.connect() as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM doc_revisions WHERE team_id=? AND target IN ('wt-clean','wt-bad')", (team,)).fetchone()[0],
                0,
            )

        # 7b. Commit failure when wt-bad was externally edited after write -> wt-clean rolls back, wt-bad preserved, raises Conflict.
        from teams import Conflict as TeamConflict
        with patch.object(self.store, 'connect', side_effect=lambda: fail_commit_connect(True)):
            with self.assertRaises(TeamConflict) as ctx:
                self.store.docs.save_shared_block(
                    team, '- 提交失败外改保留。', [],
                    insert_targets=[
                        {'worktree': 'wt-clean', 'position': 'end'},
                        {'worktree': 'wt-bad', 'position': 'end'},
                    ],
                    expected_workspace_root=ws_root,
                )
        self.assertIn('wt-bad', str(ctx.exception))
        self.assertEqual((wt_clean / 'AGENTS.md').read_text(encoding='utf-8'), clean_orig)
        self.assertEqual((wt_bad / 'AGENTS.md').read_text(encoding='utf-8'), external_after_write)

    def test_per_worktree_explicit_views_git_activity_and_security_boundaries(self):
        repo = self.root / 'wt-views-repo'
        repo.mkdir()
        git_env = os.environ | {
            'GIT_AUTHOR_NAME': 'Test User', 'GIT_AUTHOR_EMAIL': 'test@example.com',
            'GIT_COMMITTER_NAME': 'Test User', 'GIT_COMMITTER_EMAIL': 'test@example.com',
        }
        git = lambda cwd, *args: subprocess.run(
            ['git', *args], cwd=cwd, check=True, capture_output=True, text=True, encoding='utf-8', env=git_env,
        )
        git(repo, 'init', '-b', 'main')
        (repo / 'AGENTS.md').write_text('# Root Rules\n\nRoot instructions.\n', encoding='utf-8')
        (repo / 'README.md').write_text('# Repo\n', encoding='utf-8')
        git(repo, 'add', 'AGENTS.md', 'README.md')
        git(repo, 'commit', '-m', 'init root')

        wt_next = repo / 'next'
        wt_single = repo / 'single-status'
        wt_plain = repo / 'plain-git'
        git(repo, 'worktree', 'add', '-b', 'next', str(wt_next))
        git(repo, 'worktree', 'add', '-b', 'single', str(wt_single))
        git(repo, 'worktree', 'add', '-b', 'plain', str(wt_plain))

        # Root has NO local .ai/; maintenance archive logs live inside next/docs/archive-notes.
        baseline_dir = wt_next / 'docs' / 'archive-notes'
        baseline_dir.mkdir(parents=True)
        (baseline_dir / '20261201T000000Z__plan-a.md').write_text('# Archive Note A\n\nRoot maintenance note.\n', encoding='utf-8')
        (baseline_dir / '.env').write_text('SECRET=should_never_read\n', encoding='utf-8')

        # next has 55 logs to verify cap=50 and truncation + sort order.
        logs_dir = wt_next / '.ai' / 'handoffs' / 'next'
        logs_dir.mkdir(parents=True)
        for idx in range(55):
            (logs_dir / f'202612{idx:02d}__entry.md').write_text(f'# Entry {idx:02d}\nBody {idx}\n', encoding='utf-8')
        (wt_next / '.ai' / 'CURRENT.md').write_text(
            '---\nstatus: active\nupdated_at: 2026-12-24\n---\n# Next Status\n\nEverything on track.\n',
            encoding='utf-8',
        )

        # single-status uses a standalone CURRENT.md + optional rule link + dirty file + binary file.
        (wt_single / 'CURRENT.md').write_text('# Single Status\nstatus: green\n\n' + ('A' * 70000), encoding='utf-8')
        (wt_single / 'secret.txt').write_text('unconfigured secret\n', encoding='utf-8')
        (wt_single / 'bin.dat').write_bytes(b'\x00\x01\x02binary')
        (wt_single / 'tracked.txt').write_text('v1\n', encoding='utf-8')
        git(wt_single, 'add', 'tracked.txt')
        git(wt_single, 'commit', '-m', 'add tracked')
        (wt_single / 'tracked.txt').write_text('v2 modified\n', encoding='utf-8')

        # plain-git has .ai/CURRENT.md on disk, yet MUST stay pure Git unless explicitly configured!
        (wt_plain / '.ai').mkdir()
        (wt_plain / '.ai' / 'CURRENT.md').write_text('# Must not auto-discover\n', encoding='utf-8')

        team = self.api('/control/team', {'action': 'create', 'name': 'ViewTeam', 'workspace': str(repo)})['team_id']

        # 1. Default state: zero implicit .ai discovery, pure Git activity works on every worktree.
        wts = {w['relative']: w for w in self.api('/control/worktrees', {'team_id': team})['worktrees']}
        for rel in ('', 'next', 'single-status', 'plain-git'):
            self.assertNotIn('has_ai', wts[rel])
            self.assertEqual(wts[rel]['view']['mode'], 'none')
            self.assertFalse(wts[rel]['view']['configured'])

        plain_ov = self.api('/control/worktree-overview', {'team_id': team, 'worktree': 'plain-git'})
        self.assertTrue(plain_ov['git']['is_git'])
        self.assertEqual(plain_ov['git']['branch'], 'plain')
        self.assertIsNone(plain_ov['status_doc'])
        self.assertEqual(plain_ov['record_groups'], [])
        self.assertEqual(plain_ov['doc_links'], [])

        # Git dirty summary + commit detail + reject invalid flag-like commit_sha.
        single_git_ov = self.api('/control/worktree-overview', {'team_id': team, 'worktree': 'single-status'})
        self.assertTrue(single_git_ov['git']['dirty'])
        self.assertGreaterEqual(single_git_ov['git']['modified_count'], 1)
        self.assertGreaterEqual(single_git_ov['git']['untracked_count'], 1)
        head_sha = single_git_ov['git']['commits'][0]['sha']
        commit_ov = self.api('/control/worktree-overview', {
            'team_id': team, 'worktree': 'single-status', 'commit_sha': head_sha,
        })
        self.assertIn('add tracked', commit_ov['git']['selected_commit']['detail'])
        self.assertIn('tracked.txt', commit_ov['git']['selected_commit']['detail'])
        self.api('/control/worktree-overview', {
            'team_id': team, 'worktree': 'single-status', 'commit_sha': '--exec=calc',
        }, 400)

        # 2. Root container explicitly maps next/docs/archive-notes (empty status_file allowed) + AGENTS.md link.
        self.api('/control/worktree-view', {
            'action': 'save',
            'team_id': team,
            'worktree': '',
            'mode': 'status_and_records',
            'status_file': '',
            'records_dirs': ['维护归档 | next/docs/archive-notes'],
            'doc_links': ['根规范 | AGENTS.md'],
        })
        root_ov = self.api('/control/worktree-overview', {'team_id': team, 'worktree': ''})
        self.assertIsNone(root_ov['status_doc'])
        self.assertEqual(len(root_ov['record_groups']), 1)
        self.assertEqual(root_ov['record_groups'][0]['label'], '维护归档')
        # .env inside baseline_dir must NOT appear in listing AND must be rejected on direct read!
        self.assertEqual([e['name'] for e in root_ov['record_groups'][0]['entries']], ['20261201T000000Z__plan-a.md'])
        root_rec = self.api('/control/worktree-overview', {
            'team_id': team,
            'worktree': '',
            'read_target': {
                'kind': 'record',
                'dir_path': 'next/docs/archive-notes',
                'entry': '20261201T000000Z__plan-a.md',
            },
        })
        self.assertIn('Root maintenance note.', root_rec['selected_doc']['content'])
        self.api('/control/worktree-overview', {
            'team_id': team,
            'worktree': '',
            'read_target': {
                'kind': 'record',
                'dir_path': 'next/docs/archive-notes',
                'entry': '.env',
            },
        }, 409)
        # Unconfigured sibling dir inside next must be rejected even from root!
        self.api('/control/worktree-overview', {
            'team_id': team,
            'worktree': '',
            'read_target': {
                'kind': 'record',
                'dir_path': 'next/.ai/handoffs/next',
                'entry': '20261200__entry.md',
            },
        }, 409)

        # 3. single-status configures status_only (64KB truncation + binary link + unconfigured file rejection).
        self.api('/control/worktree-view', {
            'action': 'save',
            'team_id': team,
            'worktree': 'single-status',
            'mode': 'status_only',
            'status_file': 'CURRENT.md',
            'doc_links': ['二进制 | bin.dat'],
        })
        single_ov = self.api('/control/worktree-overview', {'team_id': team, 'worktree': 'single-status'})
        self.assertTrue(single_ov['status_doc']['truncated'])
        self.assertEqual(single_ov['status_doc']['meta']['status'], 'green')
        # Unconfigured secret.txt cannot be read as link, nor record when mode is status_only.
        self.api('/control/worktree-overview', {
            'team_id': team,
            'worktree': 'single-status',
            'read_target': {'kind': 'link', 'path': 'secret.txt'},
        }, 409)
        self.api('/control/worktree-overview', {
            'team_id': team,
            'worktree': 'single-status',
            'read_target': {'kind': 'record', 'dir_path': '.ai/handoffs', 'entry': 'x.md'},
        }, 409)
        # Configured binary link is reported safely as binary without crashing.
        bin_ov = self.api('/control/worktree-overview', {
            'team_id': team,
            'worktree': 'single-status',
            'read_target': {'kind': 'link', 'path': 'bin.dat'},
        })
        self.assertTrue(bin_ov['selected_doc']['binary'])
        self.assertEqual(bin_ov['selected_doc']['content'], '')

        # 4. next configures status_and_records with copy_to=['plain-git'], checks 50-entry cap & sort='name', then resets plain-git.
        saved = self.api('/control/worktree-view', {
            'action': 'save',
            'team_id': team,
            'worktree': 'next',
            'mode': 'status_and_records',
            'status_file': '.ai/CURRENT.md',
            'records_dirs': ['交接日志 | .ai/handoffs/next'],
            'copy_to': ['plain-git'],
        })
        self.assertEqual(saved['copied'], ['plain-git'])
        next_ov = self.api('/control/worktree-overview', {'team_id': team, 'worktree': 'next', 'sort': 'name'})
        self.assertEqual(next_ov['status_doc']['meta']['status'], 'active')
        self.assertEqual(next_ov['status_doc']['meta']['updated_at'], '2026-12-24')
        grp = next_ov['record_groups'][0]
        self.assertEqual(grp['total_count'], 55)
        self.assertTrue(grp['truncated'])
        self.assertEqual(len(grp['entries']), 50)
        self.assertEqual(grp['entries'][0]['name'], '20261254__entry.md')

        # Reset plain-git back to pure Git default.
        self.api('/control/worktree-view', {'action': 'reset', 'team_id': team, 'worktree': 'plain-git'})
        wts_after = {w['relative']: w for w in self.api('/control/worktrees', {'team_id': team})['worktrees']}
        self.assertFalse(wts_after['plain-git']['view']['configured'])
        self.assertTrue(wts_after['next']['view']['configured'])

        # 5. Path validation rejects traversal, absolute paths, drive letters, and .git internals.
        for bad_path in ('../outside.md', '/etc/passwd', 'C:/Windows/win.ini', '.git/HEAD', 'a/../b.md'):
            self.api('/control/worktree-view', {
                'action': 'save',
                'team_id': team,
                'worktree': 'next',
                'mode': 'status_only',
                'status_file': bad_path,
            }, 400)

        # 5b. Git overview disables core.fsmonitor & optional index locks (never executes configured fsmonitor helper).
        marker_file = self.root / 'fsmonitor-must-not-run.txt'
        fsmon_cmd = f'python -c "from pathlib import Path; Path(r\'{marker_file}\').write_text(\'RAN\')"'
        git(wt_plain, 'config', 'core.fsmonitor', fsmon_cmd)
        ov_fsmon = self.api('/control/worktree-overview', {'team_id': team, 'worktree': 'plain-git'})
        self.assertTrue(ov_fsmon['git']['is_git'])
        self.assertFalse(marker_file.exists(), 'worktree-overview must disable core.fsmonitor')

        # 6. Console HTML & workspace.js expose the new worktree overview dialog and drop legacy .ai-only preview.
        base_url = f'http://127.0.0.1:{self.server.server_port}'
        with urlopen(f'{base_url}/manage', timeout=4) as res:
            html = res.read().decode('utf-8')
        with urlopen(f'{base_url}/manage/modules/workspace.js', timeout=4) as res:
            ws_js = res.read().decode('utf-8')
        self.assertIn('id="worktree-overview-dialog"', html)
        self.assertIn('id="wt-cfg-preset-ai"', html)
        self.assertIn('id="wt-view-config-form"', html)
        self.assertNotIn('id="ai-preview-dialog"', html)
        self.assertIn('/control/worktree-overview', ws_js)
        self.assertIn('/control/worktree-view', ws_js)
        self.assertNotIn('/control/worktree-ai', ws_js)

    def test_shared_external_alert_aggregation_multi_version_and_orthogonal_adoption(self):
        import docs_store as ds_mod

        repo = self.root / 'shared-ext-repo'
        repo.mkdir()
        git_env = os.environ | {
            'GIT_AUTHOR_NAME': 'Test User', 'GIT_AUTHOR_EMAIL': 'test@example.com',
            'GIT_COMMITTER_NAME': 'Test User', 'GIT_COMMITTER_EMAIL': 'test@example.com',
        }
        git = lambda cwd, *args: subprocess.run(
            ['git', *args], cwd=cwd, check=True, capture_output=True, text=True, encoding='utf-8', env=git_env,
        )
        git(repo, 'init', '-b', 'main')
        (repo / 'AGENTS.md').write_text(
            '# Root\n\n<!-- SHARED-START -->\n- 共享规则 v1。\n<!-- SHARED-END -->\n\nRoot tail\n', encoding='utf-8',
        )
        git(repo, 'add', 'AGENTS.md')
        git(repo, 'commit', '-m', 'init root')

        wt_next = repo / 'next'
        wt_voice = repo / 'voice'
        git(repo, 'worktree', 'add', '-b', 'next', str(wt_next))
        git(repo, 'worktree', 'add', '-b', 'voice', str(wt_voice))
        (wt_next / 'AGENTS.md').write_text(
            '# Next\n\n<!-- SHARED-START -->\n- 共享规则 v1。\n<!-- SHARED-END -->\n\nNext tail\n', encoding='utf-8',
        )
        (wt_voice / 'AGENTS.md').write_text(
            '# Voice\n\n<!-- SHARED-START -->\n- 共享规则 v1。\n<!-- SHARED-END -->\n\nVoice tail\n', encoding='utf-8',
        )
        for wt in (wt_next, wt_voice):
            git(wt, 'add', 'AGENTS.md')
            git(wt, 'commit', '-m', 'init agents')

        team = self.api('/control/team', {'action': 'create', 'name': 'SharedExtTeam', 'workspace': str(repo)})['team_id']
        self.api('/control/team', {
            'action': 'git_identity', 'team_id': team,
            'git_author_name': 'Test Author', 'git_author_email': 'author@example.com',
        })
        # Initial /control creates clean baselines with 0 alerts.
        self.assertEqual(self.api('/control')['alerts'], [])

        # 1. Pure shared external edit across ALL 3 trees (consistent v2) -> ONLY 1 aggregated agents_shared alert, 0 single-tree alerts!
        for wt, hdr, tail in ((repo, '# Root', 'Root tail'), (wt_next, '# Next', 'Next tail'), (wt_voice, '# Voice', 'Voice tail')):
            (wt / 'AGENTS.md').write_text(
                f'{hdr}\n\n<!-- SHARED-START -->\n- 共享规则 v2 一致外改。\n<!-- SHARED-END -->\n\n{tail}\n',
                encoding='utf-8',
            )
        alerts = self.api('/control')['alerts']
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]['doc_key'], 'agents_shared')
        self.assertEqual(alerts[0]['version_count'], 1)
        self.assertEqual(alerts[0]['shared_count'], 3)
        for rel in ('', 'next', 'voice'):
            doc = self.api('/control/doc', {'team_id': team, 'action': 'get', 'doc_key': 'agents', 'worktree': rel})
            self.assertFalse(doc['external_changed'], rel)

        # Case A accept_only: MUST NOT rewrite disk bytes; clears alert cleanly.
        ov_v2 = self.api('/control/doc', {'team_id': team, 'action': 'agents_overview'})
        ws_root = ov_v2['workspace_root']
        ext_v2 = ov_v2['shared_group']['external']
        self.assertTrue(ext_v2['has_external_change'])
        self.assertEqual(ext_v2['version_count'], 1)
        mtimes_before = {w: (w / 'AGENTS.md').stat().st_mtime_ns for w in (repo, wt_next, wt_voice)}
        res_acc = self.api('/control/doc', {
            'team_id': team, 'action': 'accept_shared_external',
            'mode': 'accept_only',
            'chosen_hash': ext_v2['versions'][0]['hash'],
            'expected_state': ext_v2['expected_state'],
        })
        self.assertEqual(res_acc['synced'], [])
        self.assertEqual({w: (w / 'AGENTS.md').stat().st_mtime_ns for w in (repo, wt_next, wt_voice)}, mtimes_before)
        self.assertEqual(self.api('/control')['alerts'], [])
        # accept_only race check: change 1 tree after taking snapshot -> stale 409 zero write!
        (wt_next / 'AGENTS.md').write_text(
            '# Next\n\n<!-- SHARED-START -->\n- 共享规则 v3A。\n<!-- SHARED-END -->\n\nNext tail\n', encoding='utf-8',
        )
        (wt_voice / 'AGENTS.md').write_text(
            '# Voice\n\n<!-- SHARED-START -->\n- 共享规则 v3B。\n<!-- SHARED-END -->\n\nVoice tail\n', encoding='utf-8',
        )
        self.api('/control/doc', {
            'team_id': team, 'action': 'accept_shared_external',
            'mode': 'accept_only',
            'chosen_hash': ext_v2['versions'][0]['hash'],
            'expected_state': ext_v2['expected_state'],
        }, 409)

        # 2. Multi-version divergence (3 versions: v3A on next, v3B on voice, v2 baseline on root).
        alerts_multi = self.api('/control')['alerts']
        self.assertEqual(len(alerts_multi), 1)
        self.assertEqual(alerts_multi[0]['doc_key'], 'agents_shared')
        self.assertEqual(alerts_multi[0]['version_count'], 3)
        ov_m = self.api('/control/doc', {'team_id': team, 'action': 'agents_overview'})
        ext_m = ov_m['shared_group']['external']
        self.assertEqual(ext_m['version_count'], 3)
        ver_a = next(v for v in ext_m['versions'] if 'next' in v['worktrees'])
        ver_b = next(v for v in ext_m['versions'] if 'voice' in v['worktrees'])
        ver_base = next(v for v in ext_m['versions'] if v['is_baseline'])
        self.assertEqual(ver_base['worktrees'], [''])

        # Pairwise diff between arbitrary versions works via diff_shared_versions.
        pair = self.api('/control/doc', {
            'team_id': team, 'action': 'diff_shared_versions',
            'left_hash': ver_a['hash'], 'right_hash': ver_b['hash'],
        })
        self.assertGreaterEqual(pair['diff']['added'], 1)
        self.assertGreaterEqual(pair['diff']['removed'], 1)

        # 3. Pre-commit full-group verification (P1.3): mutate unwritten source tree 'next' while writing 'voice' -> 409 + rollback!
        real_write_file = ds_mod.write_file
        voice_before = (wt_voice / 'AGENTS.md').read_bytes()
        root_before = (repo / 'AGENTS.md').read_bytes()
        mutated_next = '# Next\n\n<!-- SHARED-START -->\n- 共享规则 并发篡改 v3C。\n<!-- SHARED-END -->\n\nNext tail\n'

        def mutate_unwritten_source(path, data):
            real_write_file(path, data)
            if Path(path).resolve() == (wt_voice / 'AGENTS.md').resolve() and data != voice_before:
                (wt_next / 'AGENTS.md').write_text(mutated_next, encoding='utf-8')

        with patch.object(ds_mod, 'write_file', side_effect=mutate_unwritten_source):
            self.api('/control/doc', {
                'team_id': team, 'action': 'accept_shared_external',
                'mode': 'adopt_and_sync',
                'chosen_hash': ver_a['hash'],
                'expected_state': ext_m['expected_state'],
            }, 409)
        self.assertEqual((wt_voice / 'AGENTS.md').read_bytes(), voice_before)
        self.assertEqual((repo / 'AGENTS.md').read_bytes(), root_before)
        self.assertEqual((wt_next / 'AGENTS.md').read_text(encoding='utf-8'), mutated_next)

        # 4. Orthogonal independent + shared external edit + Git commit dual guard!
        # Also modify voice's INDEPENDENT section externally (unaccepted!) while adopting next's v3C across all 3 trees.
        (wt_voice / 'AGENTS.md').write_text(
            '# Voice Unaccepted Independent\n\n<!-- SHARED-START -->\n- 共享规则 v3B。\n<!-- SHARED-END -->\n\nVoice tail\n',
            encoding='utf-8',
        )
        # Re-read fresh overview, verify BOTH agents_shared AND agents/voice alerts exist independently!
        alerts_both = self.api('/control')['alerts']
        keys_both = {(a['doc_key'], a['target']) for a in alerts_both}
        self.assertEqual(keys_both, {('agents_shared', ''), ('agents', 'voice')})
        voice_doc = self.api('/control/doc', {'team_id': team, 'action': 'get', 'doc_key': 'agents', 'worktree': 'voice'})
        self.assertTrue(voice_doc['external_changed'])
        # Single-tree diff MUST only show independent section change (not shared v3B)!
        diff_txt = ''.join(s['text'] for r in voice_doc['external_diff']['rows'] for s in r['segments'])
        self.assertIn('Voice Unaccepted Independent', diff_txt)
        self.assertNotIn('共享规则 v3B', diff_txt)

        # Adopt next's v3C with commit_worktrees=['', 'next', 'voice']:
        # - root & next commit cleanly;
        # - voice gets synced with v3C (keeping its unaccepted independent section!), skips Git commit with clear reason,
        #   and STILL retains its single-tree independent external alert!
        ov_both = self.api('/control/doc', {'team_id': team, 'action': 'agents_overview'})
        ext_both = ov_both['shared_group']['external']
        ver_c = next(v for v in ext_both['versions'] if 'next' in v['worktrees'])
        next_mtime_before = (wt_next / 'AGENTS.md').stat().st_mtime_ns
        adopted = self.api('/control/doc', {
            'team_id': team, 'action': 'accept_shared_external',
            'mode': 'adopt_and_sync',
            'chosen_hash': ver_c['hash'],
            'expected_state': ext_both['expected_state'],
            'commit_worktrees': ['', 'next', 'voice'],
        })
        self.assertEqual(sorted(adopted['synced']), ['', 'voice'])
        self.assertEqual(adopted['already_matching'], ['next'])
        self.assertEqual((wt_next / 'AGENTS.md').stat().st_mtime_ns, next_mtime_before)
        self.assertEqual(adopted['commits']['.']['status'], 'committed')
        self.assertEqual(adopted['commits']['next']['status'], 'committed')
        self.assertEqual(adopted['commits']['voice']['status'], 'skipped')
        self.assertIn('未采纳的独立区', adopted['commits']['voice']['reason'])
        # Voice independent edit preserved on disk & alert still present while agents_shared cleared!
        self.assertIn('# Voice Unaccepted Independent', (wt_voice / 'AGENTS.md').read_text(encoding='utf-8'))
        self.assertIn('共享规则 并发篡改 v3C', (wt_voice / 'AGENTS.md').read_text(encoding='utf-8'))
        rem_alerts = self.api('/control')['alerts']
        self.assertEqual([(a['doc_key'], a['target']) for a in rem_alerts], [('agents', 'voice')])

        # Now accept voice independent external edit -> all alerts clear!
        voice_doc2 = self.api('/control/doc', {'team_id': team, 'action': 'get', 'doc_key': 'agents', 'worktree': 'voice'})
        self.api('/control/doc', {
            'team_id': team, 'action': 'accept_external', 'doc_key': 'agents', 'worktree': 'voice',
            'expected_state': voice_doc2['expected_state'],
        })
        self.assertEqual(self.api('/control')['alerts'], [])

        # Reverse order: simultaneous edit on next (independent + shared) -> accept independent FIRST -> agents_shared stays!
        (wt_next / 'AGENTS.md').write_text(
            '# Next Ind OrderB\n\n<!-- SHARED-START -->\n- 共享规则 v4OrderB。\n<!-- SHARED-END -->\n\nNext tail\n',
            encoding='utf-8',
        )
        next_doc_b = self.api('/control/doc', {'team_id': team, 'action': 'get', 'doc_key': 'agents', 'worktree': 'next'})
        self.api('/control/doc', {
            'team_id': team, 'action': 'accept_external', 'doc_key': 'agents', 'worktree': 'next',
            'expected_state': next_doc_b['expected_state'],
        })
        alerts_after_ind = self.api('/control')['alerts']
        self.assertEqual([(a['doc_key'], a['target']) for a in alerts_after_ind], [('agents_shared', '')])

        # Also verify save_shared during an unaccepted independent edit on root preserves root's independent alert!
        (repo / 'AGENTS.md').write_text(
            '# Root Unaccepted Ind\n\n<!-- SHARED-START -->\n- 共享规则 并发篡改 v3C。\n<!-- SHARED-END -->\n\nRoot tail\n',
            encoding='utf-8',
        )
        self.api('/control/doc', {
            'team_id': team, 'action': 'save_shared',
            'content': '- 共享规则 v5。',
            'target_worktrees': ['', 'next', 'voice'],
            'expected_workspace_root': ws_root,
        })
        alerts_after_save = self.api('/control')['alerts']
        self.assertEqual([(a['doc_key'], a['target']) for a in alerts_after_save], [('agents', '')])

    def test_legacy_migration_cross_root_guards_broken_members_and_batch_boundaries(self):
        import docs_store as ds_mod

        git_env = os.environ | {
            'GIT_AUTHOR_NAME': 'Test User', 'GIT_AUTHOR_EMAIL': 'test@example.com',
            'GIT_COMMITTER_NAME': 'Test User', 'GIT_COMMITTER_EMAIL': 'test@example.com',
        }
        git = lambda cwd, *args: subprocess.run(
            ['git', *args], cwd=cwd, check=True, capture_output=True, text=True, encoding='utf-8', env=git_env,
        )

        # --- 1. Legacy A->B root switch + deploy on B -> upgrade MUST NOT leak A's baseline into B (P1.1) ---
        repo_a = self.root / 'legacy-repo-a'
        repo_b = self.root / 'legacy-repo-b'
        for r, txt in (
            (repo_a, '# Repo A\n\n<!-- SHARED-START -->\n- A 共享规则。\n<!-- SHARED-END -->\n'),
            (repo_b, '# Repo B\n\n<!-- SHARED-START -->\n- B 共享规则。\n<!-- SHARED-END -->\n'),
        ):
            r.mkdir()
            git(r, 'init', '-b', 'main')
            (r / 'AGENTS.md').write_text(txt, encoding='utf-8')
            git(r, 'add', 'AGENTS.md')
            git(r, 'commit', '-m', 'init')

        team_ab = self.api('/control/team', {'action': 'create', 'name': 'LegacyAB', 'workspace': str(repo_a)})['team_id']
        # Simulate pre-upgrade legacy DB state: baseline & revision created on A with workspace_root='' and baseline_kind=NULL,
        # then Team switched workspace to B and deployed hooks on B BEFORE upgrading!
        a_text = (repo_a / 'AGENTS.md').read_text(encoding='utf-8')
        a_hash = ds_mod.sha256_text(a_text)
        with self.store.connect() as db:
            db.execute("DELETE FROM doc_baselines WHERE team_id=?", (team_ab,))
            db.execute("DELETE FROM doc_revisions WHERE team_id=?", (team_ab,))
            cur = db.execute(
                "INSERT INTO doc_revisions(team_id,doc_key,target,content,content_hash,source,note,created_at,workspace_root) VALUES (?,?,?,?,?,?,?,?,?)",
                (team_ab, 'agents', '', a_text, a_hash, 'initial', 'old A', 1.0, ''),
            )
            old_a_rev_id = cur.lastrowid
            db.execute(
                "INSERT INTO doc_baselines(team_id,doc_key,target,content_hash,updated_at,baseline_kind,shared_member,workspace_root) VALUES (?,?,?,?,?,NULL,0,'')",
                (team_ab, 'agents', '', a_hash, 1.0),
            )
            db.execute("UPDATE teams SET workspace=? WHERE id=?", (str(repo_b.resolve()), team_ab))
            db.execute("INSERT INTO project_deployments(team_id,workspace,port) VALUES (?,?,?)",
                       (team_ab, str(repo_b.resolve()), self.server.server_port))
            db.commit()

        # Upgrade evaluation on B MUST downgrade mismatched legacy row to unknown, NEVER initialize agents_shared from A!
        ov_b = self.api('/control/doc', {'team_id': team_ab, 'action': 'agents_overview'})
        ws_b = ov_b['workspace_root']
        self.assertEqual(ov_b['shared_group']['external']['baseline_hash'], '')
        with self.store.connect() as db:
            row_b = db.execute("SELECT baseline_kind, shared_member FROM doc_baselines WHERE team_id=? AND doc_key='agents' AND target=''", (team_ab,)).fetchone()
            self.assertEqual(row_b['baseline_kind'], 'unknown')
            self.assertEqual(row_b['shared_member'], 0)
        # Legacy workspace_root='' revision is read-only (preview OK, rollback 409!).
        self.assertEqual(self.api('/control/doc', {'team_id': team_ab, 'action': 'revision', 'revision_id': old_a_rev_id})['id'], old_a_rev_id)
        self.api('/control/doc', {
            'team_id': team_ab, 'action': 'rollback', 'revision_id': old_a_rev_id, 'expected_workspace_root': ws_b,
        }, 409)

        # Single-tree accept on B transitions to shared_member=1, yet immediate poll STILL does NOT silently auto-create agents_shared!
        b_doc = self.api('/control/doc', {'team_id': team_ab, 'action': 'get', 'doc_key': 'agents', 'worktree': ''})
        self.api('/control/doc', {
            'team_id': team_ab, 'action': 'accept_external', 'doc_key': 'agents', 'worktree': '',
            'expected_state': b_doc['expected_state'],
        })
        ov_b2 = self.api('/control/doc', {'team_id': team_ab, 'action': 'agents_overview'})
        self.assertEqual(ov_b2['shared_group']['external']['baseline_hash'], '')
        self.assertTrue(ov_b2['shared_group']['external']['has_external_change'])

        # --- 2. Single shared tree deleted -> confirm leave -> external re-create marked AGENTS.md MUST NOT silently adopt (P1.1) ---
        # First accept shared on B so it has an active shared baseline, then delete file and confirm leave.
        ext_b2 = ov_b2['shared_group']['external']
        self.api('/control/doc', {
            'team_id': team_ab, 'action': 'accept_shared_external',
            'mode': 'accept_only', 'chosen_hash': ext_b2['versions'][0]['hash'],
            'expected_state': ext_b2['expected_state'],
        })
        (repo_b / 'AGENTS.md').unlink()
        del_doc = self.api('/control/doc', {'team_id': team_ab, 'action': 'get', 'doc_key': 'agents', 'worktree': ''})
        self.assertEqual(del_doc['probe_state'], 'deleted')
        self.assertEqual(del_doc['expected_state']['scope'], 'deleted')
        self.api('/control/doc', {
            'team_id': team_ab, 'action': 'accept_external', 'doc_key': 'agents', 'worktree': '',
            'expected_state': del_doc['expected_state'],
        })
        # Group is now completely empty -> explicit pure-insert create is allowed when 0 broken_members!
        # First test external recreation MUST NOT silently adopt as first-time onboarding:
        (repo_b / 'AGENTS.md').write_text('# Repo B Reborn\n\n<!-- SHARED-START -->\n- 外部重建规则。\n<!-- SHARED-END -->\n', encoding='utf-8')
        ov_reborn = self.api('/control/doc', {'team_id': team_ab, 'action': 'agents_overview'})
        self.assertEqual(ov_reborn['shared_group']['external']['baseline_hash'], '')
        self.assertTrue(ov_reborn['shared_group']['external']['has_external_change'])
        # Confirm empty-group pure-insert rebuild works after removing and leaving cleanly:
        (repo_b / 'AGENTS.md').unlink()
        del_doc2 = self.api('/control/doc', {'team_id': team_ab, 'action': 'get', 'doc_key': 'agents', 'worktree': ''})
        self.api('/control/doc', {
            'team_id': team_ab, 'action': 'accept_external', 'doc_key': 'agents', 'worktree': '',
            'expected_state': del_doc2['expected_state'],
        })
        self.api('/control/doc', {
            'team_id': team_ab, 'action': 'save_shared',
            'content': '- 全新重建共享规范。',
            'target_worktrees': [],
            'insert_targets': [{'worktree': '', 'position': 'end'}],
            'expected_workspace_root': ws_b,
        })
        self.assertEqual(self.api('/control')['alerts'], [])

        # --- 3. Cross-root mandatory expected_workspace_root (missing & wrong root both 409 zero write) (P1.2) ---
        repo_c = self.root / 'cross-root-c'
        repo_c.mkdir()
        git(repo_c, 'init', '-b', 'main')
        same_content = '# Same\n\n<!-- SHARED-START -->\n- 共享相同。\n<!-- SHARED-END -->\n'
        (repo_c / 'AGENTS.md').write_text(same_content, encoding='utf-8')
        git(repo_c, 'add', 'AGENTS.md')
        git(repo_c, 'commit', '-m', 'init c')
        repo_d = self.root / 'cross-root-d'
        repo_d.mkdir()
        git(repo_d, 'init', '-b', 'main')
        (repo_d / 'AGENTS.md').write_text(same_content, encoding='utf-8')
        git(repo_d, 'add', 'AGENTS.md')
        git(repo_d, 'commit', '-m', 'init d')

        team_cd = self.api('/control/team', {'action': 'create', 'name': 'CrossCD', 'workspace': str(repo_c)})['team_id']
        ov_c = self.api('/control/doc', {'team_id': team_cd, 'action': 'agents_overview'})
        ws_c = ov_c['workspace_root']
        doc_c = self.api('/control/doc', {'team_id': team_cd, 'action': 'get', 'doc_key': 'agents', 'worktree': ''})
        rev_c_id = doc_c['revisions'][0]['id']
        # Switch team_cd from C to identical-content D!
        self.api('/control/team', {'action': 'workspace', 'team_id': team_cd, 'workspace': str(repo_d)})
        # Missing expected_workspace_root AND stale ws_c BOTH fail with 409 and write NOTHING to D!
        for bad_ws in (None, '', ws_c):
            for payload in (
                {'team_id': team_cd, 'action': 'save', 'doc_key': 'agents', 'worktree': '', 'content': '# Hijack\n'},
                {'team_id': team_cd, 'action': 'save_shared', 'content': '- Hijack', 'target_worktrees': ['']},
                {'team_id': team_cd, 'action': 'batch_append', 'text': '- Hijack', 'worktrees': [''], 'position': 'end'},
                {'team_id': team_cd, 'action': 'reset', 'doc_key': 'worker'},
                {'team_id': team_cd, 'action': 'rollback', 'revision_id': rev_c_id},
            ):
                if bad_ws is not None:
                    payload = payload | {'expected_workspace_root': bad_ws}
                self.api('/control/doc', payload, 409)
        # Missing expected_state on single-tree accept_external -> 409!
        self.api('/control/doc', {'team_id': team_cd, 'action': 'accept_external', 'doc_key': 'agents', 'worktree': ''}, 409)
        self.assertEqual((repo_d / 'AGENTS.md').read_text(encoding='utf-8'), same_content)

        # --- 4. Broken markers, unreadable != deleted, save_doc/batch/rollback boundaries, CRLF & UTF-8, cache TTL (P1.3-P1.6, P2) ---
        repo_x = self.root / 'boundaries-repo'
        repo_x.mkdir()
        git(repo_x, 'init', '-b', 'main')
        crlf_root = b'# Root CRLF\r\n\r\n<!-- SHARED-START -->\r\n- \xe5\x85\xb1\xe4\xba\xab v1\r\n<!-- SHARED-END -->\r\n\r\nRoot CRLF tail\r\n'
        (repo_x / 'AGENTS.md').write_bytes(crlf_root)
        git(repo_x, 'add', 'AGENTS.md')
        git(repo_x, 'commit', '-m', 'init crlf')
        wt_x2 = repo_x / 'wt2'
        wt_plain = repo_x / 'plain'
        git(repo_x, 'worktree', 'add', '-b', 'wt2', str(wt_x2))
        git(repo_x, 'worktree', 'add', '-b', 'plain', str(wt_plain))
        (wt_x2 / 'AGENTS.md').write_text('# WT2\n\n<!-- SHARED-START -->\n- 共享 v1\n<!-- SHARED-END -->\n', encoding='utf-8')
        (wt_plain / 'AGENTS.md').write_text('# Plain Only\n\n- 独立规则。\n', encoding='utf-8')
        team_x = self.api('/control/team', {'action': 'create', 'name': 'BoundX', 'workspace': str(repo_x)})['team_id']
        ov_x = self.api('/control/doc', {'team_id': team_x, 'action': 'agents_overview'})
        ws_x = ov_x['workspace_root']

        # 4a. CRLF lossless preservation on shared sync (P2)
        self.api('/control/doc', {
            'team_id': team_x, 'action': 'save_shared',
            'content': '- 共享 v2', 'target_worktrees': ['', 'wt2'],
            'expected_workspace_root': ws_x,
        })
        root_bytes_after = (repo_x / 'AGENTS.md').read_bytes()
        self.assertIn(b'# Root CRLF\r\n\r\n<!-- SHARED-START -->\r\n', root_bytes_after)
        self.assertIn(b'<!-- SHARED-END -->\r\n\r\nRoot CRLF tail\r\n', root_bytes_after)

        # 4b. Non-UTF8 file refused on write (P2)
        (wt_x2 / 'AGENTS.md').write_bytes(b'# WT2 \xff\xfe\n<!-- SHARED-START -->\n- x\n<!-- SHARED-END -->\n')
        self.api('/control/doc', {
            'team_id': team_x, 'action': 'save_shared',
            'content': '- 共享 v3', 'target_worktrees': ['', 'wt2'],
            'expected_workspace_root': ws_x,
        }, 409)
        (wt_x2 / 'AGENTS.md').write_text('# WT2\n\n<!-- SHARED-START -->\n- 共享 v2\n<!-- SHARED-END -->\n', encoding='utf-8')

        # 4c. Broken marker on wt2 blocks BOTH single-tree accept_external AND accept_shared_external AND save_doc(independent)!
        (wt_x2 / 'AGENTS.md').write_text('# WT2\n<!-- SHARED-START -->\n未闭合\n', encoding='utf-8')
        doc_x2_bad = self.api('/control/doc', {'team_id': team_x, 'action': 'get', 'doc_key': 'agents', 'worktree': 'wt2'})
        self.assertEqual(doc_x2_bad['marker_state'], 'invalid')
        self.assertFalse(doc_x2_bad['can_accept_external'])
        self.api('/control/doc', {
            'team_id': team_x, 'action': 'accept_external', 'doc_key': 'agents', 'worktree': 'wt2',
            'expected_state': doc_x2_bad['expected_state'],
        }, 409)
        self.api('/control/doc', {
            'team_id': team_x, 'action': 'save', 'doc_key': 'agents', 'worktree': 'wt2',
            'content': '# Try wipe\n', 'content_scope': 'independent', 'expected_workspace_root': ws_x,
        }, 409)
        ov_x_bad = self.api('/control/doc', {'team_id': team_x, 'action': 'agents_overview'})
        self.assertEqual(len(ov_x_bad['shared_group']['external']['broken_members']), 1)
        self.api('/control/doc', {
            'team_id': team_x, 'action': 'accept_shared_external',
            'mode': 'adopt_and_sync',
            'chosen_hash': ov_x_bad['shared_group']['external']['versions'][0]['hash'],
            'expected_state': ov_x_bad['shared_group']['external']['expected_state'],
        }, 409)
        # Rollback wt2 from valid prior revision restores broken invalid file cleanly!
        valid_rev_x2 = next(r['id'] for r in doc_x2_bad['revisions'] if r['workspace_root'] == ws_x)
        self.api('/control/doc', {
            'team_id': team_x, 'action': 'rollback', 'revision_id': valid_rev_x2, 'expected_workspace_root': ws_x,
        })
        self.assertIn('<!-- SHARED-END -->', (wt_x2 / 'AGENTS.md').read_text(encoding='utf-8'))

        # 4d. save_doc(full) with sync_worktrees refuses markerless source AND refuses plain sync target (P1.3)!
        self.api('/control/doc', {
            'team_id': team_x, 'action': 'save', 'doc_key': 'agents', 'worktree': '',
            'content': '# Root No Markers\n', 'sync_worktrees': ['wt2'],
            'expected_workspace_root': ws_x,
        }, 409)
        self.api('/control/doc', {
            'team_id': team_x, 'action': 'save', 'doc_key': 'agents', 'worktree': '',
            'content': '# Root\n\n<!-- SHARED-START -->\n- 共享 v3\n<!-- SHARED-END -->\n',
            'sync_worktrees': ['plain'], 'expected_workspace_root': ws_x,
        }, 409)

        # 4e. batch_replace refuses hitting marker line & shared-only batch_replace preserves independent external alert!
        wt2_text = (wt_x2 / 'AGENTS.md').read_text(encoding='utf-8')
        m_pos = wt2_text.index('<!-- SHARED-START -->')
        self.api('/control/doc', {
            'team_id': team_x, 'action': 'batch_replace',
            'items': [{'worktree': 'wt2', 'start_offset': m_pos, 'end_offset': m_pos + 10, 'expected_text': '<!-- SHARE'}],
            'replacement': 'REPLACED', 'expected_workspace_root': ws_x,
        }, 409)
        # External independent edit on wt2 + shared-only batch_replace -> independent alert MUST remain!
        (wt_x2 / 'AGENTS.md').write_text('# WT2 External Ind\n\n<!-- SHARED-START -->\n- 共享 v2\n<!-- SHARED-END -->\n', encoding='utf-8')
        wt2_now = (wt_x2 / 'AGENTS.md').read_text(encoding='utf-8')
        sh_pos = wt2_now.index('- 共享 v2')
        self.api('/control/doc', {
            'team_id': team_x, 'action': 'batch_replace',
            'items': [{'worktree': 'wt2', 'start_offset': sh_pos, 'end_offset': sh_pos + len('- 共享 v2'), 'expected_text': '- 共享 v2'}],
            'replacement': '- 共享 v2b', 'expected_workspace_root': ws_x,
        })
        self.assertTrue(self.api('/control/doc', {'team_id': team_x, 'action': 'get', 'doc_key': 'agents', 'worktree': 'wt2'})['external_changed'])

        # 4f. Plain worktree with unaccepted external edit + insert shared block MUST preserve independent alert (P1.2)!
        (wt_plain / 'AGENTS.md').write_text('# Plain External Edit\n\n- 独立外部改动。\n', encoding='utf-8')
        self.api('/control/doc', {
            'team_id': team_x, 'action': 'save_shared',
            'content': '- 共享 v4', 'target_worktrees': ['', 'wt2'],
            'insert_targets': [{'worktree': 'plain', 'position': 'end'}],
            'expected_workspace_root': ws_x,
        })
        plain_after = self.api('/control/doc', {'team_id': team_x, 'action': 'get', 'doc_key': 'agents', 'worktree': 'plain'})
        self.assertTrue(plain_after['external_changed'])

        # 4g. PermissionError / unreadable MUST NOT be treated as deleted (P1.3)!
        real_lstat = os.lstat
        wt2_agents_abs_4g = os.path.normcase(os.path.abspath(str((wt_x2 / 'AGENTS.md').resolve())))

        def perm_err_on_wt2(path, *a, **kw):
            if os.path.normcase(os.path.abspath(os.fspath(path))) == wt2_agents_abs_4g:
                raise PermissionError('transient lock')
            return real_lstat(path, *a, **kw)
        with patch('docs_store.os.lstat', side_effect=perm_err_on_wt2):
            doc_unr = self.api('/control/doc', {'team_id': team_x, 'action': 'get', 'doc_key': 'agents', 'worktree': 'wt2'})
            self.assertEqual(doc_unr['probe_state'], 'unreadable')
            self.assertFalse(doc_unr['can_accept_external'])
            self.api('/control/doc', {
                'team_id': team_x, 'action': 'accept_external', 'doc_key': 'agents', 'worktree': 'wt2',
                'expected_state': {'workspace_root': ws_x, 'marker_state': 'deleted', 'scope': 'deleted', 'hash': 'deleted'},
            }, 409)

        # 4h. Cache TTL & invalidate_team_cache(team_id) clears _file_hash_cache (P1.6)!
        self.api('/control')
        with self.store._cache_lock:
            has_entries = any(isinstance(k, tuple) and k[0] == team_x for k in self.store._file_hash_cache)
        self.assertTrue(has_entries)
        self.store.invalidate_team_cache(team_x)
        with self.store._cache_lock:
            still_entries = any(isinstance(k, tuple) and k[0] == team_x for k in self.store._file_hash_cache)
        self.assertFalse(still_entries)

        # 4i. Console HTML hygiene: uses generic archive placeholder, includes shared versions panel & rev load button!
        base_url = f'http://127.0.0.1:{self.server.server_port}'
        with urlopen(f'{base_url}/manage', timeout=4) as res:
            html = res.read().decode('utf-8')
        self.assertIn('id="doc-shared-versions-panel"', html)
        self.assertIn('id="shared-pair-diff-btn"', html)
        self.assertIn('id="rev-load-editor"', html)
        self.assertIn('历史归档 | docs/archive', html)

        # 4j. Clean exact-match legacy DB auto-backfills shared + agents_shared (0 alerts) while missing-revision row becomes unknown!
        repo_leg = self.root / 'legacy-exact-match'
        repo_leg.mkdir()
        git(repo_leg, 'init', '-b', 'main')
        root_leg_txt = '# Leg Root\n\n<!-- SHARED-START -->\n- 旧库精确匹配共享规则。\n<!-- SHARED-END -->\n'
        (repo_leg / 'AGENTS.md').write_text(root_leg_txt, encoding='utf-8')
        git(repo_leg, 'add', 'AGENTS.md')
        git(repo_leg, 'commit', '-m', 'init leg')
        wt_miss = repo_leg / 'missing-rev'
        git(repo_leg, 'worktree', 'add', '-b', 'missing-rev', str(wt_miss))
        miss_leg_txt = '# Leg Miss\n\n<!-- SHARED-START -->\n- 缺修订正文行。\n<!-- SHARED-END -->\n'
        (wt_miss / 'AGENTS.md').write_text(miss_leg_txt, encoding='utf-8')
        team_leg = self.api('/control/team', {'action': 'create', 'name': 'LegacyExact', 'workspace': str(repo_leg)})['team_id']
        with self.store.connect() as db:
            db.execute("DELETE FROM doc_baselines WHERE team_id=?", (team_leg,))
            db.execute("DELETE FROM doc_revisions WHERE team_id=?", (team_leg,))
            # Root has exact matching legacy baseline + matching legacy revision body -> auto-splits into shared + agents_shared.
            db.execute(
                "INSERT INTO doc_revisions(team_id,doc_key,target,content,content_hash,source,note,created_at,workspace_root) VALUES (?,?,?,?,?,?,?,?,?)",
                (team_leg, 'agents', '', root_leg_txt, ds_mod.sha256_text(root_leg_txt), 'initial', 'legacy exact', 1.0, ''),
            )
            db.execute(
                "INSERT INTO doc_baselines(team_id,doc_key,target,content_hash,updated_at,baseline_kind,shared_member,workspace_root) VALUES (?,?,?,?,?,NULL,0,'')",
                (team_leg, 'agents', '', ds_mod.sha256_text(root_leg_txt), 1.0),
            )
            # missing-rev has legacy baseline matching disk hash, yet NO revision row -> must downgrade to unknown!
            db.execute(
                "INSERT INTO doc_baselines(team_id,doc_key,target,content_hash,updated_at,baseline_kind,shared_member,workspace_root) VALUES (?,?,?,?,?,NULL,0,'')",
                (team_leg, 'agents', 'missing-rev', ds_mod.sha256_text(miss_leg_txt), 1.0),
            )
            db.commit()
        ov_leg = self.api('/control/doc', {'team_id': team_leg, 'action': 'agents_overview'})
        self.assertEqual(ov_leg['shared_group']['external']['baseline_hash'], ds_mod.sha256_text('- 旧库精确匹配共享规则。'))
        with self.store.connect() as db:
            r_root = db.execute("SELECT baseline_kind, shared_member FROM doc_baselines WHERE team_id=? AND doc_key='agents' AND target=''", (team_leg,)).fetchone()
            r_miss = db.execute("SELECT baseline_kind, shared_member FROM doc_baselines WHERE team_id=? AND doc_key='agents' AND target='missing-rev'", (team_leg,)).fetchone()
            self.assertEqual((r_root['baseline_kind'], r_root['shared_member']), ('shared', 1))
            self.assertEqual((r_miss['baseline_kind'], r_miss['shared_member']), ('unknown', 0))
        # Root itself has NO single-tree alert; missing-rev alerts cleanly because it was downgraded to unknown.
        self.assertFalse(self.api('/control/doc', {'team_id': team_leg, 'action': 'get', 'doc_key': 'agents', 'worktree': ''})['external_changed'])
        self.assertTrue(self.api('/control/doc', {'team_id': team_leg, 'action': 'get', 'doc_key': 'agents', 'worktree': 'missing-rev'})['external_changed'])

        # 4k. External symlink AGENTS.md escaping workspace root -> link_escape refused on read AND write (409)!
        outside_file = self.root / 'outside-secret-agents.md'
        outside_file.write_text('# Outside Secret\n\n<!-- SHARED-START -->\n- 越界外链内容。\n<!-- SHARED-END -->\n', encoding='utf-8')
        outside_resolved = outside_file.resolve()
        real_resolve = Path.resolve
        wt2_agents = wt_x2 / 'AGENTS.md'
        wt2_agents_abs_4k = os.path.normcase(os.path.abspath(str(wt2_agents.resolve())))

        def fake_escape_resolve(self_p, *a, **kw):
            if os.path.normcase(os.path.abspath(str(self_p))) == wt2_agents_abs_4k:
                return outside_resolved
            return real_resolve(self_p, *a, **kw)

        with patch.object(Path, 'resolve', fake_escape_resolve):
            doc_esc = self.api('/control/doc', {'team_id': team_x, 'action': 'get', 'doc_key': 'agents', 'worktree': 'wt2'})
            self.assertEqual(doc_esc['probe_state'], 'link_escape')
            self.assertEqual(doc_esc['content'], '')
            self.api('/control/doc', {
                'team_id': team_x, 'action': 'save', 'doc_key': 'agents', 'worktree': 'wt2',
                'content': '# Overwrite Outside\n', 'expected_workspace_root': ws_x,
            }, 409)
            self.api('/control/doc', {
                'team_id': team_x, 'action': 'save_shared', 'content': '- 越界写入',
                'target_worktrees': ['wt2'], 'expected_workspace_root': ws_x,
            }, 409)
        self.assertIn('越界外链内容', outside_file.read_text(encoding='utf-8'))

        # 4l. Same-size + preserved-mtime edit detected after TTL expiry; slow pre-invalidation scan does NOT backfill cache!
        # Accept any pending alerts on team_x first so baseline matches current disk cleanly.
        self.api('/control/doc', {
            'team_id': team_x, 'action': 'save', 'doc_key': 'agents', 'worktree': 'wt2',
            'content': '# WT2 Fixed\n\n<!-- SHARED-START -->\n- 共享 AAA\n<!-- SHARED-END -->\n',
            'expected_workspace_root': ws_x,
        })
        self.api('/control/doc', {
            'team_id': team_x, 'action': 'save_shared',
            'content': '- 共享 AAA', 'target_worktrees': ['', 'wt2', 'plain'],
            'expected_workspace_root': ws_x,
        })
        for rel in ('', 'wt2', 'plain'):
            d = self.api('/control/doc', {'team_id': team_x, 'action': 'get', 'doc_key': 'agents', 'worktree': rel})
            if d['external_changed']:
                self.api('/control/doc', {
                    'team_id': team_x, 'action': 'accept_external', 'doc_key': 'agents', 'worktree': rel,
                    'expected_state': d['expected_state'],
                })
        self.assertEqual([a for a in self.api('/control')['alerts'] if a['team_id'] == team_x], [])
        # Populate cache at t=1000.0, then perform a SAME-SIZE + SAME-MTIME write changing AAA -> BBB.
        now_box = [1000.0]
        with patch('docs_store.time.monotonic', side_effect=lambda: now_box[0]):
            self.assertEqual([a for a in self.api('/control')['alerts'] if a['team_id'] == team_x], [])
            st_before = wt2_agents.stat()
            orig_txt = wt2_agents.read_text(encoding='utf-8')
            same_len_txt = orig_txt.replace('共享 AAA', '共享 BBB')
            self.assertEqual(len(orig_txt.encode('utf-8')), len(same_len_txt.encode('utf-8')))
            wt2_agents.write_text(same_len_txt, encoding='utf-8')
            os.utime(wt2_agents, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))
            # Advance monotonic clock past FILE_HASH_CACHE_TTL -> cache expires and detects BBB!
            now_box[0] = 1000.0 + ds_mod.FILE_HASH_CACHE_TTL + 1.0
            ttl_alerts = self.api('/control')['alerts']
            self.assertTrue(any(a['doc_key'] == 'agents_shared' and a['team_id'] == team_x for a in ttl_alerts))

        # Slow pre-invalidation scan racing with invalidate_team_cache(team_x) MUST NOT backfill stale entries!
        self.store.invalidate_team_cache(team_x)
        real_sample = ds_mod._sample_agents_file

        def invalidate_mid_scan(root_arg, wt_dir_arg):
            res = real_sample(root_arg, wt_dir_arg)
            self.store.invalidate_team_cache(team_x)
            return res

        with patch.object(ds_mod, '_sample_agents_file', side_effect=invalidate_mid_scan):
            self.api('/control')
        with self.store._cache_lock:
            leaked = [k for k in self.store._file_hash_cache if isinstance(k, tuple) and k[0] == team_x]
        self.assertEqual(leaked, [])

        # 4m. In-workspace symlink AGENTS.md -> readable (symlink_readonly), reported in broken_members,
        #     refused on save/save_shared/accept_shared/rollback, and mid-batch symlink swap rolls back first tree cleanly!
        in_ws_target = repo_x / 'shared-target-inside.md'
        in_ws_target.write_text('# Target Inside\n\n<!-- SHARED-START -->\n- 根内链接共享。\n<!-- SHARED-END -->\n', encoding='utf-8')
        in_ws_target_resolved = in_ws_target.resolve()
        real_is_link = ds_mod._is_symlink_or_reparse
        wt2_agents_path = wt_x2 / 'AGENTS.md'
        wt2_agents_abs_4m = os.path.normcase(os.path.abspath(str(wt2_agents_path.resolve())))
        wt2_st_4m = wt2_agents_path.stat()
        real_resolve_2 = Path.resolve

        def fake_in_ws_resolve(self_p, *a, **kw):
            if os.path.normcase(os.path.abspath(str(self_p))) == wt2_agents_abs_4m:
                return in_ws_target_resolved
            return real_resolve_2(self_p, *a, **kw)

        def fake_is_link_only_wt2(lst_obj):
            if lst_obj.st_ino == wt2_st_4m.st_ino and lst_obj.st_dev == wt2_st_4m.st_dev:
                return True
            return real_is_link(lst_obj)

        with patch.object(ds_mod, '_is_symlink_or_reparse', side_effect=fake_is_link_only_wt2), \
             patch.object(Path, 'resolve', fake_in_ws_resolve):
            # Readable in get_doc, marked read_only & symlink_readonly, cannot accept!
            doc_sym = self.api('/control/doc', {'team_id': team_x, 'action': 'get', 'doc_key': 'agents', 'worktree': 'wt2'})
            self.assertEqual(doc_sym['probe_state'], 'symlink_readonly')
            self.assertTrue(doc_sym['read_only'])
            self.assertFalse(doc_sym['can_accept_external'])
            self.assertIn('共享 BBB', doc_sym['content'])
            # Shared overview reports wt2 in broken_members with state='symlink_readonly'.
            ov_sym = self.api('/control/doc', {'team_id': team_x, 'action': 'agents_overview'})
            broken_sym = ov_sym['shared_group']['external']['broken_members']
            self.assertTrue(any(m['worktree'] == 'wt2' and m['state'] == 'symlink_readonly' for m in broken_sym))
            # Save, save_shared, accept_shared_external, and rollback ALL reject with 409 without clobbering file!
            orig_wt2_bytes = wt2_agents_path.read_bytes()
            self.api('/control/doc', {
                'team_id': team_x, 'action': 'save', 'doc_key': 'agents', 'worktree': 'wt2',
                'content': '# Must Not Clobber Symlink\n', 'expected_workspace_root': ws_x,
            }, 409)
            self.api('/control/doc', {
                'team_id': team_x, 'action': 'save_shared', 'content': '- 不可覆盖链接',
                'target_worktrees': ['', 'wt2'], 'expected_workspace_root': ws_x,
            }, 409)
            self.api('/control/doc', {
                'team_id': team_x, 'action': 'accept_shared_external', 'mode': 'adopt_and_sync',
                'chosen_hash': ov_sym['shared_group']['external']['versions'][0]['hash'],
                'expected_state': ov_sym['shared_group']['external']['expected_state'],
            }, 409)
            self.assertEqual(wt2_agents_path.read_bytes(), orig_wt2_bytes)

        # Mid-batch TOCTOU: wt2 turns into an in-workspace symlink right after tree #1 (root) is written ->
        # save_shared fails 409 and rolls back root cleanly with 0 stray revisions!
        root_before_sym = (repo_x / 'AGENTS.md').read_bytes()
        wt2_before_sym = wt2_agents_path.read_bytes()
        symlink_armed = {'on': False}
        real_write_file_sym = ds_mod.write_file

        def arm_symlink_after_root_write(path, data):
            real_write_file_sym(path, data)
            if Path(path).resolve() == (repo_x / 'AGENTS.md').resolve() and data != root_before_sym:
                symlink_armed['on'] = True

        def dynamic_is_link(lst_obj):
            if symlink_armed['on'] and lst_obj.st_ino == wt2_agents_path.stat().st_ino and lst_obj.st_dev == wt2_agents_path.stat().st_dev:
                return True
            return real_is_link(lst_obj)

        with patch.object(ds_mod, 'write_file', side_effect=arm_symlink_after_root_write), \
             patch.object(ds_mod, '_is_symlink_or_reparse', side_effect=dynamic_is_link):
            self.api('/control/doc', {
                'team_id': team_x, 'action': 'save_shared', 'content': '- 并发变链接回滚测试',
                'target_worktrees': ['', 'wt2'], 'expected_workspace_root': ws_x,
            }, 409)
        self.assertEqual((repo_x / 'AGENTS.md').read_bytes(), root_before_sym)
        self.assertEqual(wt2_agents_path.read_bytes(), wt2_before_sym)

        # 4n. Frontend Node regression (P1.1): Team switches A -> B, overview B succeeds while get B hangs/fails ->
        #     write buttons stay disabled, stale modals close, and clicking Save sends ZERO writes to B!
        import shutil
        node_bin = shutil.which('node')
        if node_bin:
            node_script = r"""
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';

const repoRoot = process.argv[1];
const studioSrc = fs.readFileSync(path.join(repoRoot, 'console/modules/docs_studio.js'), 'utf8');

class FakeEl {
  constructor(tag, id = '') {
    this.tagName = tag.toUpperCase();
    this.id = id;
    this.className = '';
    this.textContent = '';
    this.value = '';
    this.title = '';
    this.placeholder = '';
    this.hidden = false;
    this.disabled = false;
    this.checked = false;
    this.open = false;
    this.dataset = {};
    this.children = [];
    this.listeners = new Map();
    this.classList = {
      _set: new Set(),
      add(c) { this._set.add(c); },
      remove(c) { this._set.delete(c); },
      toggle(c, force) {
        const next = force === undefined ? !this._set.has(c) : Boolean(force);
        if (next) this._set.add(c); else this._set.delete(c);
        return next;
      },
    };
  }
  setAttribute(k, v) { this[k] = v; }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = [...nodes]; }
  addEventListener(ev, fn) {
    if (!this.listeners.has(ev)) this.listeners.set(ev, []);
    this.listeners.get(ev).push(fn);
  }
  async trigger(ev) {
    for (const fn of (this.listeners.get(ev) || [])) {
      await fn({ currentTarget: this, preventDefault() {} });
    }
  }
  querySelectorAll() { return []; }
  querySelector() { return null; }
  showModal() { this.open = true; }
  close() { this.open = false; }
  focus() {}
}

const byIdMap = new Map();
const byId = id => {
  if (!byIdMap.has(id)) byIdMap.set(id, new FakeEl('div', id));
  return byIdMap.get(id);
};
globalThis.document = {
  createTextNode: t => ({ textContent: t }),
  querySelectorAll: () => [],
  querySelector: () => null,
};
globalThis.requestAnimationFrame = fn => fn();
globalThis.confirm = () => true;
globalThis.Event = class { constructor(t) { this.type = t; } };

const session = { viewKind: 'team', selectedTeamId: 1 };
let teamState = { id: 1, name: 'T1', workspace: '/rootA', external_alerts: [] };
let serverWorkspaceRoot = '/rootA';
let failGet = false;
let holdGetResolve = null;
const apiCalls = [];

const api = async (url, body) => {
  apiCalls.push({ url, body });
  if (body.action === 'agents_overview') {
    return {
      workspace_root: serverWorkspaceRoot,
      shared_group: { count: 0, synced_count: 0, drifted_count: 0, external: { versions: [], broken_members: [] } },
      worktrees: [{ relative: '', label: '总工作区', branch: 'main', is_root: true, exists: true, group: 'root', group_label: '容器根', sections: [] }],
      all_sections: [],
      shared_revisions: [],
    };
  }
  if (body.action === 'get') {
    if (failGet) throw new Error('simulated get B failure');
    if (holdGetResolve === 'ARM') {
      return await new Promise(resolve => { holdGetResolve = resolve; });
    }
    return {
      doc_key: 'agents', label: 'AGENTS.md', target: '', path: serverWorkspaceRoot + '/AGENTS.md',
      workspace_root: serverWorkspaceRoot, exists: true, has_shared_markers: false,
      content: 'DRAFT FROM ' + serverWorkspaceRoot, revisions: [{ id: 11, source: 'hub', note: 'n', created_at: 1, workspace_root: serverWorkspaceRoot }],
      external_changed: false,
    };
  }
  return { ok: true };
};

// Strip ES import/export syntax cleanly to evaluate docs_studio.js in isolated Node VM.
const transformed = studioSrc
  .replace(/import[\s\S]*?from\s+['"][^'"]+['"];\s*/g, '')
  .replace(/export\s+async\s+function\s+/g, 'async function ')
  .replace(/export\s+function\s+/g, 'function ')
  + '\n;({ loadDocsStudio, initDocsStudioEvents, resetDocsOverview, setActiveDocWorktree, enterCreateSharedMode });';

const ctx = vm.createContext({
  console, setTimeout, clearTimeout, Promise, Set, Map, Array, Object, Number, Boolean, String, Error,
  document: globalThis.document, requestAnimationFrame: globalThis.requestAnimationFrame,
  confirm: globalThis.confirm, Event: globalThis.Event,
  REV_SOURCE: { hub: 'Hub', external: '外改' },
  ROLE_DOCS: [['worker', 'Worker']],
  api, byId,
  currentTeam: () => teamState,
  el: (tag, cls, txt) => { const e = new FakeEl(tag); e.className = cls || ''; if (txt !== undefined) e.textContent = txt; return e; },
  flashButtonDone: () => {},
  fmtTime: () => 't',
  formatCommitSummary: () => '',
  handleError: (err, box) => { if (box) box.textContent = String(err.message || err); },
  session,
  setSelectOptions: () => {},
  shortenPath: s => s,
  syncIndicators: () => {},
  toast: () => {},
  closeInlineDiff: () => {},
  initDocsDiffEvents: () => {},
  openInlineDiff: () => {},
});

const mod = vm.runInContext(transformed, ctx);
mod.initDocsStudioEvents({ refresh: async () => {} });

// 1. Load Root A cleanly and edit textarea with Draft A.
await mod.loadDocsStudio();
if (byId('doc-save-btn').disabled) throw new Error('Save should be enabled after Root A loads');
byId('doc-textarea').value = 'SENSITIVE DRAFT FROM ROOT A';
byId('rev-preview-dialog').showModal();

// 2. Switch Team workspace A -> B, overview B succeeds, get B REJECTS!
teamState = { id: 1, name: 'T1', workspace: '/rootB', external_alerts: [] };
serverWorkspaceRoot = '/rootB';
failGet = true;
await mod.loadDocsStudio();
if (!byId('doc-save-btn').disabled) throw new Error('Save MUST be disabled after get B fails');
if (byId('rev-preview-dialog').open) throw new Error('Open revision dialog MUST close on reload/switch');
const writesBeforeFailClick = apiCalls.filter(c => c.body.action === 'save').length;
await byId('doc-save-btn').trigger('click');
const writesAfterFailClick = apiCalls.filter(c => c.body.action === 'save').length;
if (writesAfterFailClick !== writesBeforeFailClick) throw new Error('Failed get B MUST NOT allow saving Root A draft into Root B!');

// 3. Switch while get B is PENDING (overview B already resolved, get B still in flight)!
failGet = false;
holdGetResolve = 'ARM';
const pendingLoad = mod.loadDocsStudio();
await new Promise(r => setTimeout(r, 10));
if (!byId('doc-save-btn').disabled) throw new Error('Save MUST remain disabled while get B is pending');
await byId('doc-save-btn').trigger('click');
if (apiCalls.filter(c => c.body.action === 'save').length !== 0) {
  throw new Error('Pending get B MUST NOT send Root A draft to Root B!');
}
holdGetResolve({
  doc_key: 'agents', label: 'AGENTS.md', target: '', path: '/rootB/AGENTS.md',
  workspace_root: '/rootB', exists: true, has_shared_markers: false,
  content: 'FRESH CONTENT B', revisions: [], external_changed: false,
});
await pendingLoad;
if (byId('doc-save-btn').disabled) throw new Error('Save should re-enable once get B completes');
if (byId('doc-textarea').value !== 'FRESH CONTENT B') throw new Error('Textarea must show Fresh Content B');

// 4. create_shared across root switch A -> B (both empty shared group), EVEN when currentTeam still holds stale A!
teamState = { id: 1, name: 'T1', workspace: '/rootA', external_alerts: [] };
serverWorkspaceRoot = '/rootA';
mod.resetDocsOverview();
mod.enterCreateSharedMode();
await new Promise(r => setTimeout(r, 10));
byId('doc-textarea').value = 'CREATE SHARED DRAFT FROM ROOT A';
byId('append-text-input').value = 'APPEND DRAFT FROM ROOT A';
byId('similar-query-input').value = 'SIMILAR QUERY FROM ROOT A';
// Another tab switches server Team 1 from /rootA to /rootB while currentTeam() still polls stale /rootA!
serverWorkspaceRoot = '/rootB';
await mod.loadDocsStudio();
if (byId('doc-textarea').value !== '') throw new Error('create_shared textarea draft from Root A MUST be cleared when overview returns Root B!');
if (byId('append-text-input').value !== '') throw new Error('append-text-input MUST be cleared across root change!');
if (byId('similar-query-input').value !== '') throw new Error('similar-query-input MUST be cleared across root change!');
// Even clicking Save sends ZERO save_shared requests with Root A draft!
await byId('doc-save-btn').trigger('click');
if (apiCalls.filter(c => c.body.action === 'save_shared').length !== 0) {
  throw new Error('Empty/cleared create_shared MUST NOT send Root A draft to Root B!');
}
// Same-root reload on Root B preserves fresh Root B draft cleanly!
byId('doc-textarea').value = 'FRESH CREATE DRAFT FOR ROOT B';
await mod.loadDocsStudio();
if (byId('doc-textarea').value !== 'FRESH CREATE DRAFT FOR ROOT B') {
  throw new Error('Same-root reload in create_shared should preserve current root draft');
}
console.log('NODE_DOCS_STUDIO_GUARD_OK');
"""
            proc = subprocess.run(
                [node_bin, '--input-type=module', '-e', node_script, str(Path(__file__).resolve().parent.parent)],
                capture_output=True, text=True, encoding='utf-8', timeout=15,
            )
            self.assertEqual(proc.returncode, 0, f'Node guard test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}')
            self.assertIn('NODE_DOCS_STUDIO_GUARD_OK', proc.stdout)


if __name__ == '__main__':
    unittest.main()
