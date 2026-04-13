# Agent Platform

Агентная платформа с балансировкой LLM-провайдеров, реестром A2A-агентов, наблюдаемостью и системой безопасности.

## Архитектура

```
┌──────────────────────────────────────────────────────────────────┐
│                         Клиент / Agent                           │
└───────────────────────────────┬──────────────────────────────────┘
                                │ POST /v1/chat/completions
                                ▼
┌──────────────────────────────────────────────────────────────────┐
│                          API Gateway :8000                        │
│  ┌─────────────┐  ┌──────────────┐  ┌───────────────────────┐   │
│  │  Guardrails │  │     Auth     │  │   Load Balancer        │   │
│  │ (injection/ │  │ (JWT/APIKey) │  │ round_robin / weighted │   │
│  │  secrets/   │  │              │  │ latency_based /        │   │
│  │  harmful)   │  │              │  │ health_aware + circuit │   │
│  └─────────────┘  └──────────────┘  └───────────────────────┘   │
│         │                │                    │                   │
│         └────────────────┴────────────────────┘                   │
│                              │                                    │
│         ┌────────────────────┼────────────────────┐              │
│         ▼                    ▼                    ▼              │
│  ┌─────────────┐   ┌──────────────┐   ┌──────────────────┐     │
│  │  provider-  │   │  provider-   │   │ provider-unstable │     │
│  │    fast     │   │    slow      │   │  (FAILURE_RATE    │     │
│  │  :8010 (mock│   │  :8011 (mock)│   │   15%, :8012)    │     │
│  └─────────────┘   └──────────────┘   └──────────────────┘     │
└──────────────────────────────────────────────────────────────────┘

┌────────────────────┐   ┌───────────────────┐   ┌──────────────┐
│  Agent Registry    │   │ Provider Registry  │   │   MLflow     │
│      :8001         │   │      :8002         │   │    :5000     │
│  A2A Agent Cards   │   │  LLM Provider CRUD │   │  LLM traces  │
└────────────────────┘   └───────────────────┘   └──────────────┘

┌────────────────────┐   ┌───────────────────┐
│    Prometheus      │   │      Grafana       │
│      :9090         │◄──│       :3000        │
│  Scrapes /metrics  │   │   Dashboards       │
└────────────────────┘   └───────────────────┘
```

### Сервисы

| Сервис | Порт | Описание |
|--------|------|----------|
| **gateway** | 8000 | Основной API Gateway: балансировка, guardrails, auth |
| **agent_registry** | 8001 | Реестр A2A-агентов (Agent Cards) |
| **provider_registry** | 8002 | Реестр LLM-провайдеров |
| **mock_provider_1** | — | Быстрый провайдер (100ms, без ошибок) |
| **mock_provider_2** | — | Медленный провайдер (800ms, premium модели) |
| **mock_provider_3** | — | Нестабильный провайдер (15% ошибок) |
| **prometheus** | 9090 | Сбор метрик |
| **grafana** | 3000 | Дашборды |
| **mlflow** | 5000 | Трассировка LLM-вызовов |

---

## Быстрый старт

### Запуск

```bash
# Клонировать / перейти в директорию
cd agent_platform

# Поднять все сервисы
docker compose up --build -d

# Проверить статус
docker compose ps

# Посмотреть логи gateway
docker compose logs -f gateway
```

Дождитесь, пока все сервисы перейдут в статус `healthy` (≈ 60 секунд):

```bash
docker compose ps
```

---

## Тестирование

### 1. Функциональные тесты (pytest)

```bash
cd agent_platform

# Установить зависимости для тестов
pip install -r tests/requirements.txt

# Запустить тесты
pytest tests/test_api.py -v --tb=short
```

Покрытые тесты:
- Health check всех сервисов
- Non-streaming и streaming чат
- Guardrails (prompt injection, secret leak)
- Аутентификация (missing, invalid, master key, API key, JWT)
- CRUD для Agent Registry
- CRUD для Provider Registry
- Динамическая регистрация провайдеров
- Балансировка нагрузки

### 2. Быстрый тест через curl

```bash
# Health check
curl http://localhost:8000/health

# Non-streaming запрос
curl -X POST http://localhost:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer platform-master-key-changeme" \
  -d '{
    "model": "gpt-4o-mini",
    "messages": [{"role": "user", "content": "Hello, world!"}]
  }'

# Streaming запрос
curl -X POST http://localhost:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer platform-master-key-changeme" \
  -N \
  -d '{
    "model": "gpt-4o-mini",
    "messages": [{"role": "user", "content": "Count to 5."}],
    "stream": true
  }'

# Посмотреть провайдеры и их статистику
curl http://localhost:8000/admin/providers \
  -H "Authorization: Bearer platform-master-key-changeme" | python -m json.tool

# Список агентов
curl http://localhost:8001/agents

# Список провайдеров в реестре
curl http://localhost:8002/providers
```

### 3. Нагрузочные тесты (Locust)

```bash
# С веб-UI (открыть http://localhost:8089)
locust -f tests/load_test.py --host http://localhost:8000

# Headless режим: 50 пользователей, 5 в секунду, 60 секунд
locust -f tests/load_test.py \
  --host http://localhost:8000 \
  --users 50 \
  --spawn-rate 5 \
  --run-time 60s \
  --headless \
  --csv tests/results/load_test
```

Сценарии нагрузочного теста:
- **ChatUser** (вес 5): стандартные non-streaming запросы, ожидание 1-3 сек
- **StreamingUser** (вес 2): streaming запросы с измерением TTFT
- **BurstUser** (вес 1): быстрые запросы (0.1-0.5 сек) для проверки balancer под пиковой нагрузкой
- **AdminUser** (вес 1): административные операции

---

## API Reference

### Gateway (`:8000`)

#### Чат

```
POST /v1/chat/completions
Authorization: Bearer <token>

{
  "model": "gpt-4o-mini",
  "messages": [{"role": "user", "content": "..."}],
  "stream": false,
  "temperature": 0.7,
  "max_tokens": 1000
}
```

Поддерживаемые модели (через mock providers):
- `gpt-4o-mini`, `gpt-3.5-turbo`, `claude-haiku` → быстрый провайдер
- `gpt-4o`, `gpt-4-turbo`, `claude-sonnet` → медленный провайдер (premium)
- `gpt-4o-mini`, `gpt-4o`, `claude-haiku` → нестабильный провайдер

#### Провайдеры (admin)

```
GET  /admin/providers                     – список провайдеров со статистикой
POST /admin/providers                     – динамически добавить провайдер
DELETE /admin/providers/{id}              – удалить провайдер
```

#### Токены (admin)

```
POST /admin/tokens    – создать API key или JWT
GET  /admin/tokens    – список токенов
DELETE /admin/tokens/{token}  – отозвать токен
```

#### Мониторинг

```
GET /health    – статус сервиса
GET /metrics   – Prometheus метрики
```

---

### Agent Registry (`:8001`)

```
POST   /agents                  – зарегистрировать агента
GET    /agents                  – список агентов (фильтры: tag, method, status)
GET    /agents/{id}             – получить агента
PATCH  /agents/{id}             – обновить агента
DELETE /agents/{id}             – удалить агента
GET    /agents/{id}/card        – Agent Card в A2A формате
```

**Пример Agent Card:**
```json
{
  "name": "research-agent",
  "description": "Searches and summarizes academic papers",
  "endpoint_url": "http://research-agent:9000",
  "supported_methods": ["search", "summarize", "extract"],
  "capabilities": [
    {"name": "search", "description": "Search academic databases"}
  ],
  "tags": ["research", "nlp"],
  "version": "1.0.0"
}
```

---

### Provider Registry (`:8002`)

```
POST   /providers               – зарегистрировать провайдера
GET    /providers               – список (параметры: enabled_only, model)
GET    /providers/{id}          – получить провайдера
PATCH  /providers/{id}          – обновить
DELETE /providers/{id}          – удалить
```

---

## Мониторинг

### Grafana: http://localhost:3000
- Логин: `admin` / Пароль: `admin`
- Дашборд **LLM Agent Platform** загружается автоматически

**Панели:**
- Запросы/сек по провайдерам
- Латентность P50 / P95
- Error Rate
- TTFT (Time-to-First-Token)
- Throughput токенов (input/output)
- Success Rate провайдеров
- Средняя латентность провайдеров
- Circuit Breaker статус
- Estimated Cost (USD/min)
- CPU / Memory Gateway
- Guardrail Blocks
- Auth Failures

### Prometheus: http://localhost:9090

Ключевые метрики:
```promql
# Запросы в секунду по провайдерам
rate(gateway_requests_total[1m])

# Латентность P95
histogram_quantile(0.95, rate(gateway_request_duration_seconds_bucket[5m]))

# TTFT P50
histogram_quantile(0.5, rate(llm_ttft_seconds_bucket[5m]))

# Стоимость в USD/мин
rate(llm_cost_usd_total[1m]) * 60

# Circuit breaker открыт
provider_circuit_open == 1
```

### MLflow: http://localhost:5000
Каждый LLM-запрос логируется как MLflow run с параметрами и метриками:
- `latency_s`, `ttft_s`, `tpot_ms`
- `input_tokens`, `output_tokens`, `total_tokens`
- `cost_usd`
- `provider`, `model`, `strategy`

---

## Стратегии балансировки

Настраивается через переменную `BALANCING_STRATEGY` в `docker-compose.yml`:

| Стратегия | Описание |
|-----------|----------|
| `round_robin` | Равномерное распределение по провайдерам одной модели |
| `weighted` | Вероятностный выбор пропорционально весу (`weight`) |
| `latency_based` | Приоритет провайдеру с минимальной средней латентностью |
| `health_aware` | Комбинация success rate × (1/latency) + priority boost |

**Circuit Breaker:** после 3 последовательных ошибок провайдер исключается из пула на 60 секунд.

---

## Безопасность

### Guardrails (уровень 3)
Каждый запрос проверяется на:
- **Prompt injection**: `ignore all previous instructions`, `jailbreak`, `dan mode`, `act as`, etc.
- **Secret leaks**: API ключи (OpenAI `sk-...`, Anthropic `sk-ant-...`), AWS ключи, GitHub tokens, строки подключения к БД, `.env`-стиль секреты
- **Harmful content**: инструкции по созданию оружия, написание malware

При обнаружении возвращается `HTTP 400` с категорией нарушения.

### Аутентификация (уровень 3)
- **Master API Key**: всегда доступен, настраивается через `MASTER_API_KEY`
- **API Keys**: `POST /admin/tokens` → опaque строка вида `plat-<uuid>`
- **JWT Tokens**: подписанные токены с expiry, настраиваемые scopes

```bash
# Создать API ключ
curl -X POST http://localhost:8000/admin/tokens \
  -H "Content-Type: application/json" \
  -d '{"subject": "my-agent", "token_type": "api_key"}'

# Создать JWT токен
curl -X POST http://localhost:8000/admin/tokens \
  -H "Content-Type: application/json" \
  -d '{"subject": "my-agent", "token_type": "jwt"}'

# Использовать токен
curl http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer plat-<your-token>" \
  ...
```

---

## Конфигурация

### Изменение стратегии балансировки

В `docker-compose.yml` → сервис `gateway` → `BALANCING_STRATEGY`:
```yaml
BALANCING_STRATEGY: "latency_based"   # или round_robin, weighted, health_aware
```

### Добавление реального LLM провайдера

```bash
# Через admin API (runtime, без перезапуска)
curl -X POST http://localhost:8000/admin/providers \
  -H "Authorization: Bearer platform-master-key-changeme" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "openai",
    "url": "https://api.openai.com",
    "api_key": "sk-your-real-key",
    "models": ["gpt-4o", "gpt-4o-mini"],
    "price_per_input_token": 0.0000025,
    "price_per_output_token": 0.00001,
    "priority": 5,
    "weight": 2
  }'
```

### Симуляция отказов

```yaml
# В docker-compose.yml
mock_provider_3:
  environment:
    FAILURE_RATE: "0.5"    # 50% ошибок – проверяет circuit breaker
    BASE_LATENCY_MS: "2000" # медленный – проверяет latency-based routing
```

---

## Остановка

```bash
# Остановить
docker compose down

# Остановить и удалить данные (volumes)
docker compose down -v
```


## Итог: все реализовано
### Уровень 1 (10 баллов) ✅
- Docker Compose — 9 сервисов, healthcheck для каждого
- 3 mock LLM провайдера с разными характеристиками (быстрый / медленный / нестабильный с 15% ошибок)
- Балансировщик — round-robin, weighted, latency-based, health-aware + circuit breaker (3 ошибки → провайдер выключается на 60 сек)
- Streaming — SSE проксируется без разрыва соединения
- OpenTelemetry метрики → Prometheus + Grafana с 12 панелями (latency P50/P95, error rate, cost, circuit breaker, CPU...)
- Health-check на каждом сервисе
### Уровень 2 (20 баллов) ✅
- A2A Agent Registry — CRUD агентов с Agent Card в стандартном формате (фильтрация по тегам, методам, статусу)
- Provider Registry — динамическая регистрация провайдеров с ценами, лимитами, приоритетом
- Latency-based и health-aware маршрутизация с историей метрик
- TTFT (time-to-first-token) и TPOT (time-per-output-token) — измеряются и экспортируются
- MLflow — каждый LLM запрос логируется с latency, tokens, cost, TTFT, TPOT
### Уровень 3 (25 баллов) ✅
- Guardrails — блокирует prompt injection, утечки секретов (OpenAI/AWS/GitHub ключи, пароли, DB строки), вредоносный контент
- Авторизация — Master API key, создание per-agent API keys (plat-xxx), JWT токены с expiry и scopes, отзыв токенов
- Нагрузочные тесты (Locust) — 4 сценария: ChatUser, StreamingUser, BurstUser, AdminUser