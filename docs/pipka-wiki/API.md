#api

# API Endpoints

Все эндпоинты на `https://pipka.net`. После рефакторинга `dashboard.py` (26.04.2026) разнесены по файлам в `app/api/` — сейчас 11 роутеров, включая billing и feedback (см. [[Архитектура]]). Один `APIRouter` на файл, все включаются в `app/main.py`.

## Auth (`app/api/auth.py`)

| Метод | Путь | Описание |
|-------|------|---------|
| GET | `/auth/google/login` | Редирект на Google OAuth |
| GET | `/auth/google/callback` | Callback от Google, создаёт сессию |
| POST | `/auth/logout` | Очищает сессию (`session.clear()`), возвращает `{"ok": true}`. **Требует CSRF-токен** — был GET, эксплоился через `<img src="/auth/logout">`. |
| GET | `/api/me` | `{authenticated, role, name, email, avatar, csrf_token}` |

Подробнее — [[Auth]].

## Pages (`app/api/pages.py`)

| Метод | Путь | Возвращает |
|-------|------|-----------|
| GET | `/` | dashboard.html — SPA |
| GET | `/llms.txt` | манифест для AI-краулеров |
| GET | `/infographic` | infographic.html — публичная инфографика |

## Jobs (`app/api/jobs.py`)

### Просмотр

| Метод | Путь | Параметры | Описание |
|-------|------|-----------|---------|
| GET | `/api/countries` | — | Список стран с количеством вакансий |
| GET | `/api/jobs` | `page`, `per_page`, `sort`, `order`, `search`, `country`, `countries`, `source`, `min_score`, `status`, `region`, `include_closed`, `semantic` | Список вакансий с пагинацией |

`include_closed=1` — показывать закрытые ([[Проверка ссылок]]). По умолчанию скрываются.

Без параметра `status` (вкладка «Все вакансии») **отклонённые скрываются**. Action переносится и на новую строку того же provider listing, если совпали `source + external_id` или точный URL. Отклонённые доступны на вкладке Rejected (`status=rejected`).

Если в профиле задан `hidden_countries`, `/api/jobs` исключает эти страны из основной ленты и Inbox. Явный `country`/`countries` имеет приоритет и временно показывает скрытую страну. Applied/Rejected не скрываются, чтобы история действий не пропадала.

`semantic=1` — pre-rank через cosine-similarity к embedding профиля ([[Поиск и индексация]]); top-`SEMANTIC_SEARCH_LIMIT` (default 500) кандидатов сортируются по близости. Без флага — обычный SQL-сорт по `sort` колонке.

Дефолтная сортировка — `sort=date&order=desc`: уже оценённые вакансии
показываются от новой даты публикации к старой независимо от score. Вакансии
без `posted_at` идут в конце по `scraped_at`; `id` стабилизирует пагинацию.
Явный `sort=score` по-прежнему доступен.

`search=…` на PostgreSQL использует tsvector + `websearch_to_tsquery`. На SQLite (dev) — fallback `ILIKE`.

> **Значения `source`:** `adzuna`, `linkedin`, `indeed`, `glassdoor`, `arbeitnow`, `remotive`, `arbeitsagentur`, `xing`, `berlinstartupjobs`, `wttj`, `jooble`, `builtin`, `gupy`, `watchlist`
> **Значения `region`:** `saxony`, `germany`, `dach`, `europe`, `cee`
> **Значения `sort`:** `score`, `date`, `salary`, `title`, `company`

### Действия

| Метод | Путь | Параметры | Описание |
|-------|------|-----------|---------|
| POST | `/api/jobs/{job_id}/action` | `action=save/applied/reject` | Действие через [[Трекер]] |
| GET | `/api/jobs/{job_id}/analyze` | — | Детальный AI-анализ через включённый scorer/fallback; Gemini detail выключен по умолчанию. **Rate-limit: 30/час/user** ([[Rate limiting]]) |

POST требует CSRF-заголовок — [[Безопасность#3. CSRF (double-submit)]].

## Stats (`app/api/stats.py`)

| Метод | Путь | Кэш | Описание |
|-------|------|-----|---------|
| GET | `/api/stats` | 30s/user | `{total_jobs, scored, top_matches, applied, rejected, inbox, sources}` |
| GET | `/api/public/stats` | 5min global | Публичная статистика + `history.month` (30 дней) и `history.all_time` для SMM-инфографики |

Оба history-среза содержат `jobs_collected`, `prefilter_rejected`,
`ai_analyses_performed`, `top_matches`, `active_sources`. Старые flat-поля
сохранены для обратной совместимости.

`/api/stats` инвалидируется через `invalidate_stats_cache(user_id)` после `job_action` и `update_profile`.

## Profile (`app/api/profile.py`)

| Метод | Путь | Описание |
|-------|------|---------|
| GET | `/api/profile` | Профиль текущего пользователя |
| POST | `/api/profile` | Сохранить профиль (Form data) |
| POST | `/api/profile/resume` | Upload резюме (PDF/DOCX/TXT, ≤10 MB) — парсинг в изолированном процессе, см. [[Resume parsing]] |

### Поля POST /api/profile

```
resume_text, target_titles, work_mode, preferred_countries, hidden_countries,
excluded_keywords, excluded_companies, english_only (0/1), target_companies
```

> `min_salary` удалён из API/модели/БД миграцией `0006_profile_feed_preferences`; зарплата вакансии хранится только как исходное отображаемое поле. `languages` / `experience_years` удалены из API и скоринга, их старые DB-колонки пока orphaned.
> `excluded_keywords` — фразы в title/description; `excluded_companies` — только точные названия работодателей. Заглушки `nan/null/none/n/a/unknown` при сохранении отбрасываются.

Валидация — [[Безопасность#4. Input validation]].

Изменение скоринг-релевантного профиля → новый `profile_hash` → постепенная пере-оценка stale-строк ([[Кэш и инвалидация]]). `hidden_countries` — presentation-only: не меняет hash, не инвалидирует embedding и не запускает пере-скоринг.

## Scan (`app/api/scan.py`)

| Метод | Путь | Доступ | Описание |
|-------|------|--------|---------|
| POST | `/api/scan` | admin | Запустить scan вручную |
| GET | `/api/scan/status` | публичный | `{next_run, running}` |

## Billing (`app/api/billing.py`)

| Метод | Путь | Описание |
|-------|------|----------|
| GET | `/api/billing/balance` | Текущий баланс, `subscription_tier`, `unlimited_credits`, планы и история платежей текущего пользователя. |
| POST | `/api/billing/checkout` | Создать Cryptomus invoice для `starter` или `pro`; возвращает 503, если live billing не настроен. |
| POST | `/api/billing/redeem` | Активировать текстовый промо-токен (`{code}`) для начисления кредитов или статуса `vip`. |
| POST | `/api/webhooks/crypto` | Cryptomus callback. Доступен только с настроенным ключом и корректной подписью. |

`POST /api/billing/test-fulfill/{tx_id}` существует только при
`BILLING_TEST_MODE=true` без live credentials и в production недоступен (404).
Все POST кроме webhook требуют CSRF-токен.

Модель кредитов, списание и платёжный поток — [[Биллинг и кредиты]].

## Feedback и онбординг (`app/api/feedback.py`)

| Метод | Путь | Описание |
|-------|------|----------|
| POST | `/api/feedback` | Отзыв (`category`, `message` 5–4000, `contact`) → `user_feedbacks` + Telegram-уведомление на `ALLOWED_TELEGRAM_IDS` |
| POST | `/api/onboarding/complete` | Выставить `users.onboarded = true` |

Оба требуют сессию и CSRF. Подробнее — [[Онбординг и обратная связь]].

## Ops (`app/api/ops.py`)

| Метод | Путь | Доступ | Описание |
|-------|------|--------|---------|
| GET | `/api/ops/overview?window_hours=24` | admin | Health & throughput |
| GET | `/api/ops/dedup?limit=200` | admin | Fuzzy-merged вакансии |

`/api/ops/overview` также возвращает `queues.scoring`, `queues.embeddings` и
`queues.archive`. Первые два повторяют scope реальных scheduler workers;
`archive.unscored_total` — coverage-метрика всего архива, не рабочая очередь.

Подробнее — [[Ops панель]].

## Admin (`app/api/admin.py`)

| Метод | Путь | Описание |
|-------|------|---------|
| GET | `/api/admin/user/{user_id}/profile` | Метаданные профиля + preview резюме до 1500 символов; полный `resume_text` не возвращается |
| DELETE | `/api/admin/user/{user_id}` | Soft-delete (`is_active=False`); нельзя деактивировать себя или другого admin |
| GET | `/api/admin/tokens` | Список промо/VIP-токенов и их активаций (`redemptions`) |
| POST | `/api/admin/tokens` | Создать промо-токен (`token_type="credits"\|"vip"`, `credits_amount`, `max_uses`, `target_email`, `target_user_id`, `note`) |
| DELETE | `/api/admin/tokens/{token_id}` | Деактивировать (`is_active=False`) промо-токен |

Все требуют `require_admin_async` ([[Auth]]). Успешные просмотры/деактивации и запрещённые admin attempts пишутся в `ops_events` как `admin_action`.

## Health (`app/api/health.py`)

| Метод | Путь | Ответ |
|-------|------|-------|
| GET | `/health/live` | Shallow process liveness |
| GET | `/health` | Readiness: DB, scheduler, `last_scan_at/age` |

`/health` возвращает `503 degraded`, если БД недоступна или APScheduler ещё не запущен. `/docs`, `/redoc`, `/openapi.json` по умолчанию отключены; локально включаются `API_DOCS_ENABLED=true`.

## CSRF на mutating запросах

POST/PUT/PATCH/DELETE требуют заголовок `X-CSRF-Token`, равный `csrf_token` cookie. JS-обёртка fetch автоматически подмешивает (см. [[Безопасность#3. CSRF (double-submit)]]).

Исключения: `/auth/*` (Google callback), `/health`.

## Гостевой режим

Без логина:
- `/api/me` → `{authenticated: false, role: "guest"}`.
- `/api/jobs` показывает все вакансии без `min_score` фильтра.
- Скрыты Inbox, Applied, Rejected, Settings вкладки.
- Нет кнопок действий.

Подробнее — [[Auth#Гостевой режим]].

→ [[Архитектура]] → [[Auth]] → [[База данных]] → [[Безопасность]] → [[Frontend]] → [[Поиск и индексация]] → [[Проверка ссылок]] → [[Настройки]]
