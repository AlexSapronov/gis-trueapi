#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
dc=(docker compose --env-file .env -f compose.yaml)
case "${1:-}" in
  init) test -f .env || cp .env.example .env; echo 'Set HOME_BIND_IP in deploy/home-test/.env';;
  up) "${dc[@]}" up -d --build --wait;;
  check) "${dc[@]}" ps; "${dc[@]}" exec -T api python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8000/api/warehouse/mobile/capabilities').read().decode())";;
  backup)
    mkdir -p backups
    "${dc[@]}" stop api
    trap '"${dc[@]}" start api >/dev/null' EXIT
    "${dc[@]}" run --rm --no-deps --entrypoint tar api -C /data -czf - . > "backups/home-test-$(date -u +%Y%m%dT%H%M%SZ).tgz"
    ;;
  restore)
    test "${2:-}" = '--confirm-home-test-only'
    test -f "${3:?backup path required}"
    # Only archives created by this script, after checking tar -tzf yourself.
    "${dc[@]}" stop api
    "${dc[@]}" run --rm --no-deps --entrypoint python api -c "from pathlib import Path; import shutil; p=Path('/data'); [shutil.rmtree(x) if x.is_dir() else x.unlink() for x in p.iterdir()]"
    "${dc[@]}" run --rm -T --no-deps --entrypoint tar api -C /data -xzf - < "$3"
    "${dc[@]}" up -d --wait
    ;;
  update) "$0" backup; "${dc[@]}" up -d --build --wait;;
  reset)
    test "${2:-}" = '--confirm-home-test-only'
    "$0" backup
    "${dc[@]}" down
    docker volume rm gis-home-test-data
    "${dc[@]}" up -d --build --wait
    ;;
  *) echo 'Usage: manage.sh init|up|check|backup|update|restore --confirm-home-test-only archive|reset --confirm-home-test-only'; exit 2;;
esac
