"""Durable per-member inboxes, delivery mode routing, and roster change receipts."""

import sqlite3
import uuid

from cross_groups import parse_stable_address, stable_address
from teams import Conflict

VALID_DELIVERY_MODES = ('auto', 'queue', 'steer')


def render_message(sender, body, changed=False, sender_team=None, group_name=None, reply_address=None):
    if group_name:
        origin = f'{sender_team} / {sender}' if sender_team else sender
        header = f'【跨队讨论组：{group_name}｜来自 {origin}】\n'
        if reply_address:
            header += f'（回复请点名发送至：{reply_address}）\n'
        return header + '\n' + body
    return f'【来自 {sender}】\n' + ('当前团队组织有变化\n\n' if changed else '') + body


def normalize_mode(mode):
    if mode is None or mode == '':
        return 'auto'
    if mode not in VALID_DELIVERY_MODES:
        raise ValueError('投递模式仅支持 auto、queue 或 steer。')
    return mode


class Messages:
    def __init__(self, store):
        self.store = store
        with store.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS team_messages (
                    id TEXT PRIMARY KEY, team_id INTEGER NOT NULL,
                    sender TEXT NOT NULL, sender_name TEXT NOT NULL, recipient TEXT NOT NULL,
                    body TEXT NOT NULL, notice_revision INTEGER, delivered TEXT
                );
                CREATE INDEX IF NOT EXISTS recipient_inbox ON team_messages(recipient,delivered);
            """)
            cols = {row['name'] for row in db.execute('PRAGMA table_info(team_messages)')}
            if 'mode' not in cols:
                db.execute("ALTER TABLE team_messages ADD COLUMN mode TEXT NOT NULL DEFAULT 'auto'")
            if 'sender_team_id' not in cols:
                db.execute('ALTER TABLE team_messages ADD COLUMN sender_team_id INTEGER')
            if 'group_id' not in cols:
                db.execute('ALTER TABLE team_messages ADD COLUMN group_id INTEGER')
            if 'sender_team_name' not in cols:
                db.execute('ALTER TABLE team_messages ADD COLUMN sender_team_name TEXT')
            if 'group_name' not in cols:
                db.execute('ALTER TABLE team_messages ADD COLUMN group_name TEXT')
            if 'request_to' not in cols:
                db.execute('ALTER TABLE team_messages ADD COLUMN request_to TEXT')
            db.execute(
                'CREATE INDEX IF NOT EXISTS group_messages_idx ON team_messages(group_id) WHERE group_id IS NOT NULL'
            )

    def send(self, team_id, sender, recipient_name, body, request_id=None, mode='auto'):
        delivery_mode = normalize_mode(mode)
        raw_to = (recipient_name or '').strip()
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            sender_row = db.execute("""SELECT COALESCE(r.alias,r.member) AS name, t.name AS team_name
                                       FROM roster r JOIN teams t ON r.team_id=t.id
                                       WHERE t.archived=0 AND r.team_id=? AND r.member=?""",
                                    (team_id, sender)).fetchone()
            if not sender_row:
                raise Conflict('请使用当前 Team 的成员名。')
            # Idempotency check BEFORE name resolution so renames/revocations never create duplicates or false conflicts.
            if request_id:
                prev = db.execute(
                    """SELECT team_id, sender, sender_team_id, recipient, body, mode, group_id, request_to
                       FROM team_messages WHERE id=?""",
                    (request_id,),
                ).fetchone()
                if prev is not None:
                    prev_sender_team = prev['sender_team_id'] if prev['sender_team_id'] is not None else prev['team_id']
                    same_target = (
                        (prev['request_to'] is not None and prev['request_to'].casefold() == raw_to.casefold())
                        or (prev['team_id'] == team_id and self.store.teams.lookup(db, team_id, raw_to) == prev['recipient'])
                    )
                    if (
                        prev['sender'] == sender
                        and prev_sender_team == team_id
                        and prev['body'] == body
                        and prev['mode'] == delivery_mode
                        and same_target
                    ):
                        return {'status': 'queued', 'task_id': request_id}
                    raise Conflict('消息重试与原请求内容不一致。')

            target_team_id = team_id
            sender_team_id = None
            sender_team_name = None
            group_id = None
            group_name = None
            recipient = None

            if parse_stable_address(raw_to) is not None:
                resolved = self.store.cross_groups.resolve_cross_recipient(db, team_id, sender, raw_to)
                if resolved['intra_team']:
                    recipient = resolved['member']
                else:
                    target_team_id = resolved['team_id']
                    recipient = resolved['member']
                    sender_team_id = team_id
                    sender_team_name = sender_row['team_name']
                    group_id = resolved['group_id']
                    group_name = resolved['group_name']
            else:
                # Preserve exact literal intra-team names (including names containing '/') first.
                recipient = self.store.teams.lookup(db, team_id, raw_to)
                if not recipient:
                    resolved = self.store.cross_groups.resolve_cross_recipient(db, team_id, sender, raw_to)
                    if resolved:
                        target_team_id = resolved['team_id']
                        recipient = resolved['member']
                        sender_team_id = team_id
                        sender_team_name = sender_row['team_name']
                        group_id = resolved['group_id']
                        group_name = resolved['group_name']
            if not recipient:
                raise Conflict('请使用当前 Team 或同一跨队讨论组中的成员名/稳定地址。')
            message_id = request_id or str(uuid.uuid4())
            try:
                db.execute(
                    '''INSERT INTO team_messages
                       (id,team_id,sender,sender_name,recipient,body,mode,
                        sender_team_id,group_id,sender_team_name,group_name,request_to)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?)''',
                    (message_id, target_team_id, sender, sender_row['name'], recipient, body, delivery_mode,
                     sender_team_id, group_id, sender_team_name, group_name, raw_to),
                )
            except sqlite3.IntegrityError:
                previous = db.execute(
                    'SELECT team_id,sender,recipient,body,mode FROM team_messages WHERE id=?',
                    (message_id,),
                ).fetchone()
                if tuple(previous) != (target_team_id, sender, recipient, body, delivery_mode):
                    raise Conflict('消息重试与原请求内容不一致。')
        return {'status': 'queued', 'task_id': message_id}

    def next(self, team_id, member):
        with self.store.connect() as db:
            return self.next_in_connection(db, team_id, member)

    @staticmethod
    def next_in_connection(db, team_id, member, modes=None):
        mode_sql = ''
        params = [team_id, member]
        if modes:
            placeholders = ','.join('?' for _ in modes)
            mode_sql = f' AND m.mode IN ({placeholders})'
            params.extend(modes)
        while True:
            row = db.execute(f"""
                SELECT m.id,m.body,m.mode,m.sender,m.sender_team_id,m.group_id,
                       COALESCE(s.alias,m.sender_name) AS sender_name,
                       COALESCE(m.sender_team_name, st.name) AS sender_team_name,
                       COALESCE(m.group_name, cg.name) AS group_name,
                       t.revision,r.seen_revision
                FROM team_messages m JOIN teams t ON t.id=m.team_id
                JOIN roster r ON r.team_id=m.team_id AND r.member=m.recipient
                JOIN member_controls c ON c.name=m.recipient
                LEFT JOIN roster s ON s.team_id=COALESCE(m.sender_team_id, m.team_id) AND s.member=m.sender
                LEFT JOIN teams st ON st.id=m.sender_team_id
                LEFT JOIN cross_groups cg ON cg.id=m.group_id
                WHERE m.team_id=? AND m.recipient=? AND m.delivered IS NULL AND t.archived=0
                AND c.paused=0{mode_sql}
                ORDER BY m.rowid LIMIT 1
            """, params).fetchone()
            if not row:
                return None
            is_cross = row['group_id'] is not None
            if is_cross:
                from cross_groups import CrossGroups
                authorized = CrossGroups.has_active_group_delivery_auth(
                    db, row['group_id'], row['sender_team_id'], row['sender'], team_id, member,
                )
                if not authorized:
                    db.execute(
                        "UPDATE team_messages SET delivered='canceled' WHERE id=? AND delivered IS NULL",
                        (row['id'],),
                    )
                    continue
                reply_addr = (
                    stable_address(row['sender_team_id'], row['sender'])
                    if row['sender'] != 'operator' and row['sender_team_id'] is not None
                    else None
                )
                prompt = render_message(
                    row['sender_name'],
                    row['body'],
                    changed=False,
                    sender_team=row['sender_team_name'],
                    group_name=row['group_name'],
                    reply_address=reply_addr,
                )
            else:
                prompt = render_message(row['sender_name'], row['body'], row['revision'] > row['seen_revision'])
            return {
                'id': row['id'],
                'revision': row['revision'],
                'mode': row['mode'],
                'body': row['body'],
                'sender_name': row['sender_name'],
                'group_id': row['group_id'],
                'prompt': prompt,
            }

    def received(self, team_id, member, message_id, revision, state='accepted'):
        with self.store.connect() as db:
            return self.received_in_connection(db, team_id, member, message_id, revision, state)

    @staticmethod
    def received_in_connection(db, team_id, member, message_id, revision, state):
        if type(revision) is not int or revision < 0:
            return False
        row = db.execute("""UPDATE team_messages SET delivered=?
                            WHERE id=? AND team_id=? AND recipient=?
                            AND (delivered IS NULL OR delivered IN ('submitting','cancel_requested'))
                            AND ?<=(SELECT revision FROM teams WHERE id=?)
                            RETURNING id, group_id""", (state, message_id, team_id, member, revision, team_id)).fetchone()
        if row and state in ('accepted', 'delivered'):
            db.execute('UPDATE team_messages SET notice_revision=? WHERE id=?', (revision, message_id))
            if row['group_id'] is None:
                db.execute("""UPDATE roster SET seen_revision=MAX(seen_revision,?) WHERE team_id=? AND member=?""",
                           (revision, team_id, member))
        return row is not None or db.execute("""SELECT 1 FROM team_messages WHERE id=? AND team_id=?
                            AND recipient=? AND delivered=?""", (message_id, team_id, member, state)).fetchone() is not None

    def claim_codex_hook(self, team_id, member):
        """Atomically reserve the next non-queue-only pending message for Codex PostToolUse/Stop Hook handoff."""
        return self.claim_hook_handoff(team_id, member, modes=('auto', 'steer'))

    def claim_hook_handoff(self, team_id, member, modes=None):
        """Atomically reserve the next pending message as 'submitting' for Hook handoff."""
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            delivery = self.next_in_connection(db, team_id, member, modes=modes)
            if not delivery:
                return None
            cur = db.execute("UPDATE team_messages SET delivered='submitting' WHERE id=? AND delivered IS NULL",
                             (delivery['id'],))
            if cur.rowcount != 1:
                return None
            return delivery

    def claim_desktop_pipe(self, team_id, member, message_id=None):
        """Atomically reserve the next pending message as 'submitting' for Claude Desktop named-pipe delivery."""
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            delivery = self.next_in_connection(db, team_id, member)
            if not delivery:
                return None
            if message_id is not None and delivery['id'] != message_id:
                return None
            cur = db.execute("UPDATE team_messages SET delivered='submitting' WHERE id=? AND delivered IS NULL",
                             (delivery['id'],))
            if cur.rowcount != 1:
                return None
            return delivery

    def finish_desktop_pipe(self, team_id, member, message_id, revision, outcome):
        """Finalize or release a reserved Claude Desktop named-pipe delivery safely."""
        if outcome not in ('accepted', 'delivered', 'unconfirmed', 'failed'):
            raise ValueError('Invalid desktop pipe finalization outcome.')
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute(
                'SELECT delivered FROM team_messages WHERE id=? AND team_id=? AND recipient=?',
                (message_id, team_id, member),
            ).fetchone()
            if not row:
                return None
            current = row['delivered']
            if outcome in ('accepted', 'delivered', 'unconfirmed'):
                if self.received_in_connection(db, team_id, member, message_id, revision, outcome):
                    return outcome
                return current
            if current == 'cancel_requested':
                db.execute("UPDATE team_messages SET delivered='canceled' WHERE id=? AND delivered='cancel_requested'",
                           (message_id,))
                return 'canceled'
            if current == 'submitting':
                db.execute("UPDATE team_messages SET delivered=NULL WHERE id=? AND delivered='submitting'",
                           (message_id,))
                return 'queued'
            return current

    def settle_unconfirmed_desktop_claim(self, team_id, member, message_id):
        """Settle an expired or disconnected desktop pipe claim truthfully as unconfirmed."""
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            cur = db.execute(
                """UPDATE team_messages SET delivered='unconfirmed'
                   WHERE id=? AND team_id=? AND recipient=?
                   AND delivered IN ('submitting','cancel_requested')""",
                (message_id, team_id, member),
            )
            return cur.rowcount == 1

    def message_delivery_state(self, team_id, member, message_id):
        with self.store.connect() as db:
            row = db.execute(
                'SELECT delivered FROM team_messages WHERE id=? AND team_id=? AND recipient=?',
                (message_id, team_id, member),
            ).fetchone()
            return row['delivered'] if row else None

    def finalize_codex_hook(self, team_id, member, message_id, revision, state='accepted'):
        """Finalize a Hook inbox handoff after HTTP response transmission."""
        if state not in ('accepted', 'unconfirmed'):
            raise ValueError('Invalid hook finalization state.')
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            return self.received_in_connection(db, team_id, member, message_id, revision, state)

    def reserve_codex(self, team_id, member, allow_steer=True):
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            modes = None if allow_steer else ('queue',)
            delivery = self.next_in_connection(db, team_id, member, modes=modes)
            if delivery:
                db.execute("UPDATE team_messages SET delivered='submitting' WHERE id=?", (delivery['id'],))
            return delivery

    def finish_codex_submit(self, team_id, member, message_id, revision, outcome):
        """Finalize an in-flight external codex queue call while honoring cancel_requested safely."""
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute(
                'SELECT delivered FROM team_messages WHERE id=? AND team_id=? AND recipient=?',
                (message_id, team_id, member),
            ).fetchone()
            if not row:
                return None
            current = row['delivered']
            if outcome == 'accepted':
                # External CLI succeeded: record truthfully as accepted even if cancel was requested mid-flight.
                self.received_in_connection(db, team_id, member, message_id, revision, 'accepted')
                return 'accepted'
            if outcome == 'unconfirmed':
                self.received_in_connection(db, team_id, member, message_id, revision, 'unconfirmed')
                return 'unconfirmed'
            # External CLI failed cleanly (non-zero exit / OSError): cancel if requested, otherwise re-queue.
            if current == 'cancel_requested':
                db.execute("UPDATE team_messages SET delivered='canceled' WHERE id=? AND delivered='cancel_requested'",
                           (message_id,))
                return 'canceled'
            db.execute("UPDATE team_messages SET delivered=NULL WHERE id=? AND delivered='submitting'", (message_id,))
            return 'queued'

    def retry_codex(self, message_id):
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT delivered FROM team_messages WHERE id=?', (message_id,)).fetchone()
            if not row:
                return
            if row['delivered'] == 'cancel_requested':
                db.execute("UPDATE team_messages SET delivered='canceled' WHERE id=?", (message_id,))
            elif row['delivered'] == 'submitting':
                db.execute("UPDATE team_messages SET delivered=NULL WHERE id=?", (message_id,))

    def mark_delivered(self, team_id, member, message_id):
        """Upgrade an accepted message to delivered once confirmed in target rollout context."""
        with self.store.connect() as db:
            row = db.execute(
                """UPDATE team_messages SET delivered='delivered'
                   WHERE id=? AND team_id=? AND recipient=? AND delivered='accepted'
                   RETURNING id""",
                (message_id, team_id, member),
            ).fetchone()
            return row is not None

    def cancel(self, team_id, message_id):
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute(
                'SELECT delivered FROM team_messages WHERE team_id=? AND id=?',
                (team_id, message_id),
            ).fetchone()
            if not row:
                raise Conflict('仅可取消尚未送达的消息。')
            state = row['delivered']
            if state is None:
                db.execute("UPDATE team_messages SET delivered='canceled' WHERE team_id=? AND id=? AND delivered IS NULL",
                           (team_id, message_id))
                return {'canceled': True, 'status': 'canceled', 'id': message_id}
            if state == 'submitting':
                db.execute(
                    "UPDATE team_messages SET delivered='cancel_requested' WHERE team_id=? AND id=? AND delivered='submitting'",
                    (team_id, message_id),
                )
                return {'canceled': False, 'cancel_requested': True, 'status': 'cancel_requested', 'id': message_id}
            if state == 'cancel_requested':
                return {'canceled': False, 'cancel_requested': True, 'status': 'cancel_requested', 'id': message_id}
            raise Conflict('仅可取消尚未送达的消息。')

    def send_operator(self, team_id, recipient_name, body, mode='auto', group_id=None):
        delivery_mode = normalize_mode(mode)
        raw_to = (recipient_name or '').strip()
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            parsed = parse_stable_address(raw_to)
            target_team_id = parsed[0] if parsed else team_id
            team = self.store.teams.get(db, target_team_id)
            if not team:
                raise Conflict('该 Team 不可用。')
            if parsed:
                row = db.execute(
                    'SELECT member FROM roster WHERE team_id=? AND member=?',
                    (target_team_id, parsed[1]),
                ).fetchone()
                recipient = row['member'] if row else None
            else:
                recipient = self.store.teams.lookup(db, target_team_id, raw_to)
            if not recipient:
                raise Conflict('请选择有效的收件成员。')
            group_name = None
            if group_id is not None:
                if type(group_id) is not int:
                    raise ValueError('讨论组标识无效。')
                group = self.store.cross_groups.get(db, group_id)
                if not group:
                    raise Conflict('该跨队讨论组不可用。')
                if not db.execute(
                    'SELECT 1 FROM cross_group_members WHERE group_id=? AND team_id=? AND member=?',
                    (group_id, target_team_id, recipient),
                ).fetchone():
                    raise Conflict('该成员未被勾选加入此跨队讨论组。')
                group_name = group['name']
            message_id = str(uuid.uuid4())
            db.execute(
                '''INSERT INTO team_messages
                   (id,team_id,sender,sender_name,recipient,body,mode,group_id,group_name,request_to)
                   VALUES (?,?,?,?,?,?,?,?,?,?)''',
                (message_id, target_team_id, 'operator', '管理台（操作者）', recipient, body,
                 delivery_mode, group_id, group_name, raw_to),
            )
        return {'status': 'queued', 'id': message_id}
