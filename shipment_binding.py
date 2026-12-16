"""Accounting ownership for warehouse imports. Call inside the import write transaction."""

from collections import Counter, defaultdict
import json

from warehouse_gtd import GtdAllocator


def numbers(item):
    return {
        link[k]
        for link in item.get('accounting_links', [])
        for k in ('number', 'source_number')
        if link.get(k)
    }


def closed_numbers(db):
    """Include the binding at shipment and all later edits, even legacy replacements."""
    closed = set()
    seen = set()
    for doc, shipped, stamp, raw in db.execute("""
        SELECT d.id,d.shipped_at,b.created_at,j.value
        FROM warehouse_bulk_reports b,json_each(b.report,'$.results') j
        JOIN warehouse_documents d ON d.id=json_extract(j.value,'$.document_id')
        WHERE d.shipped_at IS NOT NULL AND json_array_length(j.value,'$.accounting_links')>0
        ORDER BY b.rowid DESC"""):
        if doc in seen:
            continue
        item = json.loads(raw)
        if item.get('status') not in ('created', 'updated', 'unchanged') and not item.get(
            'accounting_metadata_only'
        ):
            continue
        closed.update((item['org_inn'], item['recipient_inn'], n) for n in numbers(item))
        if stamp <= shipped:
            seen.add(doc)
    return closed


def conflicts(item, closed):
    return any((item.get('org_inn'), item.get('recipient_inn'), n) in closed for n in numbers(item))


def signature(links):
    return Counter(
        (
            link.get('number'),
            str(link['good_id']),
            link['declaration'],
            link['quantity'],
            link.get('document_date'),
        )
        for link in links
    )


def identity(r):
    return r['from_inn'], r['to_inn'], r['good_id']


class ImportPlan:
    def __init__(self, db, groups, rows, latest):
        self.pool = GtdAllocator(rows)
        self.closed = closed_numbers(db)
        self.docs = {(d['org_inn'], d['invoice_id']): d for d in db.execute("""
            SELECT s.org_inn,s.invoice_id,d.id,d.shipped_at,d.deleted_at,d.archived_at
            FROM warehouse_shipment_sources s JOIN warehouse_documents d ON d.id=s.document_id""")}
        # A closed invoice cannot be reopened by a larger or reordered workbook.
        by_line = defaultdict(list)
        by_invoice = defaultdict(list)
        for i, r in enumerate(rows):
            if (
                not r['number']
                or r.get('is_return', '0') not in ('0', '0.0', 'False')
                or (r['from_inn'], r['to_inn'], r['number']) in self.closed
            ):
                self.pool.remaining[i] = 0
            else:
                by_line[(*identity(r), r['number'], r['declaration'])].append(i)
                by_invoice[r['from_inn'], r['to_inn'], r['number']].append(i)

        # Reserve even when the owner is absent from the current warehouse list.
        self.reserved = defaultdict(list)
        self.partial = set()
        for doc, item in latest.items():
            for link in item.get('accounting_links', []):
                key = (
                    item['org_inn'],
                    item['recipient_inn'],
                    str(link['good_id']),
                    link.get('source_number', link.get('number')),
                    link['declaration'],
                )
                left = link['quantity']
                for i in by_line.get(key, ()):
                    qty = min(self.pool.remaining[i], left)
                    if qty:
                        self.reserved[doc].append((i, qty))
                        self.pool.remaining[i] -= qty
                        left -= qty
                    if not left:
                        break
                if left:
                    self.partial.add(doc)

        # A corrected declaration belongs to the same owner only if the
        # complete quantities still agree and the invoice was never shared.
        owners = defaultdict(set)
        for doc, item in latest.items():
            for number in numbers(item):
                owners[item['org_inn'], item['recipient_inn'], number].add(doc)
        self.revised = set()
        for doc in self.partial:
            item = latest[doc]
            for number in numbers(item):
                key = item['org_inn'], item['recipient_inn'], number
                indices = by_invoice.get(key, [])
                if not indices:
                    continue
                for i in indices:
                    self.pool.remaining[i] = 0
                if owners[key] != {doc} or len(numbers(item)) != 1:
                    continue
                expected, actual = Counter(), Counter()
                for link in item['accounting_links']:
                    expected[str(link['good_id'])] += link['quantity']
                marked = [i for i in indices if rows[i]['good_id'] in expected]
                for i in marked:
                    actual[rows[i]['good_id']] += rows[i]['quantity']
                if expected == actual:
                    self.reserved[doc] = [(i, rows[i]['quantity']) for i in marked]
                    self.revised.add(doc)
        self.partial -= self.revised

        self.exact = {}
        self.demand = Counter()
        self._match_documents(groups, rows)
        self.owners = Counter()
        for g in groups:
            doc = self.document(g)
            if (
                g['errors'] or g.get('preserve')
                or self.is_exact(g)
                or (doc and (doc['shipped_at'] or doc['deleted_at'] or doc['id'] in self.reserved))
            ):
                continue
            demand = self.required(g)
            self.demand.update(demand)
            self.owners.update(demand.keys())
        self.ambiguous = set()
        for key, indices in self.pool.indices.items():
            available = [i for i in indices if self.pool.remaining[i]]
            qty = sum(self.pool.remaining[i] for i in available)
            choices = {
                (
                    rows[i]['number'],
                    rows[i]['declaration'],
                    rows[i].get('document_date'),
                    rows[i].get('unit_price'),
                    rows[i].get('rub_unit_price'),
                    rows[i].get('currency'),
                )
                for i in available
            }
            if available and (qty > self.demand[key] or (
                self.owners[key] > 1 and (len(choices) > 1 or qty < self.demand[key])
            )):
                self.ambiguous.add(key)

    def _match_documents(self, groups, rows):
        # Compare whole documents (including non-marked lines), never the order of workbooks.
        invoices = defaultdict(list)
        for i, r in enumerate(rows):
            if r['number'] and r.get('is_return', '0') in ('0', '0.0', 'False'):
                invoices[r['from_inn'], r['to_inn'], r['number']].append(i)
        candidates = defaultdict(list)
        for (org, recipient, number), indices in invoices.items():
            amounts = Counter()
            for i in indices:
                amounts[rows[i]['good_id']] += rows[i]['quantity']
            candidates[org, recipient, tuple(sorted(amounts.items()))].append(indices)
        sources = defaultdict(list)
        for g in groups:
            doc = self.document(g)
            if g['errors'] or g.get('preserve') or (
                doc and (doc['shipped_at'] or doc['deleted_at'] or doc['id'] in self.reserved)
            ):
                continue
            amounts = Counter()
            for line in g['lines']:
                amounts[line['good_id']] += line['quantity']
            sources[g['org_inn'], g['recipient_inn'], tuple(sorted(amounts.items()))].append(g)
        for key, matching in sources.items():
            if len(matching) != 1:
                continue
            group = matching[0]
            demand = self.required(group)
            choices = [
                [i for i in indices if identity(rows[i]) in demand] for indices in candidates[key]
            ]
            available = [
                indices
                for indices in choices
                if indices and all(self.pool.remaining[i] == rows[i]['quantity'] for i in indices)
            ]
            if len(available) == 1:
                indices = available[0]
                self.exact[group['org_inn'], group['invoice_id']] = indices
                for i in indices:
                    self.pool.remaining[i] = 0

    def release_for_backfill(self, excluded):
        # Metadata refresh checks exact previous ownership, after the allocation pass.
        for doc, reserved in self.reserved.items():
            if doc not in excluded and doc not in self.revised:
                for i, qty in reserved:
                    self.pool.remaining[i] += qty

    def is_exact(self, g):
        return (g['org_inn'], g['invoice_id']) in self.exact

    def document(self, g):
        return self.docs.get((g['org_inn'], g['invoice_id']))

    @staticmethod
    def required(g):
        result = Counter()
        for line in g['lines']:
            if line['gtin']:
                result[g['org_inn'], g['recipient_inn'], line['good_id']] += line['quantity']
        return result

    def plan(self, g):
        doc = self.document(g)
        required = self.required(g)
        if doc and doc['shipped_at']:
            return dict(state=None, rows=None, message=None), []
        absent = {key[2] for key in required if not self.pool.indices.get(key)}
        if absent:
            # Keep real accounting allocations authoritative in mixed tasks.
            covered = dict(g, lines=[line for line in g['lines'] if line['good_id'] not in absent])
            result, taken = self.plan(covered)
            if result['state'] != 'ready':
                return result, taken
            key = next(key for key in sorted(required) if key[2] in absent)
            result.update(state='pending', reason='waiting', missing_good_ids=sorted(absent), message=(
                f'Нет строки для ИНН {key[0]} → {key[1]}, GoodId {key[2]}, '
                f'нужно {required[key]} шт. Груз пока не упаковывать.'))
            return result, taken
        if self.is_exact(g):
            indices = self.exact[g['org_inn'], g['invoice_id']]
            result, taken = GtdAllocator([self.pool.rows[i] for i in indices]).plan(g)
            return result, [(indices[i], q) for i, q in taken]
        if doc and doc['id'] in self.reserved:
            reserved = self.reserved[doc['id']]
            actual = Counter()
            for i, qty in reserved:
                actual[identity(self.pool.rows[i])] += qty
            if actual == required and doc['id'] not in self.partial:
                # Replay the prior order, even if the workbook was sorted differently.
                replay = GtdAllocator(
                    [
                        dict(self.pool.rows[i], quantity=q, position=p)
                        for p, (i, q) in enumerate(reserved, 1)
                    ]
                )
                result, taken = replay.plan(g)
                return result, [(reserved[i][0], q) for i, q in taken]
            return self.invalid('Неполная прежняя привязка. Проверьте количество и ГТД.', 'conflict')
        for key in sorted(required):
            indices = self.pool.indices.get(key, [])
            if not indices:
                return dict(state='pending', rows=[], reason='waiting', message=(
                    f'Нет строки для ИНН {key[0]} → {key[1]}, GoodId {key[2]}, '
                    f'нужно {required[key]} шт. Груз пока не упаковывать.')), []
            if not any(self.pool.rows[i]['number'] for i in indices):
                return self.invalid(f'GoodId {key[2]}: в бухгалтерской выгрузке нет Number.', 'invalid')
            available = sum(self.pool.remaining[i] for i in indices)
            if available < required[key] and any(
                self.pool.remaining[i] < self.pool.rows[i]['quantity'] for i in indices
            ):
                blocked = sorted({self.pool.rows[i]['number'] for i in indices
                                  if self.pool.remaining[i] < self.pool.rows[i]['quantity']})
                return self.invalid(
                    f"GoodId {key[2]}: нужно {required[key]} шт., доступно {available}. "
                    f"Занятые, закрытые или возвратные строки: {', '.join(blocked)}.", 'conflict')
            if key in self.ambiguous:
                return self.invalid(
                    f'GoodId {key[2]}: неоднозначная связь. Заданий: {self.owners[key]}, '
                    f'нужно всего {self.demand[key]} шт., доступно {available}. '
                    'Сверьте состав, номера и ГТД.', 'ambiguous')
        return self.pool.plan(g)

    @staticmethod
    def invalid(message, reason):
        return dict(state='invalid', rows=[], message=message, reason=reason), []


def check_single_xml(store, doc, content):
    from warehouse_store import WarehouseError
    from shipment_report import latest_accounting_items
    from upd_xml import parse_xml

    if doc.get('shipped_at') or doc.get('archived_at') or doc.get('deleted_at'):
        raise WarehouseError('Отгрузка уже закрыта или архивирована', 409)
    number = parse_xml(content).find('Документ/СвСчФакт').get('НомерДок', '').strip()
    with store.connection() as db:
        bindings = latest_accounting_items(db)
        item = bindings.get(doc['id'], {})
        if any(
            other != doc['id']
            and (v.get('org_inn'), v.get('recipient_inn')) == (doc['org_inn'], doc['recipient_inn'])
            and number in numbers(v)
            for other, v in bindings.items()
        ):
            raise WarehouseError('УПД связан с другим заданием. Используйте пакетное заполнение.', 409)
        if (doc['org_inn'], doc['recipient_inn'], number) in closed_numbers(db):
            raise WarehouseError('Этот номер УПД уже связан с отгруженным заданием', 409)
        if item.get('accounting_links') and {x.get('number') for x in item['accounting_links']} != {
            number
        }:
            raise WarehouseError(
                'Номер УПД не совпадает с заданием или требуется пакетная обработка', 409
            )
