import io
import json
import sqlite3
from datetime import datetime
from pathlib import Path

import openpyxl
from warehouse_analytics import MSK, aggregate, archive_week, read_events, weekly_window, workbook


def fixture_db(path):
    with sqlite3.connect(path) as db:
        db.executescript("""
        CREATE TABLE warehouse_documents(id TEXT,kind TEXT,number TEXT);
        CREATE TABLE warehouse_events(id INTEGER PRIMARY KEY,document_id TEXT,created_at TEXT,action TEXT,actor TEXT,details TEXT);
        CREATE TABLE warehouse_scans(id TEXT, document_id TEXT);
        INSERT INTO warehouse_documents VALUES ('r','receipt','=HYPERLINK("x")'),('s','shipment','S1');
        INSERT INTO warehouse_scans VALUES ('old','r');
        """)
        def add(doc,at,action,detail,actor="warehouse"):
            db.execute("INSERT INTO warehouse_events(document_id,created_at,action,actor,details) VALUES(?,?,?,?,?)",
                       (doc,at,action,actor,json.dumps(detail)))
        for doc,second,device in [('r',0,'a'),('r',3,'a'),('r',4,'b'),('s',0,'a'),('s',5,'a')]:
            at=f"2026-12-11T09:00:{second:02d}+00:00"
            add(doc,at,"scan_added",{"id":f"{doc}{second}","scanned_at":at,"device_id":device,"raw_code":"SECRET"})
        add('r',"2026-12-11T09:01:00+00:00","scan_removed",{})
        add('r',"2026-12-11T09:02:00+00:00","scan_removed_for_gtd_split",{})
        add('r',"2026-12-11T12:00:00+00:00","scan_added",{"scanned_at":"2026-12-11T12:00:00+00:00"})
        add('s',"2026-12-11T09:05:00+00:00","completed",{})
    return path


def test_weekly_cutoff():
    assert weekly_window(datetime(2026,12,11,14,59,tzinfo=MSK))[1].day==4
    start,end=weekly_window(datetime(2026,12,12,9,tzinfo=MSK))
    assert start.day==7 and end.day==11 and end.hour==15


def test_report(tmp_path,monkeypatch):
    path=fixture_db(tmp_path/"warehouse.sqlite3")
    before=path.read_bytes()
    start,end=weekly_window(datetime(2026,12,11,15,tzinfo=MSK))
    events,invalid,legacy=read_events(path)
    assert invalid==0 and legacy==1
    m=aggregate(events,start,end)
    assert m["receipt"]["scans"]==3 and m["shipment"]["scans"]==2
    assert m["receipt"]["median"]==2 and m["shipment"]["median"]==5
    assert m["receipt"]["device_median"]==3
    assert m["receipt"]["task_size_median"]==3
    assert m["receipt"]["removals"]==m["receipt"]["splits"]==1
    assert m["shipment"]["completed"]==1
    data=workbook(path,start,end)
    book=openpyxl.load_workbook(io.BytesIO(data))
    assert "Аномалии" in book.sheetnames and "Нагрузка" in book.sheetnames
    assert book["Задания"]["B2"].data_type=="s"
    assert all("SECRET" not in str(cell.value) for ws in book for row in ws for cell in row)
    assert path.read_bytes()==before
    monkeypatch.setenv("WAREHOUSE_ANALYTICS_DIR",str(tmp_path/"reports"))
    archived=archive_week(path,end)
    original=archived.read_bytes()
    assert archive_week(path,end)==archived and archived.read_bytes()==original
