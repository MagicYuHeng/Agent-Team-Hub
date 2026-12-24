"""Git identity detection, safe single-file AGENTS.md commit, and read-only worktree overview."""

from datetime import datetime, timezone
import json
import os
import re
import subprocess
from pathlib import Path

from server.config_utils import NO_WINDOW
from teams import Conflict

WORKTREE_VIEW_MODES = ('none', 'status_only', 'status_and_records')
SKIP_RECORD_DIRS = {'.git', 'node_modules', '__pycache__', '.venv', 'venv', '.team-hub'}
RECORD_EXTENSIONS = {'.md', '.markdown', '.txt'}
MAX_PREVIEW_BYTES = 65536
MAX_RECORD_ENTRIES = 50
MAX_RECORD_DEPTH = 6
MAX_CONFIG_ITEMS = 12
GENTLE_META_KEYS = ('status', 'updated_at', 'date', 'branch')
IN_PROGRESS_MARKERS = ('MERGE_HEAD', 'REBASE_HEAD', 'CHERRY_PICK_HEAD', 'REVERT_HEAD', 'rebase-merge', 'rebase-apply')


def detect_git_identity(workspace):
    result = {'gh': None, 'git': None}
    try:
        proc = subprocess.run(
            ['gh', 'api', 'user', '--jq', '{name: (.name // .login), login: .login, id: .id, email: .email}'],
            capture_output=True, text=True, encoding='utf-8', timeout=5, creationflags=NO_WINDOW,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            data = json.loads(proc.stdout.strip())
            login = data.get('login') or ''
            uid = data.get('id')
            name = (data.get('name') or login).strip()
            email = (data.get('email') or (f'{uid}+{login}@users.noreply.github.com' if uid and login else '')).strip()
            if name and email:
                result['gh'] = {'name': name, 'email': email, 'login': login}
    except (OSError, ValueError, subprocess.SubprocessError):
        pass

    if workspace and Path(workspace).is_dir():
        try:
            n = subprocess.run(['git', '-C', str(workspace), 'config', 'user.name'],
                               capture_output=True, text=True, encoding='utf-8', timeout=3, creationflags=NO_WINDOW)
            e = subprocess.run(['git', '-C', str(workspace), 'config', 'user.email'],
                               capture_output=True, text=True, encoding='utf-8', timeout=3, creationflags=NO_WINDOW)
            if n.returncode == 0 and e.returncode == 0 and n.stdout.strip() and e.stdout.strip():
                result['git'] = {'name': n.stdout.strip(), 'email': e.stdout.strip()}
        except (OSError, subprocess.SubprocessError):
            pass
    return result


def _git_dir(wt_path):
    proc = subprocess.run(
        ['git', '-C', str(wt_path), 'rev-parse', '--path-format=absolute', '--git-dir'],
        capture_output=True, text=True, encoding='utf-8', timeout=4, creationflags=NO_WINDOW,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    return Path(proc.stdout.strip())


def commit_agents_file(wt_path, author_name, author_email, message='docs(agents): update AGENTS.md via Team Hub'):
    wt = Path(wt_path).resolve()
    gdir = _git_dir(wt)
    if not gdir:
        return {'status': 'skipped', 'reason': '非 Git 工作树'}
    in_progress = ('MERGE_HEAD', 'REBASE_HEAD', 'CHERRY_PICK_HEAD', 'REVERT_HEAD', 'rebase-merge', 'rebase-apply')
    for marker in in_progress:
        if (gdir / marker).exists():
            return {'status': 'skipped', 'reason': f'存在进行中的 Git 操作（{marker}）'}

    # Ensure AGENTS.md is tracked and modified without unmerged conflict.
    tracked = subprocess.run(['git', '-C', str(wt), 'ls-files', '--error-unmatch', 'AGENTS.md'],
                             capture_output=True, text=True, encoding='utf-8', timeout=4, creationflags=NO_WINDOW)
    if tracked.returncode != 0:
        return {'status': 'skipped', 'reason': 'AGENTS.md 未被 Git 跟踪'}
    unmerged = subprocess.run(['git', '-C', str(wt), 'ls-files', '--unmerged', '--', 'AGENTS.md'],
                              capture_output=True, text=True, encoding='utf-8', timeout=4, creationflags=NO_WINDOW)
    if unmerged.stdout.strip():
        return {'status': 'skipped', 'reason': 'AGENTS.md 存在未解决的合并冲突'}
    staged_agents = subprocess.run(['git', '-C', str(wt), 'diff', '--cached', '--name-only', '--', 'AGENTS.md'],
                                   capture_output=True, text=True, encoding='utf-8', timeout=4, creationflags=NO_WINDOW)
    if staged_agents.stdout.strip():
        return {'status': 'skipped', 'reason': '暂存区已有未提交的 AGENTS.md 改动，避免覆盖'}
    diff = subprocess.run(['git', '-C', str(wt), 'diff', '--name-only', '--', 'AGENTS.md'],
                          capture_output=True, text=True, encoding='utf-8', timeout=4, creationflags=NO_WINDOW)
    if not diff.stdout.strip():
        return {'status': 'unchanged', 'reason': 'AGENTS.md 相对 HEAD 无变更'}

    author = f'{author_name} <{author_email}>'
    commit = subprocess.run(
        ['git', '-C', str(wt), '-c', f'user.name={author_name}', '-c', f'user.email={author_email}',
         'commit', f'--author={author}', '--only', '-m', message, '--', 'AGENTS.md'],
        capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=15, creationflags=NO_WINDOW,
    )
    if commit.returncode != 0:
        detail = (commit.stderr or commit.stdout or 'git commit 失败').strip()
        return {'status': 'failed', 'reason': detail[:240]}
    sha = subprocess.run(['git', '-C', str(wt), 'rev-parse', '--short=7', 'HEAD'],
                         capture_output=True, text=True, encoding='utf-8', timeout=4, creationflags=NO_WINDOW).stdout.strip()
    return {'status': 'committed', 'commit': sha}


def normalize_relative_path(value, label='相对路径'):
    if not isinstance(value, str):
        raise ValueError(f'{label}必须为字符串。')
    raw = value.strip()
    if not raw or len(raw) > 240 or not raw.isprintable():
        raise ValueError(f'{label}不能为空，且长度不能超过 240 个可见字符。')
    norm = raw.replace('\\', '/')
    if norm.startswith('/') or ':' in norm:
        raise ValueError(f'{label}必须是工作树内的相对路径。')
    parts = [part for part in norm.split('/') if part]
    while parts and parts[0] == '.':
        parts.pop(0)
    if not parts or any(part in ('.', '..') for part in parts):
        raise ValueError(f'{label}包含非法路径段。')
    if any(part.casefold() == '.git' for part in parts):
        raise ValueError(f'{label}不能指向 .git 内部目录。')
    return '/'.join(parts)


def _normalize_labeled_paths(items, *, label='路径项', max_items=MAX_CONFIG_ITEMS):
    if items is None:
        return []
    if not isinstance(items, list):
        raise ValueError(f'{label}必须为列表。')
    out = []
    seen = set()
    for raw in items:
        if isinstance(raw, str):
            text = raw.strip()
            if not text:
                continue
            if '|' in text:
                lbl, rel = text.split('|', 1)
                lbl = lbl.strip()
                rel = rel.strip()
            else:
                lbl, rel = '', text
        elif isinstance(raw, dict):
            lbl = str(raw.get('label', '') or '').strip()
            rel = raw.get('path', '')
        else:
            raise ValueError(f'{label}格式不正确。')
        if lbl and (len(lbl) > 48 or not lbl.isprintable()):
            raise ValueError(f'{label}标签长度不能超过 48 个可见字符。')
        clean_path = normalize_relative_path(rel, label)
        if clean_path in seen:
            continue
        seen.add(clean_path)
        out.append({'label': lbl or Path(clean_path).name, 'path': clean_path})
        if len(out) > max_items:
            raise ValueError(f'{label}最多配置 {max_items} 项。')
    return out


def normalize_view_config(raw):
    data = raw if isinstance(raw, dict) else {}
    mode = str(data.get('mode') or 'none').strip()
    if mode not in WORKTREE_VIEW_MODES:
        raise ValueError('不支持的工作树视图模式。')
    doc_links = _normalize_labeled_paths(data.get('doc_links'), label='规则与文档入口')
    raw_status = str(data.get('status_file') or '').strip()
    if mode == 'none':
        status_file = ''
        records_dirs = []
    elif mode == 'status_only':
        if not raw_status:
            raise ValueError('单进度文件模式必须填写进度文件相对路径。')
        status_file = normalize_relative_path(raw_status, '进度文件')
        records_dirs = []
    else:
        status_file = normalize_relative_path(raw_status, '进度文件') if raw_status else ''
        records_dirs = _normalize_labeled_paths(data.get('records_dirs'), label='记录目录')
        if not records_dirs:
            raise ValueError('进度 + 记录目录模式至少需要填写一个记录目录。')
    return {
        'mode': mode,
        'status_file': status_file,
        'records_dirs': records_dirs,
        'doc_links': doc_links,
        'configured': bool(mode != 'none' or doc_links),
    }


def _resolve_confined_path(base_dir, rel_path, label='相对路径'):
    base = Path(base_dir).resolve()
    clean = normalize_relative_path(rel_path, label)
    candidate = (base / clean).resolve()
    if candidate == base or not candidate.is_relative_to(base):
        raise Conflict(f'{label}超出当前工作树允许范围。')
    rel_parts = candidate.relative_to(base).parts
    if any(part.casefold() == '.git' for part in rel_parts):
        raise Conflict(f'{label}不能指向 .git 内部目录。')
    return candidate


def _format_mtime(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _extract_gentle_meta(text):
    title = ''
    meta = {}
    lines = text.splitlines()
    start_idx = 0
    has_frontmatter = False
    if lines and lines[0].strip() == '---':
        end_idx = -1
        for i in range(1, min(len(lines), 30)):
            if lines[i].strip() == '---':
                end_idx = i
                break
        if end_idx > 0:
            has_frontmatter = True
            for line in lines[1:end_idx]:
                m = re.match(r'^([a-z_]+):\s*(.+)$', line.strip())
                if m and m.group(1) in GENTLE_META_KEYS:
                    meta[m.group(1)] = m.group(2).strip().strip('"\'')
            start_idx = end_idx + 1
    non_empty = 0
    for line in lines[start_idx:start_idx + 25]:
        s = line.strip()
        if not s:
            continue
        non_empty += 1
        if not title and s.startswith('# '):
            title = s[2:].strip()
        elif not has_frontmatter:
            m = re.match(r'^([a-z_]+):\s*(.+)$', s)
            if m and m.group(1) in GENTLE_META_KEYS and m.group(1) not in meta:
                meta[m.group(1)] = m.group(2).strip()
        if non_empty >= 12 and title:
            break
    return title, meta


def _read_text_preview(path, max_bytes=MAX_PREVIEW_BYTES):
    st = path.stat()
    with path.open('rb') as fp:
        raw = fp.read(max_bytes + 1)
    truncated = len(raw) > max_bytes
    if truncated:
        raw = raw[:max_bytes]
    if b'\x00' in raw[:4096]:
        return {
            'exists': True,
            'binary': True,
            'size': st.st_size,
            'updated_at': _format_mtime(st.st_mtime),
            'title': path.stem,
            'meta': {},
            'truncated': False,
            'content': '',
        }
    text = raw.decode('utf-8', errors='replace').replace('\r\n', '\n')
    title, meta = _extract_gentle_meta(text)
    return {
        'exists': True,
        'binary': False,
        'size': st.st_size,
        'updated_at': _format_mtime(st.st_mtime),
        'title': title or path.stem,
        'meta': meta,
        'truncated': truncated,
        'content': text,
    }


def _read_quick_title(path):
    try:
        with path.open('rb') as fp:
            raw = fp.read(2048)
    except OSError:
        return path.stem
    if b'\x00' in raw:
        return path.stem
    text = raw.decode('utf-8', errors='replace')
    title, _ = _extract_gentle_meta(text)
    return title or path.stem


def _git_ro_cmd(wt, *args):
    """Build a read-only git command that avoids index lock/refresh writes and fsmonitor helpers."""
    return [
        'git',
        '--no-optional-locks',
        '-c', 'core.fsmonitor=false',
        '-c', 'core.untrackedCache=false',
        '-c', 'core.pager=cat',
        '-C', str(wt),
        *args,
    ]


def inspect_worktree_git(wt_path, commit_limit=15, commit_sha=None):
    wt = Path(wt_path).resolve()
    gdir = _git_dir(wt)
    if not gdir:
        return {
            'is_git': False,
            'branch': '',
            'head': '',
            'dirty': False,
            'modified_count': 0,
            'untracked_count': 0,
            'dirty_preview': [],
            'in_progress': [],
            'commits': [],
            'selected_commit': None,
        }

    branch = ''
    head = ''
    try:
        bproc = subprocess.run(
            _git_ro_cmd(wt, 'rev-parse', '--abbrev-ref', 'HEAD'),
            capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=4, creationflags=NO_WINDOW,
        )
        if bproc.returncode == 0 and bproc.stdout.strip():
            branch = bproc.stdout.strip()
        else:
            sproc = subprocess.run(
                _git_ro_cmd(wt, 'symbolic-ref', '--short', 'HEAD'),
                capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=4, creationflags=NO_WINDOW,
            )
            if sproc.returncode == 0 and sproc.stdout.strip():
                branch = sproc.stdout.strip()
        hproc = subprocess.run(
            _git_ro_cmd(wt, 'rev-parse', '--short=8', 'HEAD'),
            capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=4, creationflags=NO_WINDOW,
        )
        if hproc.returncode == 0:
            head = hproc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass

    modified_count = 0
    untracked_count = 0
    dirty_preview = []
    try:
        st_proc = subprocess.run(
            _git_ro_cmd(wt, 'status', '--porcelain=v1', '-uall'),
            capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=4, creationflags=NO_WINDOW,
        )
        if st_proc.returncode == 0:
            for line in st_proc.stdout.splitlines():
                if len(line) < 4:
                    continue
                code = line[:2]
                entry = line[3:]
                if code == '??':
                    untracked_count += 1
                else:
                    modified_count += 1
                if len(dirty_preview) < 20:
                    dirty_preview.append({'status': code.strip() or 'M', 'path': entry})
    except (OSError, subprocess.SubprocessError):
        pass

    in_progress = [marker for marker in IN_PROGRESS_MARKERS if (gdir / marker).exists()]

    commits = []
    try:
        limit = max(1, min(int(commit_limit), 50))
        lproc = subprocess.run(
            _git_ro_cmd(wt, 'log', f'-n{limit}', '--format=%H%x1f%h%x1f%an%x1f%aI%x1f%s'),
            capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=4, creationflags=NO_WINDOW,
        )
        if lproc.returncode == 0:
            for line in lproc.stdout.splitlines():
                parts = line.split('\x1f')
                if len(parts) == 5:
                    commits.append({
                        'sha': parts[0],
                        'short_sha': parts[1],
                        'author': parts[2],
                        'date': parts[3],
                        'subject': parts[4],
                    })
    except (OSError, ValueError, subprocess.SubprocessError):
        pass

    selected_commit = None
    if commit_sha is not None:
        if not isinstance(commit_sha, str) or not re.fullmatch(r'[0-9a-fA-F]{4,40}', commit_sha.strip()):
            raise ValueError('提交哈希格式无效。')
        clean_sha = commit_sha.strip()
        try:
            cproc = subprocess.run(
                [
                    'git', '--no-optional-locks',
                    '-c', 'core.fsmonitor=false',
                    '-c', 'core.untrackedCache=false',
                    '-c', 'core.pager=cat',
                    '-c', 'diff.external=',
                    '-C', str(wt),
                    'show', '--stat', '--no-ext-diff', '--no-textconv', '--format=fuller', clean_sha,
                ],
                capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=5, creationflags=NO_WINDOW,
            )
            if cproc.returncode != 0:
                raise Conflict('未找到指定的 Git 提交。')
            selected_commit = {
                'sha': clean_sha,
                'detail': cproc.stdout[:30000],
            }
        except (OSError, subprocess.SubprocessError) as exc:
            raise Conflict(f'读取提交详情失败：{exc}') from exc

    return {
        'is_git': True,
        'branch': branch,
        'head': head,
        'dirty': bool(modified_count or untracked_count),
        'modified_count': modified_count,
        'untracked_count': untracked_count,
        'dirty_preview': dirty_preview,
        'in_progress': in_progress,
        'commits': commits,
        'selected_commit': selected_commit,
    }


def _scan_record_dir(dir_path, *, sort='mtime', max_entries=MAX_RECORD_ENTRIES):
    resolved_dir = dir_path.resolve()
    collected = []
    base_depth = len(resolved_dir.parts)
    for cur_root, dirnames, filenames in os.walk(resolved_dir, followlinks=False):
        cur_path = Path(cur_root)
        depth = len(cur_path.parts) - base_depth
        if depth >= MAX_RECORD_DEPTH:
            dirnames[:] = []
        else:
            dirnames[:] = [
                d for d in dirnames
                if d not in SKIP_RECORD_DIRS and not (cur_path / d).is_symlink()
            ]
        for fname in filenames:
            p = cur_path / fname
            if p.suffix.lower() not in RECORD_EXTENSIONS:
                continue
            try:
                rp = p.resolve()
                if not rp.is_relative_to(resolved_dir) or not rp.is_file():
                    continue
                st = rp.stat()
            except OSError:
                continue
            rel = p.relative_to(resolved_dir).as_posix()
            collected.append((st.st_mtime_ns, rel, st.st_size, rp))

    if sort == 'name':
        collected.sort(key=lambda item: item[1].casefold(), reverse=True)
    else:
        collected.sort(key=lambda item: (item[0], item[1].casefold()), reverse=True)

    total_count = len(collected)
    sliced = collected[:max_entries]
    entries = []
    for mtime_ns, rel, size, rp in sliced:
        entries.append({
            'entry': rel,
            'name': Path(rel).name,
            'title': _read_quick_title(rp),
            'size': size,
            'updated_at': _format_mtime(mtime_ns / 1_000_000_000),
        })
    return {
        'exists': True,
        'total_count': total_count,
        'truncated': total_count > max_entries,
        'entries': entries,
    }


def inspect_worktree_overview(workspace, worktree='', view_config=None, *, sort='mtime', read_target=None, commit_sha=None):
    if not workspace:
        raise Conflict('该 Team 尚未配置工作区。')
    root = Path(workspace).resolve()
    clean_wt = (worktree or '').strip().replace('\\', '/').strip('/')
    if clean_wt == '.':
        clean_wt = ''
    wt = (root / clean_wt).resolve() if clean_wt else root
    if not wt.is_relative_to(root) or not wt.is_dir():
        raise Conflict('工作树路径无效或不存在。')

    view = normalize_view_config(view_config)
    sort_mode = 'name' if sort == 'name' else 'mtime'
    git_data = inspect_worktree_git(wt, commit_sha=commit_sha)

    status_doc = None
    if view['mode'] in ('status_only', 'status_and_records') and view['status_file']:
        try:
            target = _resolve_confined_path(wt, view['status_file'], '进度文件')
            if target.is_file():
                status_doc = {'configured': True, 'path': view['status_file']} | _read_text_preview(target)
            else:
                status_doc = {'configured': True, 'path': view['status_file'], 'exists': False, 'error': ''}
        except (Conflict, ValueError, OSError) as exc:
            status_doc = {'configured': True, 'path': view['status_file'], 'exists': False, 'error': str(exc)}

    record_groups = []
    if view['mode'] == 'status_and_records':
        for item in view['records_dirs']:
            try:
                dir_path = _resolve_confined_path(wt, item['path'], '记录目录')
                if dir_path.is_dir():
                    scanned = _scan_record_dir(dir_path, sort=sort_mode)
                    record_groups.append({'label': item['label'], 'path': item['path'], 'error': ''} | scanned)
                else:
                    record_groups.append({
                        'label': item['label'], 'path': item['path'], 'exists': False,
                        'total_count': 0, 'truncated': False, 'entries': [], 'error': '',
                    })
            except (Conflict, ValueError, OSError) as exc:
                record_groups.append({
                    'label': item['label'], 'path': item['path'], 'exists': False,
                    'total_count': 0, 'truncated': False, 'entries': [], 'error': str(exc),
                })

    doc_links = []
    for item in view['doc_links']:
        try:
            target = _resolve_confined_path(wt, item['path'], '文档入口')
            if target.is_file():
                st = target.stat()
                doc_links.append({
                    'label': item['label'],
                    'path': item['path'],
                    'exists': True,
                    'size': st.st_size,
                    'updated_at': _format_mtime(st.st_mtime),
                    'error': '',
                })
            else:
                doc_links.append({
                    'label': item['label'], 'path': item['path'], 'exists': False, 'size': 0, 'updated_at': '', 'error': '',
                })
        except (Conflict, ValueError, OSError) as exc:
            doc_links.append({
                'label': item['label'], 'path': item['path'], 'exists': False, 'size': 0, 'updated_at': '', 'error': str(exc),
            })

    selected_doc = None
    if read_target is not None:
        if not isinstance(read_target, dict):
            raise ValueError('预览目标格式无效。')
        kind = str(read_target.get('kind') or '').strip()
        if kind == 'record':
            if view['mode'] != 'status_and_records':
                raise Conflict('当前工作树未配置记录目录。')
            dir_rel = normalize_relative_path(read_target.get('dir_path', ''), '记录目录')
            allowed_dirs = {item['path'] for item in view['records_dirs']}
            if dir_rel not in allowed_dirs:
                raise Conflict('只能读取当前工作树已配置的记录目录内文件。')
            cfg_dir = _resolve_confined_path(wt, dir_rel, '记录目录')
            if not cfg_dir.is_dir():
                raise Conflict('已配置的记录目录不存在。')
            entry_rel = normalize_relative_path(read_target.get('entry', ''), '记录文件')
            target = _resolve_confined_path(cfg_dir, entry_rel, '记录文件')
            if not target.is_relative_to(wt):
                raise Conflict('记录文件路径超出当前工作树允许范围。')
            if target.suffix.lower() not in RECORD_EXTENSIONS:
                raise Conflict('仅支持只读预览 Markdown 或纯文本记录文件。')
            if not target.is_file():
                raise Conflict('所选记录文件不存在。')
            selected_doc = {
                'kind': 'record',
                'dir_path': dir_rel,
                'entry': entry_rel,
                'path': f'{dir_rel}/{entry_rel}',
            } | _read_text_preview(target)
        elif kind == 'link':
            link_rel = normalize_relative_path(read_target.get('path', ''), '文档路径')
            allowed_links = {item['path'] for item in view['doc_links']}
            if link_rel not in allowed_links:
                raise Conflict('只能读取当前工作树已配置的文档入口。')
            target = _resolve_confined_path(wt, link_rel, '文档入口')
            if not target.is_file():
                raise Conflict('所选文档文件不存在。')
            selected_doc = {
                'kind': 'link',
                'path': link_rel,
            } | _read_text_preview(target)
        else:
            raise ValueError('不支持的只读预览目标类型。')

    return {
        'worktree': clean_wt,
        'sort': sort_mode,
        'view': view,
        'git': git_data,
        'status_doc': status_doc,
        'record_groups': record_groups,
        'doc_links': doc_links,
        'selected_doc': selected_doc,
    }
