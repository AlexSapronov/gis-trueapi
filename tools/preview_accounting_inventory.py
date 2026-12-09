"""One-off partial inventory preview; never publishes or advances export checkpoints."""
from __future__ import annotations

import argparse
import asyncio
from contextlib import contextmanager
from datetime import datetime, timezone
import os
from pathlib import Path
import pwd
import sqlite3
import subprocess
import sys
import tempfile
import time
from uuid import uuid4
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


class ReadOnlyWarehouse:
    def __init__(self, path):
        self.path = Path(path).resolve()

    @contextmanager
    def connection(self, write=False):
        if write:
            raise RuntimeError('Preview cannot modify warehouse data')
        db = sqlite3.connect(self.path.as_uri() + '?mode=ro', uri=True, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            db.execute('BEGIN')
            yield db
        finally:
            db.close()


async def preview(store, service, selected, groups, at, excluded, inventory_client=None):
    import accounting_export as exchange
    rows, _, warnings = await exchange.collect(store, service, selected, groups,
        inventory_client=inventory_client, now=datetime.fromisoformat(at), scan_organizations=selected)
    root = ET.fromstring(exchange.xml_bytes('Inventory', rows, 'preview-' + uuid4().hex, at, full=True))
    root.set('Mode', 'partial')
    root.set('Organizations', ','.join(selected))
    root.set('ExcludedOrganizations', ','.join(excluded))
    return ET.tostring(root, encoding='utf-8', xml_declaration=True), len(rows), warnings


def defer_scheduler(folder, now=None):
    """Only defer the next attempt; preserve baseline, successful flag and history."""
    path = (Path(folder) / '.state.sqlite3').resolve()
    with sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, timeout=15) as db:
        db.execute("UPDATE state SET attempted=?,error=? WHERE id=1", (
            time.time() if now is None else now,
            'Ожидание остановлено вручную для отдельного просмотра по выбранным организациям.'))


def stop_current(service_name, folder, run_as, execute=subprocess.run):
    execute(['systemctl', 'stop', service_name], check=True)
    try:
        execute([sys.executable, str(Path(__file__).resolve()), '--defer-folder', str(folder)],
                check=True, **run_as)
    finally:
        execute(['systemctl', 'start', service_name], check=True)


async def worker(args):
    from config import settings
    from organizations import registry
    from service import build_service
    from accounting_trueapi import InventoryClient

    excluded = set(args.exclude_inn)
    unknown = excluded - set(registry.inns())
    if unknown:
        raise ValueError('Неизвестные ИНН: ' + ', '.join(sorted(unknown)))
    selected = [inn for inn in registry.inns() if inn not in excluded]
    if not selected:
        raise ValueError('Не осталось организаций для просмотра')
    if settings.is_mock:
        raise ValueError('Для реальных остатков требуется GIS_MODE=live')

    service = build_service()
    class ProgressInventory(InventoryClient):
        async def request(self, method, path, token, **kwargs):
            response = await super().request(method, path, token, **kwargs)
            if path.startswith('/tasks'):
                task = response.json()
                print(f"ЧЗ: {task.get('id')} — {task.get('currentStatus')}", flush=True)
            return response

        async def owned(self, inn, token, groups):
            print('Получение отчёта ЧЗ для ИНН ' + inn, flush=True)
            result = await super().owned(inn, token, groups)
            print(f'ИНН {inn}: получено строк {len(result)}', flush=True)
            return result
    original_info = service.client.info
    async def info(codes, token):
        print(f'Проверка актуальных сведений: {len(codes)} КМ', flush=True)
        return await original_info(codes, token)
    service.client.info = info
    try:
        print('Выбраны ИНН: ' + ', '.join(selected), flush=True)
        data, count, warnings = await preview(ReadOnlyWarehouse(settings.warehouse_db), service,
            selected, settings.accounting_export_groups, args.at, sorted(excluded),
            ProgressInventory(service.client))
        with os.fdopen(args.worker_fd, 'wb') as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        print(f'Итого КМ: {count}', flush=True)
        for warning in warnings:
            print('Примечание: ' + warning, flush=True)
    finally:
        await service.aclose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--exclude-inn', action='append', default=[])
    parser.add_argument('--stop-current', action='store_true',
                        help='Briefly restart GIS and defer the next inventory attempt until the next scheduled slot')
    parser.add_argument('--output-dir', type=Path)
    parser.add_argument('--worker-fd', type=int, help=argparse.SUPPRESS)
    parser.add_argument('--defer-folder', type=Path, help=argparse.SUPPRESS)
    parser.add_argument('--at', help=argparse.SUPPRESS)
    args = parser.parse_args()
    os.chdir(ROOT)
    if args.defer_folder:
        defer_scheduler(args.defer_folder)
        return
    if args.worker_fd is not None:
        asyncio.run(worker(args))
        return
    if os.geteuid() != 0:
        parser.error('Запустите через sudo: рабочая часть выполняется от gisapp')
    if not args.exclude_inn:
        parser.error('Укажите --exclude-inn для частичного просмотра')

    from config import settings
    from accounting_export import xml_filename
    from organizations import registry
    if not set(args.exclude_inn) <= set(registry.inns()) or not set(registry.inns()) - set(args.exclude_inn):
        parser.error('Проверьте список исключаемых организаций')
    account = pwd.getpwnam('gisapp')
    run_as = dict(user=account.pw_uid, group=account.pw_gid, extra_groups=[], cwd=str(ROOT))
    owner_name = os.environ.get('SUDO_USER') or 'root'
    owner = pwd.getpwnam(owner_name)
    parent = args.output_dir.resolve() if args.output_dir else Path(owner.pw_dir)
    if not parent.is_dir():
        parser.error('Выходной каталог должен существовать')
    if args.stop_current:
        print('Короткий перезапуск GIS: прекращаем локальное ожидание отчёта.', flush=True)
        stop_current('gis-trueapi.service', settings.accounting_export_dir.resolve(), run_as)
        print('GIS запущен. Следующая автоматическая попытка остатков — по расписанию.', flush=True)

    folder = Path(tempfile.mkdtemp(prefix='gis-inventory-preview-', dir=parent))
    os.chown(folder, owner.pw_uid, owner.pw_gid)
    descriptor, temporary_name = tempfile.mkstemp(prefix='.preview-', suffix='.part', dir=folder)
    temporary = Path(temporary_name)
    os.chown(temporary, owner.pw_uid, owner.pw_gid)
    at = datetime.now(timezone.utc).isoformat()
    destination = folder / xml_filename('inventory.xml', at)
    command = [sys.executable, str(Path(__file__).resolve()), '--worker-fd', str(descriptor), '--at', at]
    for inn in args.exclude_inn:
        command.extend(['--exclude-inn', inn])
    try:
        subprocess.run(command, check=True, pass_fds=(descriptor,), **run_as)
        os.close(descriptor)
        descriptor = None
        os.replace(temporary, destination)
        print('Готов частичный файл: ' + str(destination), flush=True)
        print('Полная выгрузка, её история и отметка сравнения не изменены.', flush=True)
    finally:
        if descriptor is not None:
            os.close(descriptor)
        temporary.unlink(missing_ok=True)


if __name__ == '__main__':
    main()
