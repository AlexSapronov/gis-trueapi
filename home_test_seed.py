"""Artificial scenarios. Idempotent seed uses its own registry; never resets user data."""
import json
from pathlib import Path

GTIN = '04640638345218'


def code(serial):
    # Radio template: 20-character serial, 44 artificial crypto characters.
    serial = serial.ljust(20, 'X')
    tail = ('ArtificialTESTcrypto+/="\\' * 3)[:44]
    return '01' + GTIN + '21' + serial + '\x1d91EE12\x1d92' + tail


SCENARIOS = [
    ('TEST-RECEIPT', 'receipt', 100, ['INTRODUCEDQ100R1'], 'Приёмка известных КМ'),
    ('TEST-PN', 'pn', 100, ['INTRODUCEDQ100PN'], 'Выберите PN, затем проверка'),
    ('TEST-SHIP', 'shipment', 100, ['INTRODUCEDQ40S1', 'INTRODUCEDQ60S2'], '40 + 60 шт.; затем повтор'),
    ('TEST-REJECT', 'shipment', 100, ['EMITTEDQ100BAD', 'INTRODUCEDQ101OVER', 'INTRODUCEDQ100GOOD'], 'Отклонение; физическое изъятие; исправление'),
    ('TEST-OWNER', 'shipment', 100, ['WRONGOWNERQ100'], 'Другой владелец; изъятие'),
    ('TEST-GTD-WAIT', 'shipment', 100, ['INTRODUCEDQ100G1'], 'Ожидание бухгалтерской накладной'),
    ('TEST-GTD-SPLIT', 'shipment', 100, ['INTRODUCEDQ100G2'], 'Разбивка 40/60; выбор исходного КМ и разделение'),
    ('TEST-NETWORK', 'shipment', 100, ['INTRODUCEDQ100NET'], 'Задержки и временная недоступность проверки'),
    ('TEST-CONCURRENT', 'shipment', 100, ['INTRODUCEDQ100CC'], 'Два устройства: конфликт версии и повтор'),
    ('TEST-CLOSED', 'shipment', 100, ['INTRODUCEDQ100CL'], 'Закройте/измените/удалите в админке перед отправкой очереди'),
]


def seed():
    from config import settings
    if settings.environment != 'test' or not settings.is_mock or settings.accounting_export_enabled:
        raise RuntimeError('Seed is restricted to isolated test/mock environment')
    from tokens import FileTokenStore
    from warehouse_store import WarehouseStore
    from warehouse_mobile import initialize
    from warehouse_excel import scan_data
    tokens = FileTokenStore(settings.tokens_file)
    for org in settings.organizations:
        if not tokens.has(org['inn']):
            tokens.set(org['inn'], 'mock-home-test-' + org['inn'])
    # Bootstrap is synchronous, before serving. Reuse the outer transaction for
    # store.create/start + seed registry, so a killed bootstrap cannot duplicate.
    from contextlib import contextmanager
    class SeedStore(WarehouseStore):
        outer = None
        @contextmanager
        def connection(self, write=False):
            if self.outer is not None:
                yield self.outer
            else:
                with self.database.transaction(write) as c:
                    yield c
    store = SeedStore(settings.warehouse_db)
    initialize(store)
    with store.connection(True) as c:
        c.execute('CREATE TABLE IF NOT EXISTS home_test_seed (name TEXT PRIMARY KEY, document_id TEXT NOT NULL)')
    scenarios = SCENARIOS + [(f'TEST-PAGE-{i:03}', 'shipment', 100, [], 'Пагинация') for i in range(1, 62)]
    manifest = []
    for number, kind, qty, serials, expected in scenarios:
        with store.connection() as c:
            prior = c.execute('SELECT document_id FROM home_test_seed WHERE name=?', (number,)).fetchone()
        if prior:
            doc_id = prior[0]
        else:
            # A single bootstrap process runs before Uvicorn admits traffic.
            header = dict(kind='receipt' if kind == 'pn' else kind, number=number,
                          date='2026-12-09', org_inn='0000000001', org_name='ТЕСТ · организация 1',
                          recipient_name='ТЕСТ · получатель', strict_owner=True)
            if kind == 'pn':
                header['receipt_mode'] = 'pn'
            lines = [dict(gtin='' if kind == 'pn' else GTIN, pn='TEST-PN-1', pn_source='test', quantity=qty)]
            known = [{**scan_data(code(s)), 'quantity': qty} for s in serials] if kind == 'receipt' else []
            with store.connection(True) as c:
                store.outer = c
                try:
                    doc = store.create(header, lines, known)
                    doc = store.start(doc['id'])
                    doc_id = doc['id']
                finally:
                    store.outer = None
                c.execute('UPDATE warehouse_documents SET check_on_scan=1 WHERE id=?', (doc_id,))
                if number.startswith('TEST-GTD'):
                    c.execute("UPDATE warehouse_documents SET gtd_required=1,gtd_state=? WHERE id=?",
                              ('ready' if number.endswith('SPLIT') else 'pending', doc_id))
                    if number.endswith('SPLIT'):
                        for pos, quantity in enumerate((40, 60)):
                            c.execute('INSERT INTO warehouse_gtd_rows VALUES (?,?,?,?,?,?,?,?,?)',
                                      (doc_id, pos, 'TEST-GOOD', GTIN, quantity, f'TEST-GTD-{pos}', 'TEST', pos + 1))
                c.execute('INSERT INTO home_test_seed VALUES (?,?)', (number, doc_id))
        manifest.append(dict(number=number, document_id=doc_id, operation='receipt' if kind=='pn' else kind,
                             quantity=qty, pn='TEST-PN-1', expected=expected, codes=[code(s) for s in serials]))
    destination = settings.warehouse_db.parent / 'test-manifest.json'
    destination.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
    return manifest


if __name__ == '__main__':
    seed()
