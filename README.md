# Внешний мониторинг AtletID

Таймер systemd на резервном VPS Cloud.ru запускается каждые пять минут по UTC.
Он проверяет https://atletid.ru/api/health по HTTPS. Успех требует HTTP 200 и
JSON с логическим ok: true. Ошибка проверяется повторно через 20 секунд.

После двух ошибок Globalping делает проверку из двух точек в России и одной
в Германии. Любой корректный ответ исключает тревогу. Для подтверждённого
сбоя требуются ошибки как минимум в России и Германии из разных AS, затем
ещё одна неудачная проверка с Cloud.ru. Неопределённый результат виден в
журнале. Восстановление фиксируется после успешной проверки с Cloud.ru.

@AtletIDBot отправляет владельцу одно сообщение о подтверждённом сбое и одно
о восстановлении. Состояние и попытки доставки хранятся на VPS. Сообщение о
сбое, который успел закончиться до подтверждения доставки, снимается с очереди.
При сетевой ошибке Telegram возможен неизвестный результат отправки.

Workflow GitHub Actions запускается вручную для дополнительной проверки.
Он пишет результат HTTPS-проверки в журнал задания. Старая история доступна
в ветке monitor-state. Плановый запуск перенесён с GitHub на Cloud.ru
04.12.2026 из-за многочасовых разрывов между запусками.

## Развёртывание

Установить monitor.py с владельцем root в /usr/local/lib/atletid-uptime/
и два файла из systemd/ в /etc/systemd/system/. Служба запускается от
DynamicUser и сохраняет состояние в /var/lib/atletid-uptime/state.json.

Создать на VPS зашифрованный credential
/etc/credstore.encrypted/atletid-uptime-telegram.cred командой
systemd-creds encrypt --name=telegram.json. Через stdin передаётся JSON
с bot_token, chat_id и username действующего приватного канала владельца.
При ошибке подключения к адресу Telegram из DNS служба пробует проверенный
резервный адрес с TLS-проверкой имени api.telegram.org. Адрес задаётся в unit.

### Проверки перед включением таймера

~~~sh
python3 -m unittest -v test_monitor.py
python3 monitor.py --probe-only
python3 monitor.py --check-witness
systemd-analyze verify /etc/systemd/system/atletid-uptime.{service,timer}
systemctl daemon-reload
systemctl enable --now atletid-uptime.timer
systemctl list-timers atletid-uptime.timer
journalctl -u atletid-uptime.service -o cat
~~~

Для проверки настроенного бота и приватного получателя можно запустить
monitor.py --check-telegram в transient unit с тем же зашифрованным
credential и ATLETID_TELEGRAM_FALLBACK_IP. Этот режим обращается к getMe
и getChat. Обычная проверка здорового сайта проходит без сообщения.
