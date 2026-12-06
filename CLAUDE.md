# HeadInspect — контекст для разработки

HeadInspect (https://headinspect.ru) — бесплатный сервис массового технического
SEO-аудита. Концепция: **один обход сайта — несколько анализаторов** (Meta,
Open Graph, Schema.org, Sitemap, Canonical, Images). Подробности — `README.md`,
`CHANGELOG.md`, `docs/`.

- **Frontend** — статические HTML/CSS/JS без сборщика в `site/`, деплоится на
  GitHub Pages workflow-ом `.github/workflows/static.yml` при push в `main`.
- **Backend** — Python 3.12 / FastAPI / Uvicorn в Docker (`backend/`), за nginx,
  на `api.headinspect.ru`. Задания и результаты аудита живут в RAM; статистика —
  опциональный SQLite (`HEADINSPECT_STATS_DB`), плюс ежедневный email-отчёт.
  Деплой backend — вручную владельцем, **не** через CI: `backend/deploy.sh`
  (проверки, откат), порядок — `docs/deploy.md`; серверные файлы — `docs/server/`.

## Карта кода

Backend (`backend/app/`):

| Модуль | Назначение |
|---|---|
| `main.py` | FastAPI-приложение, эндпоинты `/health`, `POST /api/audits`, `GET /api/audits/{id}`, `/results`, `/report.xlsx` |
| `jobs.py` | `JobManager`: очередь, лимиты, domain-cooldown, жизненный цикл задания, supervised crawl |
| `audit.py` | discovery URL-ов и обработка страниц (`analyze_page` → все анализаторы на одном fetch) |
| `fetcher.py` | `safe_fetch`: безопасный HTTP-клиент с DNS-pinning, проверкой каждого redirect, лимитами размера |
| `security.py` | валидация/нормализация публичных URL, блок-листы IP/хостов (SSRF-защита) |
| `robots.py`, `sitemap.py` | чтение robots.txt и sitemap (источник URL для аудита) |
| `htmlmeta.py`, `urlnorm.py`, `canonical_resolve.py` | парсинг HTML, нормализация URL, разрешение canonical |
| `analyzers/` | `meta.py`, `open_graph.py`, `schema.py`, `canonical.py`, `images.py` |
| `report.py` | экспорт в Excel (`report.xlsx`) |
| `stats.py`, `daily_report.py` | статистика (SQLite, no-op без env) и ежедневный отчёт (`python -m app.daily_report`) |
| `config.py` | версия, User-Agent, таймауты, бюджеты обхода, лимиты конкурентности |
| `models.py` | Pydantic-модели API |

Frontend (`site/`): `common.js` (API-клиент, общий UI), `app.js`/`home.js`
(главная), по JS-файлу и каталогу на модуль (`meta.js` + `meta/`, `open-graph/`,
`schema.js` + `schema/`, `sitemap.js`, `canonical.js`, `images.js`),
`shell.js`/`footer.js`/`consent.js`, `styles.css`.

## Тесты

Backend (изолированный venv, системный Python не трогаем):

```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt -r requirements-dev.txt
pytest -q
```

Замечания для Windows:
- `tests/test_daily_report.py` импортирует `app.daily_report`, который использует
  Unix-only модуль `fcntl` — на Windows не собирается. Локально запускать
  `pytest -q --ignore=tests/test_daily_report.py`, полный прогон — в Linux/Docker.
- `test_concurrency_model.py::test_five_audits_all_make_progress_no_starvation`
  чувствителен к таймингам и изредка падает на Windows; при падении перезапустить.

Frontend (без зависимостей, встроенный `node:test`; Node 24 не принимает
каталог аргументом — нужен glob):

```powershell
node --test "tests/frontend/*.test.mjs"
```

Ограничения DOM-заглушки описаны в `tests/frontend/README.md`.

## Продуктовые ограничения (соблюдать всегда)

- Сервис **не краулер**: URL берутся только из robots.txt и sitemap; по ссылкам
  сайт не обходится.
- **Один обход — много анализаторов**: новый анализатор встраивается в
  существующий fetch страницы, а не делает свой обход.
- Не ослаблять **SSRF-защиту и DNS-pinning** (`security.py`, `fetcher.py`):
  только http/https, порты 80/443, проверка IP на каждом redirect.
- Не перегружать ни VPS (мало RAM/CPU, лимиты контейнера), ни проверяемые сайты:
  уважать лимиты конкурентности, таймауты и domain-cooldown.
- Бесплатно, без регистрации; интерфейс — на русском.
- Изменения API — **только аддитивные** (frontend на Pages и backend деплоятся
  независимо).

## Секреты

Репозиторий **публичный**. Не коммитить: `.env`, пароли SMTP, токены, ключи,
адрес/пользователя/порт VPS, пути к серверным данным. Операционные детали —
только в локальном `CLAUDE.local.md` (в `.gitignore`).

## Рабочий процесс

- Работа в отдельной ветке → PR на ревью владельцу. В `main` напрямую не пушить.
- Production (VPS, контейнер, nginx, systemd, SSL, DNS) меняется только
  отдельным согласованным заданием; без такого задания — только чтение.
- Серверные изменения (конфиги, юниты) возвращать в репозиторий/документацию.
