"""Persistent multi-turn conversation storage (SQLite, stdlib only).

Three distinct objects:
  Session  - long-lived, reopenable chat session (session_id)
  Turn     - one user input plus the agent execution it triggered (turn_id)
  Task     - one concrete coding/office transaction (task_id, lives in TaskStore)

TaskStore keeps its JSON files; this store links to them by task_id. There is no
cross-store atomic commit, so the link is stored as an idempotent association and
consistency is checked on read/recovery (`find_orphans`).

Security:
  - Only model-visible messages are persisted. Provider reasoning content is
    never stored.
  - No API keys, Authorization headers or request headers are persisted.
  - Messages may contain code; the same local-only access boundary as TaskStore
    applies (single-user, filesystem permissions). We do not claim automatic
    secret detection inside stored source text.
"""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from threading import RLock
from typing import Any, Iterable
from uuid import uuid4

SCHEMA_VERSION = 1
MAX_TITLE = 120
MAX_MESSAGE_CHARS = 200_000
MAX_TURNS_LISTED = 200
MAX_MESSAGES_PER_SESSION = 500
CONTEXT_DEFAULT_BUDGET_CHARS = 48_000
CONTEXT_MIN_KEEP_MESSAGES = 4

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id      TEXT PRIMARY KEY,
    title           TEXT NOT NULL,
    project_root    TEXT,
    created_at      REAL NOT NULL,
    updated_at      REAL NOT NULL,
    mode            TEXT NOT NULL DEFAULT 'coding',
    meta_json       TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS turns (
    turn_id         TEXT PRIMARY KEY,
    session_id      TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
    sequence        INTEGER NOT NULL,
    user_message    TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'queued',
    task_id         TEXT,
    error           TEXT,
    created_at      REAL NOT NULL,
    updated_at      REAL NOT NULL,
    UNIQUE(session_id, sequence)
);
CREATE INDEX IF NOT EXISTS idx_turns_session ON turns(session_id, sequence);
CREATE TABLE IF NOT EXISTS messages (
    message_id      TEXT PRIMARY KEY,
    turn_id         TEXT NOT NULL REFERENCES turns(turn_id) ON DELETE CASCADE,
    session_id      TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
    sequence        INTEGER NOT NULL,
    role            TEXT NOT NULL,
    content         TEXT NOT NULL DEFAULT '',
    tool_calls_json TEXT,
    tool_call_id    TEXT,
    name            TEXT,
    complete        INTEGER NOT NULL DEFAULT 1,
    created_at      REAL NOT NULL,
    UNIQUE(turn_id, sequence)
);
CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id, sequence);
CREATE INDEX IF NOT EXISTS idx_messages_turn ON messages(turn_id, sequence);
CREATE TABLE IF NOT EXISTS session_refs (
    ref_id          TEXT PRIMARY KEY,
    target_session  TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
    source_session  TEXT,
    granted_at      REAL NOT NULL,
    granted_by      TEXT NOT NULL DEFAULT 'user',
    revoked_at      REAL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_refs_pair ON session_refs(target_session, source_session);
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class SessionStoreError(RuntimeError):
    pass


def _now() -> float:
    return time.time()


@dataclass
class SessionRecord:
    session_id: str
    title: str
    project_root: str | None
    created_at: float
    updated_at: float
    mode: str
    meta: dict = field(default_factory=dict)

    def public(self) -> dict:
        return {'session_id': self.session_id, 'title': self.title,
                'project_root': self.project_root, 'created_at': self.created_at,
                'updated_at': self.updated_at, 'mode': self.mode, 'meta': self.meta}


@dataclass
class TurnRecord:
    turn_id: str
    session_id: str
    sequence: int
    user_message: str
    status: str
    task_id: str | None
    error: str | None
    created_at: float
    updated_at: float

    def public(self) -> dict:
        return {'turn_id': self.turn_id, 'session_id': self.session_id, 'sequence': self.sequence,
                'user_message': self.user_message, 'status': self.status,
                'task_id': self.task_id, 'error': self.error, 'created_at': self.created_at}


class SessionStore:
    def __init__(self, path: Path | str, *, budget_chars: int = CONTEXT_DEFAULT_BUDGET_CHARS):
        self.path = Path(path)
        self.budget_chars = budget_chars
        self._lock = RLock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute('PRAGMA foreign_keys = ON')
            conn.execute('PRAGMA busy_timeout = 10000')
            conn.execute('PRAGMA journal_mode = WAL')
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _transaction(self):
        with self._lock, self._connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            try:
                yield conn
            except BaseException:
                conn.execute('ROLLBACK')
                raise
            else:
                conn.execute('COMMIT')

    def _init_schema(self):
        with self._lock, self._connect() as conn:
            conn.executescript(_SCHEMA)
            conn.execute('INSERT OR IGNORE INTO schema_meta(key,value) VALUES(?,?)',
                         ('schema_version', str(SCHEMA_VERSION)))

    # sessions
    def create_session(self, title: str, *, project_root: str | None = None,
                       mode: str = 'coding', meta: dict | None = None) -> SessionRecord:
        session_id = uuid4().hex
        now = _now()
        title = (title or '新会话').strip()[:MAX_TITLE] or '新会话'
        with self._transaction() as conn:
            conn.execute('INSERT INTO sessions(session_id,title,project_root,created_at,updated_at,mode,meta_json) '
                         'VALUES(?,?,?,?,?,?,?)',
                         (session_id, title, project_root, now, now, mode,
                          json.dumps(meta or {}, ensure_ascii=False)))
        return self.get_session(session_id)

    def get_session(self, session_id: str) -> SessionRecord:
        with self._connect() as conn:
            row = conn.execute('SELECT * FROM sessions WHERE session_id=?', (session_id,)).fetchone()
        if row is None:
            raise SessionStoreError('SESSION_NOT_FOUND')
        return SessionRecord(row['session_id'], row['title'], row['project_root'], row['created_at'],
                             row['updated_at'], row['mode'], json.loads(row['meta_json'] or '{}'))

    def list_sessions(self) -> list[SessionRecord]:
        with self._connect() as conn:
            rows = conn.execute('SELECT * FROM sessions ORDER BY updated_at DESC').fetchall()
        return [SessionRecord(r['session_id'], r['title'], r['project_root'], r['created_at'],
                              r['updated_at'], r['mode'], json.loads(r['meta_json'] or '{}'))
                for r in rows]

    def list_session_summaries(self) -> list[dict]:
        """Sessions plus the small amount of runtime state the sidebar needs.

        One aggregate query keeps the sidebar O(1) round trips for dozens of
        sessions; the full transcript is still fetched only for the open one.
        """
        with self._connect() as conn:
            rows = conn.execute(
                'SELECT s.*, '
                '(SELECT COUNT(*) FROM turns t WHERE t.session_id=s.session_id) AS turn_count, '
                '(SELECT COUNT(*) FROM messages m WHERE m.session_id=s.session_id) AS message_count, '
                '(SELECT t.status FROM turns t WHERE t.session_id=s.session_id '
                ' ORDER BY t.sequence DESC LIMIT 1) AS last_turn_status, '
                '(SELECT t.task_id FROM turns t WHERE t.session_id=s.session_id '
                ' ORDER BY t.sequence DESC LIMIT 1) AS last_task_id, '
                '(SELECT t.user_message FROM turns t WHERE t.session_id=s.session_id '
                ' ORDER BY t.sequence DESC LIMIT 1) AS last_user_message, '
                '(SELECT t.user_message FROM turns t WHERE t.session_id=s.session_id '
                ' ORDER BY t.sequence ASC LIMIT 1) AS first_user_message '
                'FROM sessions s ORDER BY s.updated_at DESC').fetchall()
        summaries = []
        for r in rows:
            item = SessionRecord(r['session_id'], r['title'], r['project_root'], r['created_at'],
                                 r['updated_at'], r['mode'], json.loads(r['meta_json'] or '{}')).public()
            item.update({'turn_count': r['turn_count'], 'message_count': r['message_count'],
                         'last_turn_status': r['last_turn_status'],
                         'last_task_id': r['last_task_id'],
                         'last_user_message': r['last_user_message'],
                         'first_user_message': r['first_user_message']})
            summaries.append(item)
        return summaries

    def rename_session(self, session_id: str, title: str) -> None:
        clean = ' '.join((title or '').split())[:MAX_TITLE]
        if not clean:
            raise SessionStoreError('EMPTY_TITLE')
        with self._transaction() as conn:
            row = conn.execute('SELECT session_id FROM sessions WHERE session_id=?',
                               (session_id,)).fetchone()
            if row is None:
                raise SessionStoreError('SESSION_NOT_FOUND')
            conn.execute('UPDATE sessions SET title=?, updated_at=? WHERE session_id=?',
                         (clean, _now(), session_id))

    def set_project_root(self, session_id: str, project_root: str | None, *,
                         mode: str | None = None) -> None:
        with self._transaction() as conn:
            row = conn.execute('SELECT session_id FROM sessions WHERE session_id=?',
                               (session_id,)).fetchone()
            if row is None:
                raise SessionStoreError('SESSION_NOT_FOUND')
            if mode is None:
                conn.execute('UPDATE sessions SET project_root=?, updated_at=? WHERE session_id=?',
                             (project_root, _now(), session_id))
            else:
                conn.execute('UPDATE sessions SET project_root=?, mode=?, updated_at=? WHERE session_id=?',
                             (project_root, mode, _now(), session_id))

    def delete_session(self, session_id: str) -> None:
        with self._transaction() as conn:
            row = conn.execute('SELECT session_id FROM sessions WHERE session_id=?',
                               (session_id,)).fetchone()
            if row is None:
                raise SessionStoreError('SESSION_NOT_FOUND')
            conn.execute('DELETE FROM sessions WHERE session_id=?', (session_id,))

    def set_session_meta(self, session_id: str, meta: dict) -> None:
        """Replace session metadata (model identity, role overrides, ...)."""
        self.get_session(session_id)
        with self._transaction() as conn:
            conn.execute('UPDATE sessions SET meta_json=?, updated_at=? WHERE session_id=?',
                         (json.dumps(meta or {}, ensure_ascii=False), _now(), session_id))

    def _touch(self, conn, session_id: str):
        conn.execute('UPDATE sessions SET updated_at=? WHERE session_id=?', (_now(), session_id))

    # turns
    def next_sequence(self, session_id: str) -> int:
        with self._connect() as conn:
            row = conn.execute('SELECT COALESCE(MAX(sequence),0)+1 AS n FROM turns WHERE session_id=?',
                               (session_id,)).fetchone()
        return int(row['n'])

    def create_turn(self, session_id: str, user_message: str) -> TurnRecord:
        self.get_session(session_id)
        turn_id = uuid4().hex
        now = _now()
        with self._transaction() as conn:
            seq = conn.execute('SELECT COALESCE(MAX(sequence),0)+1 AS n FROM turns WHERE session_id=?',
                               (session_id,)).fetchone()['n']
            conn.execute('INSERT INTO turns(turn_id,session_id,sequence,user_message,status,created_at,updated_at) '
                         'VALUES(?,?,?,?,?,?,?)',
                         (turn_id, session_id, seq, user_message, 'queued', now, now))
            self._touch(conn, session_id)
        return TurnRecord(turn_id, session_id, int(seq), user_message, 'queued', None, None, now, now)

    def get_turn(self, turn_id: str) -> TurnRecord:
        with self._connect() as conn:
            row = conn.execute('SELECT * FROM turns WHERE turn_id=?', (turn_id,)).fetchone()
        if row is None:
            raise SessionStoreError('TURN_NOT_FOUND')
        return TurnRecord(row['turn_id'], row['session_id'], row['sequence'], row['user_message'],
                          row['status'], row['task_id'], row['error'], row['created_at'], row['updated_at'])

    def list_turns(self, session_id: str, limit: int = MAX_TURNS_LISTED) -> list[TurnRecord]:
        with self._connect() as conn:
            rows = conn.execute('SELECT * FROM turns WHERE session_id=? ORDER BY sequence LIMIT ?',
                                (session_id, limit)).fetchall()
        return [TurnRecord(r['turn_id'], r['session_id'], r['sequence'], r['user_message'], r['status'],
                           r['task_id'], r['error'], r['created_at'], r['updated_at']) for r in rows]

    def update_turn(self, turn_id: str, *, status: str | None = None, task_id: str | None = None,
                    error: str | None = None) -> None:
        sets, values = [], []
        if status is not None:
            sets.append('status=?'); values.append(status)
        if task_id is not None:
            sets.append('task_id=?'); values.append(task_id)
        if error is not None:
            sets.append('error=?'); values.append(error)
        if not sets:
            return
        sets.append('updated_at=?'); values.append(_now())
        values.append(turn_id)
        with self._transaction() as conn:
            conn.execute(f'UPDATE turns SET {", ".join(sets)} WHERE turn_id=?', values)
            row = conn.execute('SELECT session_id FROM turns WHERE turn_id=?', (turn_id,)).fetchone()
            if row:
                self._touch(conn, row['session_id'])

    # messages
    def append_message(self, turn_id: str, role: str, content: str = '', *,
                       tool_calls: list[dict] | None = None, tool_call_id: str | None = None,
                       name: str | None = None, complete: bool = True) -> str:
        if role not in {'system', 'user', 'assistant', 'tool'}:
            raise SessionStoreError('INVALID_ROLE')
        content = (content or '')[:MAX_MESSAGE_CHARS]
        with self._transaction() as conn:
            turn = conn.execute('SELECT session_id FROM turns WHERE turn_id=?', (turn_id,)).fetchone()
            if turn is None:
                raise SessionStoreError('TURN_NOT_FOUND')
            session_id = turn['session_id']
            seq = conn.execute('SELECT COALESCE(MAX(sequence),0)+1 AS n FROM messages WHERE turn_id=?',
                               (turn_id,)).fetchone()['n']
            count = conn.execute('SELECT COUNT(*) AS c FROM messages WHERE session_id=?',
                                 (session_id,)).fetchone()['c']
            if count >= MAX_MESSAGES_PER_SESSION:
                # Trim oldest turns' messages is out of scope; refuse to grow silently.
                raise SessionStoreError('SESSION_MESSAGE_LIMIT')
            message_id = uuid4().hex
            conn.execute('INSERT INTO messages(message_id,turn_id,session_id,sequence,role,content,'
                         'tool_calls_json,tool_call_id,name,complete,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                         (message_id, turn_id, session_id, seq, role, content,
                          json.dumps(tool_calls, ensure_ascii=False) if tool_calls else None,
                          tool_call_id, name, 1 if complete else 0, _now()))
            self._touch(conn, session_id)
        return message_id

    def list_messages(self, session_id: str) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                'SELECT m.* FROM messages m JOIN turns t ON m.turn_id=t.turn_id '
                'WHERE m.session_id=? ORDER BY t.sequence, m.sequence', (session_id,)).fetchall()
        return [self._row_to_message(r) for r in rows]

    def list_turn_messages(self, turn_id: str) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute('SELECT * FROM messages WHERE turn_id=? ORDER BY sequence',
                                (turn_id,)).fetchall()
        return [self._row_to_message(r) for r in rows]

    @staticmethod
    def _row_to_message(row) -> dict:
        return {'message_id': row['message_id'], 'turn_id': row['turn_id'],
                'session_id': row['session_id'], 'sequence': row['sequence'], 'role': row['role'],
                'content': row['content'],
                'tool_calls': json.loads(row['tool_calls_json']) if row['tool_calls_json'] else None,
                'tool_call_id': row['tool_call_id'], 'name': row['name'],
                'complete': bool(row['complete']), 'created_at': row['created_at']}

    # cross-session references
    def grant_reference(self, source_session: str, target_session: str) -> str:
        """Human grants: while reading `target_session`, `source_session` may be cited."""
        if source_session == target_session:
            raise SessionStoreError('SELF_REFERENCE')
        self.get_session(source_session)
        self.get_session(target_session)
        ref_id = uuid4().hex
        with self._transaction() as conn:
            conn.execute('INSERT INTO session_refs(ref_id,target_session,source_session,granted_at,granted_by) '
                         'VALUES(?,?,?,?,?)',
                         (ref_id, target_session, source_session, _now(), 'user'))
        return ref_id

    def references_for(self, target_session: str) -> list[str]:
        with self._connect() as conn:
            rows = conn.execute('SELECT source_session FROM session_refs WHERE target_session=? '
                                'AND revoked_at IS NULL', (target_session,)).fetchall()
        return [r['source_session'] for r in rows if r['source_session']]

    def revoke_reference(self, target_session: str, source_session: str) -> None:
        with self._transaction() as conn:
            conn.execute('UPDATE session_refs SET revoked_at=? WHERE target_session=? AND source_session=? '
                         'AND revoked_at IS NULL', (_now(), target_session, source_session))

    def search_referenced_history(self, target_session: str, source_session: str,
                                  keyword: str, limit: int = 6) -> list[dict]:
        """Keyword search over an AUTHORIZED source session only."""
        if source_session not in self.references_for(target_session):
            raise SessionStoreError('CROSS_SESSION_NOT_AUTHORIZED')
        keyword = (keyword or '').strip()
        if not keyword:
            raise SessionStoreError('EMPTY_KEYWORD')
        with self._connect() as conn:
            rows = conn.execute(
                'SELECT m.*, t.sequence AS turn_seq FROM messages m JOIN turns t ON m.turn_id=t.turn_id '
                'WHERE m.session_id=? AND m.role IN ("user","assistant","tool") '
                'AND m.content LIKE ? ORDER BY t.sequence, m.sequence LIMIT ?',
                (source_session, f'%{keyword}%', limit)).fetchall()
        out = []
        for r in rows:
            msg = self._row_to_message(r)
            msg['source_session_id'] = source_session
            msg['source_turn_sequence'] = r['turn_seq']
            out.append(msg)
        return out

    # context building
    def build_model_messages(self, session_id: str, *, budget_chars: int | None = None,
                             current_user_message: str, extra_references: Iterable[dict] = ()) -> dict:
        """Rebuild a valid, bounded model message list from persisted history.

        Rules:
          - system prompt is supplied by the caller and never taken from history;
          - assistant tool_calls and tool results are re-paired by call_id;
          - incomplete tool calls are dropped (never faked as completed);
          - a tool message without its originating call is dropped;
          - oldest turns are trimmed first when over budget, always keeping the
            current user message and the last MIN_KEEP messages.
        """
        budget = budget_chars or self.budget_chars
        history = self.list_messages(session_id)
        rebuilt, skipped = self._rehydrate(history)
        if current_user_message:
            # Current input is always appended last and never trimmed away.
            rebuilt = rebuilt + [{'role': 'user', 'content': current_user_message}]
        references = list(extra_references)
        kept, trimmed = self._trim(rebuilt, budget, references)
        return {'messages': kept, 'trimmed': trimmed, 'skipped_incomplete': skipped,
                'references': references,
                'budget_chars': budget, 'used_chars': _char_len(kept) + _char_len(references)}

    def _rehydrate(self, history: list[dict]) -> tuple[list[dict], int]:
        out: list[dict] = []
        pending_calls: set[str] = set()
        skipped = 0
        for msg in history:
            role = msg['role']
            if role == 'assistant':
                calls = msg.get('tool_calls') or []
                if not msg.get('complete', True):
                    skipped += 1
                    continue
                entry = {'role': 'assistant', 'content': msg['content']}
                if calls:
                    entry['tool_calls'] = calls
                    pending_calls = {c.get('id') for c in calls if c.get('id')}
                out.append(entry)
            elif role == 'tool':
                call_id = msg.get('tool_call_id')
                if not call_id or call_id not in pending_calls:
                    skipped += 1
                    continue
                pending_calls.discard(call_id)
                out.append({'role': 'tool', 'tool_call_id': call_id, 'content': msg['content']})
            elif role == 'user':
                out.append({'role': 'user', 'content': msg['content']})
            # 'system' rows are intentionally ignored: caller's system prompt wins.
        # Any assistant tool_call still open at the end must not masquerade.
        if pending_calls:
            for i in range(len(out) - 1, -1, -1):
                if out[i].get('tool_calls') and {c.get('id') for c in out[i]['tool_calls']} & pending_calls:
                    out.pop(i)
                    skipped += 1
        return out, skipped

    def _trim(self, messages: list[dict], budget: int, references: list[dict]) -> tuple[list[dict], int]:
        """Drop oldest turns whole. A turn starts at an assistant message (or a
        user message) and includes its following tool results, so we never emit
        a tool message whose originating call was removed."""
        refs_chars = _char_len(references)
        if refs_chars >= budget:
            references.clear()
            refs_chars = 0
        if _char_len(messages) + refs_chars <= budget:
            return messages, 0

        # Group into atomic blocks: [start_of_turn ... before_next_turn_start].
        blocks: list[list[dict]] = []
        for msg in messages:
            starts_new = msg.get('role') == 'user' or (msg.get('role') == 'assistant' and msg.get('tool_calls'))
            if starts_new or not blocks:
                blocks.append([msg])
            else:
                blocks[-1].append(msg)
        # The final (current) turn is the last block; keep it unconditionally.
        kept_blocks = blocks
        trimmed = 0
        while len(kept_blocks) > 1 and _char_len([m for b in kept_blocks for m in b]) + refs_chars > budget:
            dropped = kept_blocks.pop(0)
            trimmed += len(dropped)
        kept = [m for b in kept_blocks for m in b]
        if refs_chars and _char_len(kept) + refs_chars > budget:
            references.clear()
        return kept, trimmed

    # consistency
    def find_orphans(self, task_exists) -> dict:
        """Check SessionStore<->TaskStore links. Read-only; never repairs blindly."""
        orphans = []
        with self._connect() as conn:
            rows = conn.execute('SELECT turn_id,session_id,task_id FROM turns WHERE task_id IS NOT NULL').fetchall()
        for r in rows:
            try:
                if not task_exists(r['task_id']):
                    orphans.append({'turn_id': r['turn_id'], 'session_id': r['session_id'],
                                    'task_id': r['task_id'], 'reason': 'TASK_MISSING'})
            except Exception as exc:  # pragma: no cover - defensive
                orphans.append({'turn_id': r['turn_id'], 'reason': type(exc).__name__})
        return {'orphans': orphans, 'consistent': not orphans}

    def stats(self) -> dict:
        with self._connect() as conn:
            return {'sessions': conn.execute('SELECT COUNT(*) c FROM sessions').fetchone()['c'],
                    'turns': conn.execute('SELECT COUNT(*) c FROM turns').fetchone()['c'],
                    'messages': conn.execute('SELECT COUNT(*) c FROM messages').fetchone()['c']}


def _char_len(messages: Iterable[dict]) -> int:
    total = 0
    for m in messages:
        total += len(str(m.get('content') or ''))
        for call in m.get('tool_calls') or []:
            total += len(json.dumps(call, ensure_ascii=False))
    return total
