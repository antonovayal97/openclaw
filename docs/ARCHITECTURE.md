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
- `user` = `clawsaas-u<UUID>` где UUID — внутренний user ID из PostgreSQL.
- Значение `user` формируется ТОЛЬКО сервером из аутентифицированного internal user ID.
- Пользовательский ввод НИКОГДА не попадает в `user` / `x-openclaw-session-key`.
- Сброс сессии = ротация session key (новый `user`-алиас `clawsaas-u<UUID>-r<N>`),
  старая сессия остаётся в хранилище Gateway но недостижима. Это единственный
  документированный способ без выдуманных API.
- Документация multi-user прямо гласит: session ownership — не граница безопасности.
  Граница безопасности — наш backend: токен Gateway имеет уровень operator и хранится
  только в server-side окружении; Gateway слушает только loopback.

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
    OC --> S1[Session user-1]
    OC --> S2[Session user-2]
    OC --> S3[Session user-3]
    OC --> LLM[AI Provider API]
    NG[Nginx HTTPS] --> API
    NG --> ADM[Admin Panel /admin]
    PAY[Payment Webhook] --> API
```

Поток сообщения пользователя:
1. Telegram → aiogram handler → проверка подписки и лимитов (PostgreSQL/Redis).
2. Backend → `POST http://127.0.0.1:18789/v1/chat/completions` с Bearer-токеном Gateway,
   `model: "openclaw/default"`, `user: "clawsaas-u<uuid>"`, текст/изображения.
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
| `backend/app/services/openclaw_service.py` | Интеграция Gateway (контракт из раздела 1) |
| `backend/app/services/usage_service.py` | Счётчики, лимиты, rate limiting, стоимость |
| `backend/app/services/subscription_service.py` | Подписки, продление, отмена, блокировка |
| `backend/app/services/memory_service.py` | История диалогов, настройки, язык, инструкции |
| `backend/app/services/payment_provider.py` | Абстракция PaymentProvider + заглушка |
| `backend/app/models/user.py` | User, AdminUser |
| `backend/app/models/subscription.py` | Subscription, Plan |
| `backend/app/models/usage.py` | UsageRecord, UsageDaily |
| `backend/app/models/payment.py` | Payment, WebhookEvent |
| `backend/app/schemas/` | Pydantic-схемы API |
| `backend/app/middleware/` | Rate limit, security headers, логирование |
| `backend/app/security/` | Хеш паролей (argon2), JWT/сессии, CSRF, подпись webhook |
| `backend/app/utils/` | Хелперы (пагинация, время, разбиение сообщений) |
| `backend/migrations/` | Alembic: env.py, versions/ |

### admin/
| Файл | Назначение |
|---|---|
| `admin/index.html` | SPA-панель: dashboard/users/subscriptions/system/settings |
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

---

## 4. Решения безопасности (обязательные)

1. Gateway и PostgreSQL/Redis не публикуются; Gateway только `127.0.0.1:18789`.
2. Токен Gateway (`OPENCLAW_GATEWAY_TOKEN`) — только в `.env` на сервере, права 600.
3. Session key выводится сервером из internal user ID; вход пользователя не участвует.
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
12. План привязан к платежу (`payments.plan_code`); `plan_code` из формы/webhook
    не может повысить тариф; повторный success-event не продлевает подписку.

## 5. Реестр рисков

| Риск | Митигация |
|---|---|
| Токен Gateway = operator-доступ | Только loopback; backend — единственный клиент |
| Сессии не изолированы по умолчанию OpenClaw | Ключ сессии серверный; тесты изоляции в `test_sessions.py` |
| Usage-токены недоступны | Биллинг по серверным счётчикам запросов |
| 503 при старте Gateway | Ретрай с `Retry-After`; healthcheck в manage.sh |
| Архивированная сессия (409) | Авто-ротация ключа при 409 |
| Длинный ответ AI > лимита Telegram (4096) | Разбиение сообщений |
| Агент выполняет разрушительную команду / удаляет workspace | Запрет в `AGENTS.md` + `SAFETY_DIRECTIVE` в каждом запросе; ежедневный `workspace.tar.gz` в бэкапе; restore без перезаписи |
| Подмена `plan_code` при оплате | `payments.plan_code` привязан к платежу на сервере; форма/webhook не может повысить тариф |

## 6. План этапов

- ЭТАП 1 (этот документ): архитектура, контракт, реестр файлов. ✅
- ЭТАП 2: backend, модели БД, миграции, openclaw_service.
- ЭТАП 3: Telegram Bot (aiogram 3).
- ЭТАП 4: платежи и подписки (PaymentProvider + заглушка + webhook).
- ЭТАП 5: админ-панель.
- ЭТАП 6: install.sh, manage.sh, docker-compose, nginx, backup/restore.
- ЭТАП 7: тесты, безопасность, исправления.
- ЭТАП 8: README.