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
            inventory_header_found = False
            for member in members:
                raw = archive.read(member)
                try:
                    text = raw.decode('utf-8-sig')
                except UnicodeDecodeError:
                    text = raw.decode('cp1251')
                lines = text.splitlines(keepends=True)
                start = next((i for i, line in enumerate(lines) if 'requestedCis' in line and 'gtin' in line), None)
                if start is None:
                    cleaned = text.strip().strip('\ufeff').replace('\"', '').strip()
                    if (not cleaned and 'error' in member.filename.casefold()) or cleaned.casefold() in ('errors', 'errors\n[]', 'errors,[]', 'errors;[]', '[]'):
                        continue
                    raise ExportError('ЧЗ вернул служебный отчёт вместо остатков (' + member.filename + '): ' + text[:300])
                inventory_header_found = True
                header = lines[start]
                delimiter = ';' if header.count(';') > header.count(',') else ','
                reader = csv.DictReader(io.StringIO(''.join(lines[start:])), delimiter=delimiter, skipinitialspace=True)
                reader.fieldnames = [name.strip() for name in reader.fieldnames]
                errors_section = False
                for row in reader:
                    if not any(row.values()):
                        continue
                    marker = str(row.get('requestedCis') or '').strip().casefold()
                    if marker == 'errors':
                        errors_section = True
                        remaining = [v for k, v in row.items() if k != 'requestedCis']
                        if any(v not in (None, '', '[]', '{}') for v in remaining):
                            raise ExportError('ЧЗ вернул ошибки при подготовке остатков: ' + str(remaining)[:500])
                        continue
                    if errors_section:
                        if all(v in (None, '', '[]', '{}') for v in row.values()):
                            continue
                        raise ExportError('ЧЗ вернул ошибки при подготовке остатков: ' + str(row)[:500])
                    if None in row or not row.get('requestedCis'):
                        raise ExportError('Неполная строка CSV остатков ЧЗ')
                    result.append(row)
            if not inventory_header_found:
                raise ExportError('В архиве ЧЗ нет таблицы остатков; служебный отчёт нельзя считать пустым реестром')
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
                entries = {}
                page = 0
                while True:
                    response = await self.request('GET', '/results', token,
                        params={'pg': group, 'page': page, 'size': 100, 'task_ids': task_id})
                    data = response.json()
                    rows = data.get('list')
                    if not isinstance(rows, list):
                        raise ExportError('ЧЗ вернул некорректный список результатов остатков')
                    for entry in rows:
                        if entry.get('taskId') == task_id and entry.get('id'):
                            entries[str(entry['id'])] = entry
                    if len(rows) < 100:
                        break
                    page += 1
                    if page > 1000 or time.monotonic() >= deadline:
                        raise ExportError('Не удалось получить полный список результатов остатков ЧЗ')
                    await asyncio.sleep(6)
                # A task may have several generations, and the same result may
                # be repeated. Select the newest generation, not an arbitrary
                # row or the union of historical inventory snapshots.
                entries = list(entries.values())
                entries.sort(key=lambda r: (r.get('generationStartDate') or r.get('generationEndDate') or '',
                                            r.get('generationEndDate') or ''), reverse=True)
                if entries:
                    newest = entries[0]
                    stamp = (newest.get('generationStartDate') or newest.get('generationEndDate') or '',
                             newest.get('generationEndDate') or '')
                    tied = [r for r in entries if (r.get('generationStartDate') or r.get('generationEndDate') or '',
                                                   r.get('generationEndDate') or '') == stamp]
                    if any(r.get('downloadStatus') == 'FAILED' for r in tied):
                        raise ExportError(f'Ошибка подготовки файла остатков ЧЗ для ИНН {inn}')
                    if all(r.get('downloadStatus') == 'SUCCESS' and r.get('available') == 'AVAILABLE' for r in tied):
                        entries = tied
                        break
                if time.monotonic() >= deadline:
                    raise ExportError(f'Файл остатков ЧЗ не готов для ИНН {inn}')
                await asyncio.sleep(self.pause)
            snapshots = []
            for entry in entries:
                current = []
                parts = entry.get('resultFileParts') or [None]
                if entry.get('resultFilePartsSize', 0) > len(entry.get('resultFileParts') or []):
                    raise ExportError('ЧЗ вернул не все части выгрузки остатков')
                for part in parts:
                    params = {'pg': group}
                    if part:
                        params['resultFilePartId'] = part['id']
                    await asyncio.sleep(6)
                    response = await self.request('GET', '/results/' + quote(str(entry['id']), safe='') + '/file', token, params=params, timeout=300)
                    current.extend(await asyncio.to_thread(read_inventory_archive, response.content))
                snapshots.append(current)
            # Timestamp-less duplicates are accepted only if their full contents
            # agree. Never silently combine different snapshots into partial data.
            canonical = lambda rows: sorted(json.dumps(r, sort_keys=True, ensure_ascii=False) for r in rows)
            if any(canonical(rows) != canonical(snapshots[0]) for rows in snapshots[1:]):
                raise ExportError('ЧЗ вернул разные снимки остатков с одинаковой датой; выгрузка не опубликована')
            result.extend(snapshots[0])
        return result
