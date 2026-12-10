# Домашний mock-стенд

Предпочтительно отдельная Ubuntu 24.04 VM в Proxmox: ориентир для пилота
2 vCPU, 4 GiB RAM, 20 GiB диска с запасом под образы/backup. Это не нагрузочная
гарантия. Обычный Linux-хост с Docker Engine/Compose также подходит.
Android собирается на машине разработчика/CI, не на API VM.

Ниже команды выполняются владельцем checkout. Рабочая БД, .env, сертификаты,
КМ, офисная сеть и существующие сервисы не требуются и не изменяются.

## Установка на чистую Ubuntu

Установите Engine/Compose из [официального репозитория Docker](https://docs.docker.com/engine/install/ubuntu/):

```bash
sudo apt-get update
sudo apt-get install -y ca-certificates curl git
sudo install -m 0755 -d /etc/apt/keyrings
sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
sudo chmod a+r /etc/apt/keyrings/docker.asc
. /etc/os-release
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $VERSION_CODENAME stable" | sudo tee /etc/apt/sources.list.d/docker.list > /dev/null
sudo apt-get update
sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
sudo usermod -aG docker "$USER"
# Выйдите из сессии и войдите снова. Группа docker даёт административный доступ к хосту.
docker compose version
git clone https://github.com/AlexSapronov/gis-trueapi.git
cd gis-trueapi
# До слияния PR используйте его ветку. После слияния эту строку пропустите.
git switch --track origin/codex/s55-home-test
bash deploy/home-test/manage.sh init
```

На существующем Docker-хосте начните с clone и init. В
`deploy/home-test/.env` укажите `HOME_BIND_IP=<IP_ЭТОГО_ХОСТА_В_ДОМАШНЕЙ_LAN>`
и свободный `HOME_PORT=8001`. По умолчанию bind 127.0.0.1: доступ только с хоста.
Не выбирайте 0.0.0.0 для хоста с публичным интерфейсом. Если хост сам доступен
из интернета, ограничьте порт домашней подсетью в его firewall отдельной настройкой.
Порты 80/443 и Caddy/OpenWrt/Proxmox не трогаются.

```bash
bash deploy/home-test/manage.sh up
bash deploy/home-test/manage.sh check
curl -f http://<HOME_SERVER_LAN_IP>:8001/api/status
docker compose --env-file deploy/home-test/.env -f deploy/home-test/compose.yaml logs --tail 60 api
```

Compose project `gis-home-test`, volume `gis-home-test-data`, isolated internal
network для API. API не имеет маршрута в интернет. Отдельный непривилегированный
nginx ingress публикует выбранный порт и проксирует только фиксированный API;
он не является forward proxy. Это нужно, поскольку Docker internal network
сама по себе не публикует порт API на хост. Существующие proxy/80/443 не меняются.
Внутренний healthcheck доступен
только после lifespan FastAPI. Один Uvicorn worker без reload. Процесс uid/gid
10001, образ создаёт каталог /data с тем же владельцем до создания volume;
не нужен chown checkout. Не используйте bind mount чужой БД вместо volume.

`GIS_ENV=test`, `GIS_MODE=mock`, exports=0 зафиксированы в Compose.
WAREHOUSE_DB=/data/warehouse.sqlite3, TOKENS_FILE=/data/tokens.json,
ACCOUNTING_EXPORT_DIR=/data/accounting-exports. Другие окружения и secrets
блокируются Settings. Signer/True API/СУЗ используют существующие mock/demo
компоненты; тесты запрещают HTTP transport. В образ не копируются .env и данные.

Admin key автоматически создаётся **внутри этого volume**, не меняется при restart:

```bash
docker compose --env-file deploy/home-test/.env -f deploy/home-test/compose.yaml exec -T api cat /data/admin-key
```

Эта команда раскрывает ключ вам: храните его как секрет стенда, не в Git/APK.
Войдите с ним через `/admin`. Обычный склад `/warehouse` не требует этого ключа.

## Демо, тестовые листы и отказы

При старте seed создаёт 71 активное задание: TEST-RECEIPT, TEST-PN,
TEST-SHIP (40+60), TEST-REJECT, TEST-OWNER, TEST-GTD-WAIT, TEST-GTD-SPLIT,
TEST-NETWORK, TEST-CONCURRENT, TEST-CLOSED и 61 TEST-PAGE.
`/data/test-manifest.json` содержит ID, точные строки с GS и ожидаемое действие.
Seed не очищает ручные тесты и не дублирует свои задания.

```bash
docker compose --env-file deploy/home-test/.env -f deploy/home-test/compose.yaml exec -T api cat /data/test-manifest.json > home-test-manifest.json
docker compose --env-file deploy/home-test/.env -f deploy/home-test/compose.yaml exec -T api python tools/home_test_labels.py --output /data/test-labels.pdf
docker compose --env-file deploy/home-test/.env -f deploy/home-test/compose.yaml cp api:/data/test-labels.pdf ./home-test-labels.pdf
```

Листы помечены ТЕСТ, криптографический хвост искусственный и недействителен для ЧЗ.
DataMatrix декодируется после генерации с проверкой точных байтов; QR открывает
задание только на этом стенде. Статический лист кодов не переносит ID нового seed:
после reset генерируйте листы заново.

Для PN выберите TEST-PN-1; для отклонения подтвердите физическое изъятие, при
необходимости запросите помощь и верните задание через админку. Для конфликтов
откройте TEST-CONCURRENT на двух ТСД. Для устаревшего контекста сохраните очередь
без сети, измените/закройте/удалите TEST-CLOSED в админке и восстановите сеть.
Лишний GTIN: используйте дополнительный код на тестовом листе. Недостача: один
из двух КМ TEST-SHIP; превышение: Q101 из TEST-REJECT.

Для управляемых faults задайте HOME_TEST_FAULTS=1 в .env и перезапустите Compose.
Пишите `/data/faults.json` через exec, например:

```bash
docker compose --env-file deploy/home-test/.env -f deploy/home-test/compose.yaml exec -T api python -c 'from pathlib import Path; Path("/data/faults.json").write_text("{\"delay_seconds\": 5, \"unavailable\": true}")'
# Вернуть проверки: записать {} или удалить только /data/faults.json.
```

Faults работают только в test/mock + явный флаг. Для отказа HTTP запишите
`/data/http-faults.json`: `{"mode":"before_commit"}` вернёт 503 без мутации,
`{"mode":"after_commit"}` подменит ответ после атомарной мутации на 503;
`{"delay_seconds":5}` задержит запрос. `{}` выключает отказ. Файл не доступен
складу через HTTP. После снятия after_commit исходный request UUID воспроизводит
первоначальный receipt без повторного учёта.

На ТСД отключите Wi-Fi/force-stop в
нужной точке и сверьте один scan_added в аудите. Тесты реального контура не нужны.

## Restart, backup, restore, update, reset

```bash
docker compose --env-file deploy/home-test/.env -f deploy/home-test/compose.yaml restart api
bash deploy/home-test/manage.sh check
bash deploy/home-test/manage.sh backup
# Архивы в deploy/home-test/backups/. Скопируйте их на отдельный носитель.
git pull --ff-only
bash deploy/home-test/manage.sh update
tar -tzf deploy/home-test/backups/home-test-<timestamp>.tgz
bash deploy/home-test/manage.sh restore --confirm-home-test-only backups/home-test-<timestamp>.tgz
# Полный сброс ТОЛЬКО этого стенда, предварительно делает backup:
bash deploy/home-test/manage.sh reset --confirm-home-test-only
```

Backup останавливает один API и архивирует целиком его data (SQLite/WAL,
tokens, admin key, division, manifest). Restart идёт через trap. Restore принимает
**только собственный доверенный архив**; проверьте список до распаковки. Не
подставляйте архивы из сети. Reset удаляет только именованный volume; без prune.
Данные приложения сохраняются при обычном up/update. Не запускайте второй
процесс на этой БД. Обновляйте исходники их владельцем, зависимости только в образе/venv.

## Адреса Android и HTTPS

Эмулятор на машине, где опубликован порт: `http://10.0.2.2:8001` (bind должен
допускать этот маршрут). Физический S55: `http://<HOME_SERVER_LAN_IP>:8001`.
localhost на ТСД означает сам ТСД. Если сервер в VM, и эмулятор, и S55 используют
LAN-адрес VM. Для USB-пилота разработчика возможен отдельный `adb reverse` и
http://127.0.0.1:8001 на выбранном устройстве; это не проверка домашней Wi-Fi сети.
Офисный URL в APK не задан. Доверенный HTTPS можно отдельно завершать на proxy
с доверенным Android сертификатом; исключения TLS не добавляются. Доступ с другой
сети возможен через личный VPN отдельной настройкой, без маршрута в рабочий контур.
