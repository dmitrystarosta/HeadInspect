# Деплой backend HeadInspect

Frontend (`site/`) деплоится автоматически: merge в `main` → GitHub Actions
`static.yml` → GitHub Pages. Здесь — только **backend** (Docker на VPS), который
деплоится **вручную владельцем** на сервере.

Вся конфигурация, нужная для работы production, теперь в репозитории:

| Что | Где в репо | Примечание |
|---|---|---|
| Образ | `backend/Dockerfile` | каталог `/data` для статистики |
| Контейнер | `backend/compose.yaml` | `env_file`, `HEADINSPECT_STATS_DB`, volume статистики |
| Секреты | `backend/.env.example` | шаблон; настоящий `backend/.env` — только на сервере, `chmod 600` |
| Деплой/откат | `backend/deploy.sh` | этот документ |
| Автопродление SSL | `docs/server/headinspect-certbot-renew.{timer,service}` | копии с сервера |
| Ежедневный отчёт | `docs/server/crontab.txt` | см. `docs/DAILY_REPORT.md` |
| nginx | `docs/server/nginx-full-config-2026-08-29.txt` | сверено с сервером 06.12.2026 — без изменений |

Подробнее о серверных файлах — `docs/server/README.md`.

## Важные инварианты

- **Каталог compose-проекта называется `backend`.** Имя проекта Docker Compose
  берётся из имени каталога, а от него — имя volume статистики
  `backend_headinspect-stats`. Не запускать compose из другого каталога и не
  передавать `-p`, не переименовывать ключ `headinspect-stats` в `compose.yaml` —
  иначе создастся новый пустой volume и статистика «обнулится».
- **`backend/.env` обязателен в production.** В `compose.yaml` он помечен
  `required: false`, чтобы локальная сборка без секретов работала; поэтому
  `deploy.sh` сам проверяет наличие файла и всех имён переменных и без них
  останавливается.
- **Мало памяти:** ~1 ГБ RAM без swap, контейнер ограничен 448 МБ. Сборка образа
  идёт рядом с работающим API. Скрипт предупреждает, если доступно меньше 250 МБ;
  при нехватке — запускать, когда нет активных аудитов, и/или предварительно
  `docker builder prune -f` (кэш сборки ~0,4 ГБ освобождаемо).

## Обычный деплой

На сервере, из клона репозитория:

```bash
cd ~/headinspect
backend/deploy.sh --check     # предварительные проверки + какие коммиты придут; ничего не меняет
backend/deploy.sh             # деплой origin/main
```

Что делает `deploy.sh`:

1. **Проверки** (при ошибке — стоп, ничего не тронуто): ветка `main`, рабочее
   дерево без локальных правок, `backend/.env` существует (ожидается режим 600)
   и содержит все 7 имён переменных (значения не печатаются), volume
   `backend_headinspect-stats` существует, `docker compose config` валиден и
   содержит `HEADINSPECT_STATS_DB` и монтирование volume, свободно ≥ 1,5 ГБ диска,
   предупреждение о малом объёме RAM.
2. **Тег отката:** текущий образ помечается `backend-api:prev-<старый коммит>`.
3. `git pull --ff-only origin main`.
4. `docker compose build api` — работающий контейнер продолжает обслуживать
   запросы. Если сборка упала — контейнер не тронут, скрипт подскажет, как
   вернуть код (`git reset --hard <старый коммит>`).
5. Новый образ дополнительно помечается `backend-api:<новый коммит>`;
   `docker compose up -d --no-build api`.
6. **Проверка `/health`** (до 60 с). Если не поднялся — **автоматический откат
   контейнера** на `prev-<старый коммит>`, вывод последних логов, стоп.
7. **Пост-проверки:** в контейнере есть `HEADINSPECT_STATS_DB` и SMTP-переменные
   (только имена), volume смонтирован в `/data`, файл БД на месте,
   `app.daily_report` импортируется. **Письмо отчёта не отправляется.**
8. Запись в журнал `~/headinspect-deploy.log` (путь меняется переменной
   `HEADINSPECT_DEPLOY_LOG`).

## Откат

```bash
backend/deploy.sh images                 # доступные теги backend-api
backend/deploy.sh rollback prev-<коммит> # вернуть контейнер на этот образ
```

`rollback` переключает только **контейнер** (перетегирует образ в `:latest` и
перезапускает без сборки), затем проверяет `/health` и делает пост-проверки.
Код в клоне остаётся на новом коммите; чтобы следующий `deploy.sh` снова
принёс исправленную версию, выровняйте его, когда будет удобно:

```bash
git -C ~/headinspect reset --hard <коммит, на котором остаёмся>
```

(рабочее дерево чистое, поэтому `reset --hard` ничего не теряет; при сомнении
сначала `git status`).

Старые образы со временем занимают место: после нескольких успешных деплоев
лишние теги можно удалить `docker image rm backend-api:<тег>` (оставлять хотя бы
последний `prev-*`).

## Первый деплой: переход (однократно)

На 06.12.2026 на сервере развёрнут `c8ba6ce`, а в рабочем дереве есть
**незакоммиченные правки** `backend/Dockerfile` и `backend/compose.yaml` — те
самые, что теперь лежат в репозитории. Пока они есть, `git pull` упадёт, а
`deploy.sh` откажется работать (и самого `deploy.sh` на сервере ещё нет).
Порядок перехода:

```bash
cd ~/headinspect

# 1. Резервная копия локальных правок (секретов в этих файлах нет).
B=~/headinspect-predeploy-backup-$(date +%F)
mkdir -p "$B"
cp backend/Dockerfile backend/compose.yaml "$B"/
git diff > "$B/server-local-changes.diff"
git rev-parse --short HEAD > "$B/deployed-commit.txt"

# 2. Тег отката для работающего образа.
docker tag backend-api:latest backend-api:prev-$(cat "$B/deployed-commit.txt")

# 3. Убрать локальные правки (они сохранены в $B и в stash) и обновить код.
git stash push -m "predeploy server-local changes" backend/Dockerfile backend/compose.yaml
git pull --ff-only origin main

# 4. Сверка: отличие должно быть только в форме env_file
#    ("- .env" -> "- path: .env / required: false") и в комментариях.
diff <(grep -vE '^\s*(#|$)' "$B/compose.yaml") <(grep -vE '^\s*(#|$)' backend/compose.yaml)
diff <(grep -vE '^\s*(#|$)' "$B/Dockerfile")   <(grep -vE '^\s*(#|$)' backend/Dockerfile)

# 5. Проверки и сборка текущего (уже обновлённого) кода.
backend/deploy.sh --check
backend/deploy.sh rebuild
```

`rebuild` — то же, что деплой, но без `git pull`: собирает текущий checkout,
помечает работающий образ `prev-<дата-время>` для отката и делает те же
проверки и автоматический откат. Дальше обычные деплои — просто
`backend/deploy.sh`.

Если что-то пошло не так на шаге 3–5: `backend/deploy.sh rollback prev-c8ba6ce`
(контейнер), а код вернуть так: `git reset --hard c8ba6ce && git stash pop`.

После успешного перехода `git stash drop` (копия остаётся в `$B`).

## Открытые операционные вопросы

- **Перезагрузка nginx после продления сертификата — проверено, действий не
  требуется.** В `/etc/letsencrypt/renewal/api.headinspect.ru.conf` указаны
  `authenticator = nginx` и `installer = nginx`: при `certbot renew` плагин nginx
  сам перезагружает nginx после установки нового сертификата, отдельный
  `--deploy-hook` не нужен. Проверить вручную при желании (нужен sudo):
  `sudo certbot renew --dry-run` и дату сертификата после ближайшего продления:
  `echo | openssl s_client -connect api.headinspect.ru:443 -servername api.headinspect.ru 2>/dev/null | openssl x509 -noout -enddate`.
- Чистка диска (`/var/log/journal`, кэш сборки Docker) — отдельной задачей.
