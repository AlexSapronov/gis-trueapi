import json
from uuid import uuid4
import httpx
import pytest
from warehouse_division.clients import Gateway, RemoteError
from warehouse_division.codes import parse
from warehouse_division.db import Store
from .test_workflow import svc, settings, issue, CODE


async def report(svc):
    op = await issue(svc)
    job = (await svc.prepare_reports([op['id']], True))[0]
    await svc.submit(job['id'], 'demo')
    return op, svc.job(job['id'])


@pytest.mark.parametrize('status', ['FAILED', 'REJECTED'])
async def test_failure_retains_receipt_and_retries_same_codes(svc, status):
    op, job = await report(svc)
    original = svc.gateway.oms
    async def oms(inn, path, *args, **kwargs):
        if path.endswith('/report/info'):
            return {'reportStatus': status}
        if path.endswith('/receipt'):
            return {'results': [{'resultDocId': job['remote_id'], 'state': 'FAILED',
                                 'code': 1090, 'message': 'Проверка учетных данных УОТ не пройдена'}]}
        return await original(inn, path, *args, **kwargs)
    svc.gateway.oms = oms
    result = await svc.poll_report(job['id'])
    assert result['state'] == 'rejected'
    assert result['remote_status'] == status and result['last_checked']
    assert '1090' in result['error'] and 'УОТ' in result['error']
    assert json.loads(svc.store.one('SELECT payload FROM division_receipts WHERE job_id=?', (job['id'],))['payload'])['results'][0]['code'] == 1090
    replacement = (await svc.retry_report(job['id']))[0]
    assert replacement['id'] != job['id'] and replacement['body'] == job['body']
    assert svc.operation(op['id'])['new_code'] == op['new_code']
    assert svc.store.one("SELECT count(*) n FROM division_jobs WHERE kind='order'")['n'] == 1
    with pytest.raises(ValueError):
        await svc.retry_report(job['id'])
    assert svc.job(job['id'])['remote_id'] == job['remote_id']


async def test_sent_persists_actual_status_and_time_across_restart(svc):
    _, job = await report(svc)
    async def oms(*args, **kwargs):
        return {'reportStatus': 'SENT'}
    svc.gateway.oms = oms
    await svc.poll_report(job['id'])
    restored = Store(svc.store.path).one('SELECT * FROM division_jobs WHERE id=?', (job['id'],))
    assert restored['state'] == 'accepted' and restored['remote_status'] == 'SENT'
    assert restored['last_checked'] and restored['check_error'] is None


async def test_receipt_unavailable_does_not_leave_failed_report_pending(svc):
    _, job = await report(svc)
    async def oms(inn, path, *args, **kwargs):
        if path.endswith('/report/info'): return {'reportStatus': 'FAILED', 'errorMessage': 'Отказ'}
        raise RemoteError('Нет связи')
    svc.gateway.oms = oms
    result = await svc.poll_report(job['id'])
    assert result['state'] == 'rejected' and 'Отказ' in result['error']
    assert result['check_error'] == 'Нет связи'


async def test_partial_receipts_saved_without_enabling_retry(svc):
    _, job = await report(svc)
    original = svc.gateway.oms
    async def oms(inn, path, *args, **kwargs):
        if path.endswith('/receipt'):
            return {'results': [{'resultDocId': job['remote_id'], 'state':'PARTIALLY_SUCCESS', 'code':1, 'message':'Частичное выполнение'}]}
        return await original(inn, path, *args, **kwargs)
    svc.gateway.oms = oms
    result = await svc.poll_report(job['id'])
    assert result['state'] == 'accepted' and 'Частичное' in result['error']
    assert svc.store.one('SELECT job_id FROM division_receipts WHERE job_id=?', (job['id'],))
    await svc.poll_report(job['id'])
    assert svc.store.one("SELECT count(*) n FROM division_remote_checks WHERE entity=? AND kind='receipt'", (job['id'],))['n'] == 2
    with pytest.raises(ValueError): await svc.retry_report(job['id'])


async def test_registration_gate_before_prepare_and_before_post(svc):
    op = await issue(svc)
    original = svc.gateway.registered_code
    async def missing(*args): raise ValueError('Новый КМ ещё не зарегистрирован')
    svc.gateway.registered_code = missing
    with pytest.raises(ValueError, match='зарегистрирован'):
        await svc.prepare_reports([op['id']], True)
    assert svc.operation(op['id'])['state'] == 'ready'
    assert not svc.store.all("SELECT * FROM division_jobs WHERE kind='report'")
    svc.gateway.registered_code = original
    job = (await svc.prepare_reports([op['id']], True))[0]
    svc.gateway.registered_code = missing
    with pytest.raises(ValueError, match='зарегистрирован'): await svc.submit(job['id'], 'demo')
    assert svc.job(job['id'])['state'] == 'prepared'


@pytest.mark.parametrize('case', ['ok', 'missing', 'wrong_code', 'wrong_owner', 'introduced'])
async def test_live_registration_validation(svc, case):
    op = await issue(svc)
    svc.settings.mode = 'live'
    org = svc.settings.organizations[0]
    org['true_api_url'] = 'https://gis.test'
    svc.gateway.token = lambda *args: 'test-token'
    ci = {'cis': parse(op['new_code']).cis, 'ownerInn': org['inn'], 'status': 'EMITTED'}
    if case == 'wrong_code': ci['cis'] = parse(CODE).cis
    if case == 'wrong_owner': ci['ownerInn'] = 'other'
    if case == 'introduced': ci['status'] = 'INTRODUCED'
    row = {'cisInfo': ci} if case != 'missing' else {'errorCode': 4, 'errorMessage': 'Не найден'}
    svc.gateway.transport = httpx.MockTransport(lambda req: httpx.Response(200, json=[row]))
    if case == 'ok':
        assert (await svc.gateway.registered_code(op['new_code'], op['inn']))['status'] == 'EMITTED'
    else:
        with pytest.raises(ValueError): await svc.gateway.registered_code(op['new_code'], op['inn'])


@pytest.mark.parametrize('at_poll', [False, True])
async def test_cancel_definitively_rejected_order_releases_reservation(svc, at_poll):
    op = await svc.create(CODE, 30, str(uuid4()))
    job = svc.store.one('SELECT * FROM division_jobs WHERE target=?', (op['id'],))
    original = svc.gateway.oms
    async def rejected(inn, path, *args, **kwargs):
        if at_poll and path.endswith('/order/status'):
            return [{'bufferStatus':'REJECTED', 'errorMessage':'Заказ отклонён'}]
        if not at_poll and path.endswith('/order'): raise RemoteError('Заказ отклонён')
        return await original(inn, path, *args, **kwargs)
    svc.gateway.oms = rejected
    await svc.submit(job['id'], 'demo')
    if at_poll: await svc.poll_order(op['id'])
    assert (await svc.scan(CODE))['reserved'] == 30
    svc.cancel(job['id'])
    assert (await svc.scan(CODE))['reserved'] == 0
    assert svc.operation(op['id'])['state'] == 'cancelled'
