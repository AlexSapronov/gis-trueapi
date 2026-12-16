#!/usr/bin/env bash
# Run only after review/merge, as root. No application data is deleted.
set -Eeuo pipefail
umask 022
repo=$(realpath "${1:?repository path required}")
database=$(realpath -e "${2:?actual WAREHOUSE_DB path required}")
hotfix=${3:?reviewed hotfix commit SHA required}
shift 3
cd "$repo"
test "$(git branch --show-current)" = main || { echo 'Update blocked: checkout must be on main' >&2; exit 1; }
test -z "$(git status --porcelain --untracked-files=no)" || { echo 'Update blocked: tracked files have local changes' >&2; exit 1; }
git fetch origin main
git cat-file -e "$hotfix^{commit}"
git merge-base --is-ancestor "$hotfix" origin/main
git merge-base --is-ancestor HEAD origin/main
old_sha=$(git rev-parse HEAD)
target_sha=$(git rev-parse origin/main)
backup="${GIS_BACKUP_DIR:-/var/backups/gis-trueapi}/legacy-transition-$(date -u +%Y%m%dT%H%M%SZ)-$$"
test -x "$repo/.venv/bin/python"
command -v curl >/dev/null
(umask 077; mkdir -p "$backup")
printf '%s\n' "$old_sha" > "$backup/source-sha"
printf '%s\n' "$target_sha" > "$backup/target-sha"
trap 'systemctl stop gis-trueapi.service; printf "Update stopped. Inspect service before restarting. Backup: %s; original SHA: %s\n" "$backup" "$old_sha" >&2' ERR
systemctl stop gis-trueapi.service
# Include normal exporter/delivery databases as well as explicitly supplied
# custom paths. SQLite backup API incorporates WAL without copying live files.
"$repo/.venv/bin/python" - "$backup" "$database" "$@" <<'PY'
import pathlib
import sqlite3
import sys

backup = pathlib.Path(sys.argv[1])
paths = {pathlib.Path(value).resolve() for value in sys.argv[2:]}
data = pathlib.Path(sys.argv[2]).resolve().parent
paths.update(path.resolve() for path in data.rglob('*.sqlite3'))
manifest = []
for index, source in enumerate(sorted(paths)):
    if not source.is_file():
        raise RuntimeError('SQLite file missing: ' + str(source))
    destination = backup / f'{index:03d}-{source.name}'
    with sqlite3.connect(source.as_uri() + '?mode=ro', uri=True) as src:
        with sqlite3.connect(destination) as dst:
            src.backup(dst)
            if dst.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
                raise RuntimeError('Invalid backup: ' + str(destination))
    destination.chmod(0o600)
    manifest.append(str(source) + '\t' + destination.name)
(backup / 'sqlite-manifest.tsv').write_text('\n'.join(manifest) + '\n')
print('Verified SQLite backup:', backup)
PY
git merge --ff-only "$target_sha"
# Repair files created by older updater versions that used umask 077 for Git.
# Only public tracked code and its directories are affected, never runtime data.
"$repo/.venv/bin/python" - "$repo" <<'PY'
import pathlib
import stat
import subprocess
import sys

root = pathlib.Path(sys.argv[1]).resolve()
for name in subprocess.check_output(['git', 'ls-files', '-z'], cwd=root).split(b'\0'):
    if not name:
        continue
    if name.startswith((b'data/', b'.env')):
        continue
    path = root / name.decode('utf-8')
    if path.is_symlink() or not path.is_file():
        continue
    path.chmod(stat.S_IMODE(path.stat().st_mode) | 0o444)
    for parent in path.parents:
        if parent == root:
            break
        if root not in parent.parents:
            raise RuntimeError('Code path escapes repository')
        parent.chmod(stat.S_IMODE(parent.stat().st_mode) | 0o555)
PY
systemctl start gis-trueapi.service
healthy=0
for attempt in {1..30}; do
    if curl --fail --silent --max-time 2 "${GIS_HEALTH_URL:-http://127.0.0.1:8000/api/status}" >/dev/null; then
        healthy=1
        break
    fi
    sleep 1
done
test "$healthy" = 1
printf 'Updated to %s. Verified backup: %s\n' "$target_sha" "$backup"
