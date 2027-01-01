# ClawSaaS

Коммерческий SaaS-платформа: платный доступ к персональному AI-ассистенту через
Telegram. Каждый клиент получает логически изолированного AI-ассистента на базе
**OpenClaw**, с подпиской, лимитами использования, админ-панелью и резервным
копированием.

---

## Содержание

1. [Архитектура](#архитектура)
2. [Технологический стек](#технологический-стек)
3. [Быстрая установка](#быстрая-установка)
4. [Управление](#управление)
5. [Конфигурация (.env)](#конфигурация-env)
6. [Тарифы](#тарифы)
7. [Интеграция с OpenClaw](#интеграция-с-openclaw)
8. [Админ-панель](#админ-панель)
9. [Telegram-бот](#telegram-бот)
10. [Напоминания, планировщик и дайджесты](#напоминания-планировщик-и-дайджесты)
11. [Платежи](#платежи)
12. [Персональная база знаний](#персональная-база-знаний)
13. [Безопасность](#безопасность)
14. [Резервное копирование](#резервное-копирование)
15. [Тестирование](#тестирование)
16. [Структура проекта](#структура-проекта)
17. [Известные ограничения](#известные-ограничения)
18. [Устранение неполадок](#устранение-неполадок)

---

## Архитектура

```mermaid
graph TD
    TG[Telegram] --> BOT[aiogram 3 Bot]
    TG --> MINIAPP[Telegram Mini App /app]
    BOT --> API[FastAPI Backend]
    MINIAPP --> API
    API --> PG[(PostgreSQL loopback)]
    API --> RD[(Redis loopback)]
    API --> SM[Subscription Manager]
    API --> UM[Usage Manager]
    API --> OC[OpenClaw Gateway 127.0.0.1:18789]
    OC --> S1[Session user-1]
    OC --> S2[Session user-2]
    OC --> S3[Session user-3]
    OC --> LLM[OpenRouter API]
    NG[Nginx HTTPS 80/443] --> API
    NG --> MINIAPP
    NG --> ADM[Admin Panel /admin]
    PAY[Payment Webhook] --> API
```

Принципы:

- **Изоляция пользователей.** На каждого пользователя создаётся отдельный
  OpenClaw-агент (`u<uuid>`) со своим workspace (`workspace/users/<uuid>/`),
  `agentDir` и хранилищем сессий; запросы маршрутизируются через
  `model: "openclaw/u<uuid>"`. Ключ сессии выводится только сервером из
  внутреннего user ID (`clawsaas-u<uuid>-g<gen>`), пользовательский ввод в него
  не попадает. Доставка файлов ограничена каталогом пользователя. Если
  per-user агент не удалось создать, запрос **отклоняется** (fail-closed):
  общий default-агент не используется, иначе один пользователь увидел бы файлы
  другого. Сброс = ротация ключа; удаление аккаунта удаляет агента, workspace и
  состояние.
- **Gateway только на loopback.** OpenClaw Gateway слушает `127.0.0.1:18789` и
  никогда не публикуется. Токен Gateway — секрет уровня operator, хранится
  только в server-side `.env` (mode 600).
- **Биллинг по серверным счётчикам.** Единственный доверенный счётчик — запросы,
  записанные backend'ом в PostgreSQL. Токены от провайдера — best-effort
  аналитика (OpenAI-совместимый API Gateway не отдаёт usage в нестриминговом
  режиме).
- **Подписка активируется только верифицированным webhook** платёжной системы
  (подпись + идемпотентность), никогда — по success-URL.

## Технологический стек

| Компонент | Версия |
|---|---|
| ОС | Ubuntu 24.04 LTS |
| Python | 3.12+ |
| FastAPI | 0.115.12 |
| aiogram | 3.17.0 |
| SQLAlchemy | 2.0.36 (async, asyncpg) |
| Alembic | 1.14.0 |
| PostgreSQL | 16 (docker) |
| Redis | 7 (docker) |
| Nginx | 1.27 (docker) |
| OpenClaw | v2026.12.16 (установка через npm) |
| Node.js | 24.16+ / 26 (NodeSource, системно) |

Все версии Python-зависимостей зафиксированы в `backend/requirements.txt`.

## Быстрая установка

На чистый Ubuntu 24.04 VPS:

```bash
# 1. Скопируйте проект на сервер (git clone / scp)
cd clawsaas

# 2. Запустите установщик
chmod +x install.sh
sudo ./install.sh
```

Установщик интерактивно запросит:

| Параметр | Пример |
|---|---|
| Имя проекта | `clawsaas` |
| Домен | `assistant.example.com` (DNS должен указывать на сервер) |
| Email администратора | для Let's Encrypt |
| Telegram Bot Token | от @BotFather |
| OpenRouter API Key | `sk-or-v1-...` |

Далее автоматически: проверка ОС/root/ресурсов → пакеты → Docker → системный
пользователь `clawsaas` → генерация всех секретов в `.env` (mode 600) →
установка Node.js (NodeSource) и OpenClaw через npm → `openclaw.json` (gateway token,
OpenRouter-ключ, chat-completions API, генерация изображений `mediaModels.image`) →
workspace-файлы агента (`openclaw/AGENTS.md` → `~/.openclaw/workspace/` — контракт
доставки файлов) → PostgreSQL/Redis → миграции → backend/bot →
nginx + HTTPS (Let's Encrypt) → ежедневный cron-бэкап → healthcheck.

**Идемпотентность:** повторный запуск не уничтожает данные и не перезаписывает
существующие секреты без явного подтверждения.

После установки:

```
Сайт:            https://ВАШ_ДОМЕН
Мини-приложение: https://ВАШ_ДОМЕН/app/
Админ-панель:    https://ВАШ_ДОМЕН/admin  (admin / ADMIN_PASSWORD из .env)
Бот:             отправьте /start в Telegram и откройте мини-приложение
```

## Управление

```bash
sudo ./manage.sh status              # статус всех сервисов и endpoints
sudo ./manage.sh restart [service]   # перезапуск (backend, bot, nginx, ...)
sudo ./manage.sh update              # rebuild + миграции + restart + openclaw update
sudo ./manage.sh backup              # резервная копия сейчас
sudo ./manage.sh restore [timestamp] # восстановление из копии (интерактивно)
sudo ./manage.sh logs [service]      # логи (по умолчанию backend)
sudo ./manage.sh uninstall           # удаление (требует UNINSTALL; бэкапы не удаляются)
```

## Конфигурация (.env)

Все настройки — в `/srv/clawsaas/.env` (создаётся установщиком, mode 600).
Шаблон: `.env.example`.

| Переменная | Назначение |
|---|---|
| `DATABASE_URL` | PostgreSQL (asyncpg, loopback) |
| `REDIS_URL` | Redis (loopback) |
| `TELEGRAM_BOT_TOKEN` | Токен бота от @BotFather |
| `OPENCLAW_GATEWAY_URL` | `http://127.0.0.1:18789` — никогда не менять на публичный адрес |
| `OPENCLAW_GATEWAY_TOKEN` | Токен Gateway (секрет уровня operator) |
| `OPENCLAW_MODEL` | Agent target для single-tenant режима (`openclaw/default`); при `OPENCLAW_PER_USER_AGENTS=true` не используется |
| `OPENCLAW_PER_USER_AGENTS` | `true` — отдельный агент и workspace на пользователя; при сбое провижининга запрос отклоняется (fail-closed) |
| `CLAWSAAS_UID` / `CLAWSAAS_GID` | UID/GID хостового пользователя `clawsaas` для контейнеров backend/bot (владелец `OPENCLAW_STATE_DIR`); заполняется установщиком |
| `SECRET_KEY` | Подпись сессий админ-панели и ссылок на медиа в истории чата |
| `CHAT_MEDIA_DIR` | Каталог вложений истории чата (по умолчанию `<OPENCLAW_WORKSPACE_DIR>/chat-media`; входит в бэкап workspace) |
| `ADMIN_USERNAME` / `ADMIN_PASSWORD` | Начальный админ (создаётся при первом старте) |
| `PAYMENT_PROVIDER` | `stub` — заглушка; см. раздел [Платежи](#платежи) |
| `STT_API_KEY` | Ключ STT-провайдера (OpenRouter/OpenAI/Groq); пусто — голосовые отключены |
| `STT_API_URL` | Эндпоинт транскрипции (по умолчанию OpenRouter `/api/v1/audio/transcriptions`) |
| `STT_MODEL` | Модель распознавания (по умолчанию `openai/whisper-large-v3`) |
| `STT_LANGUAGE` | Подсказка языка (ISO-639-1); пусто — автоопределение |
| `OCR_API_KEY` | Ключ vision-провайдера для OCR сканов PDF (OpenRouter); пусто — OCR отключён |
| `OCR_API_URL` | Эндпоинт OCR (по умолчанию OpenRouter `/api/v1/chat/completions`) |
| `OCR_MODEL` | Vision-модель для OCR (по умолчанию `openai/gpt-4o-mini`) |
| `OCR_MAX_PAGES` | Максимум страниц скана PDF для OCR (по умолчанию 10) |
| `IMAGE_API_KEY` | Ключ OpenRouter для резервной генерации картинок (Images API); пусто — используется `VIDEO_API_KEY`/`OCR_API_KEY`/`STT_API_KEY`, затем откат на инструмент OpenClaw |
| `IMAGE_API_URL` | Эндпоинт Images API (по умолчанию OpenRouter `/api/v1/images`) |
| `IMAGE_MODEL` | Модель генерации картинок (по умолчанию `google/gemini-3.1-flash-image`) |
| `IMAGE_TIMEOUT_SECONDS` | Таймаут запроса генерации картинки (по умолчанию 180) |
| `VIDEO_API_KEY` | Ключ OpenRouter для генерации видео (Videos API); пусто — генерация видео отключена |
| `VIDEO_API_URL` | Эндпоинт Videos API (по умолчанию OpenRouter `/api/v1/videos`) |
| `VIDEO_MODEL` | Модель генерации видео (по умолчанию `heygen/heygen-video-1`) |
| `VIDEO_RESOLUTION` | Разрешение по умолчанию (`480p`, `768p`, `1080p`, `2K`; по умолчанию `768p`) |
| `VIDEO_ASPECT_RATIO` | Соотношение сторон по умолчанию (по умолчанию `16:9`) |
| `VIDEO_DURATION` | Длительность по умолчанию в секундах (5–10; по умолчанию 5) |
| `VIDEO_MIN_DURATION` | Минимальная длительность видео в секундах (по умолчанию 5; модель `heygen/heygen-video-1` поддерживает 5–30 с); запросы короче отклоняются |
| `VIDEO_MAX_DURATION` | Максимальная длительность видео в секундах (по умолчанию 10); запросы длиннее отклоняются, дефолт ограничивается этим значением |
| `VIDEO_MAX_POLL_SECONDS` | Максимальное время ожидания генерации (по умолчанию 900) |
| `BOT_RATE_LIMIT_PER_MINUTE` | Rate limit чата на пользователя |
| `MAX_UPLOAD_MB` | Лимит размера загрузок |
| `SCHEDULER_ENABLED` | Планировщик напоминаний/дайджестов (по умолчанию `true`) |
| `SCHEDULER_INTERVAL_SECONDS` | Интервал тика планировщика (по умолчанию 30) |
| `SUBSCRIPTION_REMINDER_DAYS` | За сколько дней напоминать об окончании подписки (0 — выключить) |
| `EXPIRED_NOTICE_WINDOW_DAYS` | Окно для уведомления «подписка истекла» (по умолчанию 7 дней) |
| `DIGEST_ENABLED` | Глобальный дефолт дайджестов (админка может переопределить) |
| `REMINDER_MAX_PER_USER` | Лимит активных напоминаний на пользователя |
| `REMINDER_RETENTION_DAYS` | Сколько дней хранить отправленные/отменённые напоминания |
| `DOMAIN` / `ADMIN_EMAIL` | Домен и email для nginx/certbot |

## Тарифы

Зашидированы миграцией `0001_initial`, редактируются в админ-панели:

| Тариф | Цена | Запросов/мес | Лимит/день |
|---|---|---|---|
| BASIC | €19 | 300 | 50 |
| PRO | €49 | 1500 | 250 |
| BUSINESS | €99 | 4000 | 700 |

## Интеграция с OpenClaw

Контракт **верифицирован по официальной документации** (docs.openclaw.ai,
OpenClaw v2026.12.16). Использованы только поддерживаемые интерфейсы:

- **AI-эндпоинт:** официальный OpenAI-совместимый HTTP API Gateway —
  `POST /v1/chat/completions`, `GET /v1/models`, `GET /health`. Включается в
  `openclaw.json`: `gateway.http.endpoints.chatCompletions.enabled: true`.
- **Аутентификация:** `Authorization: Bearer <OPENCLAW_GATEWAY_TOKEN>`
  (`gateway.auth.mode: "token"`).
- **Изоляция сессий:** поле `user` запроса → стабильный session key на
  пользователя. Документация OpenClaw прямо предупреждает, что ownership
  сессий не является границей безопасности — границу обеспечивает backend.
- **Обработка ошибок:** 409 (архивированная сессия) → авто-ротация ключа;
  503 `agent_database_starting` → ретрай по `Retry-After`; таймауты и
  недоступность → корректные сообщения пользователю.
- **Health:** `/health` (liveness), `/readyz` (readiness), `openclaw health --json`.
  Мониторинг никогда не дёргает `/v1/chat/completions` (создаёт сессию и LLM-вызов).

Модуль интеграции: `backend/app/services/openclaw_service.py` —
`create_user_session`, `get_user_session`, `send_message`, `reset_user_session`,
`delete_user_session`, `get_usage`, `health_check`.

## Админ-панель

`https://DOMAIN/admin` — SPA (HTML/CSS/JS без фреймворков).

- **Dashboard:** пользователи, активные подписки, MRR, доход, запросы, затраты
  AI, маржа.
- **Users:** поиск, подписка, использование, блокировка/разблокировка.
- **Subscriptions:** активные / просроченные / отменённые; история платежей.
- **Reminders:** список напоминаний (пользователь, текст, время, статус).
- **System:** статусы OpenClaw / PostgreSQL / Redis / Backend, последние ошибки.
- **Settings:** тарифы (цена, лимиты), AI-модель, системные инструкции,
  глобальный выключатель дайджестов и `SUBSCRIPTION_REMINDER_DAYS`.

Аутентификация: argon2id + подписанная TTL-сессия (HttpOnly, SameSite=Strict,
Secure), CSRF double-submit, rate limit логина.

## Telegram-бот

Бот работает в режиме **только уведомления**: интерактивные функции вынесены
в Telegram Mini App (`https://DOMAIN/app/`).

- `/start` и `/help` показывают короткое приветствие. Любое другое сообщение в
  боте перенаправляет пользователя в Mini App — чат и медиа в боте не
  обрабатываются.
- Бот доставляет уведомления: напоминания, просроченные задачи, окончание и
  истечение подписки, дайджесты. Уведомления приходят обычными текстовыми
  сообщениями без inline-кнопок.
- Постоянная кнопка меню и команды `/start` / `/help` настраиваются при
  старте бота, если задан `DOMAIN` (WebApp URL `https://DOMAIN/app/`).

### Telegram Mini App

Все интерактивные функции доступны в Mini App по адресу `https://DOMAIN/app/`:

- AI-чат: текст, изображения, документы (PDF, DOCX, XLSX, PPTX, а также
  текстовые TXT/MD/CSV/JSON), голосовые сообщения (распознавание речи через
  STT — текст расшифровки показывается пользователю перед ответом AI). Текст
  из PDF/DOCX/XLSX/PPTX извлекается на стороне backend и передаётся агенту;
  сканы PDF без текстового слоя распознаются через OCR (vision-модель).
- Несколько чатов: кнопка «Чаты» открывает список диалогов; можно создать
  новый чат, переключиться, переименовать или удалить его. У каждого чата
  своя история сообщений и отдельная сессия OpenClaw (свой контекст агента);
  агент и workspace остаются персональными для пользователя. Название чата
  автоматически берётся из первого сообщения, пока пользователь не
  переименует его вручную.
- Задачи (создание, редактирование названия/срока/приоритета, цели, приоритеты, сроки, планы на день/неделю).
- Напоминания (создание, список, отмена).
- Подписка и оплата, использование (usage), настройки (язык, часовой пояс,
  персональные инструкции, дайджест), поддержка.
- Персональная память: история диалогов, очистка истории, удаление аккаунта
  (GDPR).

Авторизация: Mini App передаёт Telegram WebApp `initData`, backend проверяет
HMAC-подпись и выдаёт сессию. API Mini App — `/api/miniapp/*`. Статика Mini App
(`miniapp/`) раздаётся nginx; для кнопки WebApp необходимо задать `DOMAIN` в
`.env`.

Конвейер защиты запросов: блокировка → подписка → месячный/дневной лимиты →
rate limit → lock параллельных запросов → STT (для голоса) / извлечение
документов → OpenClaw → учёт → память.

## Напоминания, планировщик и дайджесты

**Напоминания.** Пользователь создаёт напоминание в Mini App (раздел
«Напоминания»); бот доставляет его в указанное время как уведомление.
Поддерживаются относительные и абсолютные форматы:

- относительные: `через 10 минут`, `2h`, `1d`, `через час`;
- абсолютные: `завтра 09:00`, `завтра в 9`, `26.12.2026 18:30`, `26.12 18:30`,
  `2026-12-26 10:00`, `10:30`, ISO-8601;
- слова: `сегодня`, `завтра`, `послезавтра` (по умолчанию 09:00).

**Повторяющиеся напоминания.** В форме Mini App есть поле «Повтор», а в
чате/команде `/remind` — фразы `каждый день`, `через день`, `каждые N дней`,
`по будням`, `каждую неделю`, `каждый месяц`, `каждый год` (и английские
аналоги). Правило хранится в `reminders.recurrence` в каноническом виде:
`daily`, `weekdays`, `weekly`, `monthly`, `yearly`, `every:Nd`, `every:Nw`.
После доставки планировщик переносит напоминание на следующее срабатывание
(статус остаётся `pending`), сохраняя локальное время и день месяца/года
(исходная дата хранится в `anchor_at`). Отмена в Mini App или `/reminders`
останавливает повтор.

Список активных напоминаний и их отмена — в Mini App. Время
интерпретируется в часовом поясе пользователя (настраивается в Mini App,
по умолчанию UTC). Лимит активных напоминаний — `REMINDER_MAX_PER_USER`.

**Напоминания через AI.** Если пользователь пишет в чат «напомни завтра в 9
про встречу», backend добавляет к запросу агенту директиву с текущим временем и
часовым поясом. Агент возвращает служебную строку
`REMINDER: <ISO-8601> | <текст>`, для повторов — третий параметр
`| repeat=<daily|weekdays|weekly|monthly|yearly|every:Nd|every:Nw>` (в JSON-
форме — поле `repeat`/`recurrence`). Backend создаёт напоминание и убирает
строку из видимого ответа. Если агент не вернул строку, срабатывает
детерминированный fallback для простых форматов (`напомни через 10 минут ...`,
`напоминай каждый день в 9 ...`; без времени для повтора берётся ближайшие
09:00 в часовом поясе пользователя). Напоминания через чат требуют активной
подписки (как и обычный чат).

**Планировщик.** `SchedulerService` работает внутри процесса бота
(один asyncio-таск, тик каждые `SCHEDULER_INTERVAL_SECONDS`). Каждый тик
идемпотентен: разовые напоминания переводятся из `pending` в `sent`/`failed`,
повторяющиеся переносятся на следующее `due_at` (остаются `pending`),
у подписки выставляются `expiry_reminder_sent_at` / `expired_notified_at`,
у дайджеста — `last_digest_at`, поэтому перезапуск не приводит к повторной
отправке. Планировщик выполняет пять задач:

1. доставка напоминаний с наступившим `due_at`;
2. уведомление о просроченных задачах (одно на пакет, с `overdue_notified_at`);
3. напоминание об окончании подписки за `SUBSCRIPTION_REMINDER_DAYS` дней
   (значение можно переопределить в админке);
4. уведомление «Подписка истекла» один раз (в пределах
   `EXPIRED_NOTICE_WINDOW_DAYS` дней после окончания), если у пользователя
   нет новой активной подписки;
5. отправка дайджестов пользователям, включившим их в Mini App.

**Дайджесты.** Дайджест включается/выключается в Mini App, там же выбираются
частота (ежедневно или еженедельно по понедельникам) и час отправки в локальном
часовом поясе. Дайджест — детерминированная сводка (без вызова LLM):
запросы за период/сегодня/месяц, остаток лимита и статус подписки.
Глобальный выключатель и число дней для напоминания о подписке — в
админ-панели (Settings), список напоминаний — на вкладке Reminders.

## AI-планировщик задач

**Задачи из чата.** Если пользователь пишет «создай задачу купить хлеб»,
«составь план на день», «разбей цель на шаги» или «Помоги организовать запуск
моего проекта за 30 дней», backend добавляет к запросу агенту директиву с текущим
временем и часовым поясом. Агент возвращает служебные строки:

```
TASK: <название> | priority=<low|medium|high|urgent> | due=<ISO-8601 с часовым поясом или -> | goal=<цель или ->
```

Backend извлекает и убирает строки `TASK:` из видимого ответа, создаёт задачи и
показывает подтверждение. Для большой цели агент формирует 3–10 конкретных
шагов с одинаковым `goal` и реалистичными сроками. Поддерживаются приоритеты
`low` / `medium` / `high` / `urgent` (русские алиасы и `l/m/h/u` тоже
понимаются). Если агент не вернул строки `TASK:`, срабатывает детерминированный
fallback для явных команд (`создай задачу !high завтра 09:00 ...`).

**Задачи в Mini App.** Задачи создаются в Mini App (раздел «Задачи»), а также
из AI-чата: «создай задачу купить хлеб», «составь план на день» и т.п.
Активные задачи группируются по целям, поддерживают приоритеты и сроки;
доступны план на сегодня (включая просроченные), план на 7 дней, список
выполненных задач и прогресс по целям.

**Просроченные задачи.** Планировщик раз в тик проверяет активные задачи с
истёкшим `due_at` и отправляет пользователю одно уведомление
«Просроченные задачи» (до 10 задач в сообщении, остальные — «…и ещё N»).
После отправки выставляется `overdue_notified_at`, поэтому повторных
уведомлений нет. Заблокированные пользователи пропускаются и помечаются
обработанными.

**Лимиты и конфигурация.** `TASK_MAX_PER_USER` (по умолчанию 200) — лимит
активных задач; `TASK_RETENTION_DAYS` (по умолчанию 30) — сколько дней хранить
выполненные/отменённые задачи. Задачи удаляются при GDPR-удалении аккаунта.

## Платежи

Реализована абстракция `PaymentProvider`
(`backend/app/services/payment_provider.py`): `create_checkout`,
`verify_webhook`, `parse_event`. Встроен **stub-провайдер** (заглушка):
HMAC-SHA256 подпись webhook, checkout-ссылки вида `/pay/stub/<id>?plan=<code>`.

Webhook-роут `POST /api/webhooks/stub` реализован
(`backend/app/api/routes/webhooks.py`): проверяет подпись, сохраняет событие
в `WebhookEvent` (идемпотентность по `provider+event_id`), активирует
подписку через `SubscriptionService.activate_from_webhook` для
`payment.succeeded`, обрабатывает `payment.failed` / `refund`.

Stub-страница оплаты (`backend/app/api/routes/pay.py`): `GET /pay/stub/<id>`
— страница чекаута с кнопкой «Оплатить»; `POST /pay/stub/<id>/pay` —
имитирует успешный платёж через тот же webhook-путь; `GET /pay/success` и
`GET /pay/cancel` — страницы результата.

**Перед коммерческим использованием:**

1. Реализуйте класс-наследник `PaymentProvider` для вашей системы (Stripe и др.).
2. Укажите `PAYMENT_PROVIDER=<имя>` в `.env` и зарегистрируйте провайдер в
   `get_payment_provider()`.
3. Добавьте webhook-роут для вашего провайдера (по образцу `webhooks.py`):
   - проверяет подпись (`provider.verify_webhook`);
   - сохраняет событие в `WebhookEvent` (уникальность `provider+event_id`
     даёт идемпотентность — повторная доставка игнорируется);
   - вызывает `SubscriptionService.activate_from_webhook` только для
     подтверждённых платежей (`payment.succeeded`);
   - обрабатывает `payment.failed` / `refund` (блокировка/отмена подписки).

Инфраструктура идемпотентности и тесты готовы (`test_usage.py`,
`test_subscriptions.py`, `test_pay.py`).

## Персональная база знаний

В Mini App есть раздел **«База»** — личное хранилище заметок и документов
пользователя с поиском и ответами по загруженным материалам.

- **Заметки и идеи.** Создаются в Mini App (`POST /api/miniapp/knowledge/notes`),
  редактируются и удаляются. Если заголовок не указан, берётся первая строка
  текста.
- **Загрузка документов.** `POST /api/miniapp/knowledge/documents` принимает
  PDF, DOCX, XLSX, PPTX (через `DocumentService`, включая OCR сканов),
  текстовые файлы (TXT, MD, CSV, JSON и др.) и изображения (OCR, если настроен).
  Текст извлекается, разбивается на перекрывающиеся чанки и сохраняется в БД.
- **Категории.** Пользователь создаёт свои категории в Mini App
  (`GET/POST /api/miniapp/knowledge/categories`,
  `PATCH/DELETE /api/miniapp/knowledge/categories/{id}`), переименовывает и
  удаляет их. Готового списка категорий нет: материал может быть без
  категории, а при удалении категории материалы сохраняются без неё.
- **Поиск.** `GET /api/miniapp/knowledge/search?q=...&category_id=...` — лексический
  поиск по чанкам пользователя с ранжированием и сниппетами. Работает одинаково
  на SQLite и PostgreSQL без дополнительных расширений.
- **Ответы по материалам.** `POST /api/miniapp/knowledge/ask` находит релевантные
  чанки, передаёт их агенту как контекст и возвращает ответ со списком
  источников. Обычный чат также автоматически подмешивает релевантные
  материалы из базы знаний пользователя. Требуется активная подписка и
  соблюдаются общие лимиты запросов.
- **Изоляция и GDPR.** Все записи привязаны к `user_id`; удаление аккаунта
  стирает материалы, чанки и категории (`knowledge_items_deleted`,
  `knowledge_chunks_deleted`, `knowledge_categories_deleted`).
- **Лимиты.** `KNOWLEDGE_MAX_ITEMS_PER_USER` (по умолчанию 500),
  `KNOWLEDGE_CONTEXT_MAX_CHARS` (6000) и `KNOWLEDGE_CONTEXT_MAX_CHUNKS` (5)
  управляют размером базы и контекста для AI.

## Безопасность

- HTTPS everywhere (HSTS, TLS 1.2/1.3), nginx rate limiting.
- PostgreSQL/Redis/Gateway/Backend — только loopback; публичны только 80/443.
- Секреты: только в `.env` (600), никогда в коде; генерация `openssl rand`.
- argon2id для паролей; подписанные TTL-сессии; CSRF double-submit.
- Изоляция пользователей: отдельный OpenClaw-агент и workspace на
  пользователя (`agents.entries.u<uuid>`), серверные ключи сессий,
  reserved-неймспейсы исключены; `tools.agentToAgent.enabled=false` и
  `tools.sessions.visibility="self"`; доставка файлов только из каталога
  пользователя. При сбое провижининга запрос отклоняется (fail-closed), общий
  default-агент не используется. Контейнеры backend/bot запускаются с UID/GID
  хостового пользователя `clawsaas` (`CLAWSAAS_UID`/`CLAWSAAS_GID`), чтобы
  backend мог писать в `openclaw.json` и создавать `workspace/users/<uuid>`.
  Тесты: `test_sessions.py`, `test_isolation.py`.
- Защита данных агента: `AGENTS.md` в workspace и `SAFETY_DIRECTIVE` в каждом
  запросе запрещают разрушительные команды (`rm -rf`, `git clean` и т.п.) без
  явного подтверждения и защищают `.git/`, `memory/`, `.openclaw/`, конфиги и
  сам workspace.
- Скрытие модели: `AGENTS.md` и `MODEL_DISCLOSURE_DIRECTIVE` в каждом запросе
  запрещают агенту называть модель/провайдера/версию — на вопрос «какая ты
  модель?» он отвечает обобщённо («AI-ассистент ClawSaaS»).
- Скрытие служебных имён: `AGENTS.md` и `INTERNAL_NAMES_DIRECTIVE` в каждом
  запросе запрещают агенту называть файлы и папки workspace (`AGENTS.md`,
  `SOUL.md`, `memory/`, `skills/`, `.openclaw/` и т.п.); бот дополнительно
  редактирует утечки в тексте ответа и не отдаёт служебные файлы как вложения.
- Webhook: проверка подписи + идемпотентность по unique constraint; план
  привязан к платежу на сервере (`payments.plan_code`), `plan_code` из
  формы/webhook не может повысить тариф.
- SQL injection: только параметризованные запросы SQLAlchemy.
- Файлы: лимит размера (`MAX_UPLOAD_MB`), проверка MIME, хранение вне web-root.
- Не-root процессы; контейнеры без privileged.
- GDPR: `/settings` → удаление аккаунта стирает историю, использования и
  привязку сессии; платёжные записи сохраняются для бухгалтерских и
  юридических обязательств (документировано в `memory_service.py`).
- Логи security-событий; секреты не логируются.

## Резервное копирование

- Ежедневно в 03:00 (cron): `pg_dump` (gzip) + `.env` + `openclaw.json` +
  `workspace.tar.gz` (память, файлы агента, сгенерированные медиа, `.git`) +
  manifest с checksums. Каталог `backups/` (mode 700), файлы 600.
- Ротация: хранится 14 последних копий.
- Восстановление: `sudo ./manage.sh restore` — проверка checksums, ввод
  `RESTORE`, восстановление БД, конфигов и workspace (существующие файлы не
  перезаписываются — восстанавливается только недостающее), healthcheck.
- Бэкапы никогда не удаляются автоматически и не выгружаются наружу.

## Тестирование

```bash
cd backend
pip install -r requirements.txt
pytest tests/ -v
```

318 тестов: регистрация, авторизация, CSRF, подписки, webhook-подпись и
идемпотентность, stub-страница оплаты и webhook-активация, защита от подмены
тарифа, лимиты, rate limiting, изоляция сессий и данных, директивы
безопасности/вложений, ошибки OpenClaw (409/503/timeout/unreachable),
GDPR-удаление, парсинг времени напоминаний, повторяющиеся напоминания
(правила, next occurrence, якорь дня месяца, перенос планировщиком), AI-разбор
напоминаний (REMINDER-директивы с repeat и fallback), планировщик (доставка
напоминаний, напоминание об окончании подписки, уведомление об истёкшей
подписке, дайджесты, идемпотентность), админ-эндпоинты напоминаний и настроек
дайджеста, извлечение PDF/DOCX/XLSX/PPTX, OCR сканов PDF (MockTransport),
ошибки парсинга и шифрованные PDF, персональная база знаний (заметки,
загрузка документов, категории, поиск, RAG-ответы, изоляция и GDPR). Тесты
используют временную SQLite-БД и MockTransport — внешние сервисы не нужны.

## Структура проекта

```
clawsaas/
├── install.sh                  # установщик VPS
├── manage.sh                   # управление
├── docker-compose.yml          # postgres/redis/backend/bot/nginx
├── .env.example                # шаблон конфигурации
├── backend/
│   ├── Dockerfile
│   ├── requirements.txt
│   ├── alembic.ini
│   ├── pytest.ini
│   ├── app/
│   │   ├── main.py             # FastAPI + lifespan + bootstrap админа
│   │   ├── config.py           # Settings из .env
│   │   ├── database.py         # async engine/session
│   │   ├── dependencies.py
│   │   ├── api/routes/         # health, admin
│   │   ├── bot/                # aiogram 3: main, context, common, handlers/
│   │   ├── services/           # openclaw, stt, ocr, document, knowledge, usage,
│   │   │                       # memory, subscription, payment, reminder, task,
│   │   │                       # digest, scheduler
│   │   ├── models/             # user, subscription, usage, payment, chat,
│   │   │                       # message, system_setting, reminder, task, knowledge
│   │   ├── schemas/
│   │   ├── middleware/         # ServicesMiddleware
│   │   ├── security/           # password (argon2), tokens, csrf
│   │   └── utils/              # text, timeparse, recurrence, reminder_text, task_text
│   ├── migrations/             # alembic: 0001..0011
│   └── tests/                  # pytest: тесты backend (включая test_tasks.py, test_knowledge.py, test_chats.py)
├── admin/                      # SPA админ-панели
├── nginx/                      # nginx.conf + conf.d шаблон сайта
├── scripts/                    # backup.sh, restore.sh, healthcheck.sh, fix-image-gen.sh
└── docs/ARCHITECTURE.md        # архитектура и верифицированный контракт
```

## Известные ограничения

1. **Платёжный провайдер — заглушка.** Webhook-роут и stub-страница оплаты
   реализованы, но для реальной коммерческой активации требуется настоящий
   провайдер (Stripe и др.) — см. [Платежи](#платежи).
2. **Документы.** PDF/DOCX/XLSX/PPTX извлекаются на стороне бота
   (`pypdf`, `python-docx`, `openpyxl`, `python-pptx`) и передаются агенту
   текстом (до 20 000 символов). Сканы PDF без текстового слоя рендерятся
   через `pdftoppm` (пакет `poppler-utils` в образе) и распознаются OCR
   через vision-модель (`OCR_API_KEY`; установщик переиспользует ключ
   OpenRouter). Старые форматы `.doc/.xls/.ppt` не поддерживаются — бот
   просит сохранить файл как `.docx/.xlsx/.pptx`. Голосовые сообщения
   распознаются через STT-провайдер (`STT_API_KEY`; установщик
   переиспользует ключ OpenRouter) — на существующих деплоях блоки
   `STT_*`/`OCR_*` в `.env` добавляет повторный запуск `install.sh`.
3. **Токены best-effort:** нестриминговый ответ OpenClaw не содержит `usage`;
   биллинг ведётся по серверным счётчикам запросов.
4. **Изображения:** входящие изображения требуют `images.allowUrl: true` в `openclaw.json`
   (установщик выставляет); при отклонении data-URL бот сообщит об ошибке.
   Генерация изображений настраивается через `agents.defaults.mediaModels.image`
   (установщик выставляет его при новой установке; на существующих деплоях блок
   добавляет `scripts/fix-image-gen.sh` через `openclaw config patch` — структурный
   JSON5-merge, работающий и на переписанном `openclaw.json`; скрипт также
   заменяет отозванную модель `gemini-3.1-flash-image-preview` на актуальную
   `gemini-3.1-flash-image`). В чат-сессиях OpenClaw инструмент `image_generate`
   асинхронный (возвращает task id, а файл доставляет канал, которого у ClawSaaS
   нет), поэтому явные запросы «нарисуй/сгенерируй картинку…» бэкенд выполняет
   синхронно через Gateway `POST /tools/invoke` (`tools/invoke` возвращает готовые
   outputs, см. `OpenClawService.generate_image`). Каждая
   генерация — платный запрос к OpenRouter; доступность провайдера проверяется
   `sudo -u clawsaas openclaw infer image providers`. Если инструмент в сессии
   OpenClaw недоступен (`tools/invoke` вернул 404/ошибку или инструмент не выдан
   агенту), `OpenClawService.generate_image` автоматически использует прямой
   резервный генератор OpenRouter Images API (`ImageService`, ключ `IMAGE_API_KEY`
   или `VIDEO_API_KEY`/`OCR_API_KEY`/`STT_API_KEY` — установщик заполняет их одним
   ключом OpenRouter). Если ключа нет, остаётся агентский путь с инструкцией `Файл:`
   в каждом запросе (`MEDIA_ATTACHMENT_DIRECTIVE` в `openclaw_service.py`) —
   страховка, если агент не следует инструкции workspace-файла.
5. **У агента есть доступ к shell/файлам workspace.** Защита — инструкции
   (`AGENTS.md` + `SAFETY_DIRECTIVE` в каждом запросе) и ежедневный бэкап
   workspace (`workspace.tar.gz`). Полностью запретить агенту выполнять
   команды на стороне OpenClaw без изменения его конфигурации нельзя;
   поэтому восстановление из бэкапа — обязательная часть эксплуатации.
6. **Планировщик — один экземпляр.** `SchedulerService` запускается внутри
   процесса бота; при горизонтальном масштабировании бота (несколько
   реплик) нужен внешний планировщик или распределённая блокировка, иначе
   напоминания/дайджесты могут отправляться дважды. Дайджест — сводка
   использования и подписки (без LLM-вызова). Естественно-языковые
   напоминания зависят от того, что агент вернёт строку `REMINDER:`; для
   простых форматов есть детерминированный fallback.
7. **Изоляция пользователей.** Backend создаёт на каждого пользователя
   отдельного OpenClaw-агента (`u<uuid>`) со своим workspace
   (`workspace/users/<uuid>/`), `agentDir` и сессиями; запросы идут через
   `model: "openclaw/u<uuid>"`. Для этого контейнеры backend и bot монтируют
   `OPENCLAW_STATE_DIR` (read-write) и пишут `agents.entries` в `openclaw.json`
   (Gateway применяет hot-reload). При добавлении второго агента провижинер
   выставляет `agents.ownership: "explicit"` и `agents.defaults.systemAgent.agentId`
   — без этого OpenClaw отклоняет hot-reload multi-agent конфига. Контейнеры
   backend/bot запускаются с UID/GID хостового пользователя `clawsaas`
   (`CLAWSAAS_UID`/`CLAWSAAS_GID` в `.env`), иначе backend/bot не смогут писать
   в state dir. Если per-user агент
   создать не удалось, запрос отклоняется (fail-closed) — общий default-агент
   не используется, потому что его workspace общий для всех. Workspace
   OpenClaw — не жёсткая песочница: для жёсткой границы включите
   `OPENCLAW_AGENT_SANDBOX=true` (требует настроенного sandbox-backend
   OpenClaw) или отдельные Gateway.

## Устранение неполадок

| Симптом | Действие |
|---|---|
| Бот не отвечает | `sudo ./manage.sh logs bot`; проверьте `TELEGRAM_BOT_TOKEN` |
| Напоминания/дайджесты не приходят | `sudo ./manage.sh logs bot`: проверьте `SCHEDULER_ENABLED=true` и тик планировщика; настройки часового пояса и дайджеста в Mini App у пользователя; миграцию `0006_expired_notified` (`alembic current`) |
| Сгенерированная картинка/файл не пришёл | `sudo ./manage.sh logs bot`: для явных запросов «нарисуй/сгенерируй картинку» ищите ошибки `Gateway tool image_generate` / `/tools/invoke`; для агентских файлов — `Skipping agent file reference` или `workspace ... is not present`. Проверьте, что state dir OpenClaw смонтирован в контейнер бота (`OPENCLAW_STATE_DIR` в `.env` + volume в `docker-compose.yml`; workspace лежит внутри него), что агент сохранил файл туда и дал на него ссылку (`Файл: имя.jpg`), и что `AGENTS.md` лежит в workspace агента — установщик копирует его из `openclaw/` |
| Агент отвечает «генератор изображений в этой сессии недоступен» | Инструмент `image_generate` не выдан сессии OpenClaw. Проверьте `sudo -u clawsaas bash -lc 'export PATH="$HOME/.npm-global/bin:$PATH"; openclaw infer image providers'` (openrouter должен быть configured) и `sudo ./scripts/fix-image-gen.sh`. Для работы без инструмента задайте `IMAGE_API_KEY` (или `VIDEO_API_KEY`/`OCR_API_KEY` — используется тот же ключ OpenRouter) в `.env`: `OpenClawService.generate_image` автоматически включает прямой резервный генератор OpenRouter Images API (`ImageService`) |
| Агент пишет «Готово — картинка …», а вложения нет; генерация не работает | Быстрый фикс: `sudo ./scripts/fix-image-gen.sh` — сеет новый `AGENTS.md` в workspace агента, структурно добавляет/исправляет `mediaModels.image` в `openclaw.json` через `openclaw config patch` (с бэкапами) и перезапускает gateway. Требует свежий код на сервере (скрипт сам проверяет и скажет). Проверка: `sudo -u clawsaas bash -lc 'export PATH="$HOME/.npm-global/bin:$PATH"; openclaw infer image providers'` — openrouter должен быть configured; healthcheck (`./manage.sh status`) предупреждает, если что-то из этого отсутствует. Если картинка «зависла»/не пришла — `sudo ./manage.sh logs bot`: синхронная генерация идёт через `POST /tools/invoke` (`image_generate`), при 404 сервис откатывается на агента |
| Видео не генерируется | Проверьте `VIDEO_API_KEY` и баланс OpenRouter; `VIDEO_MIN_DURATION` должен быть не меньше 5 (`heygen/heygen-video-1` поддерживает 5–30 с, иначе OpenRouter вернёт 400); `sudo ./manage.sh logs bot` |
| `openclaw gateway` не поднят | `sudo -u clawsaas openclaw gateway status`; `openclaw doctor` |
| 503 `agent_database_starting` | Нормально сразу после старта Gateway; ретраит автоматически |
| `/api/health` degraded | `sudo ./manage.sh status`; смотрите checks |
| Сертификат не выдан | Проверьте DNS; `certbot certonly --standalone -d DOMAIN -m EMAIL --agree-tos --non-interactive` |
| Восстановление | `sudo ./manage.sh restore` |
| Агент удалил/повредил файлы workspace | `sudo ./manage.sh restore <timestamp>` — восстановит БД, конфиги и недостающие файлы workspace из `workspace.tar.gz` (существующие файлы не перезаписываются). Проверьте, что ежедневный бэкап включён: `/etc/cron.d/clawsaas-backup` |
| `Unknown agent 'u<uuid>'` / `config reload skipped (invalid config): agents.ownership` | Провижинер добавляет второго агента — OpenClaw требует `agents.ownership: "explicit"` (и владельца для system-работы `agents.defaults.systemAgent.agentId`). Обновлённый backend выставляет это сам; на существующем конфиге выполните `sudo -u clawsaas bash -lc 'export PATH="$HOME/.npm-global/bin:$PATH"; openclaw doctor --fix'` и перезапустите Gateway (`openclaw gateway restart`). |
| Пользователь видит файлы другого пользователя / `isolation_unavailable` | `sudo ./manage.sh logs bot` (и `backend`): ищите `Per-user agent provisioning failed`. Проверьте, что контейнеры backend и bot могут писать в `OPENCLAW_STATE_DIR` (UID/GID совпадает с хостовым `clawsaas`, state dir смонтирован в оба контейнера): `sudo ./manage.sh update` пересоберёт образ и синхронизирует `CLAWSAAS_UID`/`CLAWSAAS_GID` в `.env`; `./manage.sh status` покажет `backend/bot can write OpenClaw state`. Убедитесь, что `OPENCLAW_PER_USER_AGENTS=true` и `openclaw.json` доступен контейнерам. Файлы, созданные до включения изоляции, остаются в общем `workspace/` — перенесите их в `workspace/users/<uuid>/` вручную |

---

**Готовность:** установка на чистый VPS → бот отвечает → регистрация →
изолированная AI-сессия → OpenClaw обрабатывает сообщения → лимиты →
админ-панель → backup/restore (включая workspace) → 272 теста проходят.
Активация подписок после подключения реального платёжного провайдера
(раздел [Платежи](#платежи)).