import sys
from datetime import datetime

import pytest

import accounting_export as module
from tools import deliver_accounting_exports as sender
from tools.accounting_calendar import paused


def stamp(value):
    return datetime.fromisoformat(value + '+03:00').timestamp()


@pytest.mark.asyncio
async def test_holiday_schedule(tmp_path, monkeypatch):
    exchange = module.AccountingExchange(None, None, tmp_path, None, [])
    inventory, scans = exchange.streams.values()
    audit = stamp('2027-01-11T05:00')
    opening = stamp('2027-01-11T08:00')
    before = stamp('2026-12-30T23:59:59')
    assert not paused(before)
    assert module.next_workday_export(before, before) == opening
    for value in ('2026-12-31T00:00', '2027-01-04T10:00', '2027-01-10T23:59:59'):
        now = stamp(value)
        monkeypatch.setattr(module.time, 'time', lambda: now)
        assert not await inventory.tick()
        assert not await scans.tick()
        assert inventory._begin_run(True, False) is None
        assert inventory._begin_run(False, False, transition_only=True) is None
        assert scans._begin_run(True, False) is None
    now = stamp('2027-01-11T00:00')
    assert not paused(now)
    with inventory.db() as db:
        assert inventory._schedule(db, now) == (audit, audit, False)
        assert inventory._schedule(db, audit) == (audit, audit, True)
    with scans.db() as db:
        assert scans._schedule(db, now)[0] == opening
        assert scans._schedule(db, opening)[0] == opening


def test_delivery_pause(monkeypatch):
    calls = []
    monkeypatch.setattr(sys, 'argv', ['sender', '--source', 'src', '--destination', 'dst', '--ledger', 'db'])
    monkeypatch.setattr(sender, 'deliver', lambda *args: (calls.append(args), 0))
    monkeypatch.setattr(sender.time, 'time', lambda: stamp('2027-01-10T23:59:59'))
    assert sender.main() == 0 and not calls
    monkeypatch.setattr(sender.time, 'time', lambda: stamp('2027-01-11T00:00'))
    assert sender.main() == 0 and len(calls) == 1
