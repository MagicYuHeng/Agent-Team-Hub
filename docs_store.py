"""Managed team documents (AGENTS.md, team_rules, role profiles), orthogonal shared/independent external-change tracking, multi-version shared adoption, revision history, per-worktree read-only overview configs, and safe AGENTS.md single-file git commit."""

import difflib
import json
import os
import re
import sqlite3
import stat
import threading
import time
from collections import Counter
from pathlib import Path

from doc_engine.git_ops import (
    _git_dir,
    commit_agents_file,
    detect_git_identity,
    inspect_worktree_overview,
    normalize_view_config,
)
from doc_engine.text_ops import (
    GROUP_LABELS,
    SHARED_END,
    SHARED_START,
    _bigram_jaccard,
    _build_inline_diff,
    _classify_worktree,
    _clause_similarity,
    _combine_independent_and_shared,
    _diff_segments,
    _extract_clause_units,
    _extract_independent,
    _extract_sections,
    _extract_shared,
    _insert_shared_block,
    _insert_text_at_position,
    _inspect_shared_markers,
    _intraline_segments,
    _normalize_plain,
    _normalize_skeleton,
    _replace_shared,
    _shared_marker_char_spans,
    sha256_text,
)
from teams import Conflict, is_non_structured, normalize_worktree
from workspace import SOURCE, discover_worktrees, write_file


DOC_SPECS = {
    'agents': {'label': 'AGENTS.md', 'filename': 'AGENTS.md', 'has_default': False},
    'team_rules': {'label': '团队公共协作规则', 'filename': 'team_rules.md', 'has_default': True},
    'captain': {'label': 'Captain 角色规范', 'filename': 'captain.md', 'has_default': True},
    'worker': {'label': 'Worker 角色规范', 'filename': 'worker.md', 'has_default': True},
    'reviewer': {'label': 'Reviewer 角色规范', 'filename': 'reviewer.md', 'has_default': True},
    'helper': {'label': 'Helper 角色规范', 'filename': 'helper.md', 'has_default': True},
}

SHARED_DOC_KEY = 'agents_shared'
FILE_HASH_CACHE_TTL = 10.0
_SHA256_RE = re.compile(r'^[0-9a-f]{64}$')
_WIN_REPARSE_ATTR = 0x400


def _default_role_text(filename):
    path = SOURCE / 'roles' / filename
    return path.read_text(encoding='utf-8').strip() if path.is_file() else ''


def _norm_workspace_root(workspace):
    if not workspace:
        return ''
    return os.path.normcase(str(Path(workspace).resolve()))


def _doc_path(workspace, doc_key, worktree=''):
    root = Path(workspace).resolve()
    if doc_key == 'agents':
        wt = (root / worktree).resolve() if worktree else root
        if not wt.is_relative_to(root):
            raise ValueError('工作树路径超出总工作区范围。')
        return wt / 'AGENTS.md'
    spec = DOC_SPECS[doc_key]
    return root / '.team-hub' / 'roles' / spec['filename']


def _is_symlink_or_reparse(lst):
    if stat.S_ISLNK(lst.st_mode):
        return True
    attrs = getattr(lst, 'st_file_attributes', 0)
    return bool(attrs & _WIN_REPARSE_ATTR)


def _probe_agents_path(root, wt_dir):
    """Distinguish real FileNotFoundError ('deleted') from permission/IO errors ('unreadable') and symlink escapes."""
    raw_path = Path(wt_dir) / 'AGENTS.md'
    try:
        lst = os.lstat(raw_path)
    except FileNotFoundError:
        expected_resolved = Path(wt_dir).resolve() / 'AGENTS.md'
        if not expected_resolved.is_relative_to(root):
            return {
                'probe_state': 'link_escape',
                'raw_path': raw_path,
                'resolved_path': None,
                'error': 'AGENTS.md 路径超出工作区范围。',
            }
        return {
            'probe_state': 'deleted',
            'raw_path': raw_path,
            'resolved_path': expected_resolved,
            'error': '',
        }
    except OSError as exc:
        return {
            'probe_state': 'unreadable',
            'raw_path': raw_path,
            'resolved_path': None,
            'error': f'无法访问 AGENTS.md：{exc}',
        }

    is_link = _is_symlink_or_reparse(lst)
    try:
        resolved = raw_path.resolve(strict=False)
    except OSError as exc:
        return {
            'probe_state': 'unreadable',
            'raw_path': raw_path,
            'resolved_path': None,
            'error': f'无法解析 AGENTS.md 路径：{exc}',
        }
    if not resolved.is_relative_to(root):
        return {
            'probe_state': 'link_escape',
            'raw_path': raw_path,
            'resolved_path': None,
            'error': 'AGENTS.md 符号链接指向工作区外部，已拒绝读写。',
        }
    if is_link:
        try:
            st = os.stat(raw_path)
        except OSError as exc:
            return {
                'probe_state': 'unreadable',
                'raw_path': raw_path,
                'resolved_path': None,
                'error': f'AGENTS.md 符号链接失效或不可读：{exc}',
            }
        if not stat.S_ISREG(st.st_mode):
            return {
                'probe_state': 'unreadable',
                'raw_path': raw_path,
                'resolved_path': None,
                'error': 'AGENTS.md 符号链接目标不是普通文件。',
            }
        return {
            'probe_state': 'symlink_readonly',
            'raw_path': raw_path,
            'resolved_path': resolved,
            'stat': st,
            'is_symlink': True,
            'error': 'AGENTS.md 为工作区内符号链接，仅支持只读查看；为防止写入覆盖链接本身，已禁止直接写入、采纳或共享同步。',
        }
    st = lst

    if not stat.S_ISREG(st.st_mode):
        return {
            'probe_state': 'unreadable',
            'raw_path': raw_path,
            'resolved_path': None,
            'error': 'AGENTS.md 不是普通文件。',
        }
    return {
        'probe_state': 'ok',
        'raw_path': raw_path,
        'resolved_path': resolved,
        'stat': st,
        'is_symlink': False,
        'error': '',
    }


def _verify_same_resolved(raw_path, expected_resolved, root, label):
    try:
        lst = os.lstat(raw_path)
    except FileNotFoundError:
        lst = None
    except OSError as exc:
        raise Conflict(f'工作树「{label}」无法访问 AGENTS.md：{exc}') from exc
    if lst is not None and _is_symlink_or_reparse(lst):
        raise Conflict(f'工作树「{label}」的 AGENTS.md 为符号链接，已拒绝写入以防覆盖链接本身。')
    try:
        cur_resolved = raw_path.resolve(strict=False)
    except OSError as exc:
        raise Conflict(f'工作树「{label}」无法解析 AGENTS.md 路径：{exc}') from exc
    if not cur_resolved.is_relative_to(root):
        raise Conflict(f'工作树「{label}」的 AGENTS.md 指向工作区外部路径，已拒绝操作。')
    if expected_resolved is not None and os.path.normcase(str(cur_resolved)) != os.path.normcase(str(expected_resolved)):
        raise Conflict(f'工作树「{label}」的 AGENTS.md 目标路径已发生变化，已中止操作，请刷新后重试。')
    return cur_resolved


def _sample_agents_file(root, wt_dir):
    """Stable double-stat sampling with symlink verification; retries once on concurrent write."""
    for attempt in range(2):
        probe = _probe_agents_path(root, wt_dir)
        pstate = probe['probe_state']
        if pstate not in ('ok', 'symlink_readonly'):
            return {
                'probe_state': pstate,
                'raw_path': probe['raw_path'],
                'resolved_path': probe['resolved_path'],
                'error': probe['error'],
                'exists': False,
                'unstable': False,
                'raw_bytes': None,
                'text': '',
                'full_digest': '',
                'marker_state': pstate,
                'marker_error': probe['error'],
                'ind_text': '',
                'ind_hash': None,
                'shared_body': '',
                'shared_hash': '',
                'sections': [],
                'stat_sig': None,
            }
        raw_path = probe['raw_path']
        resolved_path = probe['resolved_path']
        st1 = probe['stat']
        sig1 = (st1.st_dev, st1.st_ino, st1.st_mtime_ns, st1.st_size)
        try:
            if raw_path.resolve(strict=False) != resolved_path or not resolved_path.is_relative_to(root):
                return {
                    'probe_state': 'link_escape',
                    'raw_path': raw_path,
                    'resolved_path': None,
                    'error': 'AGENTS.md 读取前解析路径越界。',
                    'exists': False,
                    'unstable': False,
                    'raw_bytes': None,
                    'text': '',
                    'full_digest': '',
                    'marker_state': 'link_escape',
                    'marker_error': 'AGENTS.md 读取前解析路径越界。',
                    'ind_text': '',
                    'ind_hash': None,
                    'shared_body': '',
                    'shared_hash': '',
                    'sections': [],
                    'stat_sig': None,
                }
            raw_bytes = raw_path.read_bytes()
            st2 = os.stat(raw_path)
            sig2 = (st2.st_dev, st2.st_ino, st2.st_mtime_ns, st2.st_size)
            cur_res = raw_path.resolve(strict=False)
        except FileNotFoundError:
            if attempt == 0:
                continue
            return {
                'probe_state': 'deleted',
                'raw_path': raw_path,
                'resolved_path': Path(wt_dir).resolve() / 'AGENTS.md',
                'error': '',
                'exists': False,
                'unstable': False,
                'raw_bytes': None,
                'text': '',
                'full_digest': '',
                'marker_state': 'deleted',
                'marker_error': '',
                'ind_text': '',
                'ind_hash': None,
                'shared_body': '',
                'shared_hash': '',
                'sections': [],
                'stat_sig': None,
            }
        except OSError as exc:
            return {
                'probe_state': 'unreadable',
                'raw_path': raw_path,
                'resolved_path': None,
                'error': f'读取 AGENTS.md 失败：{exc}',
                'exists': False,
                'unstable': False,
                'raw_bytes': None,
                'text': '',
                'full_digest': '',
                'marker_state': 'unreadable',
                'marker_error': f'读取 AGENTS.md 失败：{exc}',
                'ind_text': '',
                'ind_hash': None,
                'shared_body': '',
                'shared_hash': '',
                'sections': [],
                'stat_sig': None,
            }

        if sig1 == sig2 and cur_res == resolved_path:
            text = raw_bytes.decode('utf-8', errors='replace')
            full_digest = sha256_text(text)
            marker_info = _inspect_shared_markers(text)
            mstate = marker_info['state']
            if pstate == 'symlink_readonly':
                return {
                    'probe_state': 'symlink_readonly',
                    'raw_path': raw_path,
                    'resolved_path': resolved_path,
                    'error': probe['error'],
                    'exists': True,
                    'unstable': False,
                    'raw_bytes': raw_bytes,
                    'text': text,
                    'full_digest': full_digest,
                    'marker_state': 'symlink_readonly',
                    'marker_error': probe['error'],
                    'inner_marker_state': mstate,
                    'ind_text': text,
                    'ind_hash': None,
                    'shared_body': '',
                    'shared_hash': '',
                    'sections': _extract_sections(text),
                    'stat_sig': sig1,
                }
            if mstate == 'valid':
                ind_text = _extract_independent(text)
                ind_hash = sha256_text(ind_text)
                shared_body = marker_info['body']
                shared_hash = sha256_text(shared_body)
            else:
                ind_text = text
                ind_hash = None
                shared_body = ''
                shared_hash = ''
            return {
                'probe_state': 'ok',
                'raw_path': raw_path,
                'resolved_path': resolved_path,
                'error': '',
                'exists': True,
                'unstable': False,
                'raw_bytes': raw_bytes,
                'text': text,
                'full_digest': full_digest,
                'marker_state': mstate,
                'marker_error': marker_info['reason'],
                'ind_text': ind_text,
                'ind_hash': ind_hash,
                'shared_body': shared_body,
                'shared_hash': shared_hash,
                'sections': _extract_sections(text),
                'stat_sig': sig1,
            }
        if attempt == 0:
            continue

    return {
        'probe_state': 'unreadable',
        'raw_path': Path(wt_dir) / 'AGENTS.md',
        'resolved_path': None,
        'error': 'AGENTS.md 正在被并发修改，采样不稳定，暂不可确认。',
        'exists': False,
        'unstable': True,
        'raw_bytes': None,
        'text': '',
        'full_digest': '',
        'marker_state': 'unreadable',
        'marker_error': 'AGENTS.md 正在被并发修改，采样不稳定，暂不可确认。',
        'ind_text': '',
        'ind_hash': None,
        'shared_body': '',
        'shared_hash': '',
        'sections': [],
        'stat_sig': None,
    }


def _decode_utf8_strict(raw_bytes, label):
    try:
        return raw_bytes.decode('utf-8')
    except UnicodeDecodeError as exc:
        raise Conflict(
            f'工作树「{label}」的 AGENTS.md 包含非 UTF-8 字节，无法安全无损修改，请先手动转换为 UTF-8 编码。'
        ) from exc


def _version_label(index):
    alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ'
    if index < len(alphabet):
        return f'版本 {alphabet[index]}'
    return f'版本 {index + 1}'


def _canonical_worktree_target(workspace, wt_rel, allowed_worktrees=None):
    raw = (wt_rel or '').strip() if isinstance(wt_rel, str) else ''
    p = _doc_path(workspace, 'agents', raw)
    root = Path(workspace).resolve()
    rel_dir = p.parent.relative_to(root).as_posix()
    canon_rel = '' if rel_dir == '.' else rel_dir
    if allowed_worktrees is not None and canon_rel not in allowed_worktrees:
        raise Conflict(f'工作树「{canon_rel or "总工作区"}」不在当前发现的工作树列表中，请刷新后重试。')
    resolved = p.resolve(strict=False)
    if not resolved.is_relative_to(root):
        raise Conflict(f'工作树「{canon_rel or "总工作区"}」的 AGENTS.md 指向工作区外部路径，已拒绝操作。')
    canon_key = os.path.normcase(str(resolved))
    return canon_rel, p, resolved, canon_key


class DocStore:
    def __init__(self, store):
        self.store = store
        self._write_lock = threading.RLock()
        with store.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS doc_revisions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    team_id INTEGER NOT NULL,
                    doc_key TEXT NOT NULL,
                    target TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    source TEXT NOT NULL,
                    note TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    workspace_root TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS doc_revisions_lookup
                    ON doc_revisions(team_id, doc_key, target, id DESC);
                CREATE TABLE IF NOT EXISTS doc_baselines (
                    team_id INTEGER NOT NULL,
                    doc_key TEXT NOT NULL,
                    target TEXT NOT NULL DEFAULT '',
                    content_hash TEXT NOT NULL,
                    updated_at REAL NOT NULL,
                    baseline_kind TEXT,
                    shared_member INTEGER NOT NULL DEFAULT 0,
                    independent_hash TEXT,
                    independent_rev_id INTEGER,
                    workspace_root TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (team_id, doc_key, target)
                );
                CREATE TABLE IF NOT EXISTS worktree_views (
                    team_id INTEGER NOT NULL,
                    worktree TEXT NOT NULL DEFAULT '',
                    mode TEXT NOT NULL DEFAULT 'none',
                    status_file TEXT NOT NULL DEFAULT '',
                    records_dirs TEXT NOT NULL DEFAULT '[]',
                    doc_links TEXT NOT NULL DEFAULT '[]',
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (team_id, worktree)
                );
            """)
            self._migrate_columns(db)

    @staticmethod
    def _migrate_columns(db):
        rev_cols = {row['name'] for row in db.execute('PRAGMA table_info(doc_revisions)')}
        if 'workspace_root' not in rev_cols:
            db.execute("ALTER TABLE doc_revisions ADD COLUMN workspace_root TEXT NOT NULL DEFAULT ''")
        base_cols = {row['name'] for row in db.execute('PRAGMA table_info(doc_baselines)')}
        additions = {
            'baseline_kind': 'TEXT',
            'shared_member': 'INTEGER NOT NULL DEFAULT 0',
            'independent_hash': 'TEXT',
            'independent_rev_id': 'INTEGER',
            'workspace_root': "TEXT NOT NULL DEFAULT ''",
        }
        for col, col_def in additions.items():
            if col not in base_cols:
                db.execute(f'ALTER TABLE doc_baselines ADD COLUMN {col} {col_def}')

    @staticmethod
    def _validate_doc_key(doc_key):
        if doc_key not in DOC_SPECS:
            raise ValueError('未知的受管文档类型。')
        return DOC_SPECS[doc_key]

    @staticmethod
    def _require_expected_workspace_root(expected_workspace_root, norm_ws):
        if type(expected_workspace_root) is not str or not expected_workspace_root.strip():
            raise Conflict('缺少文档工作区标识，请刷新页面后重试。')
        if os.path.normcase(expected_workspace_root.strip()) != norm_ws:
            raise Conflict('工作区已变更或页面快照过期，请刷新后重试。')

    def _read_effective(self, workspace, doc_key, worktree=''):
        spec = self._validate_doc_key(doc_key)
        path = _doc_path(workspace, doc_key, worktree if doc_key == 'agents' else '')
        if path.is_file():
            return path.read_text(encoding='utf-8', errors='replace'), True, str(path)
        if spec['has_default']:
            return _default_role_text(spec['filename']), False, str(path)
        return '', False, str(path)

    def _record_revision_with_id(self, db, team_id, doc_key, target, content, source, note='', workspace_root=''):
        digest = sha256_text(content)
        latest = db.execute(
            '''SELECT id, content_hash, workspace_root FROM doc_revisions
               WHERE team_id=? AND doc_key=? AND target=? ORDER BY id DESC LIMIT 1''',
            (team_id, doc_key, target),
        ).fetchone()
        if latest and latest['content_hash'] == digest and latest['workspace_root'] == workspace_root:
            return latest['id'], digest
        cur = db.execute(
            '''INSERT INTO doc_revisions(team_id,doc_key,target,content,content_hash,source,note,created_at,workspace_root)
               VALUES (?,?,?,?,?,?,?,?,?)''',
            (team_id, doc_key, target, content, digest, source, note, time.time(), workspace_root),
        )
        return cur.lastrowid, digest

    def _record_revision(self, db, team_id, doc_key, target, content, source, note='', workspace_root=''):
        _, digest = self._record_revision_with_id(
            db, team_id, doc_key, target, content, source, note=note, workspace_root=workspace_root,
        )
        return digest

    def _set_baseline(self, db, team_id, doc_key, target, digest, *,
                      baseline_kind=None, shared_member=0, independent_hash=None,
                      independent_rev_id=None, workspace_root=''):
        db.execute(
            '''INSERT INTO doc_baselines(
                   team_id,doc_key,target,content_hash,updated_at,
                   baseline_kind,shared_member,independent_hash,independent_rev_id,workspace_root
               ) VALUES (?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(team_id,doc_key,target) DO UPDATE SET
                   content_hash=excluded.content_hash,
                   updated_at=excluded.updated_at,
                   baseline_kind=excluded.baseline_kind,
                   shared_member=excluded.shared_member,
                   independent_hash=excluded.independent_hash,
                   independent_rev_id=excluded.independent_rev_id,
                   workspace_root=excluded.workspace_root''',
            (team_id, doc_key, target, digest, time.time(),
             baseline_kind, int(bool(shared_member)), independent_hash, independent_rev_id, workspace_root),
        )

    def _set_shared_baseline(self, db, team_id, shared_body, norm_ws, *, source='hub', note='同步共享规范'):
        clean = (shared_body or '').replace('\r\n', '\n').strip()
        rev_id, digest = self._record_revision_with_id(
            db, team_id, SHARED_DOC_KEY, '', clean, source, note=note, workspace_root=norm_ws,
        )
        self._set_baseline(
            db, team_id, SHARED_DOC_KEY, '', digest,
            baseline_kind='shared', shared_member=0,
            independent_hash=None, independent_rev_id=rev_id,
            workspace_root=norm_ws,
        )
        return rev_id, digest

    def _load_shared_baseline(self, db, team_id, norm_ws):
        row = db.execute(
            '''SELECT content_hash, independent_rev_id, workspace_root FROM doc_baselines
               WHERE team_id=? AND doc_key=? AND target='' ''',
            (team_id, SHARED_DOC_KEY),
        ).fetchone()
        if not row or (row['workspace_root'] and row['workspace_root'] != norm_ws):
            return None, '', ''
        rev = None
        if row['independent_rev_id']:
            rev = db.execute(
                'SELECT id, content FROM doc_revisions WHERE team_id=? AND id=?',
                (team_id, row['independent_rev_id']),
            ).fetchone()
        if rev is None:
            rev = db.execute(
                '''SELECT id, content FROM doc_revisions
                   WHERE team_id=? AND doc_key=? AND target='' AND content_hash=?
                   ORDER BY id DESC LIMIT 1''',
                (team_id, SHARED_DOC_KEY, row['content_hash']),
            ).fetchone()
        text = rev['content'] if rev is not None else ''
        return row, row['content_hash'], text

    def _load_independent_baseline_text(self, db, team_id, target, base_row):
        if base_row is None:
            return None
        rev = None
        if base_row['independent_rev_id']:
            rev = db.execute(
                'SELECT content FROM doc_revisions WHERE team_id=? AND id=?',
                (team_id, base_row['independent_rev_id']),
            ).fetchone()
        if rev is None:
            rev = db.execute(
                '''SELECT content FROM doc_revisions
                   WHERE team_id=? AND doc_key='agents' AND target=? AND content_hash=?
                   ORDER BY id DESC LIMIT 1''',
                (team_id, target, base_row['content_hash']),
            ).fetchone()
        if rev is None:
            return None
        return _extract_independent(rev['content'])

    def _load_full_baseline_text(self, db, team_id, doc_key, target, base_row):
        if base_row is None:
            return None
        rev = db.execute(
            '''SELECT content FROM doc_revisions
               WHERE team_id=? AND doc_key=? AND target=? AND content_hash=?
               ORDER BY id DESC LIMIT 1''',
            (team_id, doc_key, target, base_row['content_hash']),
        ).fetchone()
        return rev['content'] if rev is not None else None

    @staticmethod
    def _elect_canonical_shared(shared_bodies):
        """Elect canonical (worktree, hash, body) by majority vote, breaking ties with 'next' then sorted order."""
        if not shared_bodies:
            return '', '', ''
        counts = Counter(h for h, _ in shared_bodies.values())
        top_count = counts.most_common(1)[0][1]
        candidates = {h for h, cnt in counts.items() if cnt == top_count}
        if 'next' in shared_bodies and shared_bodies['next'][0] in candidates:
            h, body = shared_bodies['next']
            return 'next', h, body
        for rel in sorted(shared_bodies.keys(), key=lambda r: (0 if r == '' else 1, r)):
            h, body = shared_bodies[rel]
            if h in candidates:
                return rel, h, body
        return '', '', ''

    def _ensure_baselines(self, team_id, workspace, sampled_by_rel, role_samples=None, *, db=None):
        """Unified baseline migration & onboarding under _write_lock with strict 3-state classification (Workmap v5 §2.2)."""
        norm_ws = _norm_workspace_root(workspace)
        if not norm_ws:
            return

        def _run(wdb):
            cur_team = wdb.execute(
                'SELECT workspace FROM teams WHERE id=? AND archived=0', (team_id,),
            ).fetchone()
            if not cur_team or not cur_team['workspace'] or _norm_workspace_root(cur_team['workspace']) != norm_ws:
                return

            # Step 0: Isolate any stale baselines belonging to a different workspace_root.
            wdb.execute(
                "DELETE FROM doc_baselines WHERE team_id=? AND workspace_root<>'' AND workspace_root<>?",
                (team_id, norm_ws),
            )

            # Collect pre-existing rows BEFORE inserting any new files.
            prior_agent_rows = {
                row['target']: dict(row)
                for row in wdb.execute(
                    "SELECT * FROM doc_baselines WHERE team_id=? AND doc_key='agents'", (team_id,),
                ).fetchall()
            }
            had_prior_rev = wdb.execute(
                """SELECT 1 FROM doc_revisions
                   WHERE team_id=? AND doc_key IN ('agents', 'agents_shared') AND workspace_root=? LIMIT 1""",
                (team_id, norm_ws),
            ).fetchone() is not None
            had_prior_root_management = bool(prior_agent_rows) or had_prior_rev

            # Step A: Backfill ONLY pre-existing rows with baseline_kind IS NULL using per-row exact content match.
            legacy_confirmed_shared = {}
            for target, row in prior_agent_rows.items():
                if row['baseline_kind'] is not None:
                    continue
                sample = sampled_by_rel.get(target)
                matched_rev = None
                if sample and sample['probe_state'] == 'ok' and sample['full_digest'] == row['content_hash']:
                    matched_rev = wdb.execute(
                        '''SELECT id, content FROM doc_revisions
                           WHERE team_id=? AND doc_key='agents' AND target=? AND content_hash=?
                           ORDER BY id DESC LIMIT 1''',
                        (team_id, target, row['content_hash']),
                    ).fetchone()
                if matched_rev is not None:
                    base_text = matched_rev['content']
                    minfo = _inspect_shared_markers(base_text)
                    if minfo['state'] == 'valid':
                        ind_h = sha256_text(_extract_independent(base_text))
                        sh_body = minfo['body']
                        sh_h = sha256_text(sh_body)
                        wdb.execute(
                            '''UPDATE doc_baselines
                               SET baseline_kind='shared', shared_member=1,
                                   independent_hash=?, independent_rev_id=?, workspace_root=?
                               WHERE team_id=? AND doc_key='agents' AND target=?''',
                            (ind_h, matched_rev['id'], norm_ws, team_id, target),
                        )
                        legacy_confirmed_shared[target] = (sh_h, sh_body)
                    elif minfo['state'] == 'none':
                        wdb.execute(
                            '''UPDATE doc_baselines
                               SET baseline_kind='plain', shared_member=0,
                                   independent_hash=NULL, independent_rev_id=NULL, workspace_root=?
                               WHERE team_id=? AND doc_key='agents' AND target=?''',
                            (norm_ws, team_id, target),
                        )
                    else:
                        wdb.execute(
                            '''UPDATE doc_baselines
                               SET baseline_kind='unknown', shared_member=0,
                                   independent_hash=NULL, independent_rev_id=NULL, workspace_root=?
                               WHERE team_id=? AND doc_key='agents' AND target=?''',
                            (norm_ws, team_id, target),
                        )
                else:
                    wdb.execute(
                        '''UPDATE doc_baselines
                           SET baseline_kind='unknown', shared_member=0,
                               independent_hash=NULL, independent_rev_id=NULL, workspace_root=?
                           WHERE team_id=? AND doc_key='agents' AND target=?''',
                        (norm_ws, team_id, target),
                    )

            wdb.execute(
                "UPDATE doc_baselines SET workspace_root=? WHERE team_id=? AND doc_key<>'agents' AND doc_key<>? AND workspace_root=''",
                (norm_ws, team_id, SHARED_DOC_KEY),
            )

            # Step B: Decide agents_shared baseline BEFORE inserting any newly discovered files.
            shared_row = wdb.execute(
                "SELECT 1 FROM doc_baselines WHERE team_id=? AND doc_key=? AND target=''",
                (team_id, SHARED_DOC_KEY),
            ).fetchone()
            if shared_row is None:
                if legacy_confirmed_shared:
                    _, sh_h, sh_body = self._elect_canonical_shared(legacy_confirmed_shared)
                    if sh_h:
                        self._set_shared_baseline(
                            wdb, team_id, sh_body, norm_ws, source='initial', note='升级迁移初始化共享基线',
                        )
                elif not had_prior_root_management:
                    fresh_shared = {
                        rel: (s['shared_hash'], s['shared_body'])
                        for rel, s in sampled_by_rel.items()
                        if s['probe_state'] == 'ok' and s['marker_state'] == 'valid'
                    }
                    if fresh_shared:
                        _, sh_h, sh_body = self._elect_canonical_shared(fresh_shared)
                        if sh_h:
                            self._set_shared_baseline(
                                wdb, team_id, sh_body, norm_ws, source='initial', note='首次纳入共享管理基线',
                            )

            # Step C: Insert initial rows for newly discovered stable readable files (INSERT OR IGNORE).
            now = time.time()
            for rel, sample in sampled_by_rel.items():
                if rel in prior_agent_rows:
                    continue
                if sample['probe_state'] != 'ok':
                    continue
                mstate = sample['marker_state']
                if mstate == 'valid':
                    bkind, smem, ind_h = 'shared', 1, sample['ind_hash']
                elif mstate == 'none':
                    bkind, smem, ind_h = 'plain', 0, None
                else:
                    bkind, smem, ind_h = 'unknown', 0, None
                cur = wdb.execute(
                    '''INSERT OR IGNORE INTO doc_baselines(
                           team_id,doc_key,target,content_hash,updated_at,
                           baseline_kind,shared_member,independent_hash,independent_rev_id,workspace_root
                       ) VALUES (?,?,?,?,?,?,?,?,?,?)''',
                    (team_id, 'agents', rel, sample['full_digest'], now,
                     bkind, smem, ind_h, None, norm_ws),
                )
                if cur.rowcount == 1:
                    rev_id, _ = self._record_revision_with_id(
                        wdb, team_id, 'agents', rel, sample['text'], 'initial', '首次纳入管理基线', workspace_root=norm_ws,
                    )
                    if bkind == 'shared':
                        wdb.execute(
                            "UPDATE doc_baselines SET independent_rev_id=? WHERE team_id=? AND doc_key='agents' AND target=?",
                            (rev_id, team_id, rel),
                        )

            for doc_key, text in (role_samples or {}).items():
                digest = sha256_text(text)
                cur = wdb.execute(
                    '''INSERT OR IGNORE INTO doc_baselines(
                           team_id,doc_key,target,content_hash,updated_at,
                           baseline_kind,shared_member,independent_hash,independent_rev_id,workspace_root
                       ) VALUES (?,?,?,?,?,?,?,?,?,?)''',
                    (team_id, doc_key, '', digest, now, 'plain', 0, None, None, norm_ws),
                )
                if cur.rowcount == 1:
                    self._record_revision_with_id(
                        wdb, team_id, doc_key, '', text, 'initial', '首次纳入管理基线', workspace_root=norm_ws,
                    )

        with self._write_lock:
            if db is not None:
                _run(db)
            else:
                with self.store.connect() as wdb:
                    wdb.execute('BEGIN IMMEDIATE')
                    _run(wdb)

    def _sample_worktrees(self, team_id, workspace, worktrees, *, use_cache=False, file_hash_cache=None, force_refresh=False):
        root = Path(workspace).resolve()
        cache_lock = getattr(self.store, '_cache_lock', None)
        captured_gen = None
        if use_cache and file_hash_cache is not None and cache_lock is not None:
            with cache_lock:
                captured_gen = getattr(self.store, '_cache_gen', 0)

        now = time.monotonic()
        sampled = {}
        cache_updates = {}
        for wt in worktrees:
            rel = wt['relative']
            wt_dir = Path(wt['path'])
            raw_path = wt_dir / 'AGENTS.md'
            cache_key = (team_id, os.path.normcase(str(raw_path)))
            used_entry = None
            if use_cache and not force_refresh and file_hash_cache is not None and cache_lock is not None:
                with cache_lock:
                    entry = file_hash_cache.get(cache_key)
                if entry is not None and entry['expires_at'] > now:
                    probe = _probe_agents_path(root, wt_dir)
                    if probe['probe_state'] == 'ok':
                        st = probe['stat']
                        sig = (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
                        if sig == entry['stat_sig'] and probe['resolved_path'] == entry['resolved_path']:
                            used_entry = entry

            if used_entry is not None:
                sampled[rel] = {
                    'probe_state': 'ok',
                    'raw_path': raw_path,
                    'resolved_path': used_entry['resolved_path'],
                    'error': '',
                    'exists': True,
                    'unstable': False,
                    'raw_bytes': None,
                    'text': None,
                    'full_digest': used_entry['full_digest'],
                    'marker_state': used_entry['marker_state'],
                    'marker_error': used_entry['marker_error'],
                    'ind_text': None,
                    'ind_hash': used_entry['ind_hash'],
                    'shared_body': used_entry['shared_body'],
                    'shared_hash': used_entry['shared_hash'],
                    'sections': used_entry['sections'],
                    'stat_sig': used_entry['stat_sig'],
                    'from_cache': True,
                }
            else:
                sample = _sample_agents_file(root, wt_dir)
                sample['from_cache'] = False
                sampled[rel] = sample
                if use_cache and sample['probe_state'] == 'ok' and not sample['unstable']:
                    cache_updates[cache_key] = {
                        'expires_at': now + FILE_HASH_CACHE_TTL,
                        'stat_sig': sample['stat_sig'],
                        'resolved_path': sample['resolved_path'],
                        'full_digest': sample['full_digest'],
                        'marker_state': sample['marker_state'],
                        'marker_error': sample['marker_error'],
                        'ind_hash': sample['ind_hash'],
                        'shared_body': sample['shared_body'],
                        'shared_hash': sample['shared_hash'],
                        'sections': sample['sections'],
                    }

        if cache_updates and use_cache and file_hash_cache is not None and cache_lock is not None:
            with cache_lock:
                if getattr(self.store, '_cache_gen', 0) == captured_gen:
                    file_hash_cache.update(cache_updates)
        return sampled

    def _evaluate_team_agents_state(self, db, team, worktrees, *, use_cache=False, file_hash_cache=None, force_refresh=False, in_write_tx=False):
        workspace = team.get('workspace') if isinstance(team, dict) else team['workspace']
        team_id = team['id']
        team_name = team['name']
        norm_ws = _norm_workspace_root(workspace)
        root = Path(workspace).resolve()
        wt_by_rel = {wt['relative']: wt for wt in worktrees}

        # Check whether migration/onboarding is needed -> if so, ALWAYS fresh-read!
        existing_rows = {
            (row['doc_key'], row['target']): dict(row)
            for row in db.execute('SELECT * FROM doc_baselines WHERE team_id=?', (team_id,)).fetchall()
        }
        needs_init = any(
            (r['workspace_root'] and r['workspace_root'] != norm_ws) or (k[0] == 'agents' and r['baseline_kind'] is None)
            for k, r in existing_rows.items()
        )
        if not needs_init:
            for wt in worktrees:
                if ('agents', wt['relative']) not in existing_rows:
                    if _probe_agents_path(root, Path(wt['path']))['probe_state'] == 'ok':
                        needs_init = True
                        break
        if not needs_init:
            for doc_key, spec in DOC_SPECS.items():
                if doc_key != 'agents' and (doc_key, '') not in existing_rows:
                    if (Path(workspace) / '.team-hub' / 'roles' / spec['filename']).is_file():
                        needs_init = True
                        break

        sampled = self._sample_worktrees(
            team_id, workspace, worktrees,
            use_cache=(use_cache and not needs_init),
            file_hash_cache=file_hash_cache,
            force_refresh=(force_refresh or needs_init),
        )

        # Sample role overrides if needed for baseline init or alert check.
        role_samples_missing = {}
        role_digests = {}
        for doc_key, spec in DOC_SPECS.items():
            if doc_key == 'agents':
                continue
            override = Path(workspace) / '.team-hub' / 'roles' / spec['filename']
            if not override.is_file():
                continue
            try:
                txt = override.read_text(encoding='utf-8', errors='replace')
            except OSError:
                continue
            role_digests[doc_key] = sha256_text(txt)
            if (doc_key, '') not in existing_rows:
                role_samples_missing[doc_key] = txt

        if needs_init or role_samples_missing:
            # Ensure fresh full text for every worktree before writing baselines.
            if any(s.get('from_cache') for s in sampled.values()):
                sampled = self._sample_worktrees(team_id, workspace, worktrees, use_cache=False, force_refresh=True)
            self._ensure_baselines(
                team_id, workspace, sampled,
                role_samples=role_samples_missing,
                db=(db if in_write_tx else None),
            )
            # Re-read baselines fresh from DB after migration/init.
            existing_rows = {
                (row['doc_key'], row['target']): dict(row)
                for row in db.execute('SELECT * FROM doc_baselines WHERE team_id=?', (team_id,)).fetchall()
            }

        # Load Team shared baseline
        _, shared_base_hash, shared_base_text = self._load_shared_baseline(db, team_id, norm_ws)

        # Known shared members = union of baseline.shared_member==1 and live valid discovered worktrees.
        known_shared_rels = []
        known_set = set()
        for wt in worktrees:
            rel = wt['relative']
            b_row = existing_rows.get(('agents', rel))
            s = sampled[rel]
            is_symlink_shared = (s['probe_state'] == 'symlink_readonly' and s.get('inner_marker_state') == 'valid')
            if (b_row and b_row['shared_member']) or (s['probe_state'] == 'ok' and s['marker_state'] == 'valid') or is_symlink_shared:
                known_shared_rels.append(rel)
                known_set.add(rel)
        # Also include any baseline shared_member whose worktree folder disappeared from git worktree list.
        for (dk, rel), b_row in existing_rows.items():
            if dk == 'agents' and b_row['shared_member'] and rel not in known_set:
                known_shared_rels.append(rel)
                known_set.add(rel)

        alerts = []
        wt_alert_reasons = {}
        broken_members = []
        valid_members = {}
        expected_members = {}

        # Per-worktree alerts (independent-only for healthy shared members; full-file for plain/unknown/broken/transition).
        for wt in worktrees:
            rel = wt['relative']
            label = '总工作区' if wt['is_root'] else rel
            b_row = existing_rows.get(('agents', rel))
            s = sampled[rel]
            pstate = s['probe_state']
            mstate = s['marker_state']

            if pstate in ('unreadable', 'link_escape', 'symlink_readonly'):
                reason = s['error'] or (
                    '工作区内符号链接仅支持只读查看，已禁止写入与共享同步' if pstate == 'symlink_readonly'
                    else ('文件路径越界' if pstate == 'link_escape' else '文件不可读')
                )
                wt_alert_reasons[rel] = reason
                alerts.append({
                    'team_id': team_id, 'team_name': team_name, 'doc_key': 'agents',
                    'doc_label': DOC_SPECS['agents']['label'], 'target': rel, 'disk_hash': pstate,
                })
                if rel in known_set:
                    broken_members.append({'worktree': rel, 'label': label, 'state': pstate, 'reason': reason})
                    expected_members[rel] = {'marker_state': pstate, 'shared_hash': ''}
                continue

            if pstate == 'deleted':
                if b_row is not None:
                    wt_alert_reasons[rel] = '磁盘 AGENTS.md 已被删除'
                    alerts.append({
                        'team_id': team_id, 'team_name': team_name, 'doc_key': 'agents',
                        'doc_label': DOC_SPECS['agents']['label'], 'target': rel, 'disk_hash': 'deleted',
                    })
                    if b_row['shared_member']:
                        broken_members.append({
                            'worktree': rel, 'label': label, 'state': 'deleted',
                            'reason': '原共享成员 AGENTS.md 已被删除，请恢复文件或在单树确认退组',
                        })
                        expected_members[rel] = {'marker_state': 'deleted', 'shared_hash': ''}
                continue

            # pstate == 'ok'
            if mstate == 'invalid':
                reason = s['marker_error'] or '共享标记结构异常'
                wt_alert_reasons[rel] = reason
                alerts.append({
                    'team_id': team_id, 'team_name': team_name, 'doc_key': 'agents',
                    'doc_label': DOC_SPECS['agents']['label'], 'target': rel, 'disk_hash': s['full_digest'][:12],
                })
                if rel in known_set:
                    broken_members.append({'worktree': rel, 'label': label, 'state': 'invalid', 'reason': reason})
                    expected_members[rel] = {'marker_state': 'invalid', 'shared_hash': ''}
                continue

            if mstate == 'valid':
                valid_members[rel] = s
                expected_members[rel] = {'marker_state': 'valid', 'shared_hash': s['shared_hash']}
                if b_row is not None:
                    if b_row['baseline_kind'] == 'shared' and b_row['independent_hash']:
                        if s['ind_hash'] != b_row['independent_hash']:
                            wt_alert_reasons[rel] = '独立区外部改动'
                            alerts.append({
                                'team_id': team_id, 'team_name': team_name, 'doc_key': 'agents',
                                'doc_label': DOC_SPECS['agents']['label'], 'target': rel, 'disk_hash': s['ind_hash'][:12],
                            })
                    elif b_row['baseline_kind'] in ('plain', 'unknown'):
                        # Plain->valid external marker addition OR unverified legacy unknown row.
                        if b_row['baseline_kind'] == 'unknown' or s['full_digest'] != b_row['content_hash']:
                            wt_alert_reasons[rel] = '外部新增共享标记或待确认旧基线'
                            alerts.append({
                                'team_id': team_id, 'team_name': team_name, 'doc_key': 'agents',
                                'doc_label': DOC_SPECS['agents']['label'], 'target': rel, 'disk_hash': s['full_digest'][:12],
                            })
            else:
                # mstate == 'none'
                if b_row is not None:
                    if b_row['shared_member']:
                        reason = '原共享成员的 <!-- SHARED-START/END --> 标记已被移除，请修复或确认退组'
                        wt_alert_reasons[rel] = reason
                        alerts.append({
                            'team_id': team_id, 'team_name': team_name, 'doc_key': 'agents',
                            'doc_label': DOC_SPECS['agents']['label'], 'target': rel, 'disk_hash': s['full_digest'][:12],
                        })
                        broken_members.append({'worktree': rel, 'label': label, 'state': 'missing_markers', 'reason': reason})
                        expected_members[rel] = {'marker_state': 'missing_markers', 'shared_hash': ''}
                    elif b_row['baseline_kind'] == 'unknown' or s['full_digest'] != b_row['content_hash']:
                        wt_alert_reasons[rel] = '磁盘外部改动'
                        alerts.append({
                            'team_id': team_id, 'team_name': team_name, 'doc_key': 'agents',
                            'doc_label': DOC_SPECS['agents']['label'], 'target': rel, 'disk_hash': s['full_digest'][:12],
                        })

        # Handle vanished worktrees that still have shared_member=1 in baselines.
        for rel in known_shared_rels:
            if rel in wt_by_rel:
                continue
            label = '总工作区' if rel == '' else rel
            broken_members.append({
                'worktree': rel, 'label': label, 'state': 'deleted',
                'reason': '原共享工作树已不存在，请恢复或在单树确认退组',
            })
            expected_members[rel] = {'marker_state': 'deleted', 'shared_hash': ''}
            alerts.append({
                'team_id': team_id, 'team_name': team_name, 'doc_key': 'agents',
                'doc_label': DOC_SPECS['agents']['label'], 'target': rel, 'disk_hash': 'deleted',
            })

        # Role doc alerts (unchanged)
        for doc_key, digest in role_digests.items():
            b_row = existing_rows.get((doc_key, ''))
            if b_row and b_row['content_hash'] != digest:
                alerts.append({
                    'team_id': team_id, 'team_name': team_name, 'doc_key': doc_key,
                    'doc_label': DOC_SPECS[doc_key]['label'], 'target': '', 'disk_hash': digest[:12],
                })

        # Group valid shared bodies into deduplicated candidate versions.
        by_hash = {}
        for rel, s in valid_members.items():
            sh = s['shared_hash']
            if sh not in by_hash:
                by_hash[sh] = {'hash': sh, 'body': s['shared_body'], 'worktrees': []}
            by_hash[sh]['worktrees'].append(rel)

        sorted_groups = sorted(
            by_hash.values(),
            key=lambda g: (
                1 if (shared_base_hash and g['hash'] == shared_base_hash) else 0,
                -len(g['worktrees']),
                g['worktrees'][0],
            ),
        )
        versions = []
        for idx, g in enumerate(sorted_groups):
            is_base = bool(shared_base_hash and g['hash'] == shared_base_hash)
            wt_labels = ['总工作区' if r == '' else r for r in g['worktrees']]
            diff_base = (
                None if (is_base or not shared_base_hash)
                else _build_inline_diff(shared_base_text, g['body'])
            )
            versions.append({
                'id': _version_label(idx),
                'hash': g['hash'],
                'short_hash': g['hash'][:12],
                'is_baseline': is_base,
                'worktrees': g['worktrees'],
                'worktree_labels': wt_labels,
                'body': g['body'],
                'line_count': len(g['body'].splitlines()) if g['body'] else 0,
                'diff_from_baseline': diff_base,
            })

        has_shared_external = bool(
            valid_members and (
                len(versions) >= 2
                or any(not v['is_baseline'] for v in versions)
                or bool(broken_members)
            )
        )
        if has_shared_external:
            changed_count = sum(len(v['worktrees']) for v in versions if not v['is_baseline'])
            primary_hash = versions[0]['short_hash'] if versions else 'shared'
            alerts.insert(0, {
                'team_id': team_id,
                'team_name': team_name,
                'doc_key': SHARED_DOC_KEY,
                'doc_label': '★ 主项目共享规范',
                'target': '',
                'disk_hash': primary_hash,
                'shared_count': len(valid_members),
                'version_count': len(versions),
                'changed_count': changed_count,
                'broken_count': len(broken_members),
            })

        return {
            'workspace_root': norm_ws,
            'sampled': sampled,
            'baselines': existing_rows,
            'alerts': alerts,
            'wt_alert_reasons': wt_alert_reasons,
            'valid_members': valid_members,
            'broken_members': broken_members,
            'versions': versions,
            'shared_base_hash': shared_base_hash,
            'shared_base_text': shared_base_text,
            'has_shared_external': has_shared_external,
            'expected_shared_state': {
                'workspace_root': norm_ws,
                'baseline_hash': shared_base_hash,
                'members': expected_members,
            },
        }

    def detect_external_changes(self, db, team, worktrees=None, file_hash_cache=None, force_refresh=False):
        workspace = team.get('workspace') if isinstance(team, dict) else team['workspace']
        if not workspace or not Path(workspace).is_dir():
            return []
        wt_list = discover_worktrees(workspace) if worktrees is None else worktrees
        state = self._evaluate_team_agents_state(
            db, team, wt_list,
            use_cache=True,
            file_hash_cache=file_hash_cache,
            force_refresh=force_refresh,
        )
        return state['alerts']

    def get_doc(self, team_id, doc_key, worktree=''):
        spec = self._validate_doc_key(doc_key)
        target = worktree if doc_key == 'agents' else ''
        with self._write_lock, self.store.connect() as db:
            team = self.store.teams.get(db, team_id)
            if not team or not team['workspace']:
                raise Conflict('该 Team 尚未配置工作区。')
            workspace = team['workspace']
            norm_ws = _norm_workspace_root(workspace)
            root = Path(workspace).resolve()

            if doc_key != 'agents':
                content, on_disk, file_path = self._read_effective(workspace, doc_key, '')
                digest = sha256_text(content)
                baseline = db.execute(
                    'SELECT * FROM doc_baselines WHERE team_id=? AND doc_key=? AND target=?',
                    (team_id, doc_key, ''),
                ).fetchone()
                if on_disk and baseline is None:
                    self._ensure_baselines(team_id, workspace, {}, role_samples={doc_key: content})
                    baseline = db.execute(
                        'SELECT * FROM doc_baselines WHERE team_id=? AND doc_key=? AND target=?',
                        (team_id, doc_key, ''),
                    ).fetchone()
                external_changed = bool(on_disk and baseline and baseline['content_hash'] != digest)
                revisions = [dict(row) for row in db.execute(
                    '''SELECT id,source,note,content_hash,created_at,length(content) AS size,workspace_root
                       FROM doc_revisions WHERE team_id=? AND doc_key=? AND target=?
                       ORDER BY id DESC LIMIT 30''',
                    (team_id, doc_key, ''),
                )]
                external_diff = None
                if external_changed and baseline:
                    base_text = self._load_full_baseline_text(db, team_id, doc_key, '', baseline)
                    if base_text is not None:
                        external_diff = _build_inline_diff(base_text, content)
                return {
                    'doc_key': doc_key,
                    'label': spec['label'],
                    'target': '',
                    'path': file_path,
                    'workspace_root': norm_ws,
                    'has_default': spec['has_default'],
                    'is_override': on_disk if spec['has_default'] else False,
                    'exists': on_disk,
                    'external_changed': external_changed,
                    'external_diff': external_diff,
                    'has_shared_markers': False,
                    'marker_state': 'none',
                    'marker_error': '',
                    'probe_state': 'ok' if on_disk else 'deleted',
                    'shared_line_count': 0,
                    'independent_content': content,
                    'content': content,
                    'revisions': revisions,
                    'expected_state': None,
                }

            # doc_key == 'agents'
            worktrees = discover_worktrees(workspace)
            state = self._evaluate_team_agents_state(db, team, worktrees, use_cache=False, force_refresh=True, in_write_tx=True)
            wt_rel = normalize_worktree(target)
            wt_dir = (root / wt_rel).resolve() if wt_rel else root
            if not wt_dir.is_relative_to(root):
                raise ValueError('工作树路径超出总工作区范围。')
            sample = state['sampled'].get(wt_rel) or _sample_agents_file(root, wt_dir)
            b_row = state['baselines'].get(('agents', wt_rel))
            pstate = sample['probe_state']
            mstate = sample['marker_state']
            content = sample['text'] if pstate in ('ok', 'symlink_readonly') else ''
            has_shared_markers = bool(pstate == 'ok' and mstate == 'valid')
            revisions = [dict(row) for row in db.execute(
                '''SELECT id,source,note,content_hash,created_at,length(content) AS size,workspace_root
                   FROM doc_revisions WHERE team_id=? AND doc_key='agents' AND target=?
                   ORDER BY id DESC LIMIT 30''',
                (team_id, wt_rel),
            )]

            external_changed = False
            external_diff = None
            expected_state = None
            can_accept = False
            external_reason = state['wt_alert_reasons'].get(wt_rel, '')

            if pstate in ('unreadable', 'link_escape', 'symlink_readonly'):
                external_changed = True
                can_accept = False
                expected_state = {
                    'workspace_root': norm_ws,
                    'marker_state': pstate,
                    'scope': 'full',
                    'hash': pstate,
                }
            elif pstate == 'deleted':
                if b_row is not None:
                    external_changed = True
                    can_accept = True
                    expected_state = {
                        'workspace_root': norm_ws,
                        'marker_state': 'deleted',
                        'scope': 'deleted',
                        'hash': 'deleted',
                    }
            elif mstate == 'invalid':
                external_changed = True
                can_accept = False
                expected_state = {
                    'workspace_root': norm_ws,
                    'marker_state': 'invalid',
                    'scope': 'full',
                    'hash': sample['full_digest'],
                }
                if b_row is not None:
                    base_text = self._load_full_baseline_text(db, team_id, 'agents', wt_rel, b_row)
                    if base_text is not None:
                        external_diff = _build_inline_diff(base_text, content)
            elif mstate == 'valid':
                if b_row is not None:
                    if b_row['baseline_kind'] == 'shared' and b_row['independent_hash']:
                        external_changed = sample['ind_hash'] != b_row['independent_hash']
                        if external_changed:
                            can_accept = True
                            base_ind = self._load_independent_baseline_text(db, team_id, wt_rel, b_row)
                            if base_ind is not None:
                                external_diff = _build_inline_diff(base_ind, sample['ind_text'])
                        expected_state = {
                            'workspace_root': norm_ws,
                            'marker_state': 'valid',
                            'scope': 'independent',
                            'hash': sample['ind_hash'],
                        }
                    else:
                        # plain->valid or unknown
                        external_changed = (b_row['baseline_kind'] == 'unknown') or (sample['full_digest'] != b_row['content_hash'])
                        can_accept = external_changed
                        if external_changed:
                            base_text = self._load_full_baseline_text(db, team_id, 'agents', wt_rel, b_row)
                            if base_text is not None:
                                external_diff = _build_inline_diff(base_text, content)
                        expected_state = {
                            'workspace_root': norm_ws,
                            'marker_state': 'valid',
                            'scope': 'full',
                            'hash': sample['full_digest'],
                        }
                else:
                    expected_state = {
                        'workspace_root': norm_ws,
                        'marker_state': 'valid',
                        'scope': 'independent',
                        'hash': sample['ind_hash'],
                    }
            else:
                # mstate == 'none'
                if b_row is not None:
                    external_changed = (
                        bool(b_row['shared_member'])
                        or b_row['baseline_kind'] == 'unknown'
                        or sample['full_digest'] != b_row['content_hash']
                    )
                    can_accept = external_changed
                    if external_changed:
                        base_text = self._load_full_baseline_text(db, team_id, 'agents', wt_rel, b_row)
                        if base_text is not None:
                            external_diff = _build_inline_diff(base_text, content)
                expected_state = {
                    'workspace_root': norm_ws,
                    'marker_state': 'none',
                    'scope': 'full',
                    'hash': sample['full_digest'],
                }

            return {
                'doc_key': 'agents',
                'label': spec['label'],
                'target': wt_rel,
                'path': str(sample['raw_path']),
                'workspace_root': norm_ws,
                'has_default': False,
                'is_override': False,
                'exists': pstate in ('ok', 'symlink_readonly'),
                'read_only': pstate == 'symlink_readonly',
                'probe_state': pstate,
                'marker_state': mstate,
                'marker_error': sample['marker_error'],
                'external_changed': external_changed,
                'external_reason': external_reason,
                'can_accept_external': can_accept,
                'external_diff': external_diff,
                'expected_state': expected_state,
                'has_shared_markers': has_shared_markers,
                'shared_line_count': len(sample['shared_body'].splitlines()) if has_shared_markers else 0,
                'independent_content': sample['ind_text'] if has_shared_markers else content,
                'content': content,
                'revisions': revisions,
            }

    def get_revision(self, team_id, rev_id):
        with self.store.connect() as db:
            row = db.execute(
                '''SELECT id,doc_key,target,content,content_hash,source,note,created_at,workspace_root
                   FROM doc_revisions WHERE team_id=? AND id=?''',
                (team_id, rev_id),
            ).fetchone()
            if not row:
                raise Conflict('历史版本不存在。')
            return dict(row)

    def _cleanup_orphaned_shared_baseline(self, db, team_id):
        rem = db.execute(
            "SELECT 1 FROM doc_baselines WHERE team_id=? AND doc_key='agents' AND shared_member=1 LIMIT 1",
            (team_id,),
        ).fetchone()
        if rem is None:
            db.execute("DELETE FROM doc_baselines WHERE team_id=? AND doc_key=? AND target=''", (team_id, SHARED_DOC_KEY))

    def _maybe_advance_shared_baseline(self, db, team_id, workspace, norm_ws, *, source='hub', note='同步共享规范'):
        """Advance agents_shared ONLY when ALL known shared members converge to one valid shared body and 0 broken."""
        worktrees = discover_worktrees(workspace)
        root = Path(workspace).resolve()
        wt_by_rel = {wt['relative']: wt for wt in worktrees}
        rows = {
            row['target']: dict(row)
            for row in db.execute(
                "SELECT * FROM doc_baselines WHERE team_id=? AND doc_key='agents'", (team_id,),
            ).fetchall()
        }
        known_rels = set()
        for rel, row in rows.items():
            if row['shared_member']:
                known_rels.add(rel)
        samples = {}
        for wt in worktrees:
            s = _sample_agents_file(root, Path(wt['path']))
            samples[wt['relative']] = s
            if s['probe_state'] == 'ok' and s['marker_state'] == 'valid':
                known_rels.add(wt['relative'])
        if not known_rels:
            self._cleanup_orphaned_shared_baseline(db, team_id)
            return False
        shared_hashes = set()
        shared_body = ''
        for rel in known_rels:
            if rel not in wt_by_rel:
                return False
            s = samples[rel]
            if s['probe_state'] != 'ok' or s['marker_state'] != 'valid':
                return False
            shared_hashes.add(s['shared_hash'])
            shared_body = s['shared_body']
        if len(shared_hashes) != 1:
            return False
        self._set_shared_baseline(db, team_id, shared_body, norm_ws, source=source, note=note)
        return True

    def accept_external(self, team_id, doc_key, worktree='', *, expected_state=None, expected_workspace_root=None):
        self._validate_doc_key(doc_key)
        target = normalize_worktree(worktree or '') if doc_key == 'agents' else ''
        with self._write_lock, self.store.connect() as db:
            team = self.store.teams.get(db, team_id)
            if not team or not team['workspace']:
                raise Conflict('该 Team 尚未配置工作区。')
            workspace = team['workspace']
            norm_ws = _norm_workspace_root(workspace)
            root = Path(workspace).resolve()

            if doc_key != 'agents':
                self._require_expected_workspace_root(expected_workspace_root, norm_ws)
                content, on_disk, _ = self._read_effective(workspace, doc_key, '')
                if not on_disk:
                    raise Conflict('磁盘文件不存在。')
                rev_id, digest = self._record_revision_with_id(
                    db, team_id, doc_key, '', content, 'external', '采纳外部修改版本', workspace_root=norm_ws,
                )
                self._set_baseline(
                    db, team_id, doc_key, '', digest,
                    baseline_kind='plain', shared_member=0,
                    independent_hash=None, independent_rev_id=rev_id,
                    workspace_root=norm_ws,
                )
                db.commit()
                return {'accepted': True, 'hash': digest[:12]}

            # doc_key == 'agents': strictly require expected_state with workspace_root/marker_state/scope/hash.
            if not isinstance(expected_state, dict):
                raise Conflict('缺少单树外部改动快照标识，请刷新页面后重试。')
            self._require_expected_workspace_root(expected_state.get('workspace_root'), norm_ws)
            exp_marker = expected_state.get('marker_state')
            exp_scope = expected_state.get('scope')
            exp_hash = expected_state.get('hash')
            if not all(isinstance(v, str) and v for v in (exp_marker, exp_scope, exp_hash)):
                raise Conflict('单树外部改动快照标识不完整，请刷新页面后重试。')

            worktrees = discover_worktrees(workspace)
            state = self._evaluate_team_agents_state(db, team, worktrees, use_cache=False, force_refresh=True, in_write_tx=True)
            wt_dir = (root / target).resolve() if target else root
            if not wt_dir.is_relative_to(root):
                raise ValueError('工作树路径超出总工作区范围。')
            sample = state['sampled'].get(target) or _sample_agents_file(root, wt_dir)
            b_row = state['baselines'].get(('agents', target))
            pstate = sample['probe_state']
            mstate = sample['marker_state']

            if pstate in ('unreadable', 'link_escape', 'symlink_readonly'):
                raise Conflict(sample['error'] or '文件不可读或为受限符号链接，无法采纳。')
            if mstate == 'invalid':
                raise Conflict(f'共享标记结构异常（{sample["marker_error"]}），无法直接采纳，请先修复或移除残留标记。')

            if pstate == 'deleted':
                if b_row is None:
                    raise Conflict('磁盘文件不存在且无对应基线。')
                if exp_marker != 'deleted' or exp_scope != 'deleted' or exp_hash != 'deleted':
                    raise Conflict('磁盘状态已变化，请刷新页面后再确认删除退组。')
                # Record deletion leave tombstone revision with workspace_root so root retains management history!
                self._record_revision_with_id(
                    db, team_id, 'agents', target, '', 'external', '确认删除 AGENTS.md 并退出管理', workspace_root=norm_ws,
                )
                db.execute("DELETE FROM doc_baselines WHERE team_id=? AND doc_key='agents' AND target=?", (team_id, target))
                self._cleanup_orphaned_shared_baseline(db, team_id)
                db.commit()
                return {'accepted': True, 'hash': 'deleted', 'left_shared': bool(b_row['shared_member'])}

            # pstate == 'ok' and mstate in ('valid', 'none')
            if mstate == 'valid' and b_row is not None and b_row['baseline_kind'] == 'shared' and b_row['independent_hash']:
                if exp_marker != 'valid' or exp_scope != 'independent' or exp_hash != sample['ind_hash']:
                    raise Conflict('工作树独立区内容已变化，请刷新页面后再采纳。')
                rev_id, digest = self._record_revision_with_id(
                    db, team_id, 'agents', target, sample['text'], 'external', '采纳独立区外部修改版本', workspace_root=norm_ws,
                )
                new_content_hash = digest if (state['shared_base_hash'] and sample['shared_hash'] == state['shared_base_hash']) else b_row['content_hash']
                self._set_baseline(
                    db, team_id, 'agents', target, new_content_hash,
                    baseline_kind='shared', shared_member=1,
                    independent_hash=sample['ind_hash'], independent_rev_id=rev_id,
                    workspace_root=norm_ws,
                )
                db.commit()
                return {'accepted': True, 'hash': sample['ind_hash'][:12], 'scope': 'independent'}

            # Full-file acceptance (plain->plain, plain/unknown->valid, shared->none leave).
            if exp_marker != mstate or exp_scope != 'full' or exp_hash != sample['full_digest']:
                raise Conflict('磁盘文件内容或标记状态已变化，请刷新页面后再采纳。')
            if mstate == 'valid':
                rev_id, digest = self._record_revision_with_id(
                    db, team_id, 'agents', target, sample['text'], 'external', '采纳外部版本并纳入共享组', workspace_root=norm_ws,
                )
                self._set_baseline(
                    db, team_id, 'agents', target, digest,
                    baseline_kind='shared', shared_member=1,
                    independent_hash=sample['ind_hash'], independent_rev_id=rev_id,
                    workspace_root=norm_ws,
                )
                # Deliberately do NOT auto-create or overwrite agents_shared here (Workmap v5 §2.2/§4.2).
                db.commit()
                return {'accepted': True, 'hash': digest[:12], 'scope': 'full'}

            # mstate == 'none'
            left_shared = bool(b_row and b_row['shared_member'])
            note = '确认移除共享标记并退出共享组' if left_shared else '采纳外部修改版本'
            rev_id, digest = self._record_revision_with_id(
                db, team_id, 'agents', target, sample['text'], 'external', note, workspace_root=norm_ws,
            )
            self._set_baseline(
                db, team_id, 'agents', target, digest,
                baseline_kind='plain', shared_member=0,
                independent_hash=None, independent_rev_id=rev_id,
                workspace_root=norm_ws,
            )
            if left_shared:
                self._cleanup_orphaned_shared_baseline(db, team_id)
            db.commit()
            return {'accepted': True, 'hash': digest[:12], 'scope': 'full', 'left_shared': left_shared}

    def diff_shared_versions(self, team_id, left_hash, right_hash):
        if not isinstance(left_hash, str) or not isinstance(right_hash, str):
            raise ValueError('版本标识格式无效。')
        lh = left_hash.strip()
        rh = right_hash.strip()
        if lh != 'baseline' and not _SHA256_RE.match(lh):
            raise ValueError('左侧版本哈希格式无效。')
        if rh != 'baseline' and not _SHA256_RE.match(rh):
            raise ValueError('右侧版本哈希格式无效。')
        with self.store.connect() as db:
            team = self.store.teams.get(db, team_id)
            if not team or not team['workspace']:
                raise Conflict('该 Team 尚未配置工作区。')
            worktrees = discover_worktrees(team['workspace'])
            state = self._evaluate_team_agents_state(db, team, worktrees, use_cache=False, force_refresh=True)

        lookup = {}
        if state['shared_base_hash']:
            lookup['baseline'] = ('Hub 共享基线', state['shared_base_text'])
            lookup[state['shared_base_hash']] = ('Hub 共享基线', state['shared_base_text'])
        for v in state['versions']:
            lbl = f"{v['id']}（{'、'.join(v['worktree_labels'])}）"
            lookup[v['hash']] = (lbl, v['body'])
        if lh not in lookup or rh not in lookup:
            raise Conflict('所选共享版本已失效或磁盘已更新，请刷新后重试。')
        left_label, left_body = lookup[lh]
        right_label, right_body = lookup[rh]
        return {
            'left_label': left_label,
            'right_label': right_label,
            'diff': _build_inline_diff(left_body, right_body),
        }

    def _execute_agents_plan(self, db, team, workspace, norm_ws, planned, *,
                             commit_worktrees=None, commit_message='docs(agents): update AGENTS.md via Team Hub',
                             pre_commit_verify=None, after_db_fn=None, extra_commit_targets=None):
        """Unified compensable disk+DB executor with symlink re-verification and post-commit Git dual guards."""
        root = Path(workspace).resolve()
        team_id = team['id']
        disk_written = []
        written_rels = []
        expected_bytes_by_wt = {}
        expected_resolved_by_wt = {}
        unaccepted_ind_wts = set()

        try:
            for item in planned:
                wt_rel = item['worktree']
                label = wt_rel or '总工作区'
                raw_path = item['raw_path']
                expected_resolved = item['resolved_path']
                before_bytes = item['before_bytes']
                after_bytes = item['after_bytes']

                _verify_same_resolved(raw_path, expected_resolved, root, label)
                probe_now = _probe_agents_path(root, raw_path.parent)
                if before_bytes is None:
                    if probe_now['probe_state'] != 'deleted':
                        raise Conflict(f'工作树「{label}」在写入前已存在 AGENTS.md，已中止并回滚，请刷新后重试。')
                else:
                    if probe_now['probe_state'] != 'ok':
                        raise Conflict(f'工作树「{label}」的 AGENTS.md 在写入前状态变化（{probe_now["probe_state"]}），已中止并回滚。')
                    live_bytes = raw_path.read_bytes()
                    if live_bytes != before_bytes:
                        raise Conflict(f'工作树「{label}」的 AGENTS.md 在写入前已被外部修改，已中止并回滚，请刷新后重试。')

                write_file(raw_path, after_bytes)
                disk_written.append(item)
                written_rels.append(wt_rel)
                expected_bytes_by_wt[wt_rel] = after_bytes
                expected_resolved_by_wt[wt_rel] = expected_resolved

            if pre_commit_verify is not None:
                pre_commit_verify()

            for item in disk_written:
                wt_rel = item['worktree']
                before_bytes = item['before_bytes']
                prev_text = item['prev_text']
                new_text = item['new_text']
                if before_bytes is not None and item.get('archive_external', True):
                    self._archive_external_snapshot(db, team_id, 'agents', wt_rel, prev_text, workspace_root=norm_ws)
                rev_id, digest = self._record_revision_with_id(
                    db, team_id, 'agents', wt_rel, new_text,
                    item.get('rev_source', 'hub'), item.get('rev_note', '管理台保存'),
                    workspace_root=norm_ws,
                )
                b_spec = item['baseline_update'](rev_id, digest)
                if b_spec is not None:
                    self._set_baseline(
                        db, team_id, 'agents', wt_rel, b_spec['content_hash'],
                        baseline_kind=b_spec['baseline_kind'],
                        shared_member=b_spec['shared_member'],
                        independent_hash=b_spec['independent_hash'],
                        independent_rev_id=b_spec['independent_rev_id'],
                        workspace_root=norm_ws,
                    )
                    if b_spec.get('has_unaccepted_ind'):
                        unaccepted_ind_wts.add(wt_rel)

            if after_db_fn is not None:
                after_db_fn(db)
            db.commit()
        except Exception as exc:
            unrestored = []
            skipped_external = []
            for item in reversed(disk_written):
                wt_rel = item['worktree']
                raw_path = item['raw_path']
                expected_resolved = item['resolved_path']
                before_bytes = item['before_bytes']
                after_bytes = item['after_bytes']
                try:
                    cur_res = raw_path.resolve(strict=False)
                    if (not cur_res.is_relative_to(root)
                            or os.path.normcase(str(cur_res)) != os.path.normcase(str(expected_resolved))):
                        skipped_external.append(item)
                        continue
                    cur_probe = _probe_agents_path(root, raw_path.parent)
                    cur_bytes = raw_path.read_bytes() if cur_probe['probe_state'] == 'ok' else None
                    if cur_bytes == after_bytes:
                        write_file(raw_path, before_bytes)
                    else:
                        skipped_external.append(item)
                except OSError:
                    unrestored.append(item)
            try:
                db.rollback()
            except sqlite3.Error:
                pass
            if unrestored:
                persisted_partial = False
                try:
                    for item in reversed(unrestored):
                        wt_rel = item['worktree']
                        if item['before_bytes'] is not None:
                            self._archive_external_snapshot(
                                db, team_id, 'agents', wt_rel, item['prev_text'], workspace_root=norm_ws,
                            )
                        rev_id, digest = self._record_revision_with_id(
                            db, team_id, 'agents', wt_rel, item['new_text'], 'hub',
                            (item.get('rev_note') or '管理台保存') + '（部分失败后保留）',
                            workspace_root=norm_ws,
                        )
                        b_spec = item['baseline_update'](rev_id, digest)
                        if b_spec is not None:
                            self._set_baseline(
                                db, team_id, 'agents', wt_rel, b_spec['content_hash'],
                                baseline_kind=b_spec['baseline_kind'],
                                shared_member=b_spec['shared_member'],
                                independent_hash=b_spec['independent_hash'],
                                independent_rev_id=b_spec['independent_rev_id'],
                                workspace_root=norm_ws,
                            )
                    db.commit()
                    persisted_partial = True
                except Exception:
                    try:
                        db.rollback()
                    except sqlite3.Error:
                        pass
                if not persisted_partial:
                    labels = '、'.join((it['worktree'] or '总工作区') for it in reversed(unrestored))
                    raise Conflict(
                        f'同步写入或记录历史失败（{exc}），且以下工作区文件未能自动回滚，请手工核对：{labels}'
                    ) from exc
            if skipped_external:
                labels = '、'.join((it['worktree'] or '总工作区') for it in reversed(skipped_external))
                raise Conflict(
                    f'同步失败（{exc}），以下工作区文件因期间发生外部改动未执行回滚覆盖，请刷新核对：{labels}'
                ) from exc
            raise

        # Post-commit Git single-file commits with dual guard (independent unaccepted check + exact byte check).
        for wt_rel, meta in (extra_commit_targets or {}).items():
            expected_bytes_by_wt[wt_rel] = meta['expected_bytes']
            expected_resolved_by_wt[wt_rel] = meta['resolved_path']
            if meta.get('has_unaccepted_ind'):
                unaccepted_ind_wts.add(wt_rel)

        all_commit_candidates = list(dict.fromkeys(written_rels + list((extra_commit_targets or {}).keys())))
        commits = self._commit_selected_worktrees(
            team, root, all_commit_candidates, commit_worktrees,
            message=commit_message,
            expected_bytes_by_wt=expected_bytes_by_wt,
            expected_resolved_by_wt=expected_resolved_by_wt,
            unaccepted_ind_wts=unaccepted_ind_wts,
        )
        return written_rels, commits

    def accept_shared_external(self, team_id, mode, chosen_hash, expected_state, *, commit_worktrees=None, note=''):
        clean_mode = (mode or '').strip()
        if clean_mode not in ('accept_only', 'adopt_and_sync'):
            raise ValueError('不支持的共享外改采纳模式。')
        if not isinstance(chosen_hash, str) or not _SHA256_RE.match(chosen_hash.strip()):
            raise ValueError('选定的共享版本哈希格式无效。')
        chosen_hash = chosen_hash.strip()
        if not isinstance(expected_state, dict):
            raise Conflict('缺少共享规范当前状态快照，请刷新页面后重试。')
        if clean_mode == 'accept_only' and commit_worktrees:
            raise ValueError('仅采纳磁盘版模式不执行自动 Git 提交。')

        with self._write_lock, self.store.connect() as db:
            team = self.store.teams.get(db, team_id)
            if not team or not team['workspace']:
                raise Conflict('该 Team 尚未配置工作区。')
            workspace = team['workspace']
            norm_ws = _norm_workspace_root(workspace)
            root = Path(workspace).resolve()
            self._require_expected_workspace_root(expected_state.get('workspace_root'), norm_ws)

            worktrees = discover_worktrees(workspace)
            state = self._evaluate_team_agents_state(db, team, worktrees, use_cache=False, force_refresh=True, in_write_tx=True)

            if state['broken_members']:
                labels = '、'.join(m['label'] for m in state['broken_members'])
                raise Conflict(f'存在异常或待退组的共享成员（{labels}），请先到对应单树修复或确认退组后再采纳共享规范。')
            if not state['valid_members']:
                raise Conflict('当前工作区没有有效的共享规范成员，无法执行共享采纳。')

            live_expected = state['expected_shared_state']
            if (expected_state.get('baseline_hash', '') != live_expected['baseline_hash']
                    or expected_state.get('members') != live_expected['members']):
                raise Conflict('共享规范磁盘状态已变化，请刷新页面重新比对后再确认。')

            if clean_mode == 'accept_only':
                if len(state['versions']) != 1 or state['versions'][0]['hash'] != chosen_hash:
                    raise Conflict('共享规范已出现多个不同版本或目标版本已变化，请刷新页面重新比对。')

            chosen_body = None
            for v in state['versions']:
                if v['hash'] == chosen_hash:
                    chosen_body = v['body']
                    break
            if chosen_body is None and state['shared_base_hash'] == chosen_hash:
                chosen_body = state['shared_base_text']
            if chosen_body is None:
                raise Conflict('选定的共享版本已不在当前磁盘或基线中，请刷新后重试。')

            wt_set = {wt['relative'] for wt in worktrees}
            already_matching = []
            to_sync = []
            for rel, s in state['valid_members'].items():
                if s['shared_hash'] == chosen_hash:
                    already_matching.append((rel, s))
                else:
                    to_sync.append((rel, s))

            norm_commits = []
            for raw_c in (commit_worktrees or []):
                c_rel, _, _, _ = _canonical_worktree_target(workspace, raw_c, allowed_worktrees=wt_set)
                if c_rel not in norm_commits:
                    norm_commits.append(c_rel)
            if clean_mode == 'adopt_and_sync':
                self._require_git_identity_for_commit(team, list(state['valid_members'].keys()), norm_commits)

            # Prepare write plan ONLY for divergent to_sync members (never rewrite already_matching!).
            planned = []
            seen_phys = set()
            for rel, s in to_sync:
                label = rel or '总工作区'
                canon_rel, raw_path, resolved, phys_key = _canonical_worktree_target(workspace, rel, allowed_worktrees=wt_set)
                if phys_key in seen_phys:
                    continue
                seen_phys.add(phys_key)
                before_bytes = s['raw_bytes']
                prev_strict = _decode_utf8_strict(before_bytes, label)
                new_text = _replace_shared(prev_strict, chosen_body)
                if new_text is None:
                    raise Conflict(f'工作树「{label}」共享标记已变化，请刷新后重试。')
                after_bytes = new_text.encode('utf-8')
                b_row = state['baselines'].get(('agents', canon_rel))
                has_unacc_ind = bool(
                    b_row and (
                        b_row['baseline_kind'] == 'unknown'
                        or (b_row['baseline_kind'] == 'shared' and b_row['independent_hash'] and s['ind_hash'] != b_row['independent_hash'])
                        or b_row['baseline_kind'] == 'plain'
                    )
                )

                def make_baseline_cb(orig_row, ind_h_disk, unacc):
                    def _cb(rev_id, digest):
                        if orig_row and orig_row['baseline_kind'] == 'shared' and orig_row['independent_hash']:
                            keep_ind_h = orig_row['independent_hash']
                            keep_ind_rev = orig_row['independent_rev_id']
                            c_hash = orig_row['content_hash'] if unacc else digest
                            return {
                                'content_hash': c_hash,
                                'baseline_kind': 'shared',
                                'shared_member': 1,
                                'independent_hash': keep_ind_h,
                                'independent_rev_id': keep_ind_rev,
                                'has_unaccepted_ind': unacc,
                            }
                        if orig_row and orig_row['baseline_kind'] in ('plain', 'unknown'):
                            return {
                                'content_hash': orig_row['content_hash'],
                                'baseline_kind': orig_row['baseline_kind'],
                                'shared_member': 1,
                                'independent_hash': None,
                                'independent_rev_id': None,
                                'has_unaccepted_ind': True,
                            }
                        return {
                            'content_hash': digest,
                            'baseline_kind': 'shared',
                            'shared_member': 1,
                            'independent_hash': ind_h_disk,
                            'independent_rev_id': rev_id,
                            'has_unaccepted_ind': False,
                        }
                    return _cb

                planned.append({
                    'worktree': canon_rel,
                    'raw_path': raw_path,
                    'resolved_path': resolved,
                    'before_bytes': before_bytes,
                    'prev_text': prev_strict.replace('\r\n', '\n'),
                    'new_text': new_text.replace('\r\n', '\n'),
                    'after_bytes': after_bytes,
                    'rev_source': 'hub',
                    'rev_note': note or '采纳选定共享版本并同步',
                    'baseline_update': make_baseline_cb(b_row, s['ind_hash'], has_unacc_ind),
                })

            extra_commit_targets = {}
            for rel, s in already_matching:
                b_row = state['baselines'].get(('agents', rel))
                has_unacc_ind = bool(
                    b_row and (
                        b_row['baseline_kind'] == 'unknown'
                        or (b_row['baseline_kind'] == 'shared' and b_row['independent_hash'] and s['ind_hash'] != b_row['independent_hash'])
                        or b_row['baseline_kind'] == 'plain'
                    )
                )
                extra_commit_targets[rel] = {
                    'expected_bytes': s['raw_bytes'],
                    'resolved_path': s['resolved_path'],
                    'has_unaccepted_ind': has_unacc_ind,
                }

            expected_member_set = set(state['valid_members'].keys())
            resolved_anchors = {rel: s['resolved_path'] for rel, s in state['valid_members'].items()}

            def pre_commit_full_verify():
                cur_team = db.execute('SELECT workspace FROM teams WHERE id=? AND archived=0', (team_id,)).fetchone()
                if not cur_team or not cur_team['workspace'] or _norm_workspace_root(cur_team['workspace']) != norm_ws:
                    raise Conflict('提交前检测到 Team 工作区已变更或已归档，已中止并回滚。')
                live_wts = discover_worktrees(workspace)
                live_wt_by_rel = {w['relative']: w for w in live_wts}
                live_valid_set = set()
                for w in live_wts:
                    rel_w = w['relative']
                    s_now = _sample_agents_file(root, Path(w['path']))
                    if rel_w in expected_member_set:
                        if s_now['probe_state'] != 'ok' or s_now['marker_state'] != 'valid':
                            raise Conflict(f'提交前检测到工作树「{rel_w or "总工作区"}」状态变化（{s_now["marker_state"]}），已中止并回滚，请刷新重试。')
                        if os.path.normcase(str(s_now['resolved_path'])) != os.path.normcase(str(resolved_anchors[rel_w])):
                            raise Conflict(f'提交前检测到工作树「{rel_w or "总工作区"}」路径目标变化，已中止并回滚。')
                        if s_now['shared_hash'] != chosen_hash:
                            raise Conflict(f'提交前检测到工作树「{rel_w or "总工作区"}」共享内容已被并发修改，已中止并回滚，请刷新重试。')
                        live_valid_set.add(rel_w)
                    else:
                        if s_now['probe_state'] == 'ok' and s_now['marker_state'] == 'valid':
                            raise Conflict(f'提交前检测到新增共享工作树「{rel_w or "总工作区"}」，成员集合已变化，已中止并回滚，请刷新重试。')
                if live_valid_set != expected_member_set:
                    raise Conflict('提交前检测到共享成员集合已变化，已中止并回滚，请刷新重试。')
                for rel_m in expected_member_set:
                    if rel_m not in live_wt_by_rel:
                        raise Conflict('提交前检测到共享工作树已移除，已中止并回滚。')

            def after_db_fn(wdb):
                # For already_matching trees without unaccepted independent edits, sync content_hash & archive external revision cleanly.
                for rel, s in already_matching:
                    b_row = state['baselines'].get(('agents', rel))
                    if b_row and b_row['baseline_kind'] == 'shared' and b_row['independent_hash']:
                        if s['ind_hash'] == b_row['independent_hash']:
                            rev_id, digest = self._record_revision_with_id(
                                wdb, team_id, 'agents', rel, s['text'], 'external',
                                note or '采纳共享规范外部版本', workspace_root=norm_ws,
                            )
                            self._set_baseline(
                                wdb, team_id, 'agents', rel, digest,
                                baseline_kind='shared', shared_member=1,
                                independent_hash=b_row['independent_hash'],
                                independent_rev_id=b_row['independent_rev_id'] or rev_id,
                                workspace_root=norm_ws,
                            )
                self._set_shared_baseline(
                    wdb, team_id, chosen_body, norm_ws,
                    source='external' if clean_mode == 'accept_only' else 'hub',
                    note=note or ('采纳磁盘共享规范版本' if clean_mode == 'accept_only' else '采纳选定共享版本并同步全部共享树'),
                )

            written_rels, commits = self._execute_agents_plan(
                db, team, workspace, norm_ws, planned,
                commit_worktrees=(norm_commits if clean_mode == 'adopt_and_sync' else []),
                commit_message='docs(agents): adopt and sync shared AGENTS.md block via Team Hub',
                pre_commit_verify=pre_commit_full_verify,
                after_db_fn=after_db_fn,
                extra_commit_targets=(extra_commit_targets if clean_mode == 'adopt_and_sync' else None),
            )
            return {
                'accepted': True,
                'mode': clean_mode,
                'chosen_hash': chosen_hash,
                'synced': written_rels,
                'already_matching': [rel for rel, _ in already_matching],
                'commits': commits,
            }

    def save_doc(self, team_id, doc_key, content, *, worktree='', sync_worktrees=None,
                 sync_mode='shared_if_marked', content_scope='full', auto_commit=False, commit_worktrees=None,
                 note='', expected_workspace_root=None):
        spec = self._validate_doc_key(doc_key)
        if not isinstance(content, str):
            raise ValueError('文档正文必须为文本。')
        content_clean = content.replace('\r\n', '\n')
        if content_clean and not content_clean.endswith('\n'):
            content_clean += '\n'
        target = normalize_worktree(worktree or '') if doc_key == 'agents' else ''
        with self._write_lock, self.store.connect() as db:
            team = self.store.teams.get(db, team_id)
            if not team or not team['workspace']:
                raise Conflict('该 Team 尚未配置工作区。')
            workspace = team['workspace']
            norm_ws = _norm_workspace_root(workspace)
            root = Path(workspace).resolve()
            self._require_expected_workspace_root(expected_workspace_root, norm_ws)

            if doc_key != 'agents':
                path = _doc_path(workspace, doc_key, '')
                if path.is_file():
                    prev = path.read_text(encoding='utf-8', errors='replace')
                    b = db.execute('SELECT content_hash FROM doc_baselines WHERE team_id=? AND doc_key=? AND target=?',
                                   (team_id, doc_key, '')).fetchone()
                    if b and b['content_hash'] != sha256_text(prev):
                        self._record_revision(db, team_id, doc_key, '', prev, 'external', '覆盖前自动留存外部版本', workspace_root=norm_ws)
                write_file(path, content_clean.encode('utf-8'))
                rev_id, digest = self._record_revision_with_id(
                    db, team_id, doc_key, '', content_clean, 'hub', note or '管理台保存', workspace_root=norm_ws,
                )
                self._set_baseline(
                    db, team_id, doc_key, '', digest,
                    baseline_kind='plain', shared_member=0,
                    independent_hash=None, independent_rev_id=rev_id,
                    workspace_root=norm_ws,
                )
                if doc_key == 'team_rules':
                    db.execute('UPDATE roster SET role_revision=role_revision+1 WHERE team_id=?', (team_id,))
                else:
                    db.execute(
                        "UPDATE roster SET role_revision=role_revision+1 WHERE team_id=? AND (role=? OR role LIKE ? OR role LIKE ?)",
                        (team_id, doc_key, f'{doc_key}+%', f'%+{doc_key}'),
                    )
                db.commit()
                return {'saved': True, 'synced': [str(path)], 'commits': {}}

            # doc_key == 'agents'
            worktrees = discover_worktrees(workspace)
            wt_set = {wt['relative'] for wt in worktrees}
            state = self._evaluate_team_agents_state(db, team, worktrees, use_cache=False, force_refresh=True, in_write_tx=True)

            raw_syncs = [normalize_worktree(w or '') for w in (sync_worktrees or [])]
            extra_syncs = [w for w in dict.fromkeys(raw_syncs) if w != target]
            if extra_syncs:
                if content_scope == 'independent':
                    raise ValueError('独立区编辑不支持同步到其他工作树。')
                if sync_mode != 'shared_if_marked':
                    raise ValueError('同步其他工作树仅支持 shared_if_marked 模式。')

            if content_scope == 'independent':
                if SHARED_START in content_clean or SHARED_END in content_clean:
                    raise ValueError('独立区正文不得包含 <!-- SHARED-START --> 或 <!-- SHARED-END --> 标记。')
                src_sample = state['sampled'].get(target)
                if not src_sample or src_sample['probe_state'] != 'ok' or src_sample['marker_state'] != 'valid':
                    raise Conflict('当前工作树 AGENTS.md 不含有效共享标记或处于异常态，无法以独立区模式保存。')
                canon_rel, raw_path, resolved, _ = _canonical_worktree_target(workspace, target, allowed_worktrees=wt_set)
                prev_strict = _decode_utf8_strict(src_sample['raw_bytes'], canon_rel or '总工作区')
                new_text = _combine_independent_and_shared(content_clean, prev_strict)
                ind_hash_new = sha256_text(_extract_independent(new_text))
                norm_commits = [canon_rel] if (auto_commit and (commit_worktrees is None or canon_rel in [normalize_worktree(w or '') for w in commit_worktrees])) else []
                self._require_git_identity_for_commit(team, [canon_rel], norm_commits)

                def _ind_cb(rev_id, digest):
                    return {
                        'content_hash': digest,
                        'baseline_kind': 'shared',
                        'shared_member': 1,
                        'independent_hash': ind_hash_new,
                        'independent_rev_id': rev_id,
                        'has_unaccepted_ind': False,
                    }

                planned = [{
                    'worktree': canon_rel,
                    'raw_path': raw_path,
                    'resolved_path': resolved,
                    'before_bytes': src_sample['raw_bytes'],
                    'prev_text': prev_strict.replace('\r\n', '\n'),
                    'new_text': new_text,
                    'after_bytes': new_text.encode('utf-8'),
                    'rev_source': 'hub',
                    'rev_note': note or '管理台保存独立区',
                    'baseline_update': _ind_cb,
                }]
                written_rels, commits = self._execute_agents_plan(
                    db, team, workspace, norm_ws, planned,
                    commit_worktrees=norm_commits,
                    commit_message='docs(agents): update AGENTS.md via Team Hub',
                )
                return {'saved': True, 'synced': written_rels, 'commits': commits}

            # content_scope == 'full'
            src_marker = _inspect_shared_markers(content_clean)
            if src_marker['state'] == 'invalid':
                raise ValueError(f'保存的正文共享标记结构异常：{src_marker["reason"]}')
            if extra_syncs and src_marker['state'] != 'valid':
                raise Conflict('无共享标记的正文仅允许单树保存，不能向其他工作树同步。')

            all_targets = [target] + extra_syncs
            norm_commits = []
            if auto_commit:
                cand = all_targets if commit_worktrees is None else [normalize_worktree(w or '') for w in commit_worktrees]
                norm_commits = [w for w in dict.fromkeys(cand) if w in all_targets]
            self._require_git_identity_for_commit(team, all_targets, norm_commits)

            planned = []
            seen_phys = set()
            for wt_rel in all_targets:
                label = wt_rel or '总工作区'
                canon_rel, raw_path, resolved, phys_key = _canonical_worktree_target(workspace, wt_rel, allowed_worktrees=wt_set)
                if phys_key in seen_phys:
                    continue
                seen_phys.add(phys_key)
                s = state['sampled'].get(canon_rel)
                if not s or s['probe_state'] in ('unreadable', 'link_escape', 'symlink_readonly'):
                    raise Conflict(f'工作树「{label}」的 AGENTS.md 不可写（{s["error"] if s and s.get("error") else "不可读或符号链接"}），已中止保存。')
                b_row = state['baselines'].get(('agents', canon_rel))

                if canon_rel == target:
                    before_bytes = s['raw_bytes'] if s['probe_state'] == 'ok' else None
                    prev_text = s['text'] if s['probe_state'] == 'ok' else ''
                    new_text = content_clean
                    after_bytes = new_text.encode('utf-8')
                    new_mstate = src_marker['state']
                    new_ind_h = sha256_text(_extract_independent(new_text)) if new_mstate == 'valid' else None

                    def make_src_cb(ms, ih):
                        def _cb(rev_id, digest):
                            if ms == 'valid':
                                return {
                                    'content_hash': digest,
                                    'baseline_kind': 'shared',
                                    'shared_member': 1,
                                    'independent_hash': ih,
                                    'independent_rev_id': rev_id,
                                    'has_unaccepted_ind': False,
                                }
                            return {
                                'content_hash': digest,
                                'baseline_kind': 'plain',
                                'shared_member': 0,
                                'independent_hash': None,
                                'independent_rev_id': rev_id,
                                'has_unaccepted_ind': False,
                            }
                        return _cb

                    planned.append({
                        'worktree': canon_rel,
                        'raw_path': raw_path,
                        'resolved_path': resolved,
                        'before_bytes': before_bytes,
                        'prev_text': prev_text,
                        'new_text': new_text,
                        'after_bytes': after_bytes,
                        'rev_source': 'hub',
                        'rev_note': note or '管理台保存',
                        'baseline_update': make_src_cb(new_mstate, new_ind_h),
                    })
                else:
                    # Sync target: MUST be valid shared worktree; strictly replace ONLY shared block!
                    if s['probe_state'] != 'ok' or s['marker_state'] != 'valid':
                        raise Conflict(f'同步目标工作树「{label}」不含有效共享规范标记，已拒绝整文件覆写。')
                    prev_strict = _decode_utf8_strict(s['raw_bytes'], label)
                    new_text = _replace_shared(prev_strict, src_marker['body'])
                    if new_text is None:
                        raise Conflict(f'同步目标工作树「{label}」共享标记解析失败。')
                    has_unacc = bool(
                        b_row and (
                            b_row['baseline_kind'] == 'unknown'
                            or (b_row['baseline_kind'] == 'shared' and b_row['independent_hash'] and s['ind_hash'] != b_row['independent_hash'])
                            or b_row['baseline_kind'] == 'plain'
                        )
                    )

                    def make_sync_cb(orig_row, ind_h_disk, unacc):
                        def _cb(rev_id, digest):
                            if orig_row and orig_row['baseline_kind'] == 'shared' and orig_row['independent_hash']:
                                return {
                                    'content_hash': orig_row['content_hash'] if unacc else digest,
                                    'baseline_kind': 'shared',
                                    'shared_member': 1,
                                    'independent_hash': orig_row['independent_hash'],
                                    'independent_rev_id': orig_row['independent_rev_id'],
                                    'has_unaccepted_ind': unacc,
                                }
                            return {
                                'content_hash': orig_row['content_hash'] if orig_row else digest,
                                'baseline_kind': orig_row['baseline_kind'] if orig_row else 'shared',
                                'shared_member': 1,
                                'independent_hash': None if (orig_row and orig_row['baseline_kind'] in ('plain', 'unknown')) else ind_h_disk,
                                'independent_rev_id': None if (orig_row and orig_row['baseline_kind'] in ('plain', 'unknown')) else rev_id,
                                'has_unaccepted_ind': unacc,
                            }
                        return _cb

                    planned.append({
                        'worktree': canon_rel,
                        'raw_path': raw_path,
                        'resolved_path': resolved,
                        'before_bytes': s['raw_bytes'],
                        'prev_text': prev_strict.replace('\r\n', '\n'),
                        'new_text': new_text.replace('\r\n', '\n'),
                        'after_bytes': new_text.encode('utf-8'),
                        'rev_source': 'hub',
                        'rev_note': note or f'同步自 {target or "总工作区"}',
                        'baseline_update': make_sync_cb(b_row, s['ind_hash'], has_unacc),
                    })

            def after_db_fn(wdb):
                if src_marker['state'] == 'none':
                    self._cleanup_orphaned_shared_baseline(wdb, team_id)
                elif src_marker['state'] == 'valid':
                    self._maybe_advance_shared_baseline(wdb, team_id, workspace, norm_ws, source='hub', note=note or '管理台保存共享块')

            written_rels, commits = self._execute_agents_plan(
                db, team, workspace, norm_ws, planned,
                commit_worktrees=norm_commits,
                commit_message='docs(agents): update AGENTS.md via Team Hub',
                after_db_fn=after_db_fn,
            )
            return {'saved': True, 'synced': written_rels, 'commits': commits}

    def reset_default(self, team_id, doc_key, *, expected_workspace_root=None):
        spec = self._validate_doc_key(doc_key)
        if not spec['has_default']:
            raise Conflict('AGENTS.md 不设默认值，不支持恢复默认。')
        with self._write_lock, self.store.connect() as db:
            team = self.store.teams.get(db, team_id)
            if not team or not team['workspace']:
                raise Conflict('该 Team 尚未配置工作区。')
            norm_ws = _norm_workspace_root(team['workspace'])
            self._require_expected_workspace_root(expected_workspace_root, norm_ws)
            path = _doc_path(team['workspace'], doc_key, '')
            if path.is_file():
                prev = path.read_text(encoding='utf-8', errors='replace')
                self._record_revision(db, team_id, doc_key, '', prev, 'hub', '恢复默认前备份', workspace_root=norm_ws)
                path.unlink(missing_ok=True)
            default_text = _default_role_text(spec['filename'])
            digest = self._record_revision(db, team_id, doc_key, '', default_text, 'rollback', '恢复 Hub 默认模板', workspace_root=norm_ws)
            db.execute('DELETE FROM doc_baselines WHERE team_id=? AND doc_key=? AND target=?', (team_id, doc_key, ''))
            if doc_key == 'team_rules':
                db.execute('UPDATE roster SET role_revision=role_revision+1 WHERE team_id=?', (team_id,))
            else:
                db.execute(
                    "UPDATE roster SET role_revision=role_revision+1 WHERE team_id=? AND (role=? OR role LIKE ? OR role LIKE ?)",
                    (team_id, doc_key, f'{doc_key}+%', f'%+{doc_key}'),
                )
            db.commit()
            return {'reset': True, 'hash': digest[:12]}

    def rollback(self, team_id, rev_id, *, auto_commit=False, expected_workspace_root=None):
        rev = self.get_revision(team_id, rev_id)
        if rev['doc_key'] == SHARED_DOC_KEY:
            raise Conflict('共享规范历史不支持一键整组回档，请先预览并载入编辑器确认后再同步。')
        with self._write_lock, self.store.connect() as db:
            team = self.store.teams.get(db, team_id)
            if not team or not team['workspace']:
                raise Conflict('该 Team 尚未配置工作区。')
            workspace = team['workspace']
            norm_ws = _norm_workspace_root(workspace)
            self._require_expected_workspace_root(expected_workspace_root, norm_ws)
            if not rev.get('workspace_root') or rev['workspace_root'] != norm_ws:
                raise Conflict('该历史修订缺少工作区来源记录或属于其他工作区，禁止直接回档；请预览后手动载入编辑器保存。')

            if rev['doc_key'] != 'agents':
                pass
            else:
                rev_marker = _inspect_shared_markers(rev['content'])
                if rev_marker['state'] == 'invalid':
                    raise Conflict('该历史修订包含异常共享标记，禁止直接回档。')
                target = normalize_worktree(rev['target'] or '')
                worktrees = discover_worktrees(workspace)
                state = self._evaluate_team_agents_state(db, team, worktrees, use_cache=False, force_refresh=True)
                s = state['sampled'].get(target)
                if not s or s['probe_state'] in ('unreadable', 'link_escape', 'symlink_readonly'):
                    raise Conflict('当前工作树 AGENTS.md 不可读或为受限符号链接，无法回档。')
                # Dual valid -> independent-only rollback (preserves live shared block & agents_shared!).
                if rev_marker['state'] == 'valid' and s['probe_state'] == 'ok' and s['marker_state'] == 'valid':
                    ind_body = _extract_independent(rev['content'])
                    return self.save_doc(
                        team_id, 'agents', ind_body, worktree=target,
                        content_scope='independent', auto_commit=auto_commit,
                        note=f"回档独立区至历史版本 #{rev['id']}",
                        expected_workspace_root=norm_ws,
                    )

        return self.save_doc(
            team_id,
            rev['doc_key'],
            rev['content'],
            worktree=rev['target'],
            content_scope='full',
            auto_commit=auto_commit,
            note=f"回档至历史版本 #{rev['id']}",
            expected_workspace_root=expected_workspace_root,
        )

    def _archive_external_snapshot(self, db, team_id, doc_key, target, prev, *, workspace_root=''):
        b = db.execute(
            'SELECT content_hash FROM doc_baselines WHERE team_id=? AND doc_key=? AND target=?',
            (team_id, doc_key, target),
        ).fetchone()
        if b is None:
            self._record_revision(db, team_id, doc_key, target, prev, 'initial', '覆盖前自动留存原始版本', workspace_root=workspace_root)
        elif b['content_hash'] != sha256_text(prev):
            self._record_revision(db, team_id, doc_key, target, prev, 'external', '覆盖前自动留存外部版本', workspace_root=workspace_root)
        return prev

    def _archive_external_if_needed(self, db, team_id, doc_key, target, path, *, workspace_root=''):
        if not path.is_file():
            return ''
        prev = path.read_text(encoding='utf-8', errors='replace')
        return self._archive_external_snapshot(db, team_id, doc_key, target, prev, workspace_root=workspace_root)

    @staticmethod
    def _require_git_identity_for_commit(team, targets, commit_worktrees=None, *, auto_commit=False):
        if commit_worktrees is None:
            need_commit = bool(auto_commit and targets)
        else:
            need_commit = any(w in targets for w in commit_worktrees)
        if not need_commit:
            return
        if not (team['git_author_name'] or '').strip() or not (team['git_author_email'] or '').strip():
            raise Conflict('尚未配置 Team Git 提交身份，已拦截本次修改。请先到「工作区」页配置 Git 身份，或取消勾选提交后再试。')

    def _commit_selected_worktrees(self, team, workspace, target_worktrees, commit_worktrees, message, *,
                                   expected_bytes_by_wt=None, expected_resolved_by_wt=None, unaccepted_ind_wts=None):
        selected = [w for w in (commit_worktrees or []) if w in target_worktrees]
        if not selected:
            return {}
        author_name = team['git_author_name'] or ''
        author_email = team['git_author_email'] or ''
        if not author_name or not author_email:
            raise Conflict('尚未配置 Team Git 提交身份，无法自动提交。')
        root = Path(workspace).resolve()
        unacc = unaccepted_ind_wts or set()
        commits = {}
        for wt_rel in selected:
            key = wt_rel or '.'
            if wt_rel in unacc:
                commits[key] = {
                    'status': 'skipped',
                    'reason': '该工作树存在未采纳的独立区外部改动，已跳过自动提交以防混入未审阅变更',
                }
                continue
            wt_dir = (root / wt_rel) if wt_rel else root
            if expected_bytes_by_wt is not None and wt_rel in expected_bytes_by_wt:
                raw_path = wt_dir / 'AGENTS.md'
                exp_res = (expected_resolved_by_wt or {}).get(wt_rel)
                try:
                    cur_res = raw_path.resolve(strict=False)
                    if (not cur_res.is_relative_to(root)
                            or (exp_res is not None and os.path.normcase(str(cur_res)) != os.path.normcase(str(exp_res)))):
                        commits[key] = {'status': 'skipped', 'reason': '提交前检测到文件路径异常，已跳过自动提交'}
                        continue
                    cur_bytes = raw_path.read_bytes()
                    if cur_bytes != expected_bytes_by_wt[wt_rel]:
                        commits[key] = {'status': 'skipped', 'reason': '提交前检测到磁盘内容已再次变化，已跳过自动提交'}
                        continue
                except OSError:
                    commits[key] = {'status': 'skipped', 'reason': '提交前无法校验磁盘文件，已跳过自动提交'}
                    continue
            commits[key] = commit_agents_file(wt_dir, author_name, author_email, message=message)
        return commits

    def agents_overview(self, team_id):
        with self.store.connect() as db:
            team = self.store.teams.get(db, team_id)
            if not team or not team['workspace']:
                raise Conflict('该 Team 尚未配置工作区。')
            workspace = Path(team['workspace']).resolve()
            worktrees = discover_worktrees(workspace)
            state = self._evaluate_team_agents_state(db, team, worktrees, use_cache=False, force_refresh=True, in_write_tx=True)
            shared_revisions = [dict(row) for row in db.execute(
                '''SELECT id,source,note,content_hash,created_at,length(content) AS size,workspace_root
                   FROM doc_revisions WHERE team_id=? AND doc_key=? AND target=''
                   ORDER BY id DESC LIMIT 30''',
                (team_id, SHARED_DOC_KEY),
            )]

        items = []
        shared_bodies = {}
        all_sections = []
        for wt in worktrees:
            rel = wt['relative']
            s = state['sampled'][rel]
            exists = s['probe_state'] == 'ok'
            text = s['text'] if exists else ''
            group = _classify_worktree(wt, text) if exists else ('root' if wt['is_root'] else 'standalone')
            has_shared = bool(exists and s['marker_state'] == 'valid')
            sections = s['sections'] if exists else []
            for sec in sections:
                if sec not in all_sections:
                    all_sections.append(sec)
            if group == 'shared' and has_shared:
                shared_bodies[rel] = (s['shared_hash'], s['shared_body'])
            items.append({
                'relative': rel,
                'label': '总工作区' if wt['is_root'] else rel,
                'branch': wt['branch'],
                'is_root': wt['is_root'],
                'exists': exists,
                'probe_state': s['probe_state'],
                'group': group,
                'group_label': GROUP_LABELS[group],
                'has_shared': has_shared,
                'shared_marker_state': s['marker_state'],
                'shared_marker_error': s['marker_error'],
                'shared_hash': s['shared_hash'][:12] if has_shared else '',
                'shared_hash_full': s['shared_hash'] if has_shared else '',
                'sections': sections,
                'shared_status': 'na',
                'drift_diff': '',
            })

        canonical_wt, canonical_hash_full, canonical_shared = self._elect_canonical_shared(shared_bodies)
        canonical_hash = canonical_hash_full[:12] if canonical_hash_full else ''
        canonical_label = ('总工作区' if canonical_wt == '' else canonical_wt) if shared_bodies else ''

        synced_count = 0
        drifted_count = 0
        for item in items:
            if item['group'] != 'shared':
                continue
            if item['shared_hash_full'] == canonical_hash_full:
                item['shared_status'] = 'synced'
                synced_count += 1
            else:
                item['shared_status'] = 'drifted'
                drifted_count += 1
                body = shared_bodies[item['relative']][1]
                diff_lines = list(difflib.unified_diff(
                    canonical_shared.splitlines(),
                    body.splitlines(),
                    fromfile=f'{canonical_label} (基准共享块)',
                    tofile=f'{item["label"]} (当前共享块)',
                    lineterm='',
                    n=2,
                ))
                item['drift_diff'] = '\n'.join(diff_lines[:80])
                item['drift_inline'] = _build_inline_diff(canonical_shared, body)

        external_obj = None
        if state['valid_members'] or state['broken_members']:
            external_obj = {
                'has_external_change': state['has_shared_external'],
                'baseline_hash': state['shared_base_hash'],
                'baseline_short_hash': state['shared_base_hash'][:12] if state['shared_base_hash'] else '',
                'baseline_text': state['shared_base_text'],
                'version_count': len(state['versions']),
                'versions': state['versions'],
                'broken_members': state['broken_members'],
                'expected_state': state['expected_shared_state'],
            }

        return {
            'workspace_root': state['workspace_root'],
            'worktrees': items,
            'all_sections': all_sections,
            'shared_revisions': shared_revisions,
            'shared_group': {
                'count': synced_count + drifted_count,
                'synced_count': synced_count,
                'drifted_count': drifted_count,
                'canonical_worktree': canonical_wt,
                'canonical_label': canonical_label,
                'canonical_hash': canonical_hash,
                'canonical_shared': canonical_shared,
                'external': external_obj,
            },
        }

    def save_shared_block(self, team_id, shared_content, target_worktrees, commit_worktrees=None, note='',
                          insert_targets=None, expected_workspace_root=None):
        if not isinstance(shared_content, str) or not shared_content.strip():
            raise ValueError('共享块正文不能为空。')
        shared_clean = shared_content.replace('\r\n', '\n').strip()
        if SHARED_START in shared_clean or SHARED_END in shared_clean:
            raise ValueError('共享规范正文无需包含 <!-- SHARED-START --> 或 <!-- SHARED-END --> 标记，保存时会自动包裹。')

        raw_replace = list(target_worktrees or [])
        raw_insert = list(insert_targets or [])
        if not raw_replace and not raw_insert:
            raise ValueError('请至少选择一个目标工作树。')

        with self._write_lock, self.store.connect() as db:
            team = self.store.teams.get(db, team_id)
            if not team or not team['workspace']:
                raise Conflict('该 Team 尚未配置工作区。')
            workspace = team['workspace']
            norm_ws = _norm_workspace_root(workspace)
            self._require_expected_workspace_root(expected_workspace_root, norm_ws)

            worktrees = discover_worktrees(workspace)
            wt_set = {wt['relative'] for wt in worktrees}
            state = self._evaluate_team_agents_state(db, team, worktrees, use_cache=False, force_refresh=True, in_write_tx=True)

            # Empty group guard: 0 valid shared trees blocks replace writes; pure insert allowed ONLY when 0 broken_members!
            if not state['valid_members']:
                if raw_replace:
                    raise Conflict('当前没有有效的共享工作树，无法更新共享块。')
                if state['broken_members']:
                    labels = '、'.join(m['label'] for m in state['broken_members'])
                    raise Conflict(f'存在尚未处理或退组的原共享成员（{labels}），请先到单树修复或确认退组后再新建共享区。')

            replace_entries = []
            replace_keys = set()
            for raw_wt in raw_replace:
                canon_rel, p, resolved, key = _canonical_worktree_target(workspace, raw_wt, allowed_worktrees=wt_set)
                if key in replace_keys:
                    continue
                replace_keys.add(key)
                replace_entries.append((canon_rel, p, resolved))

            insert_entries = []
            insert_keys = set()
            for raw_item in raw_insert:
                if not isinstance(raw_item, dict):
                    raise ValueError('插入目标格式无效。')
                canon_rel, p, resolved, key = _canonical_worktree_target(workspace, raw_item.get('worktree', ''), allowed_worktrees=wt_set)
                if key in replace_keys or key in insert_keys:
                    raise ValueError(f'工作树「{canon_rel or "总工作区"}」在同步目标中重复出现。')
                insert_keys.add(key)
                pos = (raw_item.get('position') or 'end').strip()
                if pos not in ('start', 'end', 'before_section', 'after_section'):
                    raise ValueError('不支持的共享区插入位置。')
                insert_entries.append({
                    'worktree': canon_rel,
                    'path': p,
                    'resolved': resolved,
                    'position': pos,
                    'section_heading': (raw_item.get('section_heading') or '').strip(),
                })

            all_targets = [wt for wt, _, _ in replace_entries] + [s['worktree'] for s in insert_entries]
            norm_commits = []
            for raw_c in (commit_worktrees or []):
                c_rel, _, _, _ = _canonical_worktree_target(workspace, raw_c, allowed_worktrees=wt_set)
                if c_rel not in norm_commits:
                    norm_commits.append(c_rel)
            self._require_git_identity_for_commit(team, all_targets, norm_commits)

            planned = []
            for wt_rel, raw_path, resolved in replace_entries:
                label = wt_rel or '总工作区'
                s = state['sampled'].get(wt_rel)
                if not s or s['probe_state'] == 'deleted':
                    raise Conflict(f'工作树「{label}」不存在 AGENTS.md。')
                if s['probe_state'] in ('unreadable', 'link_escape', 'symlink_readonly'):
                    raise Conflict(f'工作树「{label}」的 AGENTS.md 不可写（{s["error"] or s["probe_state"]}）。')
                if s['marker_state'] == 'invalid':
                    raise Conflict(
                        f'工作树「{label}」的共享规范标记结构异常（{s["marker_error"]}），已拦截同步以防破坏正文，请先手工修复标记。'
                    )
                if s['marker_state'] != 'valid':
                    raise Conflict(f'工作树「{label}」不含 <!-- SHARED-START --> 标记，已跳过以防覆盖独立规范。')
                prev_strict = _decode_utf8_strict(s['raw_bytes'], label)
                new_text = _replace_shared(prev_strict, shared_clean)
                b_row = state['baselines'].get(('agents', wt_rel))
                has_unacc = bool(
                    b_row and (
                        b_row['baseline_kind'] == 'unknown'
                        or (b_row['baseline_kind'] == 'shared' and b_row['independent_hash'] and s['ind_hash'] != b_row['independent_hash'])
                        or b_row['baseline_kind'] == 'plain'
                    )
                )

                def make_rep_cb(orig_row, ind_h_disk, unacc):
                    def _cb(rev_id, digest):
                        if orig_row and orig_row['baseline_kind'] == 'shared' and orig_row['independent_hash']:
                            return {
                                'content_hash': orig_row['content_hash'] if unacc else digest,
                                'baseline_kind': 'shared',
                                'shared_member': 1,
                                'independent_hash': orig_row['independent_hash'],
                                'independent_rev_id': orig_row['independent_rev_id'],
                                'has_unaccepted_ind': unacc,
                            }
                        if orig_row and orig_row['baseline_kind'] in ('plain', 'unknown'):
                            return {
                                'content_hash': orig_row['content_hash'],
                                'baseline_kind': orig_row['baseline_kind'],
                                'shared_member': 1,
                                'independent_hash': None,
                                'independent_rev_id': None,
                                'has_unaccepted_ind': True,
                            }
                        return {
                            'content_hash': digest,
                            'baseline_kind': 'shared',
                            'shared_member': 1,
                            'independent_hash': ind_h_disk,
                            'independent_rev_id': rev_id,
                            'has_unaccepted_ind': False,
                        }
                    return _cb

                planned.append({
                    'worktree': wt_rel,
                    'raw_path': raw_path,
                    'resolved_path': resolved,
                    'before_bytes': s['raw_bytes'],
                    'prev_text': prev_strict.replace('\r\n', '\n'),
                    'new_text': new_text.replace('\r\n', '\n'),
                    'after_bytes': new_text.encode('utf-8'),
                    'rev_source': 'hub',
                    'rev_note': note or '共享块批量同步',
                    'baseline_update': make_rep_cb(b_row, s['ind_hash'], has_unacc),
                    'is_insert': False,
                })

            for spec in insert_entries:
                wt_rel = spec['worktree']
                raw_path = spec['path']
                resolved = spec['resolved']
                label = wt_rel or '总工作区'
                if not raw_path.parent.is_dir():
                    raise Conflict(f'工作树「{label}」目录不存在。')
                s = state['sampled'].get(wt_rel)
                if not s or s['probe_state'] in ('unreadable', 'link_escape', 'symlink_readonly'):
                    raise Conflict(f'工作树「{label}」的 AGENTS.md 不可写（{s["error"] if s and s.get("error") else "不可读或符号链接"}）。')
                b_row = state['baselines'].get(('agents', wt_rel))
                if b_row and b_row['baseline_kind'] == 'unknown':
                    raise Conflict(f'工作树「{label}」存在待确认的旧基线，请先到单树确认外部改动后再插入共享规范。')
                if s['probe_state'] == 'ok':
                    if s['marker_state'] == 'valid':
                        raise Conflict(f'工作树「{label}」已包含共享规范标记，请刷新后重试。')
                    if s['marker_state'] == 'invalid':
                        raise Conflict(
                            f'工作树「{label}」存在异常的共享规范标记（{s["marker_error"]}），已拦截插入以防破坏正文，请先手工修复。'
                        )
                    before_bytes = s['raw_bytes']
                    prev_strict = _decode_utf8_strict(before_bytes, label)
                    prev_norm = prev_strict.replace('\r\n', '\n')
                else:
                    before_bytes = None
                    prev_norm = ''

                new_text = _insert_shared_block(
                    prev_norm, shared_clean,
                    position=spec['position'],
                    section_heading=spec['section_heading'],
                )
                if new_text is None:
                    heading = spec['section_heading'] or '(未指定)'
                    raise Conflict(f'工作树「{label}」未找到小节「## {heading}」，请刷新后重选插入位置。')

                # Derive independent baseline from existing plain baseline (NOT unaccepted disk!) if it existed!
                prior_plain_ind_h = None
                prior_plain_rev_id = None
                has_unacc_plain = False
                if b_row and b_row['baseline_kind'] == 'plain':
                    old_rev = db.execute(
                        '''SELECT id, content FROM doc_revisions
                           WHERE team_id=? AND doc_key='agents' AND target=? AND content_hash=?
                           ORDER BY id DESC LIMIT 1''',
                        (team_id, wt_rel, b_row['content_hash']),
                    ).fetchone()
                    if old_rev is not None:
                        prior_plain_ind_h = sha256_text(_extract_independent(old_rev['content']))
                        prior_plain_rev_id = old_rev['id']
                        has_unacc_plain = sha256_text(_extract_independent(new_text)) != prior_plain_ind_h

                new_ind_h = sha256_text(_extract_independent(new_text))

                def make_ins_cb(p_ind_h, p_rev_id, unacc, n_ind_h):
                    def _cb(rev_id, digest):
                        if p_ind_h is not None:
                            return {
                                'content_hash': digest,
                                'baseline_kind': 'shared',
                                'shared_member': 1,
                                'independent_hash': p_ind_h,
                                'independent_rev_id': p_rev_id,
                                'has_unaccepted_ind': unacc,
                            }
                        return {
                            'content_hash': digest,
                            'baseline_kind': 'shared',
                            'shared_member': 1,
                            'independent_hash': n_ind_h,
                            'independent_rev_id': rev_id,
                            'has_unaccepted_ind': False,
                        }
                    return _cb

                planned.append({
                    'worktree': wt_rel,
                    'raw_path': raw_path,
                    'resolved_path': resolved,
                    'before_bytes': before_bytes,
                    'prev_text': prev_norm,
                    'new_text': new_text,
                    'after_bytes': new_text.encode('utf-8'),
                    'rev_source': 'hub',
                    'rev_note': note or '插入共享规范块',
                    'baseline_update': make_ins_cb(prior_plain_ind_h, prior_plain_rev_id, has_unacc_plain, new_ind_h),
                    'is_insert': True,
                })

            inserted_rels = [it['worktree'] for it in planned if it.get('is_insert')]

            def after_db_fn(wdb):
                # Advance agents_shared ONLY if ALL known shared members now converge to shared_clean and 0 broken!
                self._maybe_advance_shared_baseline(
                    wdb, team_id, workspace, norm_ws,
                    source='hub',
                    note=note or ('创建共享规范块' if (inserted_rels and not replace_entries) else '共享块批量同步'),
                )

            commit_msg = (
                'docs(agents): add shared AGENTS.md block via Team Hub'
                if inserted_rels and not replace_entries
                else 'docs(agents): sync shared AGENTS.md block via Team Hub'
            )
            written_rels, commits = self._execute_agents_plan(
                db, team, workspace, norm_ws, planned,
                commit_worktrees=norm_commits,
                commit_message=commit_msg,
                after_db_fn=after_db_fn,
            )
            return {'saved': True, 'synced': written_rels, 'inserted': inserted_rels, 'commits': commits}

    def find_similar_clauses(self, team_id, query, min_score=0.55, source_worktree=None):
        q = (query or '').strip()
        if len(_normalize_plain(q)) < 3:
            raise ValueError('请先选中或输入至少 3 个有效字符的约束文本。')
        threshold = max(0.25, min(0.98, float(min_score)))
        with self.store.connect() as db:
            team = self.store.teams.get(db, team_id)
            if not team or not team['workspace']:
                raise Conflict('该 Team 尚未配置工作区。')
            workspace = Path(team['workspace']).resolve()
            worktrees = discover_worktrees(workspace)

        matches = []
        for wt in worktrees:
            sample = _sample_agents_file(workspace, Path(wt['path']))
            if sample['probe_state'] != 'ok':
                continue
            text = sample['text']
            group = _classify_worktree(wt, text)
            units = _extract_clause_units(text)
            best_by_line = {}
            for u in units:
                score = _clause_similarity(q, u['text'])
                if score < threshold:
                    continue
                prev = best_by_line.get(u['line_no'])
                if prev is None:
                    best_by_line[u['line_no']] = (score, u)
                else:
                    prev_score, prev_u = prev
                    if u['kind'] == 'line' and prev_u['kind'] == 'sentence' and score >= prev_score - 0.04:
                        best_by_line[u['line_no']] = (score, u)
                    elif score > prev_score + (0.04 if prev_u['kind'] == 'line' else 0.0):
                        best_by_line[u['line_no']] = (score, u)

            for score, u in best_by_line.values():
                matches.append({
                    'id': f"{wt['relative']}:{u['start_offset']}:{u['end_offset']}",
                    'worktree': wt['relative'],
                    'worktree_label': '总工作区' if wt['is_root'] else wt['relative'],
                    'branch': wt['branch'],
                    'group': group,
                    'group_label': GROUP_LABELS[group],
                    'zone': u['zone'],
                    'line_no': u['line_no'],
                    'kind': u['kind'],
                    'start_offset': u['start_offset'],
                    'end_offset': u['end_offset'],
                    'text': u['text'],
                    'score': score,
                    'recommended': score >= 0.70,
                    'is_source': (source_worktree is not None and wt['relative'] == source_worktree),
                    'diff_segments': _diff_segments(q, u['text']),
                })

        matches.sort(key=lambda m: (-m['score'], m['worktree'], m['line_no']))
        return {'query': q, 'min_score': threshold, 'matches': matches}

    @staticmethod
    def _assert_batch_marker_invariants(before_text, after_text, spans, label):
        before_info = _inspect_shared_markers(before_text)
        after_info = _inspect_shared_markers(after_text)
        if after_info['state'] != before_info['state'] or after_info['state'] == 'invalid':
            raise Conflict(f'工作树「{label}」的批量修改破坏或改变了共享规范标记边界，已拦截。')
        if before_info['state'] != 'valid':
            return False, False
        marker_spans = _shared_marker_char_spans(before_text)
        if not marker_spans:
            raise Conflict(f'工作树「{label}」的共享标记定位失败。')
        (s_start, s_end), (e_start, e_end) = marker_spans
        touched_shared = False
        touched_ind = False
        for sp in spans:
            st, en = sp['start'], sp['end']
            if not (en <= s_start or st >= s_end) or not (en <= e_start or st >= e_end):
                raise Conflict(f'工作树「{label}」的批量修改命中共享标记行，已拦截。')
            if st >= s_end and en <= e_start:
                touched_shared = True
            else:
                touched_ind = True
        if touched_shared and not touched_ind:
            if _extract_independent(after_text) != _extract_independent(before_text):
                raise Conflict(f'工作树「{label}」的共享区批量修改意外影响了独立区边界，已拦截。')
        if touched_ind and not touched_shared:
            if after_info['body'] != before_info['body']:
                raise Conflict(f'工作树「{label}」的独立区批量修改意外影响了共享区边界，已拦截。')
        return touched_shared, touched_ind

    def _make_batch_baseline_cb(self, orig_row, pre_ind_h, post_ind_h, before_mstate):
        def _cb(rev_id, digest):
            if before_mstate == 'valid':
                if orig_row and orig_row['baseline_kind'] == 'shared' and orig_row['independent_hash']:
                    had_unacc = pre_ind_h != orig_row['independent_hash']
                    ind_changed = post_ind_h != pre_ind_h
                    if ind_changed and not had_unacc:
                        return {
                            'content_hash': digest,
                            'baseline_kind': 'shared',
                            'shared_member': 1,
                            'independent_hash': post_ind_h,
                            'independent_rev_id': rev_id,
                            'has_unaccepted_ind': False,
                        }
                    return {
                        'content_hash': orig_row['content_hash'] if had_unacc else digest,
                        'baseline_kind': 'shared',
                        'shared_member': 1,
                        'independent_hash': orig_row['independent_hash'],
                        'independent_rev_id': orig_row['independent_rev_id'],
                        'has_unaccepted_ind': had_unacc,
                    }
                if orig_row and orig_row['baseline_kind'] in ('plain', 'unknown'):
                    return {
                        'content_hash': orig_row['content_hash'],
                        'baseline_kind': orig_row['baseline_kind'],
                        'shared_member': 1,
                        'independent_hash': None,
                        'independent_rev_id': None,
                        'has_unaccepted_ind': True,
                    }
                return {
                    'content_hash': digest,
                    'baseline_kind': 'shared',
                    'shared_member': 1,
                    'independent_hash': post_ind_h,
                    'independent_rev_id': rev_id,
                    'has_unaccepted_ind': False,
                }
            # plain file
            if orig_row and orig_row['baseline_kind'] == 'unknown':
                return {
                    'content_hash': orig_row['content_hash'],
                    'baseline_kind': 'unknown',
                    'shared_member': 0,
                    'independent_hash': None,
                    'independent_rev_id': None,
                    'has_unaccepted_ind': True,
                }
            return {
                'content_hash': digest,
                'baseline_kind': 'plain',
                'shared_member': 0,
                'independent_hash': None,
                'independent_rev_id': rev_id,
                'has_unaccepted_ind': False,
            }
        return _cb

    def batch_remove_clauses(self, team_id, items, commit_worktrees=None, note='', expected_workspace_root=None):
        if not isinstance(items, list) or not items:
            raise ValueError('请至少选择一条要移除的约束。')
        by_wt = {}
        for item in items:
            wt_rel = normalize_worktree(item.get('worktree', '') or '')
            by_wt.setdefault(wt_rel, []).append({
                'start': int(item['start_offset']),
                'end': int(item['end_offset']),
                'expected': item.get('expected_text', ''),
            })

        with self._write_lock, self.store.connect() as db:
            team = self.store.teams.get(db, team_id)
            if not team or not team['workspace']:
                raise Conflict('该 Team 尚未配置工作区。')
            workspace = team['workspace']
            norm_ws = _norm_workspace_root(workspace)
            self._require_expected_workspace_root(expected_workspace_root, norm_ws)

            worktrees = discover_worktrees(workspace)
            wt_set = {wt['relative'] for wt in worktrees}
            state = self._evaluate_team_agents_state(db, team, worktrees, use_cache=False, force_refresh=True, in_write_tx=True)

            norm_commits = []
            for raw_c in (commit_worktrees or []):
                c_rel, _, _, _ = _canonical_worktree_target(workspace, raw_c, allowed_worktrees=wt_set)
                if c_rel not in norm_commits:
                    norm_commits.append(c_rel)
            self._require_git_identity_for_commit(team, list(by_wt.keys()), norm_commits)

            planned = []
            seen_phys = set()
            removed_count = 0
            any_shared_touched = False
            for wt_rel, spans in by_wt.items():
                label = wt_rel or '总工作区'
                canon_rel, raw_path, resolved, phys_key = _canonical_worktree_target(workspace, wt_rel, allowed_worktrees=wt_set)
                if phys_key in seen_phys:
                    continue
                seen_phys.add(phys_key)
                s = state['sampled'].get(canon_rel)
                if not s or s['probe_state'] != 'ok':
                    raise Conflict(f'工作树「{label}」不存在可写的 AGENTS.md。')
                if s['marker_state'] == 'invalid':
                    raise Conflict(f'工作树「{label}」共享标记结构异常，禁止批量修改。')
                prev_strict = _decode_utf8_strict(s['raw_bytes'], label)
                text_norm = prev_strict.replace('\r\n', '\n')
                spans_sorted = sorted(spans, key=lambda sp: sp['start'], reverse=True)
                last_start = len(text_norm) + 1
                for sp in spans_sorted:
                    st_i, en_i = sp['start'], sp['end']
                    if st_i < 0 or en_i <= st_i or en_i > len(text_norm) or en_i > last_start:
                        raise Conflict(f'工作树「{label}」的目标区间无效或重叠，请重新检索后再试。')
                    if sp['expected'] and text_norm[st_i:en_i] != sp['expected']:
                        raise Conflict(f'工作树「{label}」的 AGENTS.md 内容已变化，请重新检索。')
                    last_start = st_i

                new_text = text_norm
                for sp in spans_sorted:
                    st_i, en_i = sp['start'], sp['end']
                    line_start = new_text.rfind('\n', 0, st_i) + 1
                    line_end = new_text.find('\n', en_i)
                    if line_end == -1:
                        line_end = len(new_text)
                    rem_line = (new_text[line_start:st_i] + new_text[en_i:line_end]).strip()
                    if not rem_line or re.match(r'^(?:[-*+]|\d+[.)])$', rem_line):
                        cut_end = line_end + 1 if line_end < len(new_text) else line_end
                        new_text = new_text[:line_start] + new_text[cut_end:]
                    else:
                        new_text = new_text[:st_i] + new_text[en_i:]
                    removed_count += 1
                new_text = re.sub(r'\n{3,}', '\n\n', new_text).strip() + '\n'

                t_shared, _ = self._assert_batch_marker_invariants(text_norm, new_text, spans_sorted, label)
                any_shared_touched = any_shared_touched or t_shared
                b_row = state['baselines'].get(('agents', canon_rel))
                pre_ind_h = s['ind_hash']
                post_ind_h = sha256_text(_extract_independent(new_text)) if s['marker_state'] == 'valid' else None

                planned.append({
                    'worktree': canon_rel,
                    'raw_path': raw_path,
                    'resolved_path': resolved,
                    'before_bytes': s['raw_bytes'],
                    'prev_text': text_norm,
                    'new_text': new_text,
                    'after_bytes': new_text.encode('utf-8'),
                    'rev_source': 'hub',
                    'rev_note': note or '跨工作树批量移除约束',
                    'baseline_update': self._make_batch_baseline_cb(b_row, pre_ind_h, post_ind_h, s['marker_state']),
                })

            def after_db_fn(wdb):
                if any_shared_touched:
                    self._maybe_advance_shared_baseline(wdb, team_id, workspace, norm_ws, source='hub', note=note or '批量移除共享约束')

            written_rels, commits = self._execute_agents_plan(
                db, team, workspace, norm_ws, planned,
                commit_worktrees=norm_commits,
                commit_message='docs(agents): remove matched constraint via Team Hub',
                after_db_fn=after_db_fn,
            )
            return {'removed_count': removed_count, 'updated_worktrees': written_rels, 'commits': commits}

    def batch_replace_clauses(self, team_id, items, replacement, commit_worktrees=None, note='', expected_workspace_root=None):
        if not isinstance(items, list) or not items:
            raise ValueError('请至少选择一条要替换的约束。')
        if not isinstance(replacement, str) or not replacement.strip():
            raise ValueError('请输入替换后的新正文。')
        rep_clean = replacement.replace('\r\n', '\n').strip()
        if SHARED_START in rep_clean or SHARED_END in rep_clean:
            raise ValueError('替换正文不得包含 <!-- SHARED-START --> 或 <!-- SHARED-END --> 标记。')
        by_wt = {}
        for item in items:
            wt_rel = normalize_worktree(item.get('worktree', '') or '')
            by_wt.setdefault(wt_rel, []).append({
                'start': int(item['start_offset']),
                'end': int(item['end_offset']),
                'expected': item.get('expected_text', ''),
            })

        with self._write_lock, self.store.connect() as db:
            team = self.store.teams.get(db, team_id)
            if not team or not team['workspace']:
                raise Conflict('该 Team 尚未配置工作区。')
            workspace = team['workspace']
            norm_ws = _norm_workspace_root(workspace)
            self._require_expected_workspace_root(expected_workspace_root, norm_ws)

            worktrees = discover_worktrees(workspace)
            wt_set = {wt['relative'] for wt in worktrees}
            state = self._evaluate_team_agents_state(db, team, worktrees, use_cache=False, force_refresh=True, in_write_tx=True)

            norm_commits = []
            for raw_c in (commit_worktrees or []):
                c_rel, _, _, _ = _canonical_worktree_target(workspace, raw_c, allowed_worktrees=wt_set)
                if c_rel not in norm_commits:
                    norm_commits.append(c_rel)
            self._require_git_identity_for_commit(team, list(by_wt.keys()), norm_commits)

            planned = []
            seen_phys = set()
            replaced_count = 0
            any_shared_touched = False
            for wt_rel, spans in by_wt.items():
                label = wt_rel or '总工作区'
                canon_rel, raw_path, resolved, phys_key = _canonical_worktree_target(workspace, wt_rel, allowed_worktrees=wt_set)
                if phys_key in seen_phys:
                    continue
                seen_phys.add(phys_key)
                s = state['sampled'].get(canon_rel)
                if not s or s['probe_state'] != 'ok':
                    raise Conflict(f'工作树「{label}」不存在可写的 AGENTS.md。')
                if s['marker_state'] == 'invalid':
                    raise Conflict(f'工作树「{label}」共享标记结构异常，禁止批量修改。')
                prev_strict = _decode_utf8_strict(s['raw_bytes'], label)
                text_norm = prev_strict.replace('\r\n', '\n')
                spans_sorted = sorted(spans, key=lambda sp: sp['start'], reverse=True)
                last_start = len(text_norm) + 1
                for sp in spans_sorted:
                    st_i, en_i = sp['start'], sp['end']
                    if st_i < 0 or en_i <= st_i or en_i > len(text_norm) or en_i > last_start:
                        raise Conflict(f'工作树「{label}」的目标区间无效或重叠，请重新检索后再试。')
                    if sp['expected'] and text_norm[st_i:en_i] != sp['expected']:
                        raise Conflict(f'工作树「{label}」的 AGENTS.md 内容已变化，请重新检索。')
                    last_start = st_i

                new_text = text_norm
                for sp in spans_sorted:
                    st_i, en_i = sp['start'], sp['end']
                    new_text = new_text[:st_i] + rep_clean + new_text[en_i:]
                    replaced_count += 1
                new_text = re.sub(r'\n{3,}', '\n\n', new_text).strip() + '\n'

                t_shared, _ = self._assert_batch_marker_invariants(text_norm, new_text, spans_sorted, label)
                any_shared_touched = any_shared_touched or t_shared
                b_row = state['baselines'].get(('agents', canon_rel))
                pre_ind_h = s['ind_hash']
                post_ind_h = sha256_text(_extract_independent(new_text)) if s['marker_state'] == 'valid' else None

                planned.append({
                    'worktree': canon_rel,
                    'raw_path': raw_path,
                    'resolved_path': resolved,
                    'before_bytes': s['raw_bytes'],
                    'prev_text': text_norm,
                    'new_text': new_text,
                    'after_bytes': new_text.encode('utf-8'),
                    'rev_source': 'hub',
                    'rev_note': note or '跨工作树批量替换约束',
                    'baseline_update': self._make_batch_baseline_cb(b_row, pre_ind_h, post_ind_h, s['marker_state']),
                })

            def after_db_fn(wdb):
                if any_shared_touched:
                    self._maybe_advance_shared_baseline(wdb, team_id, workspace, norm_ws, source='hub', note=note or '批量替换共享约束')

            written_rels, commits = self._execute_agents_plan(
                db, team, workspace, norm_ws, planned,
                commit_worktrees=norm_commits,
                commit_message='docs(agents): replace matched constraint via Team Hub',
                after_db_fn=after_db_fn,
            )
            return {'replaced_count': replaced_count, 'updated_worktrees': written_rels, 'commits': commits}

    def preview_batch_append(self, team_id, text, worktrees, position='before_shared', section_heading=''):
        addition = (text or '').strip()
        if not addition:
            raise ValueError('请输入要添加的约束文本。')
        targets = list(dict.fromkeys(worktrees or []))
        if not targets:
            raise ValueError('请至少选择一个目标工作树。')
        with self.store.connect() as db:
            team = self.store.teams.get(db, team_id)
            if not team or not team['workspace']:
                raise Conflict('该 Team 尚未配置工作区。')
            workspace = Path(team['workspace']).resolve()
            all_wts = {wt['relative']: wt for wt in discover_worktrees(workspace)}

        previews = []
        for wt_rel in targets:
            wt = all_wts.get(wt_rel)
            if not wt:
                continue
            sample = _sample_agents_file(workspace, Path(wt['path']))
            exists = sample['probe_state'] == 'ok'
            existing = sample['text'] if exists else ''
            group = _classify_worktree(wt, existing) if exists else ('root' if wt['is_root'] else 'standalone')
            best_score = 0.0
            best_unit = None
            if exists:
                for u in _extract_clause_units(existing):
                    sc = _clause_similarity(addition, u['text'])
                    if sc > best_score:
                        best_score = sc
                        best_unit = u
            duplicate = best_score >= 0.78
            _, resolved_label = _insert_text_at_position(existing, addition, position, section_heading)
            previews.append({
                'worktree': wt_rel,
                'worktree_label': '总工作区' if wt['is_root'] else wt_rel,
                'branch': wt['branch'],
                'group': group,
                'group_label': GROUP_LABELS[group],
                'exists': exists,
                'resolved_position': resolved_label,
                'duplicate': duplicate,
                'duplicate_score': best_score if duplicate else 0.0,
                'duplicate_line': best_unit['line_no'] if (duplicate and best_unit) else 0,
                'duplicate_text': best_unit['text'] if (duplicate and best_unit) else '',
                'default_apply': not duplicate,
            })
        return {'previews': previews}

    def batch_append(self, team_id, text, worktrees, position='before_shared', section_heading='',
                     commit_worktrees=None, note='', expected_workspace_root=None):
        addition = (text or '').strip()
        if not addition:
            raise ValueError('请输入要添加的约束文本。')
        if SHARED_START in addition or SHARED_END in addition:
            raise ValueError('批量添加正文不得包含 <!-- SHARED-START --> 或 <!-- SHARED-END --> 标记。')
        targets = [normalize_worktree(w or '') for w in dict.fromkeys(worktrees or [])]
        if not targets:
            raise ValueError('请至少选择一个要写入的工作树。')
        with self._write_lock, self.store.connect() as db:
            team = self.store.teams.get(db, team_id)
            if not team or not team['workspace']:
                raise Conflict('该 Team 尚未配置工作区。')
            workspace = team['workspace']
            norm_ws = _norm_workspace_root(workspace)
            self._require_expected_workspace_root(expected_workspace_root, norm_ws)

            all_wts = discover_worktrees(workspace)
            wt_set = {wt['relative'] for wt in all_wts}
            state = self._evaluate_team_agents_state(db, team, all_wts, use_cache=False, force_refresh=True, in_write_tx=True)

            norm_commits = []
            for raw_c in (commit_worktrees or []):
                c_rel, _, _, _ = _canonical_worktree_target(workspace, raw_c, allowed_worktrees=wt_set)
                if c_rel not in norm_commits:
                    norm_commits.append(c_rel)
            self._require_git_identity_for_commit(team, targets, norm_commits)

            planned = []
            seen_phys = set()
            any_shared_touched = False
            for wt_rel in targets:
                label = wt_rel or '总工作区'
                canon_rel, raw_path, resolved, phys_key = _canonical_worktree_target(workspace, wt_rel, allowed_worktrees=wt_set)
                if phys_key in seen_phys:
                    continue
                seen_phys.add(phys_key)
                s = state['sampled'].get(canon_rel)
                if not s or s['probe_state'] in ('unreadable', 'link_escape', 'symlink_readonly'):
                    raise Conflict(f'工作树「{label}」的 AGENTS.md 不可写（{s["error"] if s and s.get("error") else "不可读或符号链接"}）。')
                if s['probe_state'] == 'ok' and s['marker_state'] == 'invalid':
                    raise Conflict(f'工作树「{label}」共享标记结构异常，禁止批量添加。')
                if s['probe_state'] == 'ok':
                    before_bytes = s['raw_bytes']
                    prev_norm = _decode_utf8_strict(before_bytes, label).replace('\r\n', '\n')
                    before_mstate = s['marker_state']
                else:
                    before_bytes = None
                    prev_norm = ''
                    before_mstate = 'none'

                new_text, _ = _insert_text_at_position(prev_norm, addition, position, section_heading)
                after_info = _inspect_shared_markers(new_text)
                if after_info['state'] != before_mstate or after_info['state'] == 'invalid':
                    raise Conflict(f'工作树「{label}」的批量添加破坏了共享标记边界，已拦截。')
                if before_mstate == 'valid' and after_info['body'] != s['shared_body']:
                    any_shared_touched = True
                b_row = state['baselines'].get(('agents', canon_rel))
                pre_ind_h = s['ind_hash'] if before_mstate == 'valid' else None
                post_ind_h = sha256_text(_extract_independent(new_text)) if before_mstate == 'valid' else None

                planned.append({
                    'worktree': canon_rel,
                    'raw_path': raw_path,
                    'resolved_path': resolved,
                    'before_bytes': before_bytes,
                    'prev_text': prev_norm,
                    'new_text': new_text,
                    'after_bytes': new_text.encode('utf-8'),
                    'rev_source': 'hub',
                    'rev_note': note or '跨工作树批量添加约束',
                    'baseline_update': self._make_batch_baseline_cb(b_row, pre_ind_h, post_ind_h, before_mstate),
                })

            def after_db_fn(wdb):
                if any_shared_touched:
                    self._maybe_advance_shared_baseline(wdb, team_id, workspace, norm_ws, source='hub', note=note or '批量添加共享约束')

            written_rels, commits = self._execute_agents_plan(
                db, team, workspace, norm_ws, planned,
                commit_worktrees=norm_commits,
                commit_message='docs(agents): append constraint via Team Hub',
                after_db_fn=after_db_fn,
            )
            return {'updated_worktrees': written_rels, 'commits': commits}

    @staticmethod
    def _row_to_worktree_view(row):
        if row is None:
            return {
                'mode': 'none',
                'status_file': '',
                'records_dirs': [],
                'doc_links': [],
                'configured': False,
            }
        try:
            records_dirs = json.loads(row['records_dirs'] or '[]')
        except ValueError:
            records_dirs = []
        try:
            doc_links = json.loads(row['doc_links'] or '[]')
        except ValueError:
            doc_links = []
        try:
            return normalize_view_config({
                'mode': row['mode'],
                'status_file': row['status_file'],
                'records_dirs': records_dirs,
                'doc_links': doc_links,
            })
        except ValueError:
            return {
                'mode': 'none',
                'status_file': '',
                'records_dirs': [],
                'doc_links': [],
                'configured': False,
            }

    def worktree_views_map(self, db, team_id):
        rows = db.execute(
            'SELECT worktree, mode, status_file, records_dirs, doc_links FROM worktree_views WHERE team_id=?',
            (team_id,),
        ).fetchall()
        return {row['worktree']: self._row_to_worktree_view(row) for row in rows}

    def get_worktree_view(self, db, team_id, worktree=''):
        norm_wt = normalize_worktree(worktree or '')
        row = db.execute(
            'SELECT worktree, mode, status_file, records_dirs, doc_links FROM worktree_views WHERE team_id=? AND worktree=?',
            (team_id, norm_wt),
        ).fetchone()
        return self._row_to_worktree_view(row)

    def save_worktree_view(self, team_id, worktree, config, copy_to=None):
        norm_wt = normalize_worktree(worktree or '')
        view = normalize_view_config(config)
        extra_targets = []
        if copy_to is not None:
            if not isinstance(copy_to, list):
                raise ValueError('复制目标工作树列表格式无效。')
            for raw in copy_to:
                wt_rel = normalize_worktree(raw or '')
                if wt_rel != norm_wt and wt_rel not in extra_targets:
                    extra_targets.append(wt_rel)

        with self._write_lock, self.store.connect() as db:
            team = self.store.teams.get(db, team_id)
            if not team:
                raise Conflict('该 Team 不可用。')
            if is_non_structured(team):
                raise Conflict('无分工或单人 Team 不管理工作树文档映射。')
            if not team['workspace']:
                raise Conflict('该 Team 尚未配置工作区。')
            root = Path(team['workspace']).resolve()
            all_targets = [norm_wt] + extra_targets
            for target_wt in all_targets:
                wt_dir = (root / target_wt).resolve() if target_wt else root
                if not wt_dir.is_relative_to(root) or not wt_dir.is_dir():
                    raise Conflict(f'工作树「{target_wt or "总工作区"}」路径无效或不存在。')

            now = time.time()
            records_json = json.dumps(view['records_dirs'], ensure_ascii=False)
            links_json = json.dumps(view['doc_links'], ensure_ascii=False)
            for target_wt in all_targets:
                if not view['configured']:
                    db.execute('DELETE FROM worktree_views WHERE team_id=? AND worktree=?', (team_id, target_wt))
                else:
                    db.execute(
                        '''INSERT INTO worktree_views (team_id, worktree, mode, status_file, records_dirs, doc_links, updated_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?)
                           ON CONFLICT(team_id, worktree) DO UPDATE SET
                               mode=excluded.mode,
                               status_file=excluded.status_file,
                               records_dirs=excluded.records_dirs,
                               doc_links=excluded.doc_links,
                               updated_at=excluded.updated_at''',
                        (team_id, target_wt, view['mode'], view['status_file'], records_json, links_json, now),
                    )
            db.commit()
            return {'worktree': norm_wt, 'view': view, 'copied': extra_targets}

    def reset_worktree_view(self, team_id, worktree=''):
        norm_wt = normalize_worktree(worktree or '')
        with self._write_lock, self.store.connect() as db:
            team = self.store.teams.get(db, team_id)
            if not team:
                raise Conflict('该 Team 不可用。')
            if is_non_structured(team):
                raise Conflict('无分工或单人 Team 不管理工作树文档映射。')
            db.execute('DELETE FROM worktree_views WHERE team_id=? AND worktree=?', (team_id, norm_wt))
            db.commit()
            return {'worktree': norm_wt, 'view': self._row_to_worktree_view(None)}

    def get_worktree_overview(self, team_id, worktree='', *, sort='mtime', read_target=None, commit_sha=None):
        norm_wt = normalize_worktree(worktree or '')
        with self.store.connect() as db:
            team = self.store.teams.get(db, team_id)
            if not team:
                raise Conflict('该 Team 不可用。')
            if is_non_structured(team):
                raise Conflict('无分工或单人 Team 不支持工作树概览。')
            workspace = team['workspace']
            view = self.get_worktree_view(db, team_id, norm_wt)
        return inspect_worktree_overview(
            workspace, norm_wt, view, sort=sort, read_target=read_target, commit_sha=commit_sha,
        )
