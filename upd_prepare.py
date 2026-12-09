"""Shared single/batch XML preparation, including durable unmarked aliases."""
from local_work import run_local
import asyncio

from models import AppError
from upd_xml import inspect_xml, parse_xml, allocate, enrich_xml, review_plan
from warehouse_store import WarehouseError


def saved_links(info, mapping):
    aliases = {}
    for row in info['rows']:
        source = row['pn'].strip()
        target = mapping[row['id']]
        if not source or len(source) > 1000:
            raise WarehouseError('Для сохранения связи заполните PN из XML (до 1000 символов)')
        # Empty string cannot be a scan PN; it explicitly means unmarked.
        target = '' if target is None else target
        if source in aliases and aliases[source] != target:
            raise WarehouseError('Один PN из XML сопоставлен по-разному; снимите сохранение связей')
        aliases[source] = target
    return aliases


async def prepare_output(service, content, doc, mapping, fill_gtd=False, save_links=False, withdrawal_reason=None):
    if doc.get('shipment_mode') == 'samples':
        raise WarehouseError('Образцы не передаются по ЭДО; наполнение XML недоступно', 409)
    if any(pn is not None and (not pn.strip() or len(pn) > 1000) for pn in mapping.values()):
        raise WarehouseError('Некорректный PN')
    info = await run_local(inspect_xml, content, doc, {})
    root = await run_local(parse_xml, content)
    try:
        allocated = allocate(root, doc, mapping, regroup=fill_gtd)
    except WarehouseError as exc:
        if fill_gtd or exc.code != 'upd_pack_boundary':
            raise
        relaxed = allocate(root, doc, mapping, regroup=True)
        plan = review_plan(root, mapping, relaxed)
        return {**plan, 'gtd_filled': False, 'saved_links': 0}, None, None, {}, []
    aliases = saved_links(info, mapping) if save_links else {}
    declarations = None
    if fill_gtd:
        try:
            async with asyncio.timeout(180):
                declarations = await service.lookup_gtd_batch(
                    [scan['cis'] for group in allocated for scan in group], doc['org_inn'], allow_missing=True)
        except TimeoutError as exc:
            raise WarehouseError('Истекло время получения ГТД. Повторите подготовку XML.', 504) from exc
        except AppError as exc:
            raise WarehouseError(exc.message, 502) from exc
    if declarations is not None and any(not dt for dt in declarations.values()):
        plan = review_plan(root, mapping, allocated, declarations)
        return {**plan, 'gtd_filled': False, 'saved_links': 0}, None, None, {}, []
    output, filename, summary = await run_local(
        enrich_xml, content, doc, mapping, allocated, declarations, withdrawal_reason)
    used = [scan for group in allocated for scan in group]
    return dict(ready=True, rows=summary, filename=filename, saved_links=len(aliases), gtd_filled=fill_gtd), output, filename, aliases, used
