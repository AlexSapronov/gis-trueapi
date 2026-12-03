"""One-off selected-organization previews never consume the official checkpoint."""
import sqlite3
import subprocess
import xml.etree.ElementTree as ET

import pytest
from accounting_export import AccountingExporter
from tools.preview_accounting_inventory import ReadOnlyWarehouse, preview, defer_scheduler, stop_current
from test_warehouse import store, svc, document, ORG, ORG2
from test_accounting_export import NOW, ki, scan, Api, Owned


@pytest.mark.asyncio
async def test_partial_preview_filters_scans_by_selected_org_and_preserves_checkpoint(tmp_path,store,svc):
    included=document(store);scan(store,included,ki('included'),quantity=10)
    excluded=document(store);scan(store,excluded,ki('excluded'),quantity=20)
    with store.connection(True) as db:
        db.execute('UPDATE warehouse_documents SET org_inn=? WHERE id=?',(ORG2,excluded['id']))
    exporter=AccountingExporter(lambda:store,lambda:svc,tmp_path/'official',lambda:[ORG,ORG2],[28])
    with exporter.db() as db:
        db.execute('INSERT INTO baseline VALUES(?,?)',(ki('baseline'),100))
    service_api=Api();svc.client=service_api
    owned=Owned([{'requestedCis':ki('owned')}])
    data,count,_=await preview(ReadOnlyWarehouse(store.path),svc,[ORG],[28],NOW.isoformat(),[ORG2],owned)
    root=ET.fromstring(data)
    assert root.attrib['Mode']=='partial'
    assert root.attrib['Organizations']==ORG and root.attrib['ExcludedOrganizations']==ORG2
    assert {row.findtext('Code') for row in root}=={ki('included'),ki('owned')}
    assert count==2 and ki('excluded') not in {code for codes,_ in service_api.requests for code in codes}
    with exporter.db() as db:
        assert db.execute('SELECT successful FROM state').fetchone()[0]==0
        assert dict(db.execute('SELECT code,quantity FROM baseline'))=={ki('baseline'):100}
        assert db.execute('SELECT count(*) FROM runs').fetchone()[0]==0


def test_read_only_store_rejects_writes(store):
    readonly=ReadOnlyWarehouse(store.path)
    with pytest.raises(RuntimeError):
        with readonly.connection(True):pass
    with readonly.connection() as db:
        with pytest.raises(sqlite3.OperationalError,match='readonly'):
            db.execute("UPDATE warehouse_documents SET number='changed'")


def test_defer_only_changes_attempt_time_and_message(tmp_path,store,svc):
    exporter=AccountingExporter(lambda:store,lambda:svc,tmp_path/'official',lambda:[ORG],[28])
    with exporter.db() as db:
        db.execute('INSERT INTO baseline VALUES(?,?)',(ki(),42))
        db.execute('UPDATE state SET successful=1')
    defer_scheduler(exporter.folder,now=12345)
    with exporter.db() as db:
        state=db.execute('SELECT * FROM state').fetchone()
        assert state['attempted']==12345 and state['successful']==1
        assert 'остановлено вручную' in state['error']
        assert dict(db.execute('SELECT code,quantity FROM baseline'))=={ki():42}


def test_service_is_started_even_if_deferral_fails(tmp_path):
    calls=[]
    def execute(command,**kwargs):
        calls.append(command)
        if '--defer-folder' in command:
            raise subprocess.CalledProcessError(1,command)
    with pytest.raises(subprocess.CalledProcessError):
        stop_current('gis-trueapi.service',tmp_path,{},execute)
    assert calls[0]==['systemctl','stop','gis-trueapi.service']
    assert calls[-1]==['systemctl','start','gis-trueapi.service']
