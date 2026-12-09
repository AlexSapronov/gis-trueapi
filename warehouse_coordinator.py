"""Debounced bulk verification; never selects a split source for the employee."""
from __future__ import annotations

from local_work import run_local
import asyncio
import logging
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING
from operation_diagnostics import timed_async, safe_failure
from warehouse_service import check_document, refresh_gtd_splits, split_needs_refresh
from warehouse_status import timestamp, utc_now, attention_blocked
from warehouse_store import WarehouseError

if TYPE_CHECKING:
    from warehouse_store import WarehouseStore
    from service import Service


class WarehouseCoordinator:
    def __init__(self, store_getter: Callable[[], WarehouseStore], service_getter: Callable[[], Service],
                 quiet_seconds: float = 3, poll_seconds: float = 5) -> None:
        self.store_getter=store_getter
        self.service_getter=service_getter
        self.quiet_seconds=quiet_seconds
        self.poll_seconds=poll_seconds
        self.task: asyncio.Task[None] | None = None
        self.running: dict[str, asyncio.Task[None]] = {}
        self.last_attempt: dict[str, datetime] = {}
        self.initialized = False

    async def initialize(self) -> None:
        if not self.initialized:
            await run_local(self.store_getter().background.recover)
            self.initialized = True

    def start(self) -> None:
        if not self.task or self.task.done():
            self.task=asyncio.create_task(self._loop())

    async def close(self) -> None:
        if self.task:
            self.task.cancel()
            try:await self.task
            except asyncio.CancelledError:pass
            self.task=None
        pending=list(self.running.values())
        for task in pending:task.cancel()
        if pending:await asyncio.gather(*pending,return_exceptions=True)
        self.running.clear()
        self.initialized = False

    @timed_async('warehouse.coordinate', id_arg=1)
    async def process(self, document_id: str) -> None:
        store,service=self.store_getter(),self.service_getter()
        state, error = 'done', ''
        await run_local(store.background.begin, document_id)
        try:
            doc=(await run_local(store.get, document_id))
            if doc['status']!='active' or doc.get('shipped_at') or doc['checking'] or doc.get('scan_rejection'):
                return
            if doc['can_complete'] and not attention_blocked(doc):
                (await run_local(store.complete, document_id,ready_at=doc.get('result_at'),automatic=True))
                return
            if any(s['state'] in ('failed','unknown') for s in doc['splits']):
                return
            polling=split_needs_refresh(doc)
            if doc['check_current'] and not polling:
                return
            if polling and any(s['state'] not in ('done','failed') for s in doc['splits']):
                updated=await refresh_gtd_splits(store,service,doc)
                if updated['version']==doc['version'] and doc['check_current']:
                    return
            checked=await check_document(store,service,document_id)
            if checked['can_complete'] and not attention_blocked(checked):
                (await run_local(store.complete, document_id,ready_at=checked.get('result_at'),automatic=True))
        except asyncio.CancelledError:
            state = 'interrupted'
            raise
        except WarehouseError as exc:
            state, error = 'conflict' if exc.status in (404,409) else 'failed', f'WarehouseError HTTP {exc.status}'
            if exc.status not in (404,409):
                safe_failure(logging.getLogger(__name__), 'Warehouse status update failed: %s', document_id)
        except Exception as exc:
            state, error = 'failed', type(exc).__name__
            safe_failure(logging.getLogger(__name__), 'Warehouse status update failed: %s', document_id)
        finally:
            await run_local(store.background.finish, document_id, state, error)

    async def tick(self) -> None:
        self.running={key:task for key,task in self.running.items() if not task.done()}
        now=utc_now()
        store=self.store_getter()
        rows = (await run_local(store.documents.coordinator_candidates))
        active={row['id'] for row in rows}
        self.last_attempt={key:value for key,value in self.last_attempt.items() if key in active}
        for row in rows:
            if len(self.running)>=2:break
            key=row['id'];updated=timestamp(row['updated_at'])
            if key in self.running or (updated and (now-updated).total_seconds()<self.quiet_seconds):
                continue
            doc=(await run_local(store.get, key))
            if doc['checking'] or (doc['check_current'] and not doc['can_complete'] and not split_needs_refresh(doc)):
                continue
            last=self.last_attempt.get(key)
            if last and (now-last).total_seconds()<self.poll_seconds:
                continue
            self.last_attempt[key]=now
            self.running[key]=asyncio.create_task(self.process(key))

    async def _loop(self) -> None:
        await self.initialize()
        while True:
            try:await self.tick()
            except Exception:safe_failure(logging.getLogger(__name__), 'Warehouse coordinator failed')
            await asyncio.sleep(2)
