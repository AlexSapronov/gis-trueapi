"""Explicit paper-UPD withdrawal through the existing GIS Windows signer."""
from local_work import run_local
from operation_diagnostics import timed_async, safe_failure
import asyncio
import base64
from collections import Counter, defaultdict
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import hmac
import json
import logging
import re
import secrets
import sqlite3
import time
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from datamatrix import parse
from warehouse_store import WarehouseError, now
from warehouse_status import stage
from warehouse_gtd import parse_gtd_file

LOG = logging.getLogger(__name__)
LOCKED = ('queued', 'leased', 'sending', 'accepted', 'unknown', 'review')
EXPORT_COUNTRIES = {'112': ('Беларусь', 9), '051': ('Армения', 8),
                    '398': ('Казахстан', 12), '417': ('Кыргызстан', 14)}
EXPORT_REASONS = {'EAS_TRADE_' + country: country for country in EXPORT_COUNTRIES}


def plan_reason(body):
    if body['action'] == 'EAS_TRADE':
        return 'EAS_TRADE_' + body['destination_country_code']
    return body['action']


def initialize(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS paper_document_settings(
            document_id TEXT PRIMARY KEY, without_edo INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS paper_withdrawals(
            id TEXT PRIMARY KEY,document_id TEXT NOT NULL,version INTEGER NOT NULL,
            body TEXT NOT NULL,sha256 TEXT NOT NULL,manifest TEXT NOT NULL,
            state TEXT NOT NULL,remote_id TEXT,error TEXT NOT NULL DEFAULT '',
            lease TEXT,lease_until REAL,created_at TEXT NOT NULL,updated_at TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS paper_withdrawal_document ON paper_withdrawals(document_id,created_at);
        CREATE TABLE IF NOT EXISTS paper_withdrawal_codes(cis TEXT PRIMARY KEY,job_id TEXT NOT NULL);
    ''')


def public_job(row):
    return {key:row[key] for key in ('id','state','remote_id','error','created_at','updated_at')} if row else None


def latest(db, document_id):
    return db.execute('SELECT * FROM paper_withdrawals WHERE document_id=? ORDER BY rowid DESC LIMIT 1', (document_id,)).fetchone()


def locked(db, document_id):
    return db.execute('SELECT 1 FROM paper_withdrawals WHERE document_id=? AND state IN (?,?,?,?,?,?) LIMIT 1',
                      (document_id, *LOCKED)).fetchone() is not None


def accounting_links(db, doc):
    from shipment_report import latest_accounting_items
    item = latest_accounting_items(db).get(doc['id'])
    if not item:
        return []
    if (item.get('org_inn'),item.get('recipient_inn')) != (doc['org_inn'],doc['recipient_inn']):
        raise WarehouseError('ИНН сторон бухгалтерской накладной изменились. Повторите загрузку.',409)
    return item.get('accounting_links') or []


def link_key(link):
    return str(link['good_id']), link['declaration'], link['quantity']


def check_link_structure(doc, links):
    if not links or Counter(map(link_key, links)) != Counter(map(link_key, doc['gtd_rows'])):
        raise WarehouseError('Бухгалтерская накладная не соответствует актуальной разбивке ГТД',409)


def links_digest(links):
    return hashlib.sha256(serialized(links).encode()).hexdigest()


def rubles(value):
    try:
        raw = str(value).strip().replace(',', '.')
        if not re.fullmatch(r'[0-9]{1,15}(?:\.[0-9]{1,2})?', raw):
            raise ValueError()
        price = Decimal(raw)
        if not price.is_finite() or price < 0:
            raise ValueError()
        return format(price, '.2f')
    except (ValueError, InvalidOperation):
        raise WarehouseError('Введите рублёвую цену за единицу с НДС (до двух знаков после запятой)')


def refresh_accounting_links(doc, links, rows):
    """Refresh the exact historical allocation, never allocate new GTD or scan rows."""
    check_link_structure(doc, links)
    numbers = {str(x.get('source_number', x.get('number')) or '').strip() for x in links}
    if len(numbers) != 1 or not next(iter(numbers)):
        raise WarehouseError('Для отдельного обновления нужен один ранее связанный номер УПД',409)
    number = next(iter(numbers))
    selected = [r for r in rows if r['number'] == number and
                (r['from_inn'], r['to_inn']) == (doc['org_inn'], doc['recipient_inn'])]
    if not selected:
        raise WarehouseError('В файле не найден ранее связанный УПД с теми же ИНН сторон',409)
    marked = {str(x['good_id']) for x in doc['shipment_items'] if x['gtin']}
    selected = [r for r in selected if str(r['good_id']) in marked]
    if Counter(map(link_key, selected)) != Counter(map(link_key, links)):
        raise WarehouseError('Состав, количества или ГТД маркируемых строк УПД отличаются от сохранённой разбивки; обновление отменено',409)
    if any(r.get('withdrawal_error') for r in selected):
        raise WarehouseError(next(r['withdrawal_error'] for r in selected if r.get('withdrawal_error')),409)
    dates = {r.get('document_date') for r in selected}
    if len(dates) != 1 or None in dates:
        raise WarehouseError('В загруженном УПД должны быть одна дата и один номер',409)
    fields = ('number','good_id','declaration','quantity','from_inn','to_inn','document_date','unit_price','rub_unit_price','currency','is_return')
    # Multiple identical allocation keys are acceptable only when their metadata agree.
    by_key = {}
    for row in selected:
        item = {k:row[k] for k in fields if k in row}
        key = link_key(item)
        if key in by_key and by_key[key] != item:
            raise WarehouseError('Неоднозначные реквизиты одинаковых строк УПД',409)
        by_key[key] = item
    return [dict(by_key[link_key(old)]) for old in links]


def save_accounting_revision(db, doc, links, source):
    # Append an immutable report; the original import stays available for audit.
    item = dict(document_id=doc['id'], number=doc['number'], org_inn=doc['org_inn'],
                recipient_inn=doc['recipient_inn'], invoice_id=doc.get('invoice_id'),
                recipient_name=doc.get('recipient_name',''), gtd_state=doc.get('gtd_state'), status='skipped',
                accounting_metadata_only=True, accounting_links=links, accounting_source=source)
    db.execute('INSERT INTO warehouse_bulk_reports VALUES (?,?,?)',
               (uuid4().hex, now(), json.dumps(dict(results=[item]), ensure_ascii=False)))


def backfill_legacy_accounting(store, allocator, excluded_ids):
    """Only recover exact, unused accounting rows for uniquely linked legacy tasks.

    A partial or ambiguous match is intentionally left for document-scoped review.
    This path does not rerun FIFO, modify scans, or replace current/manual prices.
    """
    def identity(org, recipient, link):
        return (org, recipient, link.get('source_number',link.get('number')),
                str(link['good_id']), link['declaration'])

    available = [r for i,r in enumerate(allocator.rows) if allocator.remaining[i] == r['quantity']]
    if not available:
        return []
    available_keys = {identity(r['from_inn'],r['to_inn'],r) for r in available}
    with store.connection(True) as db:
        from shipment_report import latest_accounting_items
        latest_items = latest_accounting_items(db)
        owners = defaultdict(set)
        for doc_id,item in latest_items.items():
            for link in item.get('accounting_links') or []:
                owners[identity(item.get('org_inn'),item.get('recipient_inn'),link)].add(doc_id)
        refreshed = []
        for doc_id,item in latest_items.items():
            links = item.get('accounting_links') or []
            if doc_id in excluded_ids or not links or not any(
                    not x.get('document_date') or not x.get('from_inn') or not x.get('to_inn') for x in links):
                continue
            keys = {identity(item.get('org_inn'),item.get('recipient_inn'),x) for x in links}
            if not keys <= available_keys or any(owners[key] != {doc_id} for key in keys):
                continue
            header = db.execute('SELECT * FROM warehouse_documents WHERE id=?',(doc_id,)).fetchone()
            if not header or header['kind'] != 'shipment' or header['deleted_at'] or header['archived_at'] or header['shipped_at']:
                continue
            job = latest(db,doc_id)
            if job and job['state'] in (*LOCKED,'done'):
                continue
            doc = store._snapshot(db,doc_id)
            if stage(doc) != 'packing_ready' or (doc.get('marking_policy') or {}).get('action') != 'withdraw':
                continue
            if (item.get('org_inn'),item.get('recipient_inn')) != (doc['org_inn'],doc['recipient_inn']):
                continue
            try:
                # Validate against the complete workbook first; an allocated row
                # cannot make a partial invoice look like an exact match.
                updated = refresh_accounting_links(doc,links,allocator.rows)
                if any(owners[identity(doc['org_inn'],doc['recipient_inn'],x)] != {doc_id} for x in updated):
                    continue
                if any(r['number']==updated[0]['number'] and
                       identity(r['from_inn'],r['to_inn'],r) in keys and
                       allocator.remaining[i] != r['quantity'] for i,r in enumerate(allocator.rows)):
                    continue
            except WarehouseError:
                continue
            save_accounting_revision(db,doc,updated,'bulk_legacy_xlsx')
            refreshed.append(doc['number'])
        return refreshed


def build_export_plan(db, doc, country, action_date):
    """EAEU export without mutual recognition: LK_RECEIPT / EAS_TRADE."""
    name, length = EXPORT_COUNTRIES[country]
    recipient = doc['recipient_inn']
    if not re.fullmatch(r'[0-9]{%d}' % length, recipient or ''):
        raise WarehouseError(f'{name}: налоговый номер покупателя должен содержать {length} цифр (ToINN: {recipient or "не указан"})')
    links = accounting_links(db, doc)
    if links:
        check_link_structure(doc, links)
        for link in links:
            if (link.get('from_inn'), link.get('to_inn')) != (doc['org_inn'], recipient):
                raise WarehouseError('FromINN/ToINN бухгалтерского файла не совпадают с заданием', 409)
            if link.get('is_return', '0') not in ('0', '0.0', 'False'):
                raise WarehouseError('Экспорт не поддерживает возвраты', 409)
    pns = {line['gtin']: line['pn'] for line in doc['lines'] if line['gtin']}
    details = {x['scan_id']: x for x in doc['result']['codes']}
    manifest, products = [], []
    for scan in doc['scans']:
        parsed = parse(scan['full_code'])
        key = scan.get('document_gtin') or scan['gtin']
        detail = details.get(scan['id']) or {}
        quantity = detail.get('quantity')
        if (not parsed.structure_valid or parsed.normalized_cis != scan['cis'] or key not in pns
                or detail.get('cis') != scan['cis'] or detail.get('errors')
                or type(quantity) is not int or quantity <= 0):
            raise WarehouseError('Нет достоверного сопоставления PN и количества для каждого скана', 409)
        manifest.append(dict(scan_id=scan['id'], cis=parsed.api_cis, quantity=quantity, pn=pns[key], price=None))
        products.append(dict(cis=parsed.api_cis))
    if not products or len(products) > 30000 or len({x['cis'] for x in products}) != len(products):
        raise WarehouseError('Для вывода требуется от 1 до 30000 уникальных КМ')
    today = datetime.now(ZoneInfo('Europe/Moscow')).date().isoformat()
    return doc, dict(inn=doc['org_inn'], action='EAS_TRADE', action_date=action_date or today,
                     destination_country_code=country, importer_id=recipient, products=products), manifest


def build_plan(db, store, document_id, reason='PRODUCTION_USE', action_date=None):
    doc = store._snapshot(db, document_id, include_deleted=True)
    if doc.get('shipment_mode') == 'samples':
        from sample_shipments import build_sample_plan
        return build_sample_plan(doc, action_date=action_date)
    setting = db.execute('SELECT without_edo FROM paper_document_settings WHERE document_id=?',(document_id,)).fetchone()
    if not setting or not setting[0]:
        raise WarehouseError('Для прямого вывода отметьте «Без ЭДО» в этой накладной',409)
    if (doc.get('marking_policy') or {}).get('action') != 'withdraw':
        raise WarehouseError('В справочнике покупателя должен быть выбран «Вывод из оборота»',409)
    if doc['kind'] != 'shipment' or doc.get('deleted_at') or doc.get('archived_at') or stage(doc) != 'packing_ready':
        raise WarehouseError('Вывод доступен после полной проверки КМ и распределения по ГТД',409)
    if reason in EXPORT_REASONS:
        return build_export_plan(db, doc, EXPORT_REASONS[reason], action_date)
    if reason not in ('PRODUCTION_USE','OWN_USE'):
        raise WarehouseError('Выберите допустимую причину вывода')
    links = accounting_links(db,doc)
    if not links:
        raise WarehouseError('Загрузите бухгалтерскую накладную с Number, Date и Price',409)
    if Counter((str(x['good_id']),x['declaration'],x['quantity']) for x in links) != Counter(
            (str(x['good_id']),x['declaration'],x['quantity']) for x in doc['gtd_rows']):
        raise WarehouseError('Бухгалтерская накладная не соответствует актуальной разбивке ГТД',409)
    if any(x.get('withdrawal_error') for x in links):
        raise WarehouseError(next(x['withdrawal_error'] for x in links if x.get('withdrawal_error')),409)
    if any(not x.get('document_date') or not x.get('from_inn') or not x.get('to_inn') for x in links):
        raise WarehouseError('Не сохранены реквизиты бумажного УПД. Загрузите бухгалтерский XLSX в этой карточке.',409)
    numbers = {str(x.get('number') or '').strip() for x in links}
    dates = {x.get('document_date') for x in links}
    if len(numbers) != 1 or not next(iter(numbers)) or len(dates) != 1 or None in dates:
        raise WarehouseError('Нужны один номер Number и одна дата Date бумажного УПД на всю накладную',409)
    number, document_date = next(iter(numbers)), next(iter(dates))
    if len(number) > 255:
        raise WarehouseError('Номер бумажного УПД длиннее 255 символов')
    today = datetime.now(ZoneInfo('Europe/Moscow')).date()
    if date.fromisoformat(document_date) > today:
        raise WarehouseError('Дата бумажного УПД не может быть в будущем')
    if not re.fullmatch(r'(?:\d{10}|\d{12})',doc['recipient_inn']):
        raise WarehouseError('Для вывода нужен российский ИНН покупателя')
    prices = defaultdict(set)
    for link in links:
        if link.get('from_inn') != doc['org_inn'] or link.get('to_inn') != doc['recipient_inn']:
            raise WarehouseError('FromINN/ToINN бухгалтерского файла должны совпадать с продавцом и покупателем задания',409)
        if link.get('is_return','0') not in ('0','0.0','False'):
            raise WarehouseError('Вывод по бумажному УПД не поддерживает возвраты',409)
        value = link.get('rub_unit_price')
        if value is None:
            if link.get('currency') not in ('643','RUB','RUR'):
                raise WarehouseError('Валютный УПД: укажите фактическую рублёвую цену за единицу с НДС из Фларпа',409)
            value = link.get('unit_price')
        if value is None:
            raise WarehouseError('Нет Price в сохранённых данных. Укажите цену с НДС или загрузите бухгалтерский XLSX.',409)
        price = Decimal(value)
        if not price.is_finite() or price < 0:
            raise WarehouseError('Некорректная цена Price')
        kop = int((price * 100).quantize(Decimal('1'),rounding=ROUND_HALF_UP))
        if kop > 99999999999999999:
            raise WarehouseError('Цена превышает предел ЧЗ')
        matches = {x['gtin'] for x in doc['shipment_items'] if str(x['good_id']) == str(link['good_id']) and x['gtin']}
        if len(matches) != 1:
            raise WarehouseError('Неоднозначное соответствие GoodId и GTIN бухгалтерской накладной',409)
        prices[next(iter(matches))].add(kop)
    if any(len(values) != 1 for values in prices.values()):
        raise WarehouseError('У позиции разные цены в бухгалтерских строках; автоматический выбор цены невозможен',409)
    pns = {line['gtin']:line['pn'] for line in doc['lines'] if line['gtin']}
    details = {x['scan_id']:x for x in doc['result']['codes']}
    manifest, products = [], []
    for scan in doc['scans']:
        parsed = parse(scan['full_code'])
        key = scan.get('document_gtin') or scan['gtin']
        detail = details.get(scan['id']) or {}
        quantity = detail.get('quantity')
        if (not parsed.structure_valid or parsed.normalized_cis != scan['cis'] or not prices.get(key)
                or detail.get('cis') != scan['cis'] or detail.get('errors') or type(quantity) is not int or quantity <= 0):
            raise WarehouseError('Нет достоверного сопоставления PN, цены и количества для каждого скана',409)
        cost = next(iter(prices[key]))
        manifest.append(dict(scan_id=scan['id'],cis=parsed.api_cis,quantity=quantity,pn=pns[key],price=cost))
        products.append(dict(cis=parsed.api_cis,product_cost=cost))
    if not products or len(products) > 30000 or len({x['cis'] for x in products}) != len(products):
        raise WarehouseError('Для вывода требуется от 1 до 30000 уникальных КМ')
    body = dict(inn=doc['org_inn'],buyer_inn=doc['recipient_inn'],action=reason,
                action_date=action_date or today.isoformat(),document_type='OTHER',
                document_number=number,document_date=document_date,primary_document_custom_name='УПД',products=products)
    return doc, body, manifest


def serialized(body):
    return json.dumps(body,ensure_ascii=False,sort_keys=True,separators=(',',':'))


def receipt_document_id(response):
    """ChZ may return a bare UUID rather than a JSON string after creation."""
    text = response.text.lstrip('\ufeff').strip()
    try:
        value = json.loads(text)
    except (ValueError,TypeError):
        value = text
    if isinstance(value,str):
        return str(UUID(value.strip()))
    if isinstance(value,dict):
        values = [value[key] for key in ('value','id','documentId','docId','uuid') if value.get(key) not in (None,'')]
        if values and all(isinstance(item,str) for item in values):
            ids = {str(UUID(item.strip())) for item in values}
            if len(ids) == 1:
                return ids.pop()
    raise ValueError('ЧЗ не вернул однозначный ID созданного документа')


def same_document_id(value, expected):
    try:
        return UUID(value) == UUID(expected)
    except (ValueError,TypeError,AttributeError):
        return False


def normalized_document_date(value):
    if not isinstance(value,str):
        raise ValueError('Нет даты документа')
    try:
        return datetime.fromisoformat(value).date().isoformat()
    except ValueError:
        return datetime.strptime(value,'%d.%m.%Y').date().isoformat()


def reconciliation_differences(info, original, remote_id):
    """Only normalize equivalent API representations, never change the deal."""
    differences = []
    if not same_document_id(info.get('number'),remote_id): differences.append('ID документа')
    if info.get('senderInn') != original['inn']: differences.append('ИНН продавца')
    if info.get('type') != 'LK_RECEIPT': differences.append('тип документа')
    body = info.get('body')
    if isinstance(body,str):
        try: body = json.loads(body)
        except ValueError: body = None
    if not isinstance(body,dict):
        return differences + ['тело документа ЧЗ не получено']
    labels = {'inn':'продавец в теле документа','buyer_inn':'ИНН покупателя','action':'причина вывода',
              'action_date':'дата вывода','document_number':'номер УПД','document_date':'дата УПД',
              'document_type':'тип первичного документа','primary_document_custom_name':'наименование первичного документа'}
    if original['action'] == 'EAS_TRADE':
        labels.update(destination_country_code='страна назначения', importer_id='налоговый номер импортёра')
    for key,label in labels.items():
        actual, expected = body.get(key), original.get(key)
        if key in ('action_date','document_date') and (actual is not None or expected is not None):
            try: actual, expected = normalized_document_date(actual), normalized_document_date(expected)
            except (ValueError,TypeError): actual = None
        if actual != expected: differences.append(label)
    aliases = {}
    for product in original['products']:
        cis = product['cis']; aliases[cis] = cis
        if len(cis)==38 and cis.startswith('01') and cis[16:18]=='21':
            aliases[cis[2:16]+cis[18:]] = cis
    try:
        products = body.get('products')
        if not isinstance(products,list): raise ValueError('Нет списка КМ')
        actual_codes = []
        for product in products:
            cis = aliases.get(product.get('cis'))
            if not cis or isinstance(product.get('product_cost'),bool): raise ValueError('Неизвестный КМ/цена')
            if product.get('partial_quantity') not in (None,0,'0','0.0'): raise ValueError('Частичный вывод')
            if original['action'] == 'EAS_TRADE':
                if product.get('product_cost') is not None: raise ValueError('Цена при экспорте')
                actual_codes.append((cis, None))
            else:
                actual_codes.append((cis,Decimal(str(product.get('product_cost')))))
        expected_codes = [(x['cis'], None if original['action'] == 'EAS_TRADE' else Decimal(str(x['product_cost']))) for x in original['products']]
        if Counter(actual_codes) != Counter(expected_codes): differences.append('КМ или цены')
    except Exception:
        differences.append('КМ, цены или признак частичного вывода')
    return differences


class PaperWithdrawals:
    def _pending_dispatches(self):
        with self.store_getter().connection() as db:
            ids = [r[0] for r in db.execute("SELECT id FROM paper_withdrawals WHERE state='accepted'")]
        return ids

    def _recover_dispatches(self):
        with self.store_getter().connection(True) as db:
            db.execute("UPDATE paper_withdrawals SET state='unknown',error='Сервис остановился во время отправки. Проверьте ЛК ЧЗ.',updated_at=? WHERE state='sending'",(now(),))

    def _read_unknown_dispatch(self, document_id, store):
        with store.connection() as db:
            row = latest(db,document_id)
            if not row or row['state'] != 'unknown':
                raise WarehouseError('Привязка доступна только при неизвестном результате отправки',409)
            row = dict(row)
        return row

    def _read_dispatch_state(self, job_id, store):
        with store.connection() as db:
            state = db.execute('SELECT state FROM paper_withdrawals WHERE id=?',(job_id,)).fetchone()[0]
        return state

    def _claim_dispatch(self, job_id, manifest, original, result, row, store):
        with store.connection(True) as db:
            current = db.execute('SELECT state,lease,lease_until FROM paper_withdrawals WHERE id=?',(job_id,)).fetchone()
            if current['state'] != 'leased' or current['lease'] != result.lease or current['lease_until'] < time.time():
                raise WarehouseError('Задание подписи отменено или истекло',409)
            doc, body, current_manifest = build_plan(db,store,row['document_id'],plan_reason(original),original['action_date'])
            if doc['version'] != row['version'] or serialized(body) != row['body'] or current_manifest != manifest:
                raise WarehouseError('Данные изменились во время проверки ЧЗ. Документ не отправлен.',409)
            db.execute("UPDATE paper_withdrawals SET state='sending',lease=NULL,lease_until=NULL,updated_at=? WHERE id=?",(now(),job_id))

    def _validate_signed_plan(self, manifest, original, row, store):
        with store.connection() as db:
            doc, body, current_manifest = build_plan(db,store,row['document_id'],plan_reason(original),original['action_date'])
            if doc['version'] != row['version'] or serialized(body) != row['body'] or current_manifest != manifest:
                raise WarehouseError('Данные отгрузки или бухгалтерской накладной изменились',409)

    def _read_signer_job(self, job_id, result, store):
        with store.connection() as db:
            row = db.execute('SELECT * FROM paper_withdrawals WHERE id=?',(job_id,)).fetchone()
            if (not row or row['state'] != 'leased' or (row['lease_until'] or 0) < time.time()
                    or not hmac.compare_digest(row['lease'] or '',result.lease)
                    or not hmac.compare_digest(row['sha256'],result.sha256)):
                raise WarehouseError('Задание подписи уже обработано, отменено или истекло',409)
            row = dict(row)
        return row

    def _reserve_withdrawal(self, body, document_id, manifest, reason, store, text, version):
        with store.connection(True) as db:
            current, fresh_body, fresh_manifest = build_plan(db,store,document_id,reason,body['action_date'])
            if current['version'] != version or serialized(fresh_body) != text or manifest != fresh_manifest:
                raise WarehouseError('Накладная или бухгалтерские данные изменились во время проверки',409)
            job_id, ts = uuid4().hex, now()
            db.execute('INSERT INTO paper_withdrawals(id,document_id,version,body,sha256,manifest,state,created_at,updated_at) VALUES(?,?,?,?,?,?,\'queued\',?,?)',
                       (job_id,document_id,version,text,hashlib.sha256(text.encode()).hexdigest(),json.dumps(manifest),ts,ts))
            try:
                db.executemany('INSERT INTO paper_withdrawal_codes VALUES(?,?)',[(x['cis'],job_id) for x in manifest])
            except sqlite3.IntegrityError:
                raise WarehouseError('КМ уже включён в другой документ вывода. Повторная отправка заблокирована.',409)

    def __init__(self, store_getter, service_getter, *, enabled_getter=lambda:True):
        self.store_getter, self.service_getter = store_getter, service_getter
        self.enabled_getter = enabled_getter
        self.task = None
        self.guard = asyncio.Lock()
        self.initialized = False

    @staticmethod
    def _preview(body, manifest):
        groups = {}
        for item in manifest:
            item_group = groups.setdefault((item['pn'],item['price']),dict(pn=item['pn'],price=item['price'],quantity=0,codes=0))
            item_group['quantity'] += item['quantity']; item_group['codes'] += 1
        preview = dict(inn=body['inn'],buyer_inn=body.get('buyer_inn', body.get('importer_id', '')),
                       number=body.get('document_number',''),date=body.get('document_date',''),
                       action_date=body['action_date'],codes=len(manifest),rows=list(groups.values()),
                       sha256=hashlib.sha256(serialized(body).encode()).hexdigest())
        if body['action'] == 'EAS_TRADE':
            preview.update(country=EXPORT_COUNTRIES[body['destination_country_code']][0],
                           destination_country_code=body['destination_country_code'])
        return preview

    def view(self, document_id):
        store = self.store_getter()
        with store.connection() as db:
            doc = store._snapshot(db,document_id,include_deleted=True)
            row = latest(db,document_id)
            try:
                _, body, manifest = build_plan(db,store,document_id)
                message = ''
                preview = self._preview(body, manifest)
            except WarehouseError as exc:
                preview, message = None, exc.message
            export_previews = {}
            if doc.get('shipment_mode') != 'samples':
                for reason, country in EXPORT_REASONS.items():
                    name, length = EXPORT_COUNTRIES[country]
                    if not re.fullmatch(r'[0-9]{%d}' % length, doc.get('recipient_inn') or ''):
                        export_previews[reason] = dict(preview=None, message=f'{name}: нужен налоговый номер из {length} цифр')
                        continue
                    try:
                        _, export_body, export_manifest = build_plan(db,store,document_id,reason)
                        export_previews[reason] = dict(preview=self._preview(export_body,export_manifest),message='')
                    except WarehouseError as exc:
                        export_previews[reason] = dict(preview=None,message=exc.message)
            setting = db.execute('SELECT without_edo FROM paper_document_settings WHERE document_id=?',(document_id,)).fetchone()
            editable = not (row and row['state'] in (*LOCKED,'done')) and stage(doc) == 'packing_ready' and not doc.get('archived_at') and not doc.get('deleted_at') and (doc.get('marking_policy') or {}).get('action') == 'withdraw'
            accounting = None
            try:
                links = accounting_links(db,doc)
                check_link_structure(doc,links)
                numbers = {x.get('number') for x in links}
                dates = {x.get('document_date') for x in links}
                verified = all(x.get('from_inn') == doc['org_inn'] and x.get('to_inn') == doc['recipient_inn'] and x.get('is_return') in ('0','0.0','False') and not x.get('withdrawal_error') for x in links) and len(numbers)==1 and None not in numbers and '' not in numbers
                items = []
                for item in doc['shipment_items']:
                    if not item['gtin']: continue
                    matching = [x for x in links if str(x['good_id']) == str(item['good_id'])]
                    vals = {x.get('rub_unit_price',x.get('unit_price') if x.get('currency') in ('643','RUB','RUR') else None) for x in matching}
                    value = next(iter(vals)) if len(vals)==1 else None
                    items.append(dict(good_id=str(item['good_id']),pn=item['pn'],quantity=item['quantity'],price=value))
                accounting = dict(number=next(iter(numbers)) if len(numbers)==1 else '',date=next(iter(dates)) if len(dates)==1 else '',rows=items,sha=links_digest(links),verified=verified)
            except WarehouseError:
                pass
        return dict(without_edo=bool(setting and setting[0]),preview=preview,message=message,
                    job=public_job(row),enabled=self.enabled_getter(),version=doc['version'],revision=doc['revision'],
                    accounting=accounting,accounting_editable=bool(editable),export_previews=export_previews)

    def _accounting_edit(self, db, store, document_id, version, revision, accounting_sha):
        doc = store._snapshot(db,document_id)
        if (doc['version'],doc['revision']) != (version,revision):
            raise WarehouseError('Накладная изменилась. Обновите реквизиты.',409)
        job = latest(db,document_id)
        if doc['kind'] != 'shipment' or doc.get('archived_at') or stage(doc) != 'packing_ready' or (doc.get('marking_policy') or {}).get('action') != 'withdraw' or (job and job['state'] in (*LOCKED,'done')):
            raise WarehouseError('Реквизиты этой накладной сейчас нельзя изменить',409)
        links = accounting_links(db,doc)
        check_link_structure(doc,links)
        if not hmac.compare_digest(links_digest(links),accounting_sha):
            raise WarehouseError('Бухгалтерские реквизиты изменились. Обновите карточку.',409)
        return doc, links

    def import_accounting(self, document_id, content, version, revision, accounting_sha):
        rows = parse_gtd_file(content)
        store = self.store_getter()
        with store.connection(True) as db:
            doc, links = self._accounting_edit(db,store,document_id,version,revision,accounting_sha)
            updated = refresh_accounting_links(doc,links,rows)
            save_accounting_revision(db,doc,updated,'document_xlsx')
        return self.view(document_id)

    def edit_accounting(self, document_id, version, revision, accounting_sha, number, document_date, prices):
        number = number.strip()
        if not number or len(number)>255:
            raise WarehouseError('Укажите номер бумажного УПД')
        if document_date > datetime.now(ZoneInfo('Europe/Moscow')).date():
            raise WarehouseError('Дата бумажного УПД не может быть в будущем')
        store = self.store_getter()
        with store.connection(True) as db:
            doc, links = self._accounting_edit(db,store,document_id,version,revision,accounting_sha)
            if len({x.get('number') for x in links}) != 1 or any(
                    x.get('from_inn') != doc['org_inn'] or x.get('to_inn') != doc['recipient_inn'] or
                    x.get('is_return') not in ('0','0.0','False') or x.get('withdrawal_error') for x in links):
                raise WarehouseError('Сначала загрузите корректный бухгалтерский XLSX для проверки ИНН, номера и признака возврата',409)
            goods = {str(x['good_id']) for x in links}
            if set(prices) != goods:
                raise WarehouseError('Укажите рублёвую цену для каждой маркируемой позиции')
            values = {key:rubles(value) for key,value in prices.items()}
            updated = [dict(x,source_number=x.get('source_number',x['number']),
                            source_document_date=x.get('source_document_date',x.get('document_date')),
                            number=number,document_date=document_date.isoformat(),
                            rub_unit_price=values[str(x['good_id'])]) for x in links]
            save_accounting_revision(db,doc,updated,'admin_manual_rub')
        return self.view(document_id)

    def configure(self, document_id, without_edo, version, revision):
        store = self.store_getter()
        with store.connection(True) as db:
            doc = store._doc(db,document_id)
            if (doc['version'],doc['revision']) != (version,revision):
                raise WarehouseError('Накладная изменилась. Обновите страницу.',409)
            if doc['kind'] != 'shipment' or doc.get('archived_at') or locked(db,document_id):
                raise WarehouseError('Нельзя изменить признак ЭДО этой накладной',409)
            db.execute('INSERT OR REPLACE INTO paper_document_settings VALUES(?,?)',(document_id,int(without_edo)))
        return self.view(document_id)

    async def fresh(self, manifest, inn):
        from service import _pair_info_records
        service = self.service_getter()
        token = await run_local(service._org_token, inn)
        codes = [item['cis'] for item in manifest]
        try:
            rows = _pair_info_records(await service.client.info(codes,token), codes)
        except Exception as exc:
            raise WarehouseError('Не удалось получить однозначную проверку КМ из ЧЗ: '+getattr(exc,'message',str(exc)),502) from exc
        for item in manifest:
            record = rows.get(item['cis']) or {}
            row = record.get('cisInfo') or {}
            if record.get('errorCode') or record.get('errorMessage'):
                raise WarehouseError('ЧЗ не подтвердил сведения по одному из КМ',409)
            if row.get('status') != 'INTRODUCED':
                raise WarehouseError('Не все КМ сейчас в статусе INTRODUCED. Выполните проверку накладной.',409)
            value = row.get('quantityInPack')
            try: valid_quantity = value is not None and not isinstance(value,bool) and Decimal(str(value)) == item['quantity']
            except Exception: valid_quantity = False
            if not valid_quantity:
                raise WarehouseError('Количество КМ в ЧЗ изменилось или не получено. Повторите складскую проверку.',409)
            # Do not gate on ownerInn: ChZ applies its own transition-period rules.

    def _prepare_plan(self, document_id, version, revision, reason, preview_sha):
        store = self.store_getter()
        with store.connection() as db:
            existing = latest(db,document_id)
            if existing and existing['state'] in (*LOCKED,'done'):
                return None
            doc, body, manifest = build_plan(db,store,document_id,reason)
            if doc.get('shipment_mode') == 'samples' and reason != 'DONATION':
                raise WarehouseError('Для образцов допустима только безвозмездная передача')
            expected_body = body if reason in EXPORT_REASONS else {**body,'action':'DONATION' if doc.get('shipment_mode') == 'samples' else 'PRODUCTION_USE'}
            if not hmac.compare_digest(hashlib.sha256(serialized(expected_body).encode()).hexdigest(),preview_sha):
                raise WarehouseError('Предпросмотр бухгалтерских данных устарел. Обновите реквизиты.',409)
            if (doc['version'],doc['revision']) != (version,revision):
                raise WarehouseError('Накладная изменилась. Обновите страницу.',409)
        return doc, body, manifest

    @timed_async('withdrawal.prepare', id_arg=1)
    async def prepare(self, document_id, version, revision, reason, preview_sha):
        if not self.enabled_getter():
            raise WarehouseError('Настройте Windows-подписант GIS для прямого вывода',409)
        async with self.guard:
            store = self.store_getter()
            plan = await run_local(self._prepare_plan, document_id, version, revision, reason, preview_sha)
            if plan is None:
                return await run_local(self.view, document_id)
            doc, body, manifest = plan
            await self.fresh(manifest,body['inn'])
            text = serialized(body)
            await run_local(self._reserve_withdrawal, body, document_id, manifest, reason, store, text, version)
            return (await run_local(self.view, document_id))

    def cancel(self, document_id):
        store = self.store_getter()
        with store.connection(True) as db:
            row = latest(db,document_id)
            if not row or row['state'] not in ('queued','leased'):
                raise WarehouseError('Отменить можно только документ, который ещё не отправлен в ЧЗ',409)
            db.execute("UPDATE paper_withdrawals SET state='cancelled',lease=NULL,lease_until=NULL,updated_at=? WHERE id=?",(now(),row['id']))
            db.execute('DELETE FROM paper_withdrawal_codes WHERE job_id=?',(row['id'],))
        return self.view(document_id)

    def signer_next(self, thumbprint):
        store = self.store_getter()
        with store.connection(True) as db:
            db.execute("UPDATE paper_withdrawals SET state='queued',lease=NULL,lease_until=NULL WHERE state='leased' AND lease_until<?",(time.time(),))
            row = db.execute("SELECT * FROM paper_withdrawals WHERE state='queued' ORDER BY created_at,id LIMIT 1").fetchone()
            if not row: return None
            lease = secrets.token_urlsafe(32)
            db.execute("UPDATE paper_withdrawals SET state='leased',lease=?,lease_until=?,updated_at=? WHERE id=?",(lease,time.time()+180,now(),row['id']))
            # report is the existing detached-document kind supported by the
            # installed Windows signer; withdrawal: routes its result in GIS.
            return dict(id='withdrawal:'+row['id'],kind='report',inn=json.loads(row['body'])['inn'],
                        payload_base64=base64.b64encode(row['body'].encode()).decode(),sha256=row['sha256'],
                        detached=True,thumbprint=thumbprint,lease=lease)

    def update(self, job_id, state, error='', remote_id=None, release=False):
        with self.store_getter().connection(True) as db:
            db.execute('UPDATE paper_withdrawals SET state=?,error=?,remote_id=COALESCE(?,remote_id),lease=NULL,lease_until=NULL,updated_at=? WHERE id=?',
                       (state,error[:4000],remote_id,now(),job_id))
            if release: db.execute('DELETE FROM paper_withdrawal_codes WHERE job_id=?',(job_id,))

    def _interrupt_dispatch(self, job_id):
        # Cancellation may arrive after the accepted checkpoint was committed.
        # Preserve a known outcome and its remote ID; only unresolved sending
        # becomes unknown and keeps its reservations.
        with self.store_getter().connection(True) as db:
            db.execute("""UPDATE paper_withdrawals SET state='unknown',error=?,updated_at=?
                WHERE id=? AND state='sending'""",
                ('Ответ на отправку не получен или неоднозначен. Автоматический повтор запрещён.', now(), job_id))

    async def signer_result(self, result):
        async with self.guard:
            store = self.store_getter(); job_id = result.id.removeprefix('withdrawal:')
            row = await run_local(self._read_signer_job, job_id, result, store)
            original = json.loads(row['body']); manifest = json.loads(row['manifest'])
            try:
                await run_local(self._validate_signed_plan, manifest, original, row, store)
                await self.fresh(manifest,original['inn'])
                token = await run_local(self.service_getter()._org_token, original['inn'])
                await run_local(self._claim_dispatch, job_id, manifest, original, result, row, store)
            except asyncio.CancelledError:
                await run_local(self._interrupt_dispatch, job_id)
                raise
            except Exception as exc:
                state = await run_local(self._read_dispatch_state, job_id, store)
                if state in ('queued','leased'):
                    (await run_local(self.update, job_id,'failed',getattr(exc,'message',str(exc)),release=True))
                return dict(id=result.id,state=state if state not in ('queued','leased') else 'failed',message='Проверка перед отправкой не пройдена; документ не отправлен')
            try:
                client = self.service_getter().client
                response = await client.http.post(client._url('/api/v3/true-api/lk/documents/create'),
                    params={'pg':'radio'},headers={'Authorization':'Bearer '+token},
                    json=dict(document_format='MANUAL',type='LK_RECEIPT',product_document=base64.b64encode(row['body'].encode()).decode(),signature=result.signature),timeout=60)
                if response.status_code not in (200,201):
                    definite = response.status_code in (400,401,403,404,413,415,422,429)
                    (await run_local(self.update, job_id,'rejected' if definite else 'unknown',
                                f'ЧЗ HTTP {response.status_code}: '+response.text[:3000],release=definite))
                else:
                    remote_id = receipt_document_id(response)
                    (await run_local(self.update, job_id,'accepted',remote_id=remote_id))
            except BaseException as exc:
                await run_local(self._interrupt_dispatch, job_id)
                if not isinstance(exc,Exception): raise
            return dict(id=result.id,state=(await run_local(self.view, row['document_id']))['job']['state'])

    def complete(self, job_id, remote_id):
        """Commit the confirmed withdrawal and shipment flag together, once."""
        store = self.store_getter()
        with store.connection(True) as db:
            row = db.execute('SELECT * FROM paper_withdrawals WHERE id=?',(job_id,)).fetchone()
            if (not row or row['state'] not in ('accepted','review')
                    or not same_document_id(row['remote_id'],remote_id)):
                return
            doc = store._snapshot(db,row['document_id'])
            if doc['version'] != row['version']:
                raise WarehouseError('Накладная изменилась после отправки вывода. Проверьте отгрузку вручную.',409)
            db.execute("UPDATE paper_withdrawals SET state='done',error='',updated_at=? WHERE id=?",(now(),job_id))
            store._set_shipped(db,row['document_id'],doc['version'],doc['revision'],True,actor='system')

    def _poll_job(self, job_id):
        store = self.store_getter()
        with store.connection() as db:
            row = db.execute('SELECT * FROM paper_withdrawals WHERE id=?',(job_id,)).fetchone()
            if not row or row['state'] not in ('accepted','review') or not row['remote_id']: return
            row = dict(row)
        return row

    @timed_async('withdrawal.poll', id_arg=1)
    async def poll(self, job_id):
        store = self.store_getter()
        row = await run_local(self._poll_job, job_id)
        if row is None:
            return
        client = self.service_getter().client
        token = await run_local(self.service_getter()._org_token, json.loads(row['body'])['inn'])
        response = await client.http.get(client._url('/api/v4/true-api/doc/'+row['remote_id']+'/info'),
            params={'pg':'radio'},headers={'Authorization':'Bearer '+token},timeout=30)
        if response.status_code != 200: raise WarehouseError('Не удалось получить статус вывода из ЧЗ',502)
        values = response.json()
        if (not isinstance(values,list) or len(values) != 1 or not isinstance(values[0],dict)
                or not same_document_id(values[0].get('number'),row['remote_id'])):
            raise WarehouseError('Неоднозначный статус документа вывода из ЧЗ',502)
        info = values[0]
        if info.get('status') == 'CHECKED_OK' and not info.get('errors') and not info.get('commonErrors'):
            (await run_local(self.complete, job_id,row['remote_id']))
        elif info.get('status') in ('CHECKED_NOT_OK','PROCESSING_ERROR','PARSE_ERROR','CANCELLED'):
            (await run_local(self.update, job_id,'review',json.dumps(info,ensure_ascii=False)[:4000]))

    async def reconcile(self, document_id, remote_id):
        """Link an uncertain dispatch to its exact document in ChZ, read-only."""
        remote_id = str(UUID(remote_id))
        async with self.guard:
            store = self.store_getter()
            row = await run_local(self._read_unknown_dispatch, document_id, store)
            original = json.loads(row['body'])
            client = self.service_getter().client
            token = await run_local(self.service_getter()._org_token, original['inn'])
            response = await client.http.get(client._url('/api/v4/true-api/doc/'+remote_id+'/info'),
                params={'pg':'radio','body':'true'},headers={'Authorization':'Bearer '+token},timeout=30)
            if response.status_code != 200: raise WarehouseError('Не удалось получить документ из ЧЗ',502)
            values = response.json()
            if not isinstance(values,list) or len(values) != 1 or not isinstance(values[0],dict):
                raise WarehouseError('ЧЗ вернул неоднозначный документ',409)
            info = values[0]
            differences = reconciliation_differences(info,original,remote_id)
            if differences:
                raise WarehouseError('Документ ЧЗ не совпадает с сохранёнными данными: '+', '.join(differences),409)
            (await run_local(self.update, row['id'],'accepted',remote_id=remote_id))
            await self.poll(row['id'])
            return (await run_local(self.view, document_id))

    async def refresh(self, document_id):
        job = (await run_local(self.view, document_id))['job']
        if job: await self.poll(job['id'])
        return (await run_local(self.view, document_id))

    def _read_review_dispatch(self, document_id):
        with self.store_getter().connection() as db:
            row = latest(db, document_id)
            if not row or row['state'] != 'review' or not row['remote_id']:
                raise WarehouseError('Снять блокировку можно только для документа с подтверждённым ID в ЧЗ и статусом «Требуется разбор ошибок».', 409)
            return dict(row)

    def _release_review_dispatch(self, job_id, remote_id, info):
        terminal_rejections = {'CHECKED_NOT_OK', 'PROCESSING_ERROR', 'PARSE_ERROR', 'CANCELLED'}
        if info.get('status') not in terminal_rejections:
            raise WarehouseError('ЧЗ не подтвердил окончательный отказ. Блокировка сохранена.', 409)
        with self.store_getter().connection(True) as db:
            row = db.execute('SELECT state,remote_id FROM paper_withdrawals WHERE id=?', (job_id,)).fetchone()
            if not row or row['state'] != 'review' or not same_document_id(row['remote_id'], remote_id):
                raise WarehouseError('Состояние вывода изменилось. Обновите карточку и проверьте ЧЗ повторно.', 409)
            db.execute("UPDATE paper_withdrawals SET state='rejected',error=?,lease=NULL,lease_until=NULL,updated_at=? WHERE id=?",
                       (json.dumps(info, ensure_ascii=False)[:4000], now(), job_id))
            db.execute('DELETE FROM paper_withdrawal_codes WHERE job_id=?', (job_id,))

    async def release_rejected(self, document_id):
        """Release code reservations only after a fresh, terminal rejection from ChZ."""
        async with self.guard:
            store = self.store_getter()
            row = await run_local(self._read_review_dispatch, document_id)
            original = json.loads(row['body'])
            service = self.service_getter()
            token = await run_local(service._org_token, original['inn'])
            response = await service.client.http.get(
                service.client._url('/api/v4/true-api/doc/' + row['remote_id'] + '/info'),
                params={'pg': 'radio'}, headers={'Authorization': 'Bearer ' + token}, timeout=30)
            if response.status_code != 200:
                raise WarehouseError('Не удалось повторно проверить статус документа в ЧЗ. Блокировка сохранена.', 502)
            values = response.json()
            if (not isinstance(values, list) or len(values) != 1 or not isinstance(values[0], dict)
                    or not same_document_id(values[0].get('number'), row['remote_id'])):
                raise WarehouseError('ЧЗ вернул неоднозначный документ. Блокировка сохранена.', 502)
            info = values[0]
            if info.get('status') == 'CHECKED_OK' and not info.get('errors') and not info.get('commonErrors'):
                await run_local(self.complete, row['id'], row['remote_id'])
            elif info.get('status') in {'CHECKED_NOT_OK', 'PROCESSING_ERROR', 'PARSE_ERROR', 'CANCELLED'}:
                await run_local(self._release_review_dispatch, row['id'], row['remote_id'], info)
            else:
                status = info.get('status') or 'не указан'
                raise WarehouseError(f'ЧЗ пока не подтвердил окончательный отказ (статус: {status}). Блокировка сохранена.', 409)
            return await run_local(self.view, document_id)

    async def initialize(self):
        async with self.guard:
            if not self.initialized:
                await run_local(self._recover_dispatches)
                self.initialized = True

    def start(self):
        if not self.task or self.task.done(): self.task = asyncio.create_task(self.worker())

    async def worker(self):
        # A previous process may have dispatched before it stopped. Never replay.
        await self.initialize()
        while True:
            ids = await run_local(self._pending_dispatches)
            for job_id in ids:
                try: await self.poll(job_id)
                except Exception: safe_failure(LOG, 'Withdrawal status poll failed: %s',job_id)
            await asyncio.sleep(15)

    async def aclose(self):
        if self.task:
            self.task.cancel()
            try: await self.task
            except asyncio.CancelledError: pass
            self.task = None
        self.initialized = False
