"""SQLite unit of work. Connections are created, used and closed by one caller."""
from __future__ import annotations
import sqlite3
from contextlib import contextmanager
from collections.abc import Iterator
from pathlib import Path


class WarehouseDatabase:
    def __init__(self, path: Path) -> None:
        self.path = path

    @contextmanager
    def transaction(self, write: bool = False) -> Iterator[sqlite3.Connection]:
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
