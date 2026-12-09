"""Employee-selected split: report and introduce codes before offering labels."""
from local_work import run_local
from operation_diagnostics import safe_failure
import json
import logging
from .codes import parse, with_quantity, GS


async def advance_before_print(store, service, row, update):
    batch_id = row['id']
    operation_ids = json.loads(row['operation_ids'])
    if row['state'] in ('done','failed','creating'):
        return row
    if row['state'] == 'ordering':
        operations = []
        for op_id in operation_ids:
            op = (await run_local(service.operation, op_id))
            if op['state'] == 'order_pending':
                op = await service.poll_order(op_id)
            operations.append(op)
        if any(op['state'] in ('order_rejected','order_unknown','codes_unknown') for op in operations):
            (await run_local(update, batch_id,state='failed',error='Не удалось подготовить новые КМ; требуется разбор'))
        else:
            # Recover the report transaction if the process stopped after preparing it.
            reports = (await run_local(store.all, 'SELECT DISTINCT ri.job_id FROM division_report_items ri WHERE ri.operation_id IN (' +
                                ','.join('?' for _ in operation_ids) + ')', tuple(operation_ids))) if operation_ids else []
            if reports:
                (await run_local(update, batch_id,state='reporting',report_job_ids=[r['job_id'] for r in reports]))
            elif operations and all(op['state'] == 'ready' for op in operations):
                source = parse(row['source_code'])
                original = (await run_local(store.one, 'SELECT baseline FROM division_sources WHERE cis=?',(row['source_cis'],)))
                completed = (await run_local(store.one, "SELECT COALESCE(SUM(quantity),0) n FROM division_operations WHERE source=? AND state='done'",(row['source_cis'],)))
                remaining = original['baseline'] - completed['n'] - sum(json.loads(row['parts']))
                if remaining < 1:
                    (await run_local(update, batch_id,state='failed',error='Некорректный остаток исходного КМ'))
                else:
                    base = source.full.rsplit(GS+'30',1)[0] if source.quantity is not None else source.full
                    entries = [dict(code=op['new_code'],cis=parse(op['new_code']).cis,
                                    quantity=op['quantity'],role='new',pn=op['pn']) for op in operations]
                    entries.append(dict(code=with_quantity(base,remaining),cis=source.cis,
                                        quantity=remaining,role='source',pn=operations[0]['pn']))
                    (await run_local(update, batch_id,expected_codes=entries))
                    jobs = await service.prepare_reports(operation_ids,True)
                    (await run_local(update, batch_id,state='reporting',report_job_ids=[j['id'] for j in jobs],error=None))
        row = (await run_local(store.one, 'SELECT * FROM division_auto_split_batches WHERE id=?',(batch_id,)))
    if row['state'] == 'reporting':
        jobs = []
        for job_id in json.loads(row['report_job_ids']):
            job = (await run_local(service.job, job_id))
            if job['state'] == 'accepted':
                try:
                    job = await service.poll_report(job_id)
                except Exception:
                    safe_failure(logging.getLogger(__name__), 'Report check failed: %s', job_id)
            jobs.append(job)
        if jobs and all(j['state'] == 'done' for j in jobs):
            (await run_local(update, batch_id,state='introducing',error=None))
        elif any(j['state'] in ('rejected','unknown','cancelled') for j in jobs):
            (await run_local(update, batch_id,state='failed',error='Отчёт о разделении требует разбора ответственным'))
        row = (await run_local(store.one, 'SELECT * FROM division_auto_split_batches WHERE id=?',(batch_id,)))
    if row['state'] == 'introducing':
        try:
            for item in json.loads(row['expected_codes']):
                info = await service.gateway.info(item['code'])
                if info['status'] != 'INTRODUCED' or info['quantity'] != item['quantity']:
                    return row
            (await run_local(update, batch_id,state='ready_to_rescan',error=None))
        except Exception as exc:
            (await run_local(update, batch_id,error='Ожидается обновление статуса КМ в ЧЗ: '+str(exc)[:700]))
    return (await run_local(store.one, 'SELECT * FROM division_auto_split_batches WHERE id=?',(batch_id,)))
