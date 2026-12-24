# ClawSaaS 🦞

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
10. [Платежи](#платежи)
11. [Безопасность](#безопасность)
12. [Резервное копирование](#резервное-копирование)
13. [Тестирование](#тестирование)
14. [Структура проекта](#структура-проекта)
15. [Известные ограничения](#известные-ограничения)
16. [Устранение неполадок](#устранение-неполадок)

---

## Архитектура

```mermaid
graph TD
    TG[Telegram] --> BOT[aiogram 3 Bot]
    BOT --> API[FastAPI Backend]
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
    NG --> ADM[Admin Panel /admin]
    PAY[Payment Webhook] --> API
```

Принципы:

- **Изоляция сессий.** Ключ сессии OpenClaw выводится только сервером из
  внутреннего user ID (`clawsaas-u<uuid>-g<gen>`). Пользовательский ввод никогда
  не попадает в session key. Сброс = ротация ключа.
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
Сайт:        https://ВАШ_ДОМЕН
Админ-панель: https://ВАШ_ДОМЕН/admin  (admin / ADMIN_PASSWORD из .env)
Бот:          отправьте /start в Telegram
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
| `OPENCLAW_MODEL` | Agent target (`openclaw/default`) |
| `SECRET_KEY` | Подпись сессий админ-панели |
| `ADMIN_USERNAME` / `ADMIN_PASSWORD` | Начальный админ (создаётся при первом старте) |
| `PAYMENT_PROVIDER` | `stub` — заглушка; см. раздел [Платежи](#платежи) |
| `STT_API_KEY` | Ключ STT-провайдера (OpenRouter/OpenAI/Groq); пусто — голосовые отключены |
| `STT_API_URL` | Эндпоинт транскрипции (по умолчанию OpenRouter `/api/v1/audio/transcriptions`) |
| `STT_MODEL` | Модель распознавания (по умолчанию `openai/whisper-large-v3`) |
| `STT_LANGUAGE` | Подсказка языка (ISO-639-1); пусто — автоопределение |
| `BOT_RATE_LIMIT_PER_MINUTE` | Rate limit чата на пользователя |
| `MAX_UPLOAD_MB` | Лимит размера загрузок |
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
- **System:** статусы OpenClaw / PostgreSQL / Redis / Backend, последние ошибки.
- **Settings:** тарифы (цена, лимиты), AI-модель, системные инструкции.

Аутентификация: argon2id + подписанная TTL-сессия (HttpOnly, SameSite=Strict,
Secure), CSRF double-submit, rate limit логина.

## Telegram-бот

Команды: `/start` `/help` `/plan` `/subscribe` `/usage` `/account` `/settings`
`/support` `/cancel`. Главное меню: 🤖 Ассистент / 💳 Подписка / 📊
Использование / ⚙️ Настройки / 🆘 Поддержка.

Поддерживается: текст, изображения, текстовые документы (TXT/MD/CSV/JSON),
голосовые и видеосообщения (распознавание речи через STT — текст расшифровки
показывается пользователю перед ответом AI).
Конвейер защиты: блокировка → подписка → месячный/дневной лимиты → rate limit →
lock параллельных запросов → typing indicator → STT (для голоса) → OpenClaw →
учёт → память.

Персональная память: история диалогов, язык, личные инструкции, очистка
истории, удаление аккаунта (GDPR).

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

## Безопасность

- HTTPS everywhere (HSTS, TLS 1.2/1.3), nginx rate limiting.
- PostgreSQL/Redis/Gateway/Backend — только loopback; публичны только 80/443.
- Секреты: только в `.env` (600), никогда в коде; генерация `openssl rand`.
- argon2id для паролей; подписанные TTL-сессии; CSRF double-submit.
- Изоляция сессий: серверные ключи, reserved-неймспейсы исключены, тесты
  изоляции в `test_sessions.py`.
- Защита данных агента: `AGENTS.md` в workspace и `SAFETY_DIRECTIVE` в каждом
  запросе запрещают разрушительные команды (`rm -rf`, `git clean` и т.п.) без
  явного подтверждения и защищают `.git/`, `memory/`, `.openclaw/`, конфиги и
  сам workspace.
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

99 тестов: регистрация, авторизация, CSRF, подписки, webhook-подпись и
идемпотентность, stub-страница оплаты и webhook-активация, защита от подмены
тарифа, лимиты, rate limiting, изоляция сессий и данных, директивы
безопасности/вложений, ошибки OpenClaw (409/503/timeout/unreachable),
GDPR-удаление. Тесты используют временную SQLite-БД и MockTransport —
внешние сервисы не нужны.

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
│   │   ├── services/           # openclaw, stt, usage, memory, subscription, payment
│   │   ├── models/             # user, subscription, usage, payment, message, system_setting
│   │   ├── schemas/
│   │   ├── middleware/         # ServicesMiddleware
│   │   ├── security/           # password (argon2), tokens, csrf
│   │   └── utils/
│   ├── migrations/             # alembic: 0001..0004
│   └── tests/                  # pytest: 99 тестов
├── admin/                      # SPA админ-панели
├── nginx/                      # nginx.conf + conf.d шаблон сайта
├── scripts/                    # backup.sh, restore.sh, healthcheck.sh, fix-image-gen.sh
└── docs/ARCHITECTURE.md        # архитектура и верифицированный контракт
```

## Известные ограничения

1. **Платёжный провайдер — заглушка.** Webhook-роут и stub-страница оплаты
   реализованы, но для реальной коммерческой активации требуется настоящий
   провайдер (Stripe и др.) — см. [Платежи](#платежи).
2. **Бинарные документы (PDF/DOCX)** не передаются в OpenAI-совместимый
   API Gateway — бот сообщает об этом честно; текстовые документы
   обрабатываются (извлечение текста). Голосовые сообщения распознаются
   через STT-провайдер (`STT_API_KEY`; установщик переиспользует ключ
   OpenRouter) — на существующих деплоях блок `STT_*` в `.env` добавляет
   повторный запуск `install.sh`.
3. **Токены best-effort:** нестриминговый ответ OpenClaw не содержит `usage`;
   биллинг ведётся по серверным счётчикам запросов.
4. **Изображения:** входящие изображения требуют `images.allowUrl: true` в `openclaw.json`
   (установщик выставляет); при отклонении data-URL бот сообщит об ошибке.
   Генерация изображений идёт через встроенный инструмент агента `image_generate`
   по OpenRouter (тот же ключ): настраивается `agents.defaults.mediaModels.image`
   (установщик выставляет его при новой установке; на существующих деплоях блок
   нужно добавить вручную — установщик предупредит, если его нет). Каждая
   генерация — платный запрос к OpenRouter; доступность провайдера проверяется
   `sudo -u clawsaas openclaw infer image providers`. Доставка сгенерированного
   файла идёт по ссылке в ответе агента (`MEDIA:file://…`): помимо `AGENTS.md`
   в workspace, бот добавляет инструкцию о прикреплении в КАЖДЫЙ запрос
   (`MEDIA_ATTACHMENT_DIRECTIVE` в `openclaw_service.py`) — страховка, если
   агент не следует инструкции workspace-файла.
5. **У агента есть доступ к shell/файлам workspace.** Защита — инструкции
   (`AGENTS.md` + `SAFETY_DIRECTIVE` в каждом запросе) и ежедневный бэкап
   workspace (`workspace.tar.gz`). Полностью запретить агенту выполнять
   команды на стороне OpenClaw без изменения его конфигурации нельзя;
   поэтому восстановление из бэкапа — обязательная часть эксплуатации.

## Устранение неполадок

| Симптом | Действие |
|---|---|
| Бот не отвечает | `sudo ./manage.sh logs bot`; проверьте `TELEGRAM_BOT_TOKEN` |
| Сгенерированная картинка/файл не пришёл | `sudo ./manage.sh logs bot`: ищите `Skipping agent file reference` или `workspace ... is not present`; проверьте, что workspace OpenClaw смонтирован в контейнер бота (`OPENCLAW_WORKSPACE_DIR` в `.env` + volume в `docker-compose.yml`), что агент сохранил файл туда и дал на него ссылку в ответе (`MEDIA:file://...`), и что `AGENTS.md` лежит в workspace агента — установщик копирует его из `openclaw/`, без него агент не знает контракт доставки |
| Агент пишет «Готово — картинка …», а вложения нет | Быстрый фикс: `sudo ./scripts/fix-image-gen.sh` — сеет новый `AGENTS.md` в workspace агента, добавляет `mediaModels.image` в `openclaw.json` (с бэкапами) и перезапускает gateway. Требует свежий код на сервере (скрипт сам проверяет и скажет). Проверка: `sudo -u clawsaas bash -lc 'export PATH="$HOME/.npm-global/bin:$PATH"; openclaw infer image providers'` — openrouter должен быть configured; healthcheck (`./manage.sh status`) предупреждает, если что-то из этого отсутствует |
| `openclaw gateway` не поднят | `sudo -u clawsaas openclaw gateway status`; `openclaw doctor` |
| 503 `agent_database_starting` | Нормально сразу после старта Gateway; ретраит автоматически |
| `/api/health` degraded | `sudo ./manage.sh status`; смотрите checks |
| Сертификат не выдан | Проверьте DNS; `certbot certonly --standalone -d DOMAIN -m EMAIL --agree-tos --non-interactive` |
| Восстановление | `sudo ./manage.sh restore` |
| Агент удалил/повредил файлы workspace | `sudo ./manage.sh restore <timestamp>` — восстановит БД, конфиги и недостающие файлы workspace из `workspace.tar.gz` (существующие файлы не перезаписываются). Проверьте, что ежедневный бэкап включён: `/etc/cron.d/clawsaas-backup` |

---

**Готовность:** установка на чистый VPS → бот отвечает → регистрация →
изолированная AI-сессия → OpenClaw обрабатывает сообщения → лимиты →
админ-панель → backup/restore (включая workspace) → 99 тестов проходят.
Активация подписок после подключения реального платёжного провайдера
(раздел [Платежи](#платежи)).