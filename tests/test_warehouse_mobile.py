import asyncio
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4
import pytest
from fastapi.testclient import TestClient
import main
from test_warehouse import store, svc, document, code
from warehouse_mobile import initialize, instance_id


@pytest.fixture
def client(store, svc, monkeypatch):
    initialize(store)
    monkeypatch.setattr(main, 'warehouse', store)
    monkeypatch.setattr(main, 'svc', svc)
    return TestClient(main.app)


def body(store, doc, raw=None):
    return dict(protocol=1, instance_id=instance_id(store), request_id=str(uuid4()),
                document_id=doc['id'], operation=doc['kind'], version=doc['version'],
                revision=doc['revision'], code=raw or code())


def test_capabilities_advertise_discovery_without_breaking_protocol_one(client):
    caps=client.get('/api/warehouse/mobile/capabilities').json()
    assert caps['protocol']==1 and caps['min_apk']==1
    assert caps['discovery_protocol']==1 and caps['queue_owner']=='native'


def send(client, payload, device='installation-1'):
    return client.post('/api/warehouse/mobile/scans', json=payload, headers={'X-Warehouse-Device': device})


def test_lost_response_replays_exact_receipt_and_preserves_raw(client, store):
    doc = document(store)
    raw = code(tail='91AbCd\x1d92Crypto"\\+/=' + 'x'*900)
    payload = body(store, doc, raw)
    first = send(client, payload)
    assert first.status_code == 200, first.text
    assert send(client, payload).json() == first.json()
    saved = store.get(doc['id'])
    assert len(saved['scans']) == 1
    assert saved['scans'][0]['raw_code'] == raw
    assert send(client, {**payload, 'code': code('INTRODUCEDQ99')}).status_code == 409


def test_context_environment_and_operation_guards(client, store):
    doc = document(store)
    payload = body(store, doc)
    assert send(client, {**payload, 'instance_id': str(uuid4())}).status_code == 409
    assert send(client, {**payload, 'operation': 'receipt'}).status_code == 409
    assert send(client, {**payload, 'revision': 999}).status_code == 409
    assert not store.get(doc['id'])['scans']


def test_rejected_2xx_receipt_survives_isolation_ack(client, store):
    doc = document(store)
    doc = store.set_check_on_scan(doc['id'], True)
    payload = body(store, doc, code('EMITTEDQ100BAD'))
    first = send(client, payload)
    assert first.status_code == 200, first.text
    assert first.json()['rejected'] is True
    store.acknowledge_isolation(doc['id'], first.json()['rejection']['id'], True)
    assert send(client, payload).json() == first.json()
    assert not store.get(doc['id'])['scan_rejection']
    assert not store.get(doc['id'])['scans']


def test_four_clients_concurrent_context_conflicts(client, store):
    doc = document(store)
    payloads = [body(store, doc, code(f'INTRODUCEDQ25D{i}')) for i in range(4)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        responses = list(pool.map(lambda p: send(client, p, p['request_id']), payloads))
    assert sum(r.status_code == 200 for r in responses) == 1
    assert sum(r.status_code == 409 for r in responses) == 3
    assert len(store.get(doc['id'])['scans']) == 1


def test_instance_persisted(store):
    initialize(store)
    prior = instance_id(store)
    initialize(store)
    assert prior == instance_id(store)


def test_failed_transaction_does_not_save_receipt(client, store, monkeypatch):
    doc = document(store)
    payload = body(store, doc)
    original = store._event
    def failure(*args, **kwargs):
        raise RuntimeError('commit interrupted')
    monkeypatch.setattr(store, '_event', failure)
    with pytest.raises(RuntimeError):
        send(client, payload)
    with store.connection() as c:
        assert c.execute("SELECT COUNT(*) FROM warehouse_mobile_requests WHERE result<>''").fetchone()[0] == 0
        assert c.execute('SELECT COUNT(*) FROM warehouse_scans').fetchone()[0] == 0
    monkeypatch.setattr(store, '_event', original)
    assert send(client, payload).status_code == 200


def test_pn_changes_need_new_request_uuid_even_after_selection_error(client, store):
    doc=store.create(dict(kind='receipt',receipt_mode='pn',number='MOBILE-PN',date='2026-12-09',
                         org_inn='0000000001',org_name='ТЕСТ'),
                     [dict(gtin='',pn='TEST-PN',pn_source='test',quantity=100)],[])
    doc=store.start(doc['id'])
    payload=body(store,doc)
    first=send(client,payload)
    assert first.status_code==422 and first.json()['code']=='pn_selection_required'
    selected={**payload,'pn_line_id':doc['lines'][0]['pn_line_id']}
    assert send(client,selected).json()['code']=='request_id_conflict'
    selected['request_id']=str(uuid4())
    accepted=send(client,selected)
    assert accepted.status_code==200 and accepted.json()['validated'] is True, accepted.text
    assert send(client,selected).json()==accepted.json()


@pytest.mark.parametrize('requested,required,validated', [(True,False,True),(False,False,False),(False,True,True)])
def test_terminal_live_check_is_additive_and_pinned(client, store, requested, required, validated):
    doc = document(store, quantity=200)
    if required:
        doc = store.set_check_on_scan(doc['id'], True)
    payload = dict(body(store, doc), live_check=requested)
    response = send(client, payload)
    assert response.status_code == 200, response.text
    assert response.json()['validated'] is validated
    if validated:
        assert response.json()['mobile']['quantity'] == 100
    assert store.get(doc['id'])['check_on_scan'] is required
    assert send(client, payload).json() == response.json()
    assert send(client, dict(payload, live_check=not requested)).status_code == 409


def test_terminal_live_rejection_does_not_add_scan(client, store):
    doc = document(store)
    payload = dict(body(store, doc, code('EMITTEDQ100BAD')), live_check=True)
    assert send(client, payload).json()['rejected']
    assert store.get(doc['id'])['scan_rejection']
    assert not store.get(doc['id'])['scans']


def test_active_task_snapshot_only_lists_visible_active_jobs(client, store):
    a = document(store)
    b = document(store, 'receipt')
    document(store, start=False)
    hidden = document(store)
    with store.connection(True) as c:
        c.execute("UPDATE warehouse_documents SET worker_hidden_at='hidden' WHERE id=?", (hidden['id'],))
    data = client.get('/api/warehouse/mobile/active-tasks').json()
    assert data['instance_id'] == instance_id(store)
    assert {row['id'] for row in data['tasks']} == {a['id'], b['id']}
    assert all(set(row) == {'id','number','kind'} for row in data['tasks'])


def test_inspection_gets_model_and_quantity_without_guessing(client, svc, monkeypatch):
    def scan():
        return client.post('/api/scan', headers={'X-Warehouse-Device':'pilot'}, json={'code':code()}).json()
    result = scan()
    assert result['pn'] == 'MOCK-PN-04640638345218'
    assert result['quantity_in_pack'] == 100

    async def ambiguous(gtins, token):
        return [{'gtin':gtins[0], 'model':m} for m in ('A','B')]
    monkeypatch.setattr(svc.client, 'product_info', ambiguous)
    assert scan()['pn'] is None
    assert 'pn' not in client.post('/api/scan', json={'code':code()}).json()
