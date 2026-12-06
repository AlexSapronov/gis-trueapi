"""Debounced bulk verification; never selects a split source for the employee."""
import asyncio
import logging
from warehouse_service import check_document, refresh_gtd_splits, split_needs_refresh
from warehouse_status import timestamp, utc_now, attention_blocked
from warehouse_store import WarehouseError


class WarehouseCoordinator:
    def __init__(self, store_getter, service_getter, quiet_seconds=3, poll_seconds=5):
        self.store_getter=store_getter
        self.service_getter=service_getter
        self.quiet_seconds=quiet_seconds
        self.poll_seconds=poll_seconds
        self.task=None
        self.running={}
        self.last_attempt={}

    def start(self):
        if not self.task or self.task.done():
            self.task=asyncio.create_task(self._loop())

    async def close(self):
        if self.task:
            self.task.cancel()
            try:await self.task
            except asyncio.CancelledError:pass
            self.task=None
        pending=list(self.running.values())
        for task in pending:task.cancel()
        if pending:await asyncio.gather(*pending,return_exceptions=True)
        self.running.clear()

    async def process(self, document_id):
        store,service=self.store_getter(),self.service_getter()
        try:
            doc=store.get(document_id)
            if doc['status']!='active' or doc.get('shipped_at') or doc['checking'] or doc.get('scan_rejection'):
                return
            if doc['can_complete'] and not attention_blocked(doc):
                store.complete(document_id,ready_at=doc.get('result_at'),automatic=True)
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
                store.complete(document_id,ready_at=checked.get('result_at'),automatic=True)
        except WarehouseError as exc:
            if exc.status not in (404,409):
                logging.exception('Warehouse status update failed: %s',document_id)
        except Exception:
            logging.exception('Warehouse status update failed: %s',document_id)

    async def tick(self):
        self.running={key:task for key,task in self.running.items() if not task.done()}
        now=utc_now()
        store=self.store_getter()
        with store.connection() as connection:
            features=store._settings(connection)['values']
            reports=features['report_issues'];returns=reports and features['return_to_warehouse']
            rows=connection.execute("""SELECT id,updated_at FROM warehouse_documents d
                WHERE kind='shipment' AND status='active' AND deleted_at IS NULL AND archived_at IS NULL AND shipped_at IS NULL
                  AND (EXISTS(SELECT 1 FROM warehouse_scans s WHERE s.document_id=d.id)
                       OR EXISTS(SELECT 1 FROM warehouse_splits s WHERE s.document_id=d.id))
                  AND NOT EXISTS(SELECT 1 FROM warehouse_scan_rejections r WHERE r.document_id=d.id AND r.acknowledged_at IS NULL)
                  AND (?=0 OR NOT EXISTS(SELECT 1 FROM warehouse_issues i WHERE i.document_id=d.id AND i.resolved_at IS NULL))
                  AND (?=0 OR NOT EXISTS(SELECT 1 FROM warehouse_returns r WHERE r.document_id=d.id AND r.acknowledged_at IS NULL))
                  AND NOT EXISTS(SELECT 1 FROM warehouse_splits s WHERE s.document_id=d.id AND s.state IN ('failed','unknown'))
                  AND (result IS NULL OR result_version IS NULL OR result_version!=version
                       OR json_extract(result,'$.ok')=1
                       OR EXISTS(SELECT 1 FROM warehouse_splits s WHERE s.document_id=d.id))
                ORDER BY updated_at,id""",(int(reports),int(returns))).fetchall()
        active={row['id'] for row in rows}
        self.last_attempt={key:value for key,value in self.last_attempt.items() if key in active}
        for row in rows:
            if len(self.running)>=2:break
            key=row['id'];updated=timestamp(row['updated_at'])
            if key in self.running or (updated and (now-updated).total_seconds()<self.quiet_seconds):
                continue
            doc=store.get(key)
            if doc['checking'] or (doc['check_current'] and not doc['can_complete'] and not split_needs_refresh(doc)):
                continue
            last=self.last_attempt.get(key)
            if last and (now-last).total_seconds()<self.poll_seconds:
                continue
            self.last_attempt[key]=now
            self.running[key]=asyncio.create_task(self.process(key))

    async def _loop(self):
        while True:
            try:await self.tick()
            except Exception:logging.exception('Warehouse coordinator failed')
            await asyncio.sleep(2)
