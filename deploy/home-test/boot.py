"""Only home-test entry point. Refuse live settings before importing application."""
import os
from pathlib import Path
import secrets


def boot():
    from config import settings
    if settings.environment != 'test' or not settings.is_mock:
        raise RuntimeError('Home test server requires GIS_ENV=test and GIS_MODE=mock')
    root = settings.warehouse_db.parent
    root.mkdir(parents=True, exist_ok=True)
    key = root / 'admin-key'
    if not key.exists():
        with key.open('x', encoding='ascii') as stream:
            stream.write(secrets.token_urlsafe(48))
        key.chmod(0o600)
    os.environ['ADMIN_KEY'] = key.read_text(encoding='ascii')
    settings.admin_key = os.environ['ADMIN_KEY']
    from home_test_seed import seed
    seed()
    import uvicorn
    uvicorn.run('main:app', host='0.0.0.0', port=8000, workers=1, access_log=False)


if __name__ == '__main__':
    boot()
