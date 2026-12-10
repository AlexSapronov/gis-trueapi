# MERTECH S55: сборка, обновление и пилот

## Версии и подпись

Kotlin 2.1.20, AGP 8.9.2, Gradle Wrapper 8.11.1 с SHA-256, JDK 17,
AndroidX WebKit 1.12.1, Room 2.7.1. compile/target API 35, min API 26:
минимальная версия выбрана для надёжного private storage/сетевых API и без
поддержки устаревших Android 5-7; S55 Android 13/API 33 входит в диапазон.
Target 35 совместим с выбранной [матрицей AGP](https://developer.android.com/build/releases/agp-8-9-0-release-notes).
Это выбранная проверяемая версия инструментов, не утверждение о последней версии.
Поведение новых Android и требования Play Store проверяйте отдельно перед
публикацией: пилот распространяется APK, не через Play.

`homeTestRelease`: `ru.gistrueapi.warehouse.test`, «Склад · ТЕСТ».
`officeRelease`: `ru.gistrueapi.warehouse`, «Склад». Debug дополнительно имеет
суффикс `.dev`; CI debug не обновляет подписанный pilot release.
Version 0.4.0, versionCode 6, backend contract 1/min_apk 1.
Обновление 0.1.0 → 0.2.0 использует тот же постоянный test signing key и `install -r`;
Room и installation ID сохраняются. Новый поиск требует backend с `/api/warehouse/resolve-scan`.

Установите JDK 17 и Android command-line tools, sdkmanager:

```bash
sdkmanager 'platforms;android-35' 'build-tools;35.0.0' 'platform-tools'
cd android/warehouse-app
./gradlew testHomeTestDebugUnitTest lintHomeTestDebug assembleHomeTestDebug
```

Для подписанного pilot APK создайте **один постоянный test key** вне checkout
(при наличии уже выданного ключа используйте его, не генерируйте новый):

```bash
mkdir -p ../private-signing
# keytool запросит пароль интерактивно; имя файла вне Git.
keytool -genkeypair -keystore ../private-signing/warehouse-test.jks \
  -alias warehouse-test -keyalg RSA -keysize 3072 -validity 3650 \
  -dname 'CN=GIS Warehouse Home Test,OU=Test only,O=Warehouse Pilot,C=RU'
export WAREHOUSE_TEST_KEYSTORE="$(realpath ../private-signing/warehouse-test.jks)"
export WAREHOUSE_TEST_KEY_ALIAS=warehouse-test
read -rs -p 'Store password: ' WAREHOUSE_TEST_STORE_PASSWORD; echo
export WAREHOUSE_TEST_STORE_PASSWORD
export WAREHOUSE_TEST_KEY_PASSWORD="$WAREHOUSE_TEST_STORE_PASSWORD"
./gradlew assembleHomeTestRelease
apksigner verify --print-certs app/build/outputs/apk/homeTest/release/app-homeTest-release.apk
sha256sum app/build/outputs/apk/homeTest/release/app-homeTest-release.apk
```

Windows: `gradlew.bat`, переменные `$env:...`, `Get-FileHash -Algorithm SHA256`.
В поставке ключ тестового пилота и пароль сохраняются отдельно от исходников.
Храните приватный signing-комплект как секрет, сделайте резервную копию. Без него
новая подпись не обновит установленный APK с сохранением private queue.

Office signing читает только WAREHOUSE_OFFICE_KEYSTORE,
WAREHOUSE_OFFICE_STORE_PASSWORD, WAREHOUSE_OFFICE_KEY_ALIAS,
WAREHOUSE_OFFICE_KEY_PASSWORD из окружения. Без рабочего ключа office release
собирается **unsigned**, это не устанавливаемый production release. CI проверяет
такую сборку и никогда не заменяет office подпись случайным debug ключом.

## Установка и обновление

```bash
adb devices -l
adb -s <PILOT_SERIAL> install -r app-homeTest-release.apk
# На последующих версиях тот же applicationId, тот же signing key, больший versionCode.
```

Ручная установка: передайте APK на S55, разрешите установку для выбранного
файлового менеджера, откройте APK и подтвердите установку/обновление. При конфликте
подписей **не удаляйте приложение**, пока есть незавершённая очередь; найдите
исходный ключ/верную сборку. Очистка данных также удаляет очередь и installation ID.
Политика backup: Android backup целиком отключён; другой терминал получает новый UUID.

Первый запуск: задайте локальный PIN администратора (6+ цифр), URL собственного
mock-стенда и имя устройства. PIN защищает настройки, не заменяет серверные права
и не используется для входа сотрудников. Доступные операции не требуют логина.
При смене URL очередь не переносится; старый origin/instance остаётся у записей.
До перехода из Chrome завершите браузерную очередь в Chrome: WebView её не видит.

## Barcode Utility: проверено по фактической прошивке

Официальные источники:
[Barcode Utility](https://help.mertech.ru/tsd/Mertech_MovFast/Barcode_Utility.html),
[SDK](https://docs.mertech.ru/tsd/movfast/XCScanner_SDK.html),
[официальный пример movfast](https://github.com/XCApex/XCScannerSDK/tree/2f813e44bc2d9fcf1756b067ea23ade37c132b18).
SDK описывает setScanResultBroadcast(action, resultKey), String callback,
init/deInit и состояния лицензии. Автоматической активации/реактивации лицензии
нет. В APK используется Broadcast без обязательной SDK-библиотеки.

Пилотный S55 Android 13: Barcode Utility `1.3.62.2.4`, decoder H2.0.8,
HAL 2.0.6.1211. Это фактически прочитанные версии, а не универсальный профиль
всех S55. На этой прошивке есть **два похожих раздела**:
Directional output (Enable Intent/Action Name) и Settings broadcast options.
Для нашего адаптера нужны значения именно **Settings broadcast options**.

1. «Функции сканера» -> «Режим вывода данных сканирования» ->
   **Output to broadcast**, без Keyboard/Cursor/Focus и комбинированных режимов.
2. В том же длинном экране найдите **Settings broadcast options**:
   Scan Result Action = `ru.gistrueapi.warehouse.SCAN`,
   Scan Result Data Key = `barcode`. Это собственные настраиваемые значения
   приложения, не якобы заводские константы MERTECH.
3. Scan Result Permission оставить пустым, PackageName/ClassName пустыми для
   динамического receiver. Если необходима адресация только пакету, используйте
   фактический applicationId установленной сборки: test release `.test`, debug
   `.test.dev`; непроверенный ClassName не задавайте.
4. UTF-8/String, Data Matrix With Separators включён, no length truncation,
   регистр без преобразования, Character transform/replacement выключены.
   Удаление GS или криптохвоста недопустимо. MultiBarcodes limit=1.
5. Префикс и суффикс отключить. В APK suffix=none. Если конкретный профиль
   неизбежно добавляет CR/LF, выберите точный cr/lf/crlf: удаляется ровно один
   согласованный **транспортный** суффикс, не trim полезной строки.
6. В настройках APK выбран только broadcast и те же action/key. Писк модуля
   означает декодирование; текст приложения отдельно подтверждает локальное
   сохранение, серверное принятие и успешную проверку. Дополнительный звук
   приложения можно включить отдельно.

Диалог PN/изоляция/недоступный документ останавливают сканы, пока сотрудник не
выполнит требуемое действие. Один физический код можно намеренно считать ещё раз;
сервер решает duplicate или сценарий выбора исходной упаковки.

Для keyboard fallback сначала отдельно проверьте точное сохранение GS и хвоста
на этой прошивке; выключите Broadcast в Utility и выберите только keyboard в APK.
Enter завершает нативный буфер и не попадает в payload. В Broadcast клавиатурные
события не добавляют второй скан. Не включайте общий debounce одинаковых КМ.

Тиражирование: экспортируйте настроенный профиль через «Управление настройками»,
сохраните копию и версии прошивки/Utility, импортируйте на S55 с теми же версиями.
На каждом устройстве проверьте тестовый Data Matrix, GS, хвост и один локальный
record на событие; задайте уникальное имя. PIN настроек сканера задаёт администратор.
Для обычного тестового пилота не выполнять firmware update, factory reset или
device-owner provisioning. Отдельно заказанный управляемый рабочий режим описан ниже.
Fullscreen APK не является kiosk. Lock task — отдельная политика управления
устройствами, см. [Android lock task](https://developer.android.com/work/dpc/dedicated-devices/lock-task-mode).

## Управляемый рабочий ТСД и локальный HTTP

`officeRelease` по-прежнему принимает только HTTPS. Для явно выбранного HTTP-сервера
в частной IPv4-сети используйте `officeLanRelease` с тем же рабочим applicationId
и постоянным office signing key. Это рабочая среда: проверка capabilities по-прежнему
требует `environment=office`; тестовый APK не получает доступ к рабочей среде.

```bash
# Укажите свой адрес; пример ниже не является адресом поставки.
python tools/office_lan_policy.py --origin http://10.0.2.2:8001
cd android/warehouse-app
./gradlew testOfficeLanDebugUnitTest lintOfficeLanRelease assembleOfficeLanRelease \
  -PwarehouseOfficeHttpOrigin=http://10.0.2.2:8001
```

Генератор создаёт исключённый из Git XML overlay только для одного узла. Android
ограничивает HTTP по узлу; нативная проверка дополнительно ограничивает точный
origin, включая порт. В обычном office HTTP закрыт. URL предзаполняется при первой
установке; при обновлении сохранённый URL не заменяется. Ключи подписи, пароли,
PIN и профили устройств хранятся отдельно от репозитория.

Режим управления включается только после отдельного запроса владельца устройств.
Перед настройкой сохраните список пакетов/отключений, версию WebView, исходный
HOME и параметры питания. Установите подписанный рабочий APK, через нативные
настройки задайте PIN администратора, сервер, уникальное имя и профиль Broadcast.
Проверьте сканер и доступ администратора до блокировки. На устройстве без учётных
записей и другого владельца назначьте владельца через доверенный ADB:

```bash
adb -s SERIAL shell dpm list-owners
adb -s SERIAL shell dpm set-device-owner ru.gistrueapi.warehouse/.WarehouseAdminReceiver
adb -s SERIAL shell am start -n ru.gistrueapi.warehouse/.MainActivity
```

Не сбрасывайте устройство, если назначение отклонено: сначала разберите причину.
Обычная установка APK сама не делает его владельцем. Для управляемого APK:

- только «Склад» разрешён в Lock Task; Home, уведомления и системные меню закрыты;
- «Склад» назначен постоянным HOME, запускается после загрузки и обновления;
- штатный launcher скрыт политикой в рабочем режиме и возвращается при выходе по PIN;
- после потери фокуса рабочее приложение возвращается на экран; это также закрывает
  пустой Quickstep, который прошивка S55 может открыть по служебной команде Recents;
- безопасная загрузка и добавление пользователей закрыты в рабочем режиме;
- «Настройки и диагностика» → PIN → «Выйти в Android» открывает штатный launcher,
  шторку и обычное меню. Home, запуск «Склад» либо перезагрузка возвращают рабочий режим.
  Постоянный HOME остаётся рабочим APK, чтобы задержка BOOT_COMPLETED на S55 не
  открывала системный рабочий стол во время загрузки после административного выхода.

Это не замена серверным правам. PIN не передаётся серверу. Доверенный служебный ADB
остаётся каналом обслуживания. Не отключайте Android SystemUI, клавиатуру, WebView,
сетевые службы, scanner/decoder, лицензирование и обновления. При деблоте используйте
обратимое `pm disable-user --user 0 PACKAGE`; сохраните исходное состояние каждого
пакета. Старые тестовые APK можно отключить, сохранив их очереди.

Проверка каждого ТСД: неправильный PIN не открывает настройки, правильный PIN
позволяет выйти; возврат в «Склад» снова закрывает меню; Home/Recents/шторка не
показывают другие приложения; после перезагрузки открыт «Склад» и Lock Task=LOCKED.
Повторите выход по PIN после загрузки: рабочая Activity теперь имеет тип HOME,
что отличается от первого запуска из обычного launcher. Для открытия Android
запускать его launcher через application context с NEW_TASK, без токена HOME Activity
и без перемещения HOME task назад.
На S55 восстановление скрытого launcher завершается асинхронно: перед открытием
есть короткое ожидание и ограниченные повторы, пока рабочая Activity остаётся
в фокусе и открыт подтверждённый PIN-кодом административный сеанс.
Если рабочая сеть недоступна, фиксируйте настройку URL отдельно от проверки связи.
Записи и завершение рабочих документов проверяются только после подключения к ней.

## Короткий пилот сотрудника

В главном меню APK есть отдельная «Проверка кода». Это одиночная проверка с
исходной главной страницы: используется существующий `/api/scan`, результат
содержит товар, количество в упаковке, статус и владельца. Перед запросом
проверяется соответствие тестовой/рабочей среды сервера. Raw-код передаётся
полностью, включая GS и регистр. В этом режиме не создаются строки Room,
сохранённые задания или записи документов; ошибка сети не ставит КМ в очередь.
Повторить запрос можно явной кнопкой или новым сканом. Пока проверка идёт,
следующий скан не накапливается: сотрудник получает просьбу дождаться результата.
Кнопка «В меню» возвращает к операциям. Скан из самого главного меню по-прежнему
ищет подходящие активные документы; для отдельной проверки сначала выберите её режим.

1. После смены роли открыть «Приёмка» или «Сборка отгрузки», найти документ QR
   или номером, открыть вторую страницу списка и вернуться к нужному заданию.
2. Проверить номер, организацию, получателя и остаток в штуках; считать полный КМ.
   Различить локальную запись, ожидание отправки и подтверждение сервера.
3. TEST-PN: выбрать PN фактического товара. TEST-REJECT: изъять ошибочную упаковку,
   явно подтвердить и продолжить; при необходимости отправить помощь ответственному.
4. TEST-GTD-WAIT: увидеть ожидание накладной. TEST-GTD-SPLIT: выбрать исходный КМ,
   дождаться новых этикеток, открыть PDF, распределить товар и пересканировать.
5. Отключить связь: сохранить скан, вернуться к операциям, перезапустить APK;
   старая очередь не отправляется до явного выбора сохранённой работы.
6. Вернуть сеть, сверить конфликт версии, завершить подтверждённую операцию.
   Упаковка/отгрузка и ЧЗ не подтверждаются офлайн. Физическую печать проверить
   на используемом принтере/Android print service отдельно.

Отдельная независимая проверка отгрузки не определена заказчиком и не реализована
как выдуманный статус. См. результаты и оставшиеся проверки в ANDROID_TEST_REPORT.md.
