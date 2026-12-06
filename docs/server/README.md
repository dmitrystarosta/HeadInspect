# Серверная конфигурация HeadInspect (копии и шаблоны)

Файлы, которые живут **вне** Docker-образа, на самом VPS. Здесь лежат их копии,
чтобы сервер можно было восстановить или пересобрать по репозиторию. Секретов,
адреса сервера и имени пользователя здесь нет (`<user>` — пользователь сервиса).
Порядок деплоя — `docs/deploy.md`.

| Файл | Куда на сервере | Сверено |
|---|---|---|
| `nginx-full-config-2026-08-29.txt` | `/etc/nginx/nginx.conf`, `sites-available/api.headinspect.ru`, `sites-available/default` (+ `sites-enabled/` симлинки) | 06.12.2026: все три файла совпадают со снимком |
| `headinspect-certbot-renew.timer` | `/etc/systemd/system/` | 06.12.2026, точная копия |
| `headinspect-certbot-renew.service` | `/etc/systemd/system/` | 06.12.2026, точная копия |
| `crontab.txt` | crontab пользователя сервиса (`crontab -e`) | 06.12.2026 (путь к home заменён на `<user>`) |

## SSL: certbot

- certbot установлен в venv (`/opt/certbot`, симлинк `/usr/local/bin/certbot`);
  snap-certbot и штатный `certbot.timer` не используются — продление делает
  `headinspect-certbot-renew.timer` (ежедневно, случайная задержка до 1 ч,
  `Persistent=true`).
- В renewal-конфиге сертификата `authenticator = nginx`, `installer = nginx`:
  после продления certbot сам перезагружает nginx, deploy-hook не нужен.
- Установка юнитов на новом сервере (нужен sudo):
  ```bash
  sudo cp docs/server/headinspect-certbot-renew.{timer,service} /etc/systemd/system/
  sudo systemctl daemon-reload
  sudo systemctl enable --now headinspect-certbot-renew.timer
  systemctl list-timers headinspect-certbot-renew.timer
  ```

## Ежедневный отчёт (cron)

Часовой пояс сервера — `Europe/Moscow`, поэтому `5 0 * * *` = 00:05 МСК. Для
сервера в UTC нужно `5 21 * * *` (ISC cron не поддерживает `CRON_TZ`). Подробно —
`docs/DAILY_REPORT.md`.

## Состояние Docker (для справки, 06.12.2026)

- Docker 29.1.3, Docker Compose 2.40.3 (поддерживает `env_file` с `required: false`).
- Проект `backend`, контейнер `headinspect-api`, образ `backend-api`,
  volume `backend_headinspect-stats` → `/data`.
