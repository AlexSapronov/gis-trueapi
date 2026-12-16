"""Exercise the real updater with local Git/SQLite and stubbed service control."""
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys

import pytest


@pytest.mark.skipif(sys.platform != 'linux', reason='Production deploy runs on Linux')
def test_update_preserves_private_backup_and_readable_code(tmp_path):
    script = Path(__file__).resolve().parents[1] / 'tools/update_legacy_transition.sh'
    remote, seed, live = (tmp_path / name for name in ('remote', 'seed', 'live'))

    def git(folder, *args):
        return subprocess.check_output(['git', '-C', str(folder), *args], text=True).strip()

    subprocess.run(['git', 'init', '--bare', str(remote)], check=True, capture_output=True)
    subprocess.run(['git', 'init', '-b', 'main', str(seed)], check=True, capture_output=True)
    git(seed, 'config', 'user.name', 'Test')
    git(seed, 'config', 'user.email', 'test@example.invalid')
    (seed / 'main.py').write_text('old\n')
    (seed / 'existing.py').write_text('unchanged code\n')
    (seed / '.gitignore').write_text('.env\n.venv/\ndata/\n')
    git(seed, 'add', '.')
    git(seed, 'commit', '-m', 'before')
    git(seed, 'remote', 'add', 'origin', str(remote))
    git(seed, 'push', '-u', 'origin', 'main')
    subprocess.run(['git', 'clone', '--branch', 'main', str(remote), str(live)], check=True, capture_output=True)
    (seed / 'main.py').write_text('new\n')
    (seed / 'static').mkdir()
    (seed / 'static/app.js').write_text('new code\n')
    git(seed, 'add', '.')
    git(seed, 'commit', '-m', 'hotfix')
    hotfix = git(seed, 'rev-parse', 'HEAD')
    git(seed, 'push', 'origin', 'main')
    (live / 'main.py').chmod(0o600)
    (live / 'existing.py').chmod(0o600)
    (live / '.cache').mkdir()
    (live / '.env').write_text('PRIVATE=test\n')
    (live / '.env').chmod(0o600)
    (live / '.venv/bin').mkdir(parents=True)
    (live / '.venv/bin/python').symlink_to(sys.executable)
    (live / 'data').mkdir(mode=0o700)
    database = live / 'data/warehouse.sqlite3'
    with sqlite3.connect(database) as db:
        db.execute('CREATE TABLE evidence(value TEXT)')
        db.execute("INSERT INTO evidence VALUES('preserved')")
    database.chmod(0o600)
    binaries = tmp_path / 'bin'
    binaries.mkdir()
    for name in ('systemctl', 'curl'):
        binary = binaries / name
        binary.write_text('#!/bin/sh\nexit 0\n')
        binary.chmod(0o755)
    result = subprocess.run(['bash', str(script), str(live), str(database), hotfix],
                            env={**os.environ, 'PATH': str(binaries) + ':' + os.environ['PATH'],
                                 'GIS_BACKUP_DIR': str(tmp_path / 'backups')},
                            text=True, capture_output=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'Updated to ' + hotfix in result.stdout
    assert (live / 'main.py').read_text() == 'new\n'
    assert stat.S_IMODE((live / 'main.py').stat().st_mode) & 0o444 == 0o444
    assert stat.S_IMODE((live / 'existing.py').stat().st_mode) & 0o444 == 0o444
    assert stat.S_IMODE((live / 'static').stat().st_mode) & 0o555 == 0o555
    assert stat.S_IMODE((live / '.env').stat().st_mode) == 0o600
    assert stat.S_IMODE(database.stat().st_mode) == 0o600
    assert stat.S_IMODE((live / 'data').stat().st_mode) == 0o700
    backup = next((tmp_path / 'backups').glob('legacy-transition-*'))
    assert stat.S_IMODE(backup.stat().st_mode) == 0o700
    copied = next(backup.glob('*.sqlite3'))
    assert stat.S_IMODE(copied.stat().st_mode) == 0o600
    with sqlite3.connect(copied) as db:
        assert db.execute('SELECT value FROM evidence').fetchone()[0] == 'preserved'
