"""Opt-in, local test faults. Never imported in office mode."""
import asyncio
import json
from config import settings
from mockclient import MockTrueApiClient
from trueapi import TrueApiError
from models import ErrorCategory


class HomeTestClient(MockTrueApiClient):
    async def info(self, cises, token):
        if settings.environment != 'test' or not settings.is_mock:
            raise RuntimeError('Home test client outside test environment')
        import os
        path = settings.warehouse_db.parent / 'faults.json'
        if os.getenv('HOME_TEST_FAULTS') == '1' and path.exists():
            faults = json.loads(path.read_text(encoding='utf-8'))
            await asyncio.sleep(min(max(float(faults.get('delay_seconds', 0)), 0), 60))
            if faults.get('unavailable'):
                raise TrueApiError(ErrorCategory.API_UNAVAILABLE, 'ТЕСТ: проверка временно недоступна')
        records = await super().info(cises, token)
        for cis, record in zip(cises, records):
            if 'WRONGOWNER' in cis:
                record['cisInfo'].update(ownerInn='0000000002', ownerName='ТЕСТ · другой владелец')
        return records

