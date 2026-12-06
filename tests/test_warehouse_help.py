import pytest
from test_warehouse import store,svc,clients,document,code
from warehouse_store import WarehouseError


def test_help_before_any_check_is_durable_and_idempotent(store):
    doc=document(store)
    args=dict(document_id=doc['id'],version=doc['version'],revision=doc['revision'],
        reason='label',message='',request_id='help-1',pending_count=2,pending_code=code())
    first=store.request_help(**args)
    assert store.request_help(**args)=={'id':first['id'],'duplicate':True}
    issue=store.issue(doc['id'],first['id'])
    assert issue['snapshot']['result'] is None
    assert issue['snapshot']['help_context']['pending_count']==2
    assert 'этикеткой' in issue['message']
    assert store.get(doc['id'])['open_issues']==1
    with pytest.raises(WarehouseError):store.request_help(**{**args,'reason':'damaged'})


def test_help_rejects_stale_snapshot_and_disabled_feature(store):
    doc=document(store)
    with pytest.raises(WarehouseError):
        store.request_help(doc['id'],doc['version'],doc['revision']+1,'other','','request')
    values=store.application_settings();values['values']['report_issues']=False
    store.update_settings(values['revision'],values['values'])
    with pytest.raises(WarehouseError):
        store.request_help(doc['id'],doc['version'],doc['revision'],'other','','request')


def test_help_records_device_and_operator_claim_in_audit(clients,store):
    _,worker=clients;doc=document(store)
    headers={'X-Warehouse-Device':'tsd-2','X-Warehouse-Operator':'%D0%98%D0%B2%D0%B0%D0%BD'}
    response=worker.post('/api/warehouse/documents/'+doc['id']+'/help',headers=headers,
        json={'version':doc['version'],'revision':doc['revision'],'reason':'connection','request_id':'request'})
    assert response.status_code==200,response.text
    event=store.issue_events(doc['id'],response.json()['id'])['events'][0]
    assert event['details']['operator_claim']=={'device':'tsd-2','operator':'Иван'}
