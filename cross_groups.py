"""Cross-team discussion groups: 3-tier orchestration (group -> teams/solo -> checked members), stable addressing, and revocation."""

import re
import time

from teams import Conflict, PRODUCT_ROLES, optional_text, short_text, team_mode


STABLE_ADDR_RE = re.compile(r'^t:(\d+)/([A-Za-z0-9_-]{1,64})$')


def stable_address(team_id, member):
    return f't:{team_id}/{member}'


def parse_stable_address(value):
    if not isinstance(value, str):
        return None
    match = STABLE_ADDR_RE.match(value.strip())
    if not match:
        return None
    return int(match.group(1)), match.group(2)


class CrossGroups:
    def __init__(self, store):
        self.store = store
        with store.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS cross_groups (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    note TEXT NOT NULL DEFAULT '',
                    revision INTEGER NOT NULL DEFAULT 1,
                    archived INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS cross_group_teams (
                    group_id INTEGER NOT NULL,
                    team_id INTEGER NOT NULL,
                    added_at REAL NOT NULL,
                    PRIMARY KEY (group_id, team_id)
                );
                CREATE TABLE IF NOT EXISTS cross_group_members (
                    group_id INTEGER NOT NULL,
                    team_id INTEGER NOT NULL,
                    member TEXT NOT NULL,
                    added_at REAL NOT NULL,
                    PRIMARY KEY (group_id, team_id, member)
                );
                CREATE INDEX IF NOT EXISTS cgm_member_idx ON cross_group_members(member, group_id);
                CREATE INDEX IF NOT EXISTS cgt_team_idx ON cross_group_teams(team_id, group_id);
            """)

    @staticmethod
    def get(db, group_id):
        return db.execute('SELECT * FROM cross_groups WHERE id=? AND archived=0', (group_id,)).fetchone()

    @staticmethod
    def _bump(db, group_id):
        db.execute('UPDATE cross_groups SET revision=revision+1 WHERE id=?', (group_id,))

    @staticmethod
    def _assert_unique_name(db, name, exclude_id=None):
        rows = db.execute('SELECT id, name FROM cross_groups WHERE archived=0').fetchall()
        for row in rows:
            if exclude_id is not None and row['id'] == exclude_id:
                continue
            if row['name'].strip().casefold() == name.strip().casefold():
                raise Conflict('已存在同名跨队讨论组。')

    @staticmethod
    def _cancel_revoked_member_messages(db, group_id, team_id, member):
        db.execute(
            """UPDATE team_messages SET delivered='canceled'
               WHERE group_id=? AND delivered IS NULL
                 AND ((team_id=? AND recipient=?) OR (sender_team_id=? AND sender=?))""",
            (group_id, team_id, member, team_id, member),
        )

    @staticmethod
    def _cancel_revoked_team_messages(db, group_id, team_id):
        db.execute(
            """UPDATE team_messages SET delivered='canceled'
               WHERE group_id=? AND delivered IS NULL
                 AND (team_id=? OR sender_team_id=?)""",
            (group_id, team_id, team_id),
        )

    def create(self, name, note=''):
        clean_name = short_text(name, 60, '讨论组名称')
        clean_note = optional_text(note, 200, '议题说明')
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            self._assert_unique_name(db, clean_name)
            group_id = db.execute(
                'INSERT INTO cross_groups(name, note, revision, archived, created_at) VALUES (?,?,1,0,?)',
                (clean_name, clean_note, time.time()),
            ).lastrowid
        return {'group_id': group_id, 'name': clean_name, 'note': clean_note, 'revision': 1}

    def rename(self, group_id, name, note=None):
        if type(group_id) is not int:
            raise ValueError('请选择跨队讨论组。')
        clean_name = short_text(name, 60, '讨论组名称')
        clean_note = optional_text(note, 200, '议题说明') if note is not None else None
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            group = self.get(db, group_id)
            if not group:
                raise Conflict('该跨队讨论组不可用。')
            self._assert_unique_name(db, clean_name, exclude_id=group_id)
            next_note = group['note'] if clean_note is None else clean_note
            if clean_name != group['name'] or next_note != group['note']:
                db.execute(
                    'UPDATE cross_groups SET name=?, note=?, revision=revision+1 WHERE id=?',
                    (clean_name, next_note, group_id),
                )
        return {'updated': True, 'group_id': group_id}

    def add_team(self, group_id, team_id, members=None):
        if type(group_id) is not int or type(team_id) is not int:
            raise ValueError('请选择讨论组与团队。')
        now = time.time()
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if not self.get(db, group_id):
                raise Conflict('该跨队讨论组不可用。')
            team = self.store.teams.get(db, team_id)
            if not team:
                raise Conflict('该 Team 不可用。')
            db.execute(
                'INSERT OR IGNORE INTO cross_group_teams(group_id, team_id, added_at) VALUES (?,?,?)',
                (group_id, team_id, now),
            )
            valid_members = {
                row['member']
                for row in db.execute('SELECT member FROM roster WHERE team_id=?', (team_id,)).fetchall()
            }
            if members is None and team_mode(team) == 'solo':
                target_members = sorted(valid_members)
            elif members is None:
                target_members = []
            else:
                if not isinstance(members, list):
                    raise ValueError('成员列表格式不正确。')
                target_members = []
                for m in members:
                    if not isinstance(m, str) or m not in valid_members:
                        raise Conflict('所选成员不属于目标 Team。')
                    if m not in target_members:
                        target_members.append(m)
                if team_mode(team) == 'solo' and set(target_members) != valid_members:
                    raise Conflict('独立单成员加入讨论组时必须保持勾选状态。')
            for m in target_members:
                db.execute(
                    'INSERT OR IGNORE INTO cross_group_members(group_id, team_id, member, added_at) VALUES (?,?,?,?)',
                    (group_id, team_id, m, now),
                )
            self._bump(db, group_id)
            rev = db.execute('SELECT revision FROM cross_groups WHERE id=?', (group_id,)).fetchone()['revision']
        return {'updated': True, 'group_id': group_id, 'team_id': team_id, 'revision': rev}

    def toggle_member(self, group_id, team_id, member, selected):
        if type(group_id) is not int or type(team_id) is not int or not isinstance(member, str) or type(selected) is not bool:
            raise ValueError('请提供有效的讨论组、团队、成员与勾选状态。')
        now = time.time()
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if not self.get(db, group_id):
                raise Conflict('该跨队讨论组不可用。')
            team = self.store.teams.get(db, team_id)
            if not team:
                raise Conflict('该 Team 不可用。')
            if not db.execute(
                'SELECT 1 FROM cross_group_teams WHERE group_id=? AND team_id=?',
                (group_id, team_id),
            ).fetchone():
                raise Conflict('该 Team 尚未加入此跨队讨论组。')
            if not db.execute(
                'SELECT 1 FROM roster WHERE team_id=? AND member=?',
                (team_id, member),
            ).fetchone():
                raise Conflict('该成员不属于目标 Team。')
            if team_mode(team) == 'solo' and not selected:
                raise Conflict('独立单成员不可仅取消勾选；如需移出请直接移出该单成员卡片。')
            if selected:
                db.execute(
                    'INSERT OR IGNORE INTO cross_group_members(group_id, team_id, member, added_at) VALUES (?,?,?,?)',
                    (group_id, team_id, member, now),
                )
            else:
                db.execute(
                    'DELETE FROM cross_group_members WHERE group_id=? AND team_id=? AND member=?',
                    (group_id, team_id, member),
                )
                self._cancel_revoked_member_messages(db, group_id, team_id, member)
            self._bump(db, group_id)
            rev = db.execute('SELECT revision FROM cross_groups WHERE id=?', (group_id,)).fetchone()['revision']
        return {'updated': True, 'group_id': group_id, 'team_id': team_id, 'member': member, 'selected': selected, 'revision': rev}

    def set_members(self, group_id, team_id, members, expected_revision=None):
        if type(group_id) is not int or type(team_id) is not int or not isinstance(members, list):
            raise ValueError('请提供有效的讨论组、团队与成员列表。')
        if expected_revision is not None and type(expected_revision) is not int:
            raise ValueError('版本号格式不正确。')
        now = time.time()
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            group = self.get(db, group_id)
            if not group:
                raise Conflict('该跨队讨论组不可用。')
            if expected_revision is not None and group['revision'] != expected_revision:
                raise Conflict('讨论组成员配置已被其他操作更新，请刷新后重试。')
            team = self.store.teams.get(db, team_id)
            if not team:
                raise Conflict('该 Team 不可用。')
            if not db.execute(
                'SELECT 1 FROM cross_group_teams WHERE group_id=? AND team_id=?',
                (group_id, team_id),
            ).fetchone():
                raise Conflict('该 Team 尚未加入此跨队讨论组。')
            valid_members = {
                row['member']
                for row in db.execute('SELECT member FROM roster WHERE team_id=?', (team_id,)).fetchall()
            }
            desired = set()
            for m in members:
                if not isinstance(m, str) or m not in valid_members:
                    raise Conflict('所选成员不属于目标 Team。')
                desired.add(m)
            if team_mode(team) == 'solo' and desired != valid_members:
                raise Conflict('独立单成员不可取消勾选；如需移出请直接移出该单成员卡片。')
            existing = {
                row['member']
                for row in db.execute(
                    'SELECT member FROM cross_group_members WHERE group_id=? AND team_id=?',
                    (group_id, team_id),
                ).fetchall()
            }
            removed = existing - desired
            added = desired - existing
            for m in removed:
                db.execute(
                    'DELETE FROM cross_group_members WHERE group_id=? AND team_id=? AND member=?',
                    (group_id, team_id, m),
                )
                self._cancel_revoked_member_messages(db, group_id, team_id, m)
            for m in added:
                db.execute(
                    'INSERT OR IGNORE INTO cross_group_members(group_id, team_id, member, added_at) VALUES (?,?,?,?)',
                    (group_id, team_id, m, now),
                )
            self._bump(db, group_id)
            rev = db.execute('SELECT revision FROM cross_groups WHERE id=?', (group_id,)).fetchone()['revision']
        return {'updated': True, 'group_id': group_id, 'team_id': team_id, 'revision': rev}

    def add_solo_member(self, group_id, name, product):
        if type(group_id) is not int:
            raise ValueError('请选择跨队讨论组。')
        if product not in PRODUCT_ROLES:
            raise ValueError('请选择 Agent 产品。')
        now = time.time()
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if not self.get(db, group_id):
                raise Conflict('该跨队讨论组不可用。')
            team_id, member, alias = self.store.teams.create_solo_member_in_db(db, name, product)
            db.execute(
                'INSERT INTO cross_group_teams(group_id, team_id, added_at) VALUES (?,?,?)',
                (group_id, team_id, now),
            )
            db.execute(
                'INSERT INTO cross_group_members(group_id, team_id, member, added_at) VALUES (?,?,?,?)',
                (group_id, team_id, member, now),
            )
            self._bump(db, group_id)
            rev = db.execute('SELECT revision FROM cross_groups WHERE id=?', (group_id,)).fetchone()['revision']
        return {
            'updated': True,
            'group_id': group_id,
            'team_id': team_id,
            'member': member,
            'name': alias,
            'revision': rev,
        }

    def remove_team(self, group_id, team_id):
        if type(group_id) is not int or type(team_id) is not int:
            raise ValueError('请选择讨论组与团队。')
        detached_members = []
        detached_threads = []
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if not self.get(db, group_id):
                raise Conflict('该跨队讨论组不可用。')
            team = self.store.teams.get(db, team_id)
            is_solo = bool(team and team_mode(team) == 'solo')
            orphan_solo = False
            if is_solo:
                other = db.execute(
                    """SELECT 1 FROM cross_group_teams cgt
                       JOIN cross_groups cg ON cg.id=cgt.group_id
                       WHERE cgt.team_id=? AND cgt.group_id<>? AND cg.archived=0""",
                    (team_id, group_id),
                ).fetchone()
                orphan_solo = other is None
                if orphan_solo:
                    self.store.teams._assert_team_safe_to_archive(db, team_id)
            self._cancel_revoked_team_messages(db, group_id, team_id)
            db.execute('DELETE FROM cross_group_members WHERE group_id=? AND team_id=?', (group_id, team_id))
            db.execute('DELETE FROM cross_group_teams WHERE group_id=? AND team_id=?', (group_id, team_id))
            self._bump(db, group_id)
            if orphan_solo:
                dm, dt = self.store.teams.archive_team_in_db(db, team_id)
                detached_members.extend(dm)
                detached_threads.extend(dt)
            rev = db.execute('SELECT revision FROM cross_groups WHERE id=?', (group_id,)).fetchone()['revision']
        return {
            'updated': True,
            'group_id': group_id,
            'team_id': team_id,
            'revision': rev,
            'detached_members': detached_members,
            'detached_threads': detached_threads,
        }

    def archive(self, group_id):
        if type(group_id) is not int:
            raise ValueError('请选择跨队讨论组。')
        detached_members = []
        detached_threads = []
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if not self.get(db, group_id):
                raise Conflict('该跨队讨论组不可用。')
            solo_rows = db.execute(
                """SELECT t.id FROM cross_group_teams cgt
                   JOIN teams t ON t.id=cgt.team_id
                   WHERE cgt.group_id=? AND t.archived=0 AND COALESCE(t.mode,'structured')='solo'""",
                (group_id,),
            ).fetchall()
            orphan_solos = []
            for row in solo_rows:
                other = db.execute(
                    """SELECT 1 FROM cross_group_teams cgt
                       JOIN cross_groups cg ON cg.id=cgt.group_id
                       WHERE cgt.team_id=? AND cgt.group_id<>? AND cg.archived=0""",
                    (row['id'], group_id),
                ).fetchone()
                if other is None:
                    self.store.teams._assert_team_safe_to_archive(db, row['id'])
                    orphan_solos.append(row['id'])
            db.execute(
                "UPDATE team_messages SET delivered='canceled' WHERE group_id=? AND delivered IS NULL",
                (group_id,),
            )
            db.execute('UPDATE cross_groups SET archived=1, revision=revision+1 WHERE id=?', (group_id,))
            db.execute('DELETE FROM cross_group_members WHERE group_id=?', (group_id,))
            db.execute('DELETE FROM cross_group_teams WHERE group_id=?', (group_id,))
            for solo_id in orphan_solos:
                dm, dt = self.store.teams.archive_team_in_db(db, solo_id)
                detached_members.extend(dm)
                detached_threads.extend(dt)
        return {
            'archived': True,
            'group_id': group_id,
            'detached_members': detached_members,
            'detached_threads': detached_threads,
        }

    @staticmethod
    def has_active_group_delivery_auth(db, group_id, sender_team_id, sender, target_team_id, recipient):
        if group_id is None:
            return True
        if not db.execute('SELECT 1 FROM cross_groups WHERE id=? AND archived=0', (group_id,)).fetchone():
            return False
        if not db.execute(
            """SELECT 1 FROM cross_group_members cgm
               JOIN teams t ON t.id=cgm.team_id
               JOIN roster r ON r.team_id=cgm.team_id AND r.member=cgm.member
               WHERE cgm.group_id=? AND cgm.team_id=? AND cgm.member=? AND t.archived=0""",
            (group_id, target_team_id, recipient),
        ).fetchone():
            return False
        if sender == 'operator':
            return True
        if sender_team_id is None:
            return False
        return db.execute(
            """SELECT 1 FROM cross_group_members cgm
               JOIN teams t ON t.id=cgm.team_id
               JOIN roster r ON r.team_id=cgm.team_id AND r.member=cgm.member
               WHERE cgm.group_id=? AND cgm.team_id=? AND cgm.member=? AND t.archived=0""",
            (group_id, sender_team_id, sender),
        ).fetchone() is not None

    def resolve_cross_recipient(self, db, sender_team_id, sender_member, raw_target):
        target = (raw_target or '').strip()
        if not target:
            return None
        parsed = parse_stable_address(target)
        shared_rows = db.execute(
            """SELECT cg.id AS group_id, cg.name AS group_name
               FROM cross_group_members cgm
               JOIN cross_groups cg ON cg.id=cgm.group_id
               WHERE cgm.team_id=? AND cgm.member=? AND cg.archived=0""",
            (sender_team_id, sender_member),
        ).fetchall()
        shared_groups = {row['group_id']: row['group_name'] for row in shared_rows}

        if parsed is not None:
            target_team_id, target_member = parsed
            if target_team_id == sender_team_id:
                row = db.execute(
                    'SELECT member FROM roster WHERE team_id=? AND member=?',
                    (sender_team_id, target_member),
                ).fetchone()
                if not row:
                    raise Conflict('找不到指定的本队成员。')
                return {'intra_team': True, 'team_id': sender_team_id, 'member': target_member}
            if not shared_groups:
                raise Conflict('当前成员未加入任何活跃跨队讨论组，无法发送跨队消息。')
            placeholders = ','.join('?' for _ in shared_groups)
            hit = db.execute(
                f"""SELECT MAX(cgm.group_id) AS group_id
                    FROM cross_group_members cgm
                    JOIN teams t ON t.id=cgm.team_id
                    JOIN roster r ON r.team_id=cgm.team_id AND r.member=cgm.member
                    WHERE cgm.group_id IN ({placeholders})
                      AND cgm.team_id=? AND cgm.member=? AND t.archived=0""",
                (*shared_groups.keys(), target_team_id, target_member),
            ).fetchone()
            if not hit or hit['group_id'] is None:
                raise Conflict('该成员未与你处于同一活跃跨队讨论组，无法发送跨队消息。')
            gid = hit['group_id']
            return {
                'intra_team': False,
                'team_id': target_team_id,
                'member': target_member,
                'group_id': gid,
                'group_name': shared_groups[gid],
            }

        if not shared_groups:
            return None

        placeholders = ','.join('?' for _ in shared_groups)
        rows = db.execute(
            f"""SELECT cgm.group_id, cgm.team_id, t.name AS team_name,
                       cgm.member, COALESCE(r.alias, r.member) AS member_name
                FROM cross_group_members cgm
                JOIN teams t ON t.id=cgm.team_id
                JOIN roster r ON r.team_id=cgm.team_id AND r.member=cgm.member
                WHERE cgm.group_id IN ({placeholders})
                  AND cgm.team_id<>? AND t.archived=0""",
            (*shared_groups.keys(), sender_team_id),
        ).fetchall()

        # Deduplicate candidates by (team_id, member), keeping MAX(group_id) deterministically.
        candidates = {}
        for row in rows:
            key = (row['team_id'], row['member'])
            prev = candidates.get(key)
            if prev is None or row['group_id'] > prev['group_id']:
                candidates[key] = {
                    'team_id': row['team_id'],
                    'team_name': row['team_name'],
                    'member': row['member'],
                    'member_name': row['member_name'],
                    'group_id': row['group_id'],
                    'group_name': shared_groups[row['group_id']],
                }

        folded = target.casefold()
        q_parts = [p.strip().casefold() for p in target.split('/')] if '/' in target else None
        exact_hits = []
        for cand in candidates.values():
            m_clean = cand['member_name'].strip()
            t_clean = cand['team_name'].strip()
            if m_clean.casefold() == folded:
                exact_hits.append(cand)
                continue
            # Segment-based folded comparison avoids both naive split('/', 1) and Unicode casefold length expansion bugs.
            if q_parts is not None:
                t_parts = [p.strip().casefold() for p in t_clean.split('/')]
                m_parts = [p.strip().casefold() for p in m_clean.split('/')]
                if q_parts == t_parts + m_parts:
                    exact_hits.append(cand)

        if not exact_hits:
            return None
        if len(exact_hits) > 1:
            choices = '、'.join(
                f"{c['team_name']} / {c['member_name']}（{stable_address(c['team_id'], c['member'])}）"
                for c in sorted(exact_hits, key=lambda c: (c['team_name'].casefold(), c['member_name'].casefold(), c['team_id']))
            )
            raise Conflict(f'跨队讨论组中存在多个匹配收件人，请改用稳定地址指定：{choices}')
        chosen = exact_hits[0]
        return {
            'intra_team': False,
            'team_id': chosen['team_id'],
            'member': chosen['member'],
            'group_id': chosen['group_id'],
            'group_name': chosen['group_name'],
        }

    def member_groups_for_roster(self, db, team_id, member, bindings, codex_status=None, check_rollout_disk=True):
        """Strict whitelisted 3-tier cross-group roster projection for agent clients."""
        groups = db.execute(
            """SELECT cg.id, cg.name, cg.note
               FROM cross_group_members cgm
               JOIN cross_groups cg ON cg.id=cgm.group_id
               WHERE cgm.team_id=? AND cgm.member=? AND cg.archived=0
               ORDER BY cg.id""",
            (team_id, member),
        ).fetchall()
        if not groups:
            return []
        roster_cache = {}
        result = []
        for g in groups:
            team_rows = db.execute(
                """SELECT t.* FROM cross_group_teams cgt
                   JOIN teams t ON t.id=cgt.team_id
                   WHERE cgt.group_id=? AND t.archived=0 AND t.id<>?
                   ORDER BY cgt.added_at, t.id""",
                (g['id'], team_id),
            ).fetchall()
            projected_teams = []
            for trow in team_rows:
                tid = trow['id']
                checked = {
                    r['member']
                    for r in db.execute(
                        'SELECT member FROM cross_group_members WHERE group_id=? AND team_id=?',
                        (g['id'], tid),
                    ).fetchall()
                }
                if not checked:
                    continue
                if tid not in roster_cache:
                    roster_cache[tid] = self.store.teams.roster(
                        db, trow, bindings, codex_status=codex_status, check_rollout_disk=check_rollout_disk,
                    )
                mode = team_mode(trow)
                members_out = []
                for slot in roster_cache[tid]:
                    if slot['member'] not in checked:
                        continue
                    entry = {
                        'name': slot['name'],
                        'address': stable_address(tid, slot['member']),
                        'product': slot['product'],
                        'online': bool(slot['online']),
                    }
                    if mode == 'structured':
                        entry['role'] = slot['role']
                    members_out.append(entry)
                if members_out:
                    projected_teams.append({
                        'team_id': tid,
                        'team_name': trow['name'],
                        'is_solo': mode == 'solo',
                        'members': members_out,
                    })
            result.append({
                'id': g['id'],
                'name': g['name'],
                'note': g['note'],
                'teams': projected_teams,
            })
        return result

    @staticmethod
    def member_group_tags(db):
        tags = {}
        rows = db.execute(
            """SELECT cgm.member, cg.id, cg.name
               FROM cross_group_members cgm
               JOIN cross_groups cg ON cg.id=cgm.group_id
               WHERE cg.archived=0
               ORDER BY cg.id""",
        ).fetchall()
        for row in rows:
            tags.setdefault(row['member'], []).append({'id': row['id'], 'name': row['name']})
        return tags

    def console_list(self, db, bindings, codex_status=None, roster_cache=None):
        if roster_cache is None:
            roster_cache = {}
        groups = db.execute('SELECT * FROM cross_groups WHERE archived=0 ORDER BY id').fetchall()
        out = []
        for g in groups:
            gid = g['id']
            team_rows = db.execute(
                """SELECT t.* FROM cross_group_teams cgt
                   JOIN teams t ON t.id=cgt.team_id
                   WHERE cgt.group_id=? AND t.archived=0
                   ORDER BY CASE WHEN COALESCE(t.mode,'structured')='solo' THEN 1 ELSE 0 END, cgt.added_at, t.id""",
                (gid,),
            ).fetchall()
            teams_out = []
            selected_total = 0
            online_total = 0
            for trow in team_rows:
                tid = trow['id']
                if tid not in roster_cache:
                    roster_cache[tid] = self.store.teams.roster(db, trow, bindings, codex_status=codex_status)
                all_members = roster_cache[tid]
                selected_set = {
                    r['member']
                    for r in db.execute(
                        'SELECT member FROM cross_group_members WHERE group_id=? AND team_id=?',
                        (gid, tid),
                    ).fetchall()
                }
                for m in all_members:
                    if m['member'] in selected_set:
                        selected_total += 1
                        if m.get('online'):
                            online_total += 1
                mode = team_mode(trow)
                teams_out.append({
                    'team_id': tid,
                    'name': trow['name'],
                    'mode': mode,
                    'is_solo': mode == 'solo',
                    'workspace': trow['workspace'] or '',
                    'all_members': all_members,
                    'selected_members': sorted(selected_set),
                })
            pending_count = db.execute(
                """SELECT COUNT(*) FROM team_messages
                   WHERE group_id=? AND (delivered IS NULL OR delivered IN ('submitting','cancel_requested'))""",
                (gid,),
            ).fetchone()[0]
            activity = [
                dict(row)
                for row in db.execute(
                    """SELECT m.id,
                              m.team_id AS recipient_team_id,
                              COALESCE(m.sender_team_name, st.name, '') AS sender_team,
                              COALESCE(s.alias, m.sender_name) AS sender,
                              rt.name AS recipient_team,
                              COALESCE(r.alias, m.recipient) AS recipient,
                              m.body,
                              COALESCE(m.delivered, 'queued') AS status
                       FROM team_messages m
                       JOIN teams rt ON rt.id=m.team_id
                       LEFT JOIN roster r ON r.team_id=m.team_id AND r.member=m.recipient
                       LEFT JOIN teams st ON st.id=m.sender_team_id
                       LEFT JOIN roster s ON s.team_id=COALESCE(m.sender_team_id, m.team_id) AND s.member=m.sender
                       WHERE m.group_id=?
                       ORDER BY m.rowid DESC LIMIT 50""",
                    (gid,),
                ).fetchall()
            ]
            out.append({
                'id': gid,
                'name': g['name'],
                'note': g['note'],
                'revision': g['revision'],
                'created_at': g['created_at'],
                'teams': teams_out,
                'selected_count': selected_total,
                'online_count': online_total,
                'pending_count': pending_count,
                'activity': activity,
            })
        return out
