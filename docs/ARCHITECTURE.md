# ClawSaaS — Архитектура и интеграционный контракт (ЭТАП 1)

Статус: УТВЕРЖДЕНО
Дата анализа: 2026-12-20
Проверенная версия OpenClaw: **v2026.12.16** (docs.openclaw.ai, актуальный stable-релиз на дату анализа)

---

## 1. Верифицированный контракт интеграции с OpenClaw

Все факты ниже получены из официальной документации OpenClaw (docs.openclaw.ai) и являются
единственным разрешённым способом интеграции. Выдуманные CLI-команды, endpoint'ы и методы
запрещены.

### 1.1 Установка OpenClaw (официальный способ)

```bash
# Неинтерактивная установка без onboarding (поддерживается официально):
curl -fsSL https://openclaw.ai/install.sh | bash -s -- --no-onboard

# Альтернатива при-managed Node (npm 12):
npm install -g openclaw@latest --allow-scripts=openclaw
# npm 11.15 и ранее: без флага --allow-scripts

# Проверка:
openclaw --version
openclaw doctor
openclaw gateway status
```

Требования: Node 24.16.0+ (24.x) или 26.1.0+; рекомендуется Node 26.
Конфигурация: `~/.openclaw/openclaw.json` (JSON5).
Сервис: `openclaw gateway install` + `openclaw gateway start` (systemd user service на Linux).

### 1.2 AI-движок: OpenAI-совместимый HTTP API Gateway

Включается в конфиге:

```json5
{
  gateway: {
    http: {
      endpoints: {
        chatCompletions: { enabled: true },
      },
    },
  },
}
```

Эндпоинты (тот же порт, что и Gateway — по умолчанию 18789, WS+HTTP мультиплекс):

| Метод | Путь | Назначение |
| --- | --- | --- |
| POST | `/v1/chat/completions` | Основной чат с агентом |
| GET | `/v1/models` | Список agent targets |
| GET | `/v1/models/{id}` | Детали агента |
| POST | `/v1/embeddings` | Эмбеддинги (memory search) |

Аутентификация: `Authorization: Bearer <token>` из `gateway.auth.token` /
`OPENCLAW_GATEWAY_TOKEN`.

Модель-контракт: поле `model` = agent target, не provider model:
- `openclaw/default` — дефолтный агент (стабильный алиас, можно хардкодить);
- `openclaw/<agentId>` — конкретный агент.

Заголовки:
- `x-openclaw-model: <provider/model>` — переопределение backend-модели;
- `x-openclaw-session-key: <key>` — явная маршрутизация сессии (нельзя namespace
  `subagent:`, `cron:`, `acp:` — иначе 400).

### 1.3 Изоляция сессий (критично для мультитенантности)

Официальный механизм: поле `user` в теле запроса → Gateway детерминированно выводит
стабильный session key; повторные вызовы с тем же `user` продолжают ту же сессию агента.

**Решение ClawSaaS:**
- **Отдельный агент на пользователя.** Backend провижинит агента `u<uuid>`
  (`agents.entries.u<uuid>` в `openclaw.json`, hot-reload) со своим workspace
  (`workspace/users/<uuid>/`), `agentDir` и хранилищем сессий. Запросы идут с
  `model: "openclaw/u<uuid>"`. Это документированный способ изоляции данных
  (документация OpenClaw: session ownership — не граница безопасности; для
  разделения файлов/сессий нужны отдельные агенты или шлюзы).
- **Fail-closed.** Если per-user агент создать не удалось (state dir недоступен,
  нет прав, битый конфиг), запрос отклоняется с `isolation_unavailable`;
  общий default-агент не используется, потому что его workspace общий для всех
  пользователей. Default-агент применяется только при явном
  `OPENCLAW_PER_USER_AGENTS=false`.
- **UID/GID и state dir контейнеров.** Backend и bot запускаются с UID/GID
  хостового пользователя `clawsaas` (`CLAWSAAS_UID`/`CLAWSAAS_GID` в `.env`),
  которому принадлежит `OPENCLAW_STATE_DIR`, и оба монтируют его read-write:
  `ensure_agent` вызывается из процесса бота на каждом сообщении, поэтому без
  доступа к `openclaw.json` провижининг падает (и запрос отклоняется
  fail-closed).
- **Multi-agent roster.** При добавлении второго агента провижинер выставляет
  `agents.ownership: "explicit"` и `agents.defaults.systemAgent.agentId` (по
  умолчанию `main`); без этого OpenClaw отклоняет hot-reload
  (`config reload skipped (invalid config): agents.ownership`) и новый агент
  остаётся неизвестным Gateway.
- **Seed workspace.** `AGENTS.md` из default-workspace копируется в каждый
  per-user workspace (и обновляется при изменении), чтобы агент видел контракт
  доставки и правила безопасности.
- `user` = `clawsaas-u<UUID>-g<gen>` где UUID — внутренний user ID из PostgreSQL.
- Значение `user` формируется ТОЛЬКО сервером из аутентифицированного internal user ID.
- Пользовательский ввод НИКОГДА не попадает в `user` / `x-openclaw-session-key`.
- Сброс сессии = ротация session key; старая сессия остаётся в хранилище Gateway,
  но недостижима. Удаление аккаунта удаляет агента, workspace и состояние.
- Доставка файлов в боте резолвит ссылки только внутри workspace пользователя.
- `tools.agentToAgent.enabled=false`, `tools.sessions.visibility="self"` в
  `openclaw.json`; при необходимости включается per-agent sandbox
  (`OPENCLAW_AGENT_SANDBOX=true`).
- Токен Gateway имеет уровень operator и хранится только в server-side окружении;
  Gateway слушает только loopback.

### 1.4 Лимиты и коды ошибок API

- Тело запроса: 20 MB; 8 `image_url` частей; 60 s deadline чтения тела (408 при превышении).
- Архивированная сессия: HTTP 409 `invalid_request_error`.
- БД агента ещё готовится после старта Gateway: HTTP 503, `Retry-After: 1`,
  type `service_unavailable`, code `agent_database_starting` → backend ретраит.
- Ошибки провайдера: 401 `authentication_error` (нет ключа), 404 `invalid_request_error`
  (неизвестная модель), 503 `api_error` (перегрузка), 500 `api_error` (внутренняя).
- Стриминг: SSE, `data: [DONE]`; при `stream_options.include_usage=true` — usage-chunk
  перед `[DONE]`, если провайдер вернул токены. Нестриминговый JSON `usage` НЕ содержит.

### 1.5 Health-проверки (аутентифицированные не требуются)

| Endpoint | Смысл |
| --- | --- |
| `GET /health`, `/healthz` | HTTP-сервер жив (`{"ok":true,"status":"live"}`) |
| `GET /startup`, `/startupz` | Startup-фаза завершена |
| `GET /ready`, `/readyz` | Готов принимать трафик (каналы, БД агентов) |

CLI: `openclaw health --json`, `openclaw status --deep`.
Мониторинг обязан использовать `/health`, НЕ `/v1/chat/completions`
(каждый chat-запрос создаёт сессию и LLM-вызов).

### 1.6 Следствия для Usage Management

Токены от OpenAI-совместимого endpoint недоступны в нестриминговом режиме и best-effort
в стриминговом. Поэтому:
- **Биллинг-единица = запрос** (серверный счётчик в PostgreSQL, не доверен клиенту) —
  ровно как в тарифах ТЗ (300/1500/4000 запросов в месяц).
- Токены/стоимость фиксируются как best-effort метрика (стриминг + include_usage),
  используются для аналитики и маржи в админ-панели, но не для биллинга.
- Дневные/месячные лимиты, rate limit и лимит параллельных запросов — на стороне backend.

---

## 2. Архитектура системы

```mermaid
graph TD
    TG[Telegram Bot API] --> BOT[aiogram 3 Bot]
    BOT --> API[FastAPI Backend]
    API --> PG[(PostgreSQL)]
    API --> RD[(Redis)]
    API --> SM[Subscription Manager]
    API --> UM[Usage Manager]
    API --> OC[OpenClaw Gateway 127.0.0.1:18789]
    OC --> A1[Agent u1 + workspace/users/u1]
    OC --> A2[Agent u2 + workspace/users/u2]
    OC --> A3[Agent u3 + workspace/users/u3]
    OC --> LLM[AI Provider API]
    NG[Nginx HTTPS] --> API
    NG --> ADM[Admin Panel /admin]
    PAY[Payment Webhook] --> API
```

Поток сообщения пользователя:
1. Telegram → aiogram handler → проверка подписки и лимитов (PostgreSQL/Redis).
2. Backend → `POST http://127.0.0.1:18789/v1/chat/completions` с Bearer-токеном Gateway,
   `model: "openclaw/u<uuid>"` (агент пользователя), `user: "clawsaas-u<uuid>-g<gen>"`,
   текст/изображения.
3. Инкремент счётчика использования (серверный).
4. Ответ → Telegram (с typing indicator, таймаутом, разбиением длинных сообщений).

---

## 3. Реестр файлов проекта (полный список)

Корень: `clawsaas/`

### Корень
| Файл | Назначение |
| ---|---|
| `install.sh` | Идемпотентный интерактивный установщик на чистый Ubuntu 24.04 |
| `manage.sh` | status / restart / update / backup / restore / logs / uninstall |
| `docker-compose.yml` | Сервисы: backend, bot, postgres, redis, nginx |
| `.env.example` | Шаблон всех переменных окружения |
| `.gitignore` | Исключения (секреты, данные, бэкапы) |
| `README.md` | Полная инструкция установки и эксплуатации |
| `docs/ARCHITECTURE.md` | Этот документ |

### backend/
| Файл | Назначение |
|---|---|
| `backend/Dockerfile` | Python 3.12 образ, фиксированные зависимости |
| `backend/requirements.txt` | Зафиксированные версии |
| `backend/app/main.py` | Точка входа FastAPI, роутеры, middleware |
| `backend/app/config.py` | Pydantic Settings из .env |
| `backend/app/database.py` | SQLAlchemy 2 engine/session, async |
| `backend/app/dependencies.py` | DI: сессия БД, сервисы, текущий пользователь |
| `backend/app/api/routes/health.py` | `/api/health`, `/api/ready` |
| `backend/app/api/routes/subscriptions.py` | Тарифы, статус подписки, checkout |
| `backend/app/api/routes/users.py` | Профиль, настройки, удаление аккаунта (GDPR) |
| `backend/app/api/routes/admin.py` | API админ-панели (auth, CSRF, роли) |
| `backend/app/api/routes/webhooks.py` | Платёжные webhook'и (подпись, идемпотентность) |
| `backend/app/bot/main.py` | Точка входа aiogram 3, диспетчер |
| `backend/app/bot/handlers/start.py` | /start, регистрация, главное меню |
| `backend/app/bot/handlers/chat.py` | Чат с AI: текст/фото/документы, typing, лимиты |
| `backend/app/bot/handlers/billing.py` | /subscribe /plan /usage, кнопки оплаты |
| `backend/app/bot/handlers/account.py` | /account /settings /support, сброс истории, удаление |
| `backend/app/bot/handlers/reminders.py` | /remind /reminders /digest /timezone, отмена напоминаний |
| `backend/app/bot/handlers/tasks.py` | /task /tasks /today /week /goals, кнопки задач |
| `backend/app/services/openclaw_service.py` | Интеграция Gateway (контракт из раздела 1) |
| `backend/app/services/ocr_service.py` | OCR сканов PDF через vision-модель (OpenAI-совместимый API) |
| `backend/app/services/document_service.py` | Извлечение текста из PDF/DOCX/XLSX/PPTX + OCR сканов |
| `backend/app/services/usage_service.py` | Счётчики, лимиты, rate limiting, стоимость |
| `backend/app/services/subscription_service.py` | Подписки, продление, отмена, блокировка |
| `backend/app/services/memory_service.py` | История диалогов, настройки, язык, инструкции |
| `backend/app/services/media_service.py` | Хранение вложений истории чата (картинки/файлы/видео) и подписанные ссылки |
| `backend/app/services/payment_provider.py` | Абстракция PaymentProvider + заглушка |
| `backend/app/services/reminder_service.py` | CRUD напоминаний, выборка due, перенос повторяющихся, очистка |
| `backend/app/services/task_service.py` | CRUD задач, планы на день/неделю, цели, просроченные |
| `backend/app/services/digest_service.py` | Сводка использования/подписки, расписание дайджестов |
| `backend/app/services/scheduler_service.py` | Фоновый планировщик: напоминания, просроченные задачи, окончание подписки, дайджесты |
| `backend/app/models/user.py` | User, AdminUser |
| `backend/app/models/subscription.py` | Subscription, Plan |
| `backend/app/models/usage.py` | UsageRecord, UsageDaily |
| `backend/app/models/payment.py` | Payment, WebhookEvent |
| `backend/app/models/reminder.py` | Reminder, ReminderStatus |
| `backend/app/models/task.py` | Task, TaskStatus, TaskPriority |
| `backend/app/schemas/` | Pydantic-схемы API |
| `backend/app/middleware/` | Rate limit, security headers, логирование |
| `backend/app/security/` | Хеш паролей (argon2), JWT/сессии, CSRF, подпись webhook |
| `backend/app/utils/` | Хелперы (пагинация, время, разбиение сообщений, `timeparse.py`, `reminder_text.py`, `task_text.py`) |
| `backend/migrations/` | Alembic: env.py, versions/ (0001..0009) |

### admin/
| Файл | Назначение |
|---|---|
| `admin/index.html` | SPA-панель: dashboard/users/subscriptions/payments/reminders/system/settings |
| `admin/assets/css/style.css` | Стили |
| `admin/assets/js/app.js` | Логика панели (fetch API, CSRF) |

### nginx/
| Файл | Назначение |
|---|---|
| `nginx/nginx.conf` | HTTPS, reverse proxy, лимиты, security headers |

### scripts/
| Файл | Назначение |
|---|---|
| `scripts/backup.sh` | Ежедневный бэкап PG + конфиги + workspace + ротация |
| `scripts/restore.sh` | Проверяемое восстановление (БД, конфиги, workspace) |
| `scripts/healthcheck.sh` | Проверка всех сервисов |

### tests/
| Файл | Назначение |
|---|---|
| `tests/conftest.py` | Фикстуры pytest (SQLite/PG, тестовый клиент) |
| `tests/test_users.py` | Регистрация, авторизация, удаление аккаунта |
| `tests/test_subscriptions.py` | Подписки, продление, отмена, блокировка |
| `tests/test_security.py` | CSRF, подпись webhook, rate limit, path traversal |
| `tests/test_sessions.py` | Изоляция сессий, ротация key, недоверие клиентскому вводу |
| `tests/test_usage.py` | Лимиты, счётчики, повторная обработка webhook |
| `tests/test_reminders.py` | Парсинг времени, повторяющиеся напоминания, напоминания, планировщик, дайджесты, админ-API |
| `tests/test_tasks.py` | Планировщик задач: парсинг, сервис, scheduler, GDPR, admin |
| `tests/test_documents.py` | Извлечение PDF/DOCX/XLSX/PPTX, OCR сканов, ошибки парсинга |
| `tests/test_ocr.py` | OCR-сервис: успех, ошибки, таймаут, отключённое состояние |

---

## 4. Решения безопасности (обязательные)

1. Gateway и PostgreSQL/Redis не публикуются; Gateway только `127.0.0.1:18789`.
2. Токен Gateway (`OPENCLAW_GATEWAY_TOKEN`) — только в `.env` на сервере, права 600.
3. Session key выводится сервером из internal user ID; вход пользователя не участвует.
   На каждого пользователя — отдельный OpenClaw-агент (`u<uuid>`) со своим workspace
   (`workspace/users/<uuid>/`), `agentDir` и сессиями; доставка файлов ограничена
   каталогом пользователя; `tools.agentToAgent.enabled=false`,
   `tools.sessions.visibility="self"`.
4. Подписка активируется только по верифицированному webhook (подпись + идемпотентность
   по event ID), не по success URL.
5.argon2 для паролей админов; CSRF-токены; сессии админа с TTL.
6. Rate limiting: per-user (запросы/мин), per-IP (API), глобальный.
7. Файлы: проверка MIME, лимит размера, хранение вне web-root, случайные имена.
8. Логи security-событий; секреты маскируются.
9. GDPR: `/account` → экспорт и удаление всех данных пользователя (PG + сессия OpenClaw).
10. Все процессы не-root; контейнеры с `user: clawsaas`.
11. Данные агента: `AGENTS.md` + `SAFETY_DIRECTIVE` в каждом запросе запрещают
    разрушительные команды без подтверждения и защищают `.git/`, `memory/`,
    `.openclaw/`, конфиги и workspace; workspace ежедневно бэкапится
    (`workspace.tar.gz`) и восстанавливается без перезаписи существующих файлов.
    `MODEL_DISCLOSURE_DIRECTIVE` в каждом запросе и раздел в `AGENTS.md`
    запрещают агенту раскрывать модель/провайдера/версию.
    `INTERNAL_NAMES_DIRECTIVE` в каждом запросе и раздел в `AGENTS.md`
    запрещают агенту называть служебные файлы/папки workspace; бот
    редактирует утечки в тексте и не отдаёт служебные файлы как вложения.
12. План привязан к платежу (`payments.plan_code`); `plan_code` из формы/webhook
    не может повысить тариф; повторный success-event не продлевает подписку.

## 5. Реестр рисков

| Риск | Митигация |
|---|---|
| Токен Gateway = operator-доступ | Только loopback; backend — единственный клиент |
| Сессии/файлы не изолированы по умолчанию OpenClaw | Отдельный агент и workspace на пользователя; серверный ключ сессии; доставка только из каталога пользователя; тесты в `test_sessions.py`, `test_isolation.py` |
| Usage-токены недоступны | Биллинг по серверным счётчикам запросов |
| 503 при старте Gateway | Ретрай с `Retry-After`; healthcheck в manage.sh |
| Архивированная сессия (409) | Авто-ротация ключа при 409 |
| Длинный ответ AI > лимита Telegram (4096) | Разбиение сообщений |
| Агент выполняет разрушительную команду / удаляет workspace | Запрет в `AGENTS.md` + `SAFETY_DIRECTIVE` в каждом запросе; ежедневный `workspace.tar.gz` в бэкапе; restore без перезаписи |
| Подмена `plan_code` при оплате | `payments.plan_code` привязан к платежу на сервере; форма/webhook не может повысить тариф |
| Дублирование напоминаний/дайджестов при нескольких репликах бота | Планировщик запускается в одном процессе бота; при горизонтальном масштабировании нужен внешний планировщик или распределённая блокировка |
| Агент не вернул `REMINDER:`-строку | Директива добавляется только при триггере напоминания; для простых форматов есть детерминированный fallback |
| Агент не вернул `TASK:`-строки | Директива добавляется только при триггере задачи/плана; для простых форматов есть детерминированный fallback (`создай задачу ...`); при отсутствии строк задача не создаётся, пользователь может использовать `/task` |

## 6. План этапов

- ЭТАП 1 (этот документ): архитектура, контракт, реестр файлов. ✅
- ЭТАП 2: backend, модели БД, миграции, openclaw_service.
- ЭТАП 3: Telegram Bot (aiogram 3).
- ЭТАП 4: платежи и подписки (PaymentProvider + заглушка + webhook).
- ЭТАП 5: админ-панель.
- ЭТАП 6: install.sh, manage.sh, docker-compose, nginx, backup/restore.
- ЭТАП 7: тесты, безопасность, исправления.
- ЭТАП 8: README.