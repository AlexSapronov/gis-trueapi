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
        groups = list(groups)
        self.docs = {
            (d['org_inn'], d['invoice_id']): dict(d)
            for d in db.execute("""SELECT s.org_inn,s.invoice_id,d.id,d.number,d.recipient_inn,
                d.shipped_at,d.deleted_at,d.archived_at
                FROM warehouse_shipment_sources s
                JOIN warehouse_documents d ON d.id=s.document_id""")
        }
        docs_by_id = {item['id']: item for item in self.docs.values()}
        groups_by_doc = {(g['org_inn'], g['invoice_id']): g for g in groups}

        by_line = defaultdict(list)
        by_invoice = defaultdict(list)
        for i, row in enumerate(rows):
            key = (row['from_inn'], row['to_inn'], row['number'])
            if (not row['number']
                    or row.get('is_return', '0') not in ('0', '0.0', 'False')
                    or key in self.closed):
                self.pool.remaining[i] = 0
                continue
            by_line[(*identity(row), row['number'], row['declaration'])].append(i)
            by_invoice[key].append(i)
        self.by_invoice = by_invoice

        def task_identity(item):
            return tuple(str(item.get(key) or '') for key in
                         ('org_inn', 'recipient_inn', 'number', 'invoice_id'))

        # Keep every historical identity. A changed warehouse number must not
        # detach old accounting rows from their former owner or make them reusable.
        bindings = defaultdict(list)
        owners = defaultdict(set)
        current_bindings = {}
        for doc, item in latest.items():
            history = item.get('historical_accounting_bindings') or (
                [item] if item.get('accounting_links') else []
            )
            current_doc = docs_by_id.get(doc)
            current_identity = task_identity(current_doc) if current_doc else None
            for binding in history:
                if not binding.get('accounting_links'):
                    continue
                binding_id = task_identity(binding)
                is_current = current_identity is not None and binding_id == current_identity
                bindings[doc].append((binding, is_current))
                if is_current:
                    current_bindings[doc] = binding
                for number in numbers(binding):
                    owners[binding['org_inn'], binding['recipient_inn'], number].add(
                        (doc, binding_id)
                    )

        self.reserved = defaultdict(list)
        self.partial = set()
        self.revision_blocked = set()
        for doc, history in bindings.items():
            for binding, is_current in history:
                binding_numbers = numbers(binding)
                for link in binding.get('accounting_links', []):
                    number = link.get('source_number', link.get('number'))
                    owner_key = (binding['org_inn'], binding['recipient_inn'], number)
                    key = (*owner_key[:2], str(link['good_id']), number, link['declaration'])
                    left = link['quantity']
                    for i in by_line.get(key, ()):
                        quantity = min(self.pool.remaining[i], left)
                        if quantity:
                            if is_current:
                                self.reserved[doc].append((i, quantity))
                            self.pool.remaining[i] -= quantity
                            left -= quantity
                        if not left:
                            break
                    if left and is_current:
                        self.partial.add(doc)

                # Historical links from a different warehouse identity are
                # protected wholesale, but are never replayed onto the new task.
                if not is_current:
                    self.revision_blocked.add(doc)
                    for number in binding_numbers:
                        owner_key = (binding['org_inn'], binding['recipient_inn'], number)
                        for i in by_invoice.get(owner_key, ()):
                            self.pool.remaining[i] = 0
                    continue

                group = groups_by_doc.get((binding['org_inn'], binding['invoice_id']))
                if not group or len(binding_numbers) != 1:
                    self.revision_blocked.add(doc)
                    for number in binding_numbers:
                        owner_key = (binding['org_inn'], binding['recipient_inn'], number)
                        for i in by_invoice.get(owner_key, ()):
                            self.pool.remaining[i] = 0
                    continue

                number = next(iter(binding_numbers))
                owner_key = binding['org_inn'], binding['recipient_inn'], number
                linked = Counter()
                for link in binding['accounting_links']:
                    linked[str(link['good_id'])] += link['quantity']
                marked = Counter()
                for line in group['lines']:
                    if line['gtin']:
                        marked[str(line['good_id'])] += line['quantity']
                if linked != marked:
                    self.partial.add(doc)
                    self.revision_blocked.add(doc)
                    for i in by_invoice.get(owner_key, ()):
                        self.pool.remaining[i] = 0
                    continue

                # Unmarked lines are part of invoice identity, even though they
                # must never become GTD links. Reserve them from this same Number.
                for line in group['lines']:
                    if line['gtin']:
                        continue
                    left = line['quantity']
                    for i in by_invoice.get(owner_key, ()):
                        if rows[i]['good_id'] != str(line['good_id']):
                            continue
                        quantity = min(self.pool.remaining[i], left)
                        if quantity:
                            self.pool.remaining[i] -= quantity
                            left -= quantity
                        if not left:
                            break
                    if left:
                        self.partial.add(doc)
                        self.revision_blocked.add(doc)
                        for i in by_invoice.get(owner_key, ()):
                            self.pool.remaining[i] = 0
                        break

        # Preserve the existing, narrowly-scoped correction path: a declaration
        # may change for the same task identity only when complete quantities still agree.
        self.revised = set()
        for doc in list(self.partial):
            if doc in self.revision_blocked:
                continue
            binding = current_bindings.get(doc)
            if not binding:
                continue
            for number in numbers(binding):
                owner_key = binding['org_inn'], binding['recipient_inn'], number
                indices = by_invoice.get(owner_key, [])
                if not indices:
                    continue
                for i in indices:
                    self.pool.remaining[i] = 0
                binding_id = task_identity(binding)
                if owners[owner_key] != {(doc, binding_id)} or len(numbers(binding)) != 1:
                    continue
                expected, actual = Counter(), Counter()
                for link in binding['accounting_links']:
                    expected[str(link['good_id'])] += link['quantity']
                marked = [i for i in indices if rows[i]['good_id'] in expected]
                for i in marked:
                    actual[rows[i]['good_id']] += rows[i]['quantity']
                if expected == actual:
                    self.reserved[doc] = [(i, rows[i]['quantity']) for i in marked]
                    self.revised.add(doc)
        self.partial -= self.revised

        self.exact = {}
        self.ambiguous_groups = set()
        self._match_documents(groups, rows)

    @staticmethod
    def composition(group):
        result = Counter()
        for line in group['lines']:
            result[line['good_id']] += line['quantity']
        return result

    @staticmethod
    def _subsets(groups, target, *, max_states=20000):
        """Return at most two subsets whose complete GoodId composition equals target."""
        target = Counter(target)
        target_key = tuple(sorted(target.items()))
        states = {(): [()]}
        for index, group in enumerate(groups):
            amounts = ImportPlan.composition(group)
            snapshot = list(states.items())
            for state, subsets in snapshot:
                combined = Counter(dict(state))
                combined.update(amounts)
                if any(quantity > target.get(good_id, 0)
                       for good_id, quantity in combined.items()):
                    continue
                key = tuple(sorted(combined.items()))
                additions = [subset + (index,) for subset in subsets]
                states[key] = (states.get(key, []) + additions)[:2]
                if len(states) > max_states:
                    return None
        return states.get(target_key, [])

    def _match_documents(self, groups, rows):
        """Bind a single accounting Number to one exact task or an exact task set."""
        by_parties = defaultdict(list)
        for group in groups:
            doc = self.document(group)
            if (group['errors'] or group.get('preserve')
                    or (doc and (doc['shipped_at'] or doc['deleted_at']
                                 or doc['id'] in self.reserved))):
                continue
            by_parties[group['org_inn'], group['recipient_inn']].append(group)

        candidates = defaultdict(list)
        ambiguous = set()
        group_lookup = {
            (g['org_inn'], g['invoice_id']): g
            for values in by_parties.values() for g in values
        }
        for (org, recipient), party_groups in by_parties.items():
            subset_cache = {}
            invoices = []
            for (from_inn, to_inn, number), indices in self.by_invoice.items():
                if (from_inn, to_inn) != (org, recipient):
                    continue
                # Historical quantities are removed first. The remaining rows
                # may still form an exact, independently assignable part of this
                # same Number for another warehouse task.
                available_indices = [i for i in indices if self.pool.remaining[i] > 0]
                if not available_indices:
                    continue
                amounts = Counter()
                for i in available_indices:
                    amounts[rows[i]['good_id']] += self.pool.remaining[i]
                invoices.append((number, available_indices, amounts))

            for number, indices, amounts in invoices:
                target_key = tuple(sorted(amounts.items()))
                if target_key not in subset_cache:
                    subset_cache[target_key] = self._subsets(party_groups, amounts)
                subsets = subset_cache[target_key]
                if subsets is None:
                    ambiguous.update((g['org_inn'], g['invoice_id']) for g in party_groups)
                    continue
                if len(subsets) > 1:
                    ambiguous.update((g['org_inn'], g['invoice_id']) for g in party_groups)
                    continue
                if not subsets:
                    continue
                subset = tuple((party_groups[i]['org_inn'], party_groups[i]['invoice_id'])
                               for i in subsets[0])
                candidate = dict(number=number, from_inn=org, to_inn=recipient,
                                  indices=indices, groups=subset)
                for group_key in subset:
                    candidates[group_key].append(candidate)

        self.ambiguous_groups.update(ambiguous)
        for group_key, options in candidates.items():
            if len(options) > 1:
                self.ambiguous_groups.add(group_key)

        # Accept a match only when every task in the exact composition has one
        # and the same unambiguous accounting Number candidate.
        accepted = set()
        for group_key, options in candidates.items():
            if len(options) != 1:
                continue
            candidate = options[0]
            candidate_id = id(candidate)
            if candidate_id in accepted:
                continue
            if (any(member in self.ambiguous_groups for member in candidate['groups'])
                    or any(len(candidates.get(member, ())) != 1
                           or candidates[member][0] is not candidate
                           for member in candidate['groups'])):
                self.ambiguous_groups.update(candidate['groups'])
                continue
            if any(member in self.exact for member in candidate['groups']):
                self.ambiguous_groups.update(candidate['groups'])
                continue

            remaining = {i: self.pool.remaining[i] for i in candidate['indices']}
            allocations = {}
            ordered_groups = sorted(
                candidate['groups'], key=lambda key: str(key[1])
            )
            # Locate groups from the global input without depending on workbook order.
            valid = True
            for member in ordered_groups:
                group = group_lookup[member]
                allocation = []
                for (_org, _recipient, good_id), quantity in sorted(self.required(group).items()):
                    left = quantity
                    for i in candidate['indices']:
                        row = rows[i]
                        if (row['good_id'] != good_id
                                or row['from_inn'] != candidate['from_inn']
                                or row['to_inn'] != candidate['to_inn']):
                            continue
                        take = min(left, remaining[i])
                        if take:
                            allocation.append((i, take))
                            remaining[i] -= take
                            left -= take
                        if not left:
                            break
                    if left:
                        valid = False
                        break
                if not valid:
                    break
                allocations[member] = allocation
            if not valid:
                self.ambiguous_groups.update(candidate['groups'])
                continue
            for member, allocation in allocations.items():
                self.exact[member] = allocation
            accepted.add(candidate_id)
            # Lock every row in the selected Number, including unmarked lines.
            for i in candidate['indices']:
                self.pool.remaining[i] = 0

    def release_for_backfill(self, excluded):
        # Only current-identity reservations can be offered to legacy backfill.
        for doc, reserved in self.reserved.items():
            if doc not in excluded and doc not in self.revised:
                for i, quantity in reserved:
                    self.pool.remaining[i] += quantity

    def is_exact(self, group):
        return (group['org_inn'], group['invoice_id']) in self.exact

    def document(self, group):
        return self.docs.get((group['org_inn'], group['invoice_id']))

    @staticmethod
    def required(group):
        result = Counter()
        for line in group['lines']:
            if line['gtin']:
                result[group['org_inn'], group['recipient_inn'], line['good_id']] += line['quantity']
        return result

    def _partial_uploaded_plan(self, group, missing):
        """Keep a current mixed legacy task pending without guessing its full invoice.

        This is deliberately unavailable to linked_existing tasks. The rows from
        one Number must exactly cover every present task line, including unmarked
        goods; missing marked GoodIds remain pending for the usual KM/date checks.
        """
        if not group.get('uploaded') or not missing:
            return None
        missing_goods = {key[2] for key in missing}
        present_lines = [line for line in group['lines']
                         if line['good_id'] not in missing_goods]
        if not present_lines or not any(line['gtin'] for line in present_lines):
            return None

        result, taken = self.pool.plan(dict(group, lines=present_lines))
        if result.get('state') != 'ready' or not taken:
            return None
        selected_numbers = {
            str(self.pool.rows[index].get('number') or '').strip()
            for index, _quantity in taken
        }
        if len(selected_numbers) != 1:
            return None
        number = next(iter(selected_numbers))
        invoice_key = (group['org_inn'], group['recipient_inn'], number)

        expected = Counter()
        for line in present_lines:
            expected[str(line['good_id'])] += line['quantity']
        actual = Counter()
        for index in self.by_invoice.get(invoice_key, ()):
            quantity = self.pool.remaining[index]
            if quantity:
                actual[str(self.pool.rows[index]['good_id'])] += quantity
        if actual != expected:
            return None

        missing_ids = sorted(missing_goods)
        first = next(key for key in sorted(missing) if key[2] in missing_goods)
        result.update(
            state='pending',
            reason='waiting',
            missing_good_ids=missing_ids,
            message=(f'Нет строки для ИНН {first[0]} → {first[1]}, GoodId {first[2]}, '
                     f'нужно {self.required(group)[first]} шт. Груз пока не упаковывать.')
        )
        return result, taken

    def plan(self, group):
        doc = self.document(group)
        required = self.required(group)
        group_key = (group['org_inn'], group['invoice_id'])
        if doc and doc['shipped_at']:
            return dict(state=None, rows=None, message=None), []

        if doc and doc['id'] in self.reserved:
            reserved = self.reserved[doc['id']]
            actual = Counter()
            for i, quantity in reserved:
                actual[identity(self.pool.rows[i])] += quantity
            replay = GtdAllocator([
                dict(self.pool.rows[i], quantity=quantity, position=position)
                for position, (i, quantity) in enumerate(reserved, 1)
            ])
            if actual == required and doc['id'] not in self.partial:
                result, taken = replay.plan(group)
                return result, [(reserved[i][0], quantity) for i, quantity in taken]

            # Preserve a previously accepted partial binding for a current mixed
            # legacy task. Missing marked GoodIds stay pending; no new rows are
            # attached and the existing owner/date checks remain authoritative.
            missing = [key for key in sorted(required) if not self.pool.indices.get(key)]
            if missing:
                missing_goods = {key[2] for key in missing}
                covered = dict(group, lines=[
                    line for line in group['lines'] if line['good_id'] not in missing_goods
                ])
                covered_required = self.required(covered)
                reserved_numbers = {
                    str(self.pool.rows[i].get('number') or '').strip()
                    for i, _quantity in reserved
                }
                invoice_matches_covered = False
                if len(reserved_numbers) == 1:
                    number = next(iter(reserved_numbers))
                    invoice_key = (group['org_inn'], group['recipient_inn'], number)
                    invoice_amounts = Counter()
                    for index in self.by_invoice.get(invoice_key, ()):
                        invoice_amounts[str(self.pool.rows[index]['good_id'])] += self.pool.rows[index]['quantity']
                    expected_amounts = Counter()
                    for line in covered['lines']:
                        expected_amounts[str(line['good_id'])] += line['quantity']
                    invoice_matches_covered = invoice_amounts == expected_amounts
                if covered_required and actual == covered_required and invoice_matches_covered:
                    result, taken = replay.plan(covered)
                    if result.get('state') == 'ready':
                        first = missing[0]
                        result.update(
                            state='pending',
                            reason='waiting',
                            missing_good_ids=sorted(missing_goods),
                            message=(f'Нет строки для ИНН {first[0]} → {first[1]}, '
                                     f'GoodId {first[2]}, нужно {required[first]} шт. '
                                     'Груз пока не упаковывать.')
                        )
                        return result, [(reserved[i][0], quantity) for i, quantity in taken]
            return self.invalid('Неполная прежняя привязка. Проверьте количество и ГТД.', 'conflict')

        if group_key in self.exact:
            allocation = self.exact[group_key]
            replay = GtdAllocator([
                dict(self.pool.rows[i], quantity=quantity, position=position)
                for position, (i, quantity) in enumerate(allocation, 1)
            ])
            result, taken = replay.plan(group)
            return result, [(allocation[i][0], quantity) for i, quantity in taken]

        missing = []
        numberless = []
        available = False
        for key in sorted(required):
            indices = self.pool.indices.get(key, [])
            if not indices:
                missing.append(key)
                continue
            if any(not self.pool.rows[i].get('number') for i in indices):
                numberless.append(key)
            if any(self.pool.remaining[i] > 0 for i in indices):
                available = True
        if numberless:
            key = numberless[0]
            return self.invalid(f'GoodId {key[2]}: в бухгалтерской строке не заполнен Number.', 'invalid')
        if missing:
            partial = self._partial_uploaded_plan(group, missing)
            if partial is not None:
                return partial
            if not available:
                key = missing[0]
                return dict(state='pending', rows=[], reason='waiting',
                            missing_good_ids=sorted({value[2] for value in missing}),
                            message=(f'Нет строки для ИНН {key[0]} → {key[1]}, GoodId {key[2]}, '
                                     f'нужно {required[key]} шт. Груз пока не упаковывать.')), []
        if group_key in self.ambiguous_groups or available:
            details = []
            for key in sorted(required):
                total = sum(self.pool.rows[i]['quantity'] for i in self.pool.indices.get(key, []))
                details.append(f"GoodId {key[2]}: нужно {required[key]} шт., в выгрузке {total} шт.")
            detail_text = ' ' + ' '.join(details) if details else ''
            return self.invalid(
                'Не найдено однозначное соответствие одной бухгалтерской накладной '
                'по полному составу GoodId и количествам. Проверьте Number и все товарные позиции.'
                + detail_text,
                'ambiguous')
        locked_numbers = sorted({
            str(self.pool.rows[i].get('number') or '').strip()
            for key in required for i in self.pool.indices.get(key, [])
            if self.pool.rows[i].get('number')
        })
        suffix = f" Number: {', '.join(locked_numbers)}." if locked_numbers else ''
        return self.invalid(
            'Подходящие бухгалтерские строки уже зарезервированы за исторической привязкой, '
            'закрытым заданием или другим документом.' + suffix,
            'conflict')

    @staticmethod
    def invalid(message, reason):
        return dict(state='invalid', rows=[], message=message, reason=reason), []


def _single_xml_reference(doc, item, bindings, closed, root, number):
    """Allow a numeric 1C export only for one unambiguous dated binding."""
    import re
    from datetime import date
    from upd_xml import parties

    links = item.get('accounting_links') or []
    refs = {link.get('number') for link in links}
    if len(refs) != 1 or number in refs or not re.fullmatch('[0-9]+', number):
        return number

    def equivalent(value):
        match = re.fullmatch('[А-ЯЁA-Z]?([0-9]+)', value or '')
        return bool(match and match[1].lstrip('0') == number.lstrip('0'))

    ref = next(iter(refs))
    pair = (doc['org_inn'], doc['recipient_inn'])
    if not equivalent(ref) or not number.strip('0') or parties(root) != pair:
        return number
    if any(item.get(k) != doc.get(k) for k in ('number', 'invoice_id', 'org_inn', 'recipient_inn')):
        return number
    stamp = root.find('Документ/СвСчФакт').get('ДатаДок')
    for link in links:
        try:
            expected = date.fromisoformat(link.get('document_date') or '').strftime('%d.%m.%Y')
        except (ValueError, TypeError):
            return number
        if expected != stamp or (link.get('from_inn'), link.get('to_inn')) != pair:
            return number
    if any((a, b) == pair and equivalent(n) for a, b, n in closed):
        return number
    for other, binding in bindings.items():
        if other != doc['id'] and (binding.get('org_inn'), binding.get('recipient_inn')) == pair:
            if any(equivalent(n) for n in numbers(binding)):
                return number
    return ref


def check_single_xml(store, doc, content):
    from warehouse_store import WarehouseError
    from shipment_report import latest_accounting_items
    from upd_xml import parse_xml

    if doc.get('shipped_at') or doc.get('archived_at') or doc.get('deleted_at'):
        raise WarehouseError('Отгрузка уже закрыта или архивирована', 409)
    root = parse_xml(content)
    number = root.find('Документ/СвСчФакт').get('НомерДок', '').strip()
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
        closed = closed_numbers(db)
        if (doc['org_inn'], doc['recipient_inn'], number) in closed:
            raise WarehouseError('Этот номер УПД уже связан с отгруженным заданием', 409)
        number = _single_xml_reference(doc, item, bindings, closed, root, number)
        if item.get('accounting_links') and {x.get('number') for x in item['accounting_links']} != {
            number
        }:
            raise WarehouseError(
                'Номер УПД не совпадает с заданием или требуется пакетная обработка', 409
            )
