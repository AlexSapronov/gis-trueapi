#!/bin/bash
# Run with sudo on the GIS server. Password is entered locally, not in arguments.
set -euo pipefail
if [[ $EUID -ne 0 ]]; then
    echo 'Запустите через sudo bash.' >&2
    exit 1
fi
project_root=$(cd -- "$(dirname -- "$0")/.." && pwd)
if [[ "$project_root" != /opt/gis-trueapi ]]; then
    echo 'Установщик рассчитан на /opt/gis-trueapi.' >&2
    exit 1
fi
apt-get update
apt-get install -y cifs-utils
install -d -m 0755 /mnt/mind-exceldata
umask 077
IFS= read -r -s -p 'Пароль MT\sapronov.a для MIND: ' mind_password </dev/tty
printf '\n' >/dev/tty
if [[ -z "$mind_password" ]]; then
    echo 'Пароль не введён; настройки не изменены.' >&2
    exit 1
fi
printf '%s\n' 'username=sapronov.a' 'domain=MT' "password=$mind_password" > /etc/gis-mind.credentials
unset mind_password
chmod 0600 /etc/gis-mind.credentials
for unit in 'mnt-mind\x2dexceldata.mount' 'mnt-mind\x2dexceldata.automount' gis-accounting-delivery.service gis-accounting-delivery.timer; do
    install -m 0644 "$project_root/deploy/$unit" "/etc/systemd/system/$unit"
done
systemctl daemon-reload
systemctl enable --now 'mnt-mind\x2dexceldata.automount'
systemctl start 'mnt-mind\x2dexceldata.mount'
# Verify actual SMB connection and write access before enabling delivery.
runuser -u gisapp -- python3 - <<'PY'
import tempfile
with tempfile.NamedTemporaryFile(dir='/mnt/mind-exceldata', prefix='.gis-access-', suffix='.tmp') as out:
    out.write(b'GIS delivery access check\n')
    out.flush()
print('MIND: подключение и запись доступны')
PY
systemctl enable --now gis-accounting-delivery.timer
systemctl start gis-accounting-delivery.service
journalctl -u gis-accounting-delivery.service -n 25 --no-pager -o cat
