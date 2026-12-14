"""SQLite unit of work. Connections are created, used and closed by one caller."""
from __future__ import annotations
import sqlite3
import threading
from contextlib import contextmanager
from collections.abc import Iterator
from pathlib import Path


class WarehouseDatabase:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._local = threading.local()

    @contextmanager
    def atomic_import(self) -> Iterator[sqlite3.Connection]:
        """One writer from reservation through report publication, including nested store calls."""
        with self.transaction(True) as db:
            self._local.batch = db
            try:
                yield db
            finally:
                del self._local.batch

    @contextmanager
    def transaction(self, write: bool = False) -> Iterator[sqlite3.Connection]:
        batch = getattr(self._local, 'batch', None)
        if batch is not None:
            batch.execute('SAVEPOINT import_step')
            try:
                yield batch
            except BaseException:
                batch.execute('ROLLBACK TO import_step')
                raise
            finally:
                batch.execute('RELEASE import_step')
            return
        connection = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute('PRAGMA foreign_keys=ON')
            connection.execute('PRAGMA busy_timeout=15000')
            connection.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()
