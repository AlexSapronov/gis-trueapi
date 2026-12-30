"""Deliver completed accounting XML generations to a mounted SMB share.

Run independently of GIS: a disconnected share cannot block XML generation.
Only this tool's delivery ledger is writable; export databases stay read-only.
"""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import logging
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import time
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo

LOG = logging.getLogger(__name__)
RUN_ID = re.compile(r'[0-9]{8}T[0-9]{6}Z-[0-9a-f]{12}')


def filename(role, created_at):
    at = datetime.fromisoformat(created_at.replace('Z', '+00:00'))
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    prefix = {'inventory': 'TRS', 'scans': 'BCIB'}[role]
    return prefix + at.astimezone(ZoneInfo('Europe/Moscow')).strftime('_%Y%m%d%H%M.xml')


def completed_files(folder):
    """Include legacy pairs and both independent streams, without following latest."""
    files = []
    found = False
    for base in (folder, folder / 'scans'):
        database = base / '.state.sqlite3'
        if not database.is_file():
            continue
        found = True
        with sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True) as db:
            db.row_factory = sqlite3.Row
            columns = {r[1] for r in db.execute('PRAGMA table_info(runs)')}
            kind_column = 'kind' if 'kind' in columns else "'both' AS kind"
            rows = db.execute("SELECT id,created_at," + kind_column +
                              " FROM runs WHERE state='completed' ORDER BY created_at,id").fetchall()
        for run in rows:
            if not RUN_ID.fullmatch(run['id']):
                raise ValueError('Invalid export run ID')
            roles = ('inventory', 'scans') if run['kind'] == 'both' else (run['kind'],)
            for role in roles:
                name = filename(role, run['created_at'])
                source = base / run['id'] / name
                if not source.is_file():
                    source = base / run['id'] / (role + '.xml')
                files.append((run['created_at'], str(source.relative_to(folder)), name, source))
    if not found:
        raise FileNotFoundError('No accounting export databases in ' + str(folder))
    return sorted(files)


def require_smb_mount(destination):
    # Access triggers a systemd automount. Then insist on an actual SMB mount,
    # never silently write into the local directory beneath a missing share.
    if not destination.is_dir():
        raise OSError('SMB destination is not available: ' + str(destination))
    target = str(destination.resolve())
    for line in Path('/proc/self/mountinfo').read_text().splitlines():
        info, filesystem = line.split(' - ', 1)
        mountpoint = re.sub(r'\\([0-7]{3})', lambda m: chr(int(m[1], 8)), info.split()[4])
        if mountpoint == target and filesystem.split()[0] in ('cifs', 'smb3'):
            return
    raise OSError('Destination is not mounted as SMB: ' + target)


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest() if hasattr(hashlib, 'file_digest') else hashlib.sha256(stream.read()).hexdigest()


def has_records(path):
    """Use actual Item records, not file size or an untrusted Count attribute."""
    found = False
    with path.open('rb') as stream:
        for _, element in ET.iterparse(stream):
            if element.tag == 'Item':
                found = True
            element.clear()
    return found


@contextmanager
def delivery_lock(ledger):
    ledger.parent.mkdir(parents=True, exist_ok=True)
    with ledger.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def deliver(folder, destination, ledger):
    folder, destination, ledger = map(Path, (folder, destination, ledger))
    with delivery_lock(ledger):
        files = completed_files(folder)
        require_smb_mount(destination)
        with sqlite3.connect(ledger) as db:
            db.execute('CREATE TABLE IF NOT EXISTS delivered(source TEXT PRIMARY KEY, sha256 TEXT NOT NULL, filename TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS settings(id INTEGER PRIMARY KEY, destination TEXT NOT NULL)')
            target = str(destination.resolve())
            previous = db.execute('SELECT destination FROM settings WHERE id=1').fetchone()
            if previous and previous[0] != target:
                raise ValueError('Use a separate delivery ledger for a different destination')
            db.execute('INSERT OR IGNORE INTO settings VALUES(1,?)', (target,))
            db.commit()
            sent, waiting, empty = 0, 0, 0
            # Preserve FIFO within each stream: an inventory delta must not
            # overtake a failed full export. The other stream can still proceed.
            blocked = set()
            for _, key, name, source in files:
                previous = db.execute('SELECT sha256 FROM delivered WHERE source=?', (key,)).fetchone()
                if previous:
                    continue
                stream = name.split('_', 1)[0]
                if stream in blocked:
                    waiting += 1
                    continue
                temporary = None
                try:
                    sha = digest(source)
                    if not has_records(source):
                        db.execute('INSERT INTO delivered VALUES(?,?,?)', (key, sha, name))
                        db.commit()
                        empty += 1
                        LOG.info('Skipped empty XML %s (%s)', name, key)
                        continue
                    target_file = destination / name
                    if target_file.exists() and digest(target_file) != sha:
                        LOG.warning('Waiting for consumption of %s: a different XML already uses this name', name)
                        blocked.add(stream)
                        waiting += 1
                        continue
                    if not target_file.exists():
                        with tempfile.NamedTemporaryFile(dir=destination, prefix='.gis-', suffix='.tmp', delete=False) as out:
                            temporary = Path(out.name)
                            with source.open('rb') as inp:
                                for chunk in iter(lambda: inp.read(1024 * 1024), b''):
                                    out.write(chunk)
                            out.flush()
                            os.fsync(out.fileno())
                        if digest(temporary) != sha:
                            raise OSError('Copied XML checksum mismatch')
                        os.replace(temporary, target_file)
                        temporary = None
                    db.execute('INSERT INTO delivered VALUES(?,?,?)', (key, sha, name))
                    db.commit()
                    sent += 1
                    LOG.info('Delivered %s (%s)', name, key)
                except (OSError, ET.ParseError):
                    LOG.exception('Could not deliver %s; it will be retried', key)
                    blocked.add(stream)
                    waiting += 1
                finally:
                    if temporary is not None:
                        try:
                            temporary.unlink(missing_ok=True)
                        except OSError:
                            LOG.warning('Could not remove temporary file %s', temporary)
            LOG.info('Delivery complete: %d delivered, %d waiting, %d empty skipped', sent, waiting, empty)
            return sent, waiting


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', required=True, type=Path)
    parser.add_argument('--destination', required=True, type=Path)
    parser.add_argument('--ledger', required=True, type=Path)
    args = parser.parse_args()
    if __name__ == '__main__' and not __package__:
        from accounting_calendar import paused
    else:
        from tools.accounting_calendar import paused
    if paused(time.time()):
        return 0
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')
    try:
        _, waiting = deliver(args.source, args.destination, args.ledger)
        return 1 if waiting else 0
    except (OSError, sqlite3.Error, ValueError):
        LOG.exception('Delivery unavailable; existing XML files and export checkpoints are unchanged')
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
