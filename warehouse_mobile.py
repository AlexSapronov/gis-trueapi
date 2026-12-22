"""Versioned mobile contract and atomic scan receipts; no external mutations here."""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
import json
import sqlite3
from typing import Any
from uuid import UUID, uuid4

from warehouse_store import WarehouseError


@dataclass(frozen=True)
class ScanRequest:
    request_id: str
    device: str
    fingerprint: str
    document_id: str
    operation: str
    version: int
    revision: int


current_scan: ContextVar[ScanRequest | None] = ContextVar('mobile_scan', default=None)


class ReplayScan(Exception):
    def __init__(self, result: dict[str, Any]):
        self.result = result


def initialize(store):
    with store.connection(True) as c:
        c.execute('CREATE TABLE IF NOT EXISTS warehouse_mobile_instance (id INTEGER PRIMARY KEY CHECK(id=1), uuid TEXT NOT NULL)')
        c.execute('INSERT OR IGNORE INTO warehouse_mobile_instance VALUES (1,?)', (str(uuid4()),))
        c.execute('''CREATE TABLE IF NOT EXISTS warehouse_mobile_requests (
            device TEXT NOT NULL, request_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
            document_id TEXT NOT NULL, result TEXT NOT NULL,
            PRIMARY KEY(device,request_id))''')


def instance_id(store):
    with store.connection() as c:
        return c.execute('SELECT uuid FROM warehouse_mobile_instance WHERE id=1').fetchone()[0]


def begin(c: sqlite3.Connection, document_id: str) -> None:
    request = current_scan.get()
    if request is None:
        return
    prior = c.execute('SELECT * FROM warehouse_mobile_requests WHERE device=? AND request_id=?',
                      (request.device, request.request_id)).fetchone()
    if prior:
        if prior['fingerprint'] != request.fingerprint:
            raise WarehouseError('Идентификатор запроса уже использован с другими данными.', 409, 'request_id_conflict')
        if prior['result']:
            raise ReplayScan(json.loads(prior['result']))
    doc = c.execute('SELECT * FROM warehouse_documents WHERE id=?', (document_id,)).fetchone()
    if (not doc or request.document_id != document_id or doc['kind'] != request.operation
            or doc['version'] != request.version or doc['revision'] != request.revision):
        raise WarehouseError('Задание изменилось. Сверьте очередь с карточкой и подтвердите повтор.', 409, 'mobile_context_changed')


def finish(c: sqlite3.Connection, document_id: str, result: dict[str, Any]) -> dict[str, Any]:
    request = current_scan.get()
    if request is None:
        return result
    doc = c.execute('SELECT version,revision FROM warehouse_documents WHERE id=?', (document_id,)).fetchone()
    result = {**result, 'mobile': {'request_id': request.request_id, 'version': doc['version'], 'revision': doc['revision']}}
    if result.get('validated') and result.get('scan'):
        verification = c.execute('SELECT result FROM warehouse_scan_verifications WHERE scan_id=?',
                                 (result['scan']['id'],)).fetchone()
        if verification:
            detail = json.loads(verification['result'])
            result['mobile']['quantity'] = result['quantity'] if result.get('kitu') else detail.get('quantity')
            model = ((detail.get('api') or {}).get('raw_api') or {}).get('model')
            if isinstance(model, str) and model.strip():
                result['mobile']['pn'] = model.strip()
    c.execute('''INSERT INTO warehouse_mobile_requests VALUES (?,?,?,?,?)
              ON CONFLICT(device,request_id) DO UPDATE SET result=excluded.result''',
              (request.device, request.request_id, request.fingerprint, document_id,
               json.dumps(result, ensure_ascii=False)))
    return result


def claim(store):
    """Pin fingerprint even when PN selection or validation returns no mutation."""
    request = current_scan.get()
    if request is None:
        return
    with store.connection(True) as c:
        prior=c.execute('SELECT * FROM warehouse_mobile_requests WHERE device=? AND request_id=?',
                        (request.device,request.request_id)).fetchone()
        if prior:
            if prior['fingerprint']!=request.fingerprint:
                raise WarehouseError('Идентификатор запроса уже использован с другими данными.',409,'request_id_conflict')
            if prior['result']:
                raise ReplayScan(json.loads(prior['result']))
        else:
            c.execute('INSERT INTO warehouse_mobile_requests VALUES (?,?,?,?,?)',
                      (request.device,request.request_id,request.fingerprint,request.document_id,''))


def prepare(store, body, device):
    if not device or len(device) > 64:
        raise WarehouseError('Устройство не настроено.', 422)
    UUID(body.request_id)
    if body.instance_id != instance_id(store):
        raise WarehouseError('Другой экземпляр сервера. Очередь оставлена на устройстве.', 409, 'mobile_instance_changed')
    payload = body.model_dump()
    # Preserve fingerprints of queued and already committed protocol-1 requests.
    if payload['live_check'] is None:
        del payload['live_check']
    fingerprint = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False,
                                            separators=(',', ':')).encode('utf-8')).hexdigest()
    return ScanRequest(body.request_id, device, fingerprint, body.document_id,
                       body.operation, body.version, body.revision)
