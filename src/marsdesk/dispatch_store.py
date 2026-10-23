"""Durable automatic-delivery intent and deduplication; no device I/O."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
from pathlib import Path


def model_key(value):
    return re.sub(r'[^a-z0-9]', '', str(value).casefold()).removeprefix('elegoo')


def delivery_key(scope, signature):
    return hashlib.sha256(json.dumps([scope, signature], ensure_ascii=False).encode('utf-8')).hexdigest()


class DispatchStore:
    """Commit intent before upload; ambiguous outcomes require human resolution."""
    def __init__(self, path=None):
        if path is not None:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._closed = False
        self._db = sqlite3.connect(str(path) if path is not None else ':memory:',
                                   check_same_thread=False, timeout=5)
        self._db.execute('PRAGMA synchronous=FULL')
        self._db.execute('''CREATE TABLE IF NOT EXISTS deliveries (
            id TEXT PRIMARY KEY, dedupe TEXT NOT NULL UNIQUE, state TEXT NOT NULL,
            scope TEXT NOT NULL, board TEXT NOT NULL, payload TEXT NOT NULL,
            created INTEGER NOT NULL DEFAULT (unixepoch())
        )''')
        self._db.execute('CREATE INDEX IF NOT EXISTS delivery_state ON deliveries(state, created)')
        self._db.execute('CREATE INDEX IF NOT EXISTS delivery_scope ON deliveries(scope, board, state)')
        self._db.commit()

    @staticmethod
    def _payload(job):
        return json.dumps({k: str(v) if k == 'path' else v for k, v in job.items()
                           if k not in ('retry_after', 'dispatching')}, ensure_ascii=False)

    def insert(self, job):
        with self._lock, self._db:
            cursor = self._db.execute('''INSERT OR IGNORE INTO deliveries
                (id,dedupe,state,scope,board,payload) VALUES(?,?,?,?,?,?)''',
                (job['id'], job['dedupe_key'], job['state'], job['scope'],
                 job['target_board'], self._payload(job)))
            return cursor.rowcount == 1

    def update(self, job):
        with self._lock, self._db:
            cursor = self._db.execute('UPDATE deliveries SET state=?,board=?,payload=? WHERE id=?',
                (job['state'], job['target_board'], self._payload(job), job['id']))
            if cursor.rowcount != 1:
                raise RuntimeError('任务记录不存在，已停止自动发送')

    def restore(self):
        with self._lock:
            rows = self._db.execute('''SELECT payload FROM deliveries
                WHERE state IN ('queued','sending','uncertain') ORDER BY created,rowid''').fetchall()
            rows += self._db.execute('''SELECT payload FROM deliveries
                WHERE state NOT IN ('queued','sending','uncertain')
                ORDER BY created DESC,rowid DESC LIMIT 100''').fetchall()[::-1]
            jobs = []
            for (payload,) in rows:
                job = json.loads(payload)
                job['path'] = Path(job['path'])
                job['signature'] = tuple(job['signature'])
                job['retry_after'] = 0
                if job['state'] == 'sending':
                    job.update(state='uncertain', label='上次传输中断，结果待确认；不会自动重发')
                    self.update(job)
                jobs.append(job)
            return jobs

    def allocation_counts(self, scope):
        with self._lock:
            return dict(self._db.execute('''SELECT board,COUNT(*) FROM deliveries
                WHERE scope=? AND board<>'' AND state IN ('sending','done','uncertain')
                GROUP BY board''', (scope,)))

    def close(self):
        with self._lock:
            if not self._closed:
                self._db.close()
                self._closed = True
