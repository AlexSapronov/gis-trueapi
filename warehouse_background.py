"""Durable coordinator attempts. This journal never drives external replays."""
from __future__ import annotations
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from warehouse_store import WarehouseStore


class BackgroundJournal:
    def __init__(self, store: WarehouseStore) -> None:
        self.store = store
        with store.connection(True) as db:
            db.execute('''CREATE TABLE IF NOT EXISTS warehouse_background_attempts(
                document_id TEXT PRIMARY KEY, attempts INTEGER NOT NULL,
                started_at TEXT NOT NULL, finished_at TEXT, state TEXT NOT NULL,
                error TEXT NOT NULL DEFAULT '')''')

    def begin(self, document_id: str) -> None:
        from warehouse_store import now
        with self.store.connection(True) as db:
            db.execute('''INSERT INTO warehouse_background_attempts
                VALUES(?,1,?,NULL,'running','') ON CONFLICT(document_id) DO UPDATE SET
                attempts=attempts+1,started_at=excluded.started_at,finished_at=NULL,state='running',error='' ''',
                (document_id, now()))

    def finish(self, document_id: str, state: str, error: str = '') -> None:
        from warehouse_store import now
        with self.store.connection(True) as db:
            db.execute('''UPDATE warehouse_background_attempts SET state=?,error=?,finished_at=?
                WHERE document_id=?''', (state, error, now(), document_id))

    def recover(self) -> None:
        from warehouse_store import now
        with self.store.connection(True) as db:
            db.execute("""UPDATE warehouse_background_attempts SET state='interrupted',
                error='Process stopped; verification remains retryable',finished_at=?
                WHERE state='running'""", (now(),))
