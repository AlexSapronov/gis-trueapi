"""SMB delivery queues only committed XML, independently of export checkpoints."""
import importlib.util
from pathlib import Path
import sqlite3

import pytest

SPEC = importlib.util.spec_from_file_location('accounting_delivery', Path(__file__).parents[1] / 'tools/deliver_accounting_exports.py')
delivery = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(delivery)


def generation(folder, index=1, *, kind='inventory', state='completed', content=b'<XML/>', legacy=False):
    folder.mkdir(parents=True, exist_ok=True)
    at = f'2026-12-04T10:{index:02d}:00+00:00'
    run = f'20261204T10{index:02d}00Z-{index:012x}'
    with sqlite3.connect(folder / '.state.sqlite3') as db:
        db.execute('CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY, created_at TEXT, kind TEXT, state TEXT)')
        db.execute('INSERT INTO runs VALUES(?,?,?,?)', (run, at, kind, state))
    target = folder / run
    target.mkdir()
    for role in (('inventory', 'scans') if kind == 'both' else (kind,)):
        name = delivery.filename(role, at)
        (target / (role+'.xml' if legacy else name)).write_bytes(content)
    return run, delivery.filename('inventory' if kind == 'both' else kind, at)


@pytest.fixture
def locations(tmp_path, monkeypatch):
    source, target = tmp_path / 'source', tmp_path / 'share'
    source.mkdir(); target.mkdir()
    monkeypatch.setattr(delivery, 'require_smb_mount', lambda path: None)
    return source, target, tmp_path / 'delivery.sqlite3'


def test_backlog_both_streams_legacy_and_consumed_files_not_recreated(locations):
    source, target, ledger = locations
    generation(source, 1, kind='both', legacy=True)
    generation(source, 2)
    generation(source/'scans', 3, kind='scans')
    generation(source, 4, state='pending')
    generation(source, 5, state='failed')
    source_before = (source/'.state.sqlite3').read_bytes()
    assert delivery.deliver(*locations) == (4, 0)
    assert sorted(p.name for p in target.iterdir()) == [
        'BCIB_202612041301.xml', 'BCIB_202612041303.xml', 'TRS_202612041301.xml', 'TRS_202612041302.xml']
    for file in target.iterdir(): file.unlink()
    assert delivery.deliver(*locations) == (0, 0)
    assert not list(target.iterdir())
    generation(source/'scans', 6, kind='scans', content=b'<NEW/>')
    assert delivery.deliver(*locations) == (1, 0)
    assert (target/'BCIB_202612041306.xml').read_bytes() == b'<NEW/>'
    assert (source/'.state.sqlite3').read_bytes() == source_before


def test_disconnection_and_failed_copy_retry_without_marking_delivered(locations, monkeypatch):
    source, target, ledger = locations
    generation(source)
    original = delivery.require_smb_mount
    def offline(path): raise OSError('Share is offline')
    monkeypatch.setattr(delivery, 'require_smb_mount', offline)
    with pytest.raises(OSError): delivery.deliver(*locations)
    assert not list(target.iterdir())
    monkeypatch.setattr(delivery, 'require_smb_mount', original)
    replace = delivery.os.replace
    def denied(*args): raise PermissionError('Network interrupted')
    monkeypatch.setattr(delivery.os, 'replace', denied)
    assert delivery.deliver(*locations) == (0, 1)
    assert not list(target.iterdir())
    monkeypatch.setattr(delivery.os, 'replace', replace)
    assert delivery.deliver(*locations) == (1, 0)


def test_filename_collision_waits_without_overwriting_other_stream_progresses(locations):
    source, target, ledger = locations
    _, name = generation(source, content=b'<NEW/>')
    generation(source/'scans', kind='scans')
    (target/name).write_bytes(b'<OLD/>')
    assert delivery.deliver(*locations) == (1, 1)
    assert (target/name).read_bytes() == b'<OLD/>'
    (target/name).unlink()
    assert delivery.deliver(*locations) == (1, 0)
    assert (target/name).read_bytes() == b'<NEW/>'


def test_existing_identical_xml_is_acknowledged_and_never_resent(locations):
    source, target, ledger = locations
    _, name = generation(source)
    (target/name).write_bytes(b'<XML/>')
    assert delivery.deliver(*locations) == (1, 0)
    (target/name).unlink()
    assert delivery.deliver(*locations) == (0, 0)


def test_plain_local_directory_is_not_an_smb_mount(tmp_path):
    with pytest.raises(OSError, match='not mounted as SMB'):
        delivery.require_smb_mount(tmp_path)


def test_only_finished_xml_is_visible_after_atomic_rename(locations, monkeypatch):
    source, target, ledger = locations
    generation(source, content=b'<FULL/>')
    original = delivery.os.replace
    def inspect(temporary, final):
        assert not list(target.glob('*.xml'))
        assert temporary.suffix == '.tmp'
        assert temporary.read_bytes() == b'<FULL/>'
        original(temporary, final)
    monkeypatch.setattr(delivery.os, 'replace', inspect)
    assert delivery.deliver(*locations) == (1, 0)
    assert not list(target.glob('*.tmp'))


def test_failed_inventory_generation_blocks_later_deltas_but_not_scans(locations):
    source, target, ledger = locations
    run, name = generation(source, 1)
    (source/run/name).unlink()
    generation(source, 2, content=b'<DELTA/>')
    generation(source/'scans', 3, kind='scans')
    assert delivery.deliver(*locations) == (1, 2)
    assert [p.name for p in target.iterdir()] == ['BCIB_202612041303.xml']
    (source/run/name).write_bytes(b'<FULL/>')
    assert delivery.deliver(*locations) == (2, 0)
