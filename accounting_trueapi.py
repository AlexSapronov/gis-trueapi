"""True API bulk inventory export (official dispenser API, no 10,000 search cap)."""
from __future__ import annotations

import asyncio
import csv
import io
import json
import time
import zipfile
from urllib.parse import quote

PREFIX = '/api/v3/true-api/dispenser'


class ExportError(ValueError):
    pass


def read_inventory_archive(content: bytes) -> list[dict]:
    """The official CSV has an optional Filter(...) preamble and quoted headers."""
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            members = [m for m in archive.infolist() if m.filename.lower().endswith('.csv')]
            if not members or sum(m.file_size for m in members) > 512 * 1024 * 1024:
                raise ExportError('Некорректный архив остатков ЧЗ')
            result = []
            for member in members:
                raw = archive.read(member)
                try:
                    text = raw.decode('utf-8-sig')
                except UnicodeDecodeError:
                    text = raw.decode('cp1251')
                lines = text.splitlines(keepends=True)
                start = next((i for i, line in enumerate(lines) if 'requestedCis' in line and 'gtin' in line), None)
                if start is None:
                    raise ExportError('В CSV остатков ЧЗ отсутствуют requestedCis и gtin')
                header = lines[start]
                delimiter = ';' if header.count(';') > header.count(',') else ','
                reader = csv.DictReader(io.StringIO(''.join(lines[start:])), delimiter=delimiter, skipinitialspace=True)
                reader.fieldnames = [name.strip() for name in reader.fieldnames]
                for row in reader:
                    if not any(row.values()):
                        continue
                    if None in row or not row.get('requestedCis'):
                        raise ExportError('Неполная строка CSV остатков ЧЗ')
                    result.append(row)
            return result
    except (zipfile.BadZipFile, UnicodeError, csv.Error) as exc:
        raise ExportError('Не удалось прочитать архив остатков ЧЗ') from exc


class InventoryClient:
    def __init__(self, client, *, pause=15, timeout=1800):
        self.client = client
        self.pause = pause  # status endpoint: at most 5 requests/minute
        self.timeout = timeout

    async def request(self, method, path, token, **kwargs):
        response = await self.client.http.request(method, self.client._url(PREFIX + path),
            headers={'Authorization': 'Bearer ' + token, 'Accept': '*/*'}, **kwargs)
        if response.status_code != 200:
            self.client._raise_http(response)
        return response

    async def owned(self, inn, token, groups):
        result = []
        for group in groups:
            response = await self.request('POST', '/tasks', token, json={
                'format': 'CSV', 'name': 'FILTERED_CIS_REPORT', 'periodicity': 'SINGLE',
                'productGroupCode': str(group), 'params': json.dumps({
                    'participantInn': inn, 'packageType': ['UNIT', 'LEVEL1'], 'status': 'INTRODUCED'})})
            task = response.json()
            task_id = str(task.get('id') or '')
            if not task_id:
                raise ExportError('ЧЗ не вернул идентификатор выгрузки остатков')
            deadline = time.monotonic() + self.timeout
            while task.get('currentStatus') != 'COMPLETED':
                if task.get('currentStatus') in ('FAILED', 'CANCELED', 'ARCHIVE'):
                    raise ExportError(f'ЧЗ не сформировал остатки для ИНН {inn}')
                if time.monotonic() >= deadline:
                    raise ExportError(f'Истекло ожидание остатков ЧЗ для ИНН {inn}')
                await asyncio.sleep(self.pause)
                response = await self.request('GET', '/tasks/' + quote(task_id, safe=''), token, params={'pg': group})
                task = response.json()
            while True:
                response = await self.request('GET', '/results', token,
                    params={'pg': group, 'page': 0, 'size': 100, 'task_ids': task_id})
                data = response.json()
                entries = [r for r in data.get('list', []) if r.get('taskId') == task_id]
                if any(r.get('downloadStatus') == 'FAILED' for r in entries):
                    raise ExportError(f'Ошибка подготовки файла остатков ЧЗ для ИНН {inn}')
                if entries and all(r.get('downloadStatus') == 'SUCCESS' and r.get('available') == 'AVAILABLE' for r in entries):
                    break
                if time.monotonic() >= deadline:
                    raise ExportError(f'Файл остатков ЧЗ не готов для ИНН {inn}')
                await asyncio.sleep(self.pause)
            if len(entries) != 1:
                raise ExportError('ЧЗ вернул неоднозначный результат выгрузки остатков')
            entry = entries[0]
            parts = entry.get('resultFileParts') or [None]
            if entry.get('resultFilePartsSize', 0) > len(entry.get('resultFileParts') or []):
                raise ExportError('ЧЗ вернул не все части выгрузки остатков')
            for part in parts:
                params = {'pg': group}
                if part:
                    params['resultFilePartId'] = part['id']
                response = await self.request('GET', '/results/' + quote(str(entry['id']), safe='') + '/file', token, params=params, timeout=300)
                result.extend(await asyncio.to_thread(read_inventory_archive, response.content))
                # Download endpoint: at most 12/minute across results and files.
                await asyncio.sleep(6)
        return result
