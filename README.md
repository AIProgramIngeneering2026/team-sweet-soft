# Sweet Soft: сервис прогона матчей для бота StarCraft II
 
Сервис принимает задание на прогон (серия реплеев, сравнение версий бота, выгрузка результатов ладдера AI Arena), выполняет его и хранит результаты. Он отвечает на вопрос «новая версия бота лучше предыдущей?» по цифрам.

## Какую проблему решает и для кого
 
Мы пишем бота для StarCraft II. Чтобы понять, стал ли он лучше, его приходится гонять сериями матчей и сравнивать версии вручную: собирать реплеи, считать победы по картам и соперникам, переносить цифры в таблицу, отдельно заходить за результатами ладдера на AI Arena.
 
Сервис автоматизирует эту рутину. Пользователь это разработчик бота: он ставит задание на прогон, а сервис выполняет его, сохраняет результат и историю и дает посмотреть итог через HTTP API.

## Что входит в систему
 
- HTTP API (FastAPI, OpenAPI 3) для создания, просмотра и отмены прогонов.
- Исполнители с общим контрактом `validate(params)` и `run(params) -> ToolResult`:
  - `replay_stats` разбирает реплеи;
  - `series_summary` считает процент побед по серии;
  - `ab_compare` сравнивает две серии, то есть две версии бота;
  - `arena_sync` забирает результаты ладдера с AI Arena;
  - `local_match` запускает матчи против встроенного ИИ (по желанию, отдельный профиль).
- Хранилище прогонов, истории переходов, результатов и данных о реплеях. Для прогонов можно использовать SQLite или PostgreSQL. Схема управляется миграциями Alembic.
- Адаптер API AI Arena и fake-сервер AI Arena для тестов.
- Запуск одной командой через Docker Compose.

## Что в систему не входит
 
- **Сам бот.** Для сервиса бот это просто zip-архив. Сервис не содержит логики бота, не обучает и не улучшает его.
- **Клиент StarCraft II.** Для работы сервиса он не нужен. Только `local_match` требует клиента, поэтому вынесен в отдельный профиль Compose и по умолчанию выключен.
- **Сама AI Arena.** Сервис только забирает с нее результаты через адаптер.

## Как это работает
 
Единица работы это прогон (Job, в API `/runs`). Он проходит состояния `created → queued → running → done / partial / failed / cancelled`. Разрешенные переходы и правила отмены описаны в [docs/requirements.md](docs/requirements.md#жизненный-цикл-job).
 
API:
 
| Метод | Назначение |
| --- | --- |
| `POST /runs` | создать прогон (идемпотентно по заголовку `Idempotency-Key`) |
| `GET /runs/{id}` | статус, результат и история переходов |
| `GET /runs` | список прогонов |
| `POST /runs/{id}/cancel` | отменить прогон |
| `POST /runs/{id}/analysis` | запросить анализ завершённого `arena_sync` (mock-агент) |
| `GET /runs/{id}/analysis` | получить предложение и решение оператора |
| `POST /runs/{id}/analysis/{proposal_id}/decision` | принять или отклонить предложение с комментарием |
| `GET /tools` | список доступных исполнителей |
| `GET /health/live` | отвечает ли HTTP-приложение (liveness) |
| `GET /health/ready` | готово ли приложение принимать Job (readiness) |
| `GET /health` | прежний адрес проверки готовности |
 
Все ошибки приходят в одном формате: `{"error": {"code", "message", "correlation_id"}}`.

Полный контракт API: [docs/api/openapi.yaml](docs/api/openapi.yaml). Как работает повторный запрос с `Idempotency-Key`: [ADR-0002](docs/adr/0002-idempotency-key.md).

## Запуск из чистого клона

Из корня репозитория запустите Docker Compose v2 с поддержкой `--wait`. Достаточно настроек по умолчанию, без файла `.env`, токена AI Arena и клиента StarCraft II.

```bash
docker compose up --build --wait
```

Compose запускает PostgreSQL 16 и локальный fake AI Arena. После их готовности контейнер API применяет миграции Alembic и запускает Uvicorn с одним worker. Команда ждет успешного ответа `/health/ready`. Для проверки выполните

```bash
curl -fsS http://127.0.0.1:8000/health/ready
```

Ожидается HTTP 200 и `{"status":"ok","checks":{"db":"ok"}}`. При ошибке запуска посмотрите `docker compose logs api db fake-arena`.

Для локальной разработки PostgreSQL использует `trust` во внутренней сети `database`, доступной контейнерам API и тестов. На хост опубликован только API на loopback. Порт меняется через `SWEETSOFT_PORT`. В [примере конфигурации](.env.example) также указаны таймауты и статус fake. По умолчанию fake возвращает один завершённый матч с ID 101.

Полный набор тестов, включая PostgreSQL во временных схемах, запускается отдельной командой.

```bash
docker compose run --build --rm tests
```

Остановить сервисы и сохранить данные PostgreSQL в томе `pgdata` можно командой `docker compose down`.

### Как воспроизвести отказ AI Arena

Задайте `FAKE_ARENA_STATUS=500` в `.env` и повторите `docker compose up --build --wait`. При доступной БД `/health` по-прежнему вернёт HTTP 200. Чтобы вызвать отказ, выполните в Bash команду ниже. Она создаёт Job через `POST /runs` и опрашивает адрес из `Location` до завершения.

```bash
docker compose exec -T api python - <<'PY'
import time
import httpx

with httpx.Client(base_url="http://127.0.0.1:8000") as client:
    created = client.post("/runs", json={"tool": "arena_sync", "params": {"bot_id": 1234}})
    created.raise_for_status()
    location = created.headers["Location"]
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        job = client.get(location).raise_for_status().json()
        if job["status"] not in {"created", "queued", "running"}:
            break
        time.sleep(0.5)
    else:
        raise SystemExit(f"Job {location} не завершилась за 40 с")
    print(location, job["status"], job["error_code"])
    if job["status"] != "failed" or job["error_code"] != "external_unavailable":
        raise SystemExit("Ожидался отказ AI Arena")
PY
```

Ожидаемый вывод — `/runs/<id> failed external_unavailable`. В `docker compose logs api` найдите по этому ID три события `arena_attempt_finished` с HTTP 500 и итоговое `job_finished`. Для возврата к успешным ответам задайте `FAKE_ARENA_STATUS=200` и повторите команду запуска. [Разбор отказа по журналу](docs/arena-failure.md).

## Хранилище прогонов

По умолчанию используется файл SQLite `sweetsoft.sqlite3`. Путь к файлу можно задать через `SWEETSOFT_DB_PATH`. Для PostgreSQL создайте базу и задайте `SWEETSOFT_DATABASE_URL`, например `postgresql://sweetsoft@localhost:5432/sweetsoft`. Alembic и HTTP-приложение выбирают базу по одной конфигурации. Пример переменных есть в [`.env.example`](.env.example).

После установки зависимостей примените миграции и запустите приложение из корня проекта.

```bash
python -m alembic upgrade head
python -m uvicorn sweetsoft.api:app
```

API по умолчанию доступен на `http://127.0.0.1:8000`. `GET /tools` показывает зарегистрированные исполнители. При локальном запуске доступны `series_summary` и `ab_compare`. `POST /runs` возвращает `201` со статусом `queued` и заголовком `Location`. По этому адресу можно опрашивать статус до завершения и получить `result`. Диспетчер очереди работает в процессе FastAPI, поэтому запускайте Uvicorn с одним worker.

`SQLiteJobStore` и `PostgreSQLJobStore` реализуют `JobStore`. Оба записывают состояние, результат или ошибку и историю одной транзакцией. Для модульных тестов доступен `InMemoryJobStore`.

### Проверки состояния

`GET /health/live` возвращает `200 {"status":"ok"}`, пока HTTP-приложение отвечает. Проверка не обращается к БД и AI Arena.

`GET /health/ready` и прежний `GET /health` сверяют ревизии Alembic и читают таблицы `jobs`, `job_transitions`, `arena_matches`, `analysis_proposals` и `analysis_decisions`. При успехе ответ содержит `200 {"status":"ok","checks":{"db":"ok"}}`. При недоступной БД, отсутствии таблицы или неверной ревизии ответ содержит `503` и код `service_unavailable`. AI Arena нужна только для отдельных прогонов, поэтому ее отказ не меняет готовность сервиса.

Для проверки используйте отдельное тестовое окружение Compose без активных заданий. Команды ниже останавливают только тестовую БД. Сравните идентификатор и время запуска API до и после проверки.

```bash
docker inspect -f '{{.Id}} {{.State.StartedAt}}' "$(docker compose ps -q api)"
curl -i http://127.0.0.1:8000/health/live
curl -i http://127.0.0.1:8000/health/ready
docker compose stop db
curl -i http://127.0.0.1:8000/health/live
curl -i http://127.0.0.1:8000/health/ready
docker compose up --wait --no-recreate db
curl -i http://127.0.0.1:8000/health/live
curl -i http://127.0.0.1:8000/health/ready
docker inspect -f '{{.Id}} {{.State.StartedAt}}' "$(docker compose ps -q api)"
```

Для liveness ожидаются три ответа 200. Для readiness ожидаются 200, 503 и снова 200 без перезапуска API.

### Перенос тестовой Job из SQLite в PostgreSQL

После запуска Compose выполните из корня проекта в Bash.

```bash
job_id=$(docker compose exec -T api python -m sweetsoft.demo_transfer)
curl -fsS "http://127.0.0.1:8000/runs/$job_id"
```

В PowerShell первая команда имеет вид `$job_id = docker compose exec -T api python -m sweetsoft.demo_transfer`, для HTTP-запроса используйте `curl.exe`.

При запуске без Docker задайте `SWEETSOFT_DATABASE_URL` для тестовой PostgreSQL, примените миграции и запустите API по инструкции выше. В другом терминале с тем же адресом БД выполните `python -m sweetsoft.demo_transfer` и подставьте полученный UUID в `GET /runs/{id}`.

Команда создает временную SQLite со схемой Alembic и синтетической завершенной Job `arena_sync` для бота 1234. Затем повторно открывает SQLite, читает Job по UUID и сохраняет ее вместе с историей в PostgreSQL. После сверки всех полей команда выводит UUID. Исходная временная база удаляется, запись в PostgreSQL остается. Каждый запуск создает новую тестовую Job без обращения к AI Arena.

Ожидается HTTP 200 с тем же UUID, статусом `done`, значениями `fetched=0`, `new_matches=0` и историей `created → queued → running → done`. [Интеграционный тест](tests/test_postgresql_job_store.py) также проверяет, что повторный перенос того же UUID не перезаписывает данные.

### Анализ завершённых прогонов `arena_sync` (Практика 8)

План и контракт описаны в [docs/p8-plan.md](docs/p8-plan.md) и [docs/p8-contract.md](docs/p8-contract.md). Mock-агент (`MockArenaAnalysisTool`) работает локально без LLM, внешних API и ключей. Настройки таймаута и конкурентности задаются через `SWEETSOFT_ANALYSIS_TIMEOUT` и `SWEETSOFT_ANALYSIS_MAX_CONCURRENCY` (примеры в [`.env.example`](.env.example)).

Запустите сервис из чистого клона через Docker Compose (внутри уже подняты PostgreSQL и локальный `fake-arena`, поэтому работают и `POST /runs`, и `demo_transfer`):

```bash
# 1. Поднять стек и дождаться готовности /health/ready
docker compose up --build --wait

# 2. Создать завершённый тестовый Job без обращения к AI Arena
#    (demo_transfer работает только с PostgreSQL, не с SQLite)
run_id=$(docker compose exec -T api python -m sweetsoft.demo_transfer)

# 3. Запросить анализ (возвращает предложение со статусом pending_operator)
curl -fsS -X POST "http://127.0.0.1:8000/runs/$run_id/analysis"

# 4. Прочитать предложение (обычный GET анализ не запускает)
curl -fsS "http://127.0.0.1:8000/runs/$run_id/analysis"

# 5. Подставьте proposal_id из шага 3 и зафиксируйте решение оператора
proposal_id="<proposal_id>"
curl -fsS -X POST "http://127.0.0.1:8000/runs/$run_id/analysis/$proposal_id/decision" \
  -H "Content-Type: application/json" \
  -d '{"choice":"accept","comment":"Сверю выборку матчей вручную"}'

# 6. Проверить сохранённые decision/decided_at и неизменность исходного Job
curl -fsS "http://127.0.0.1:8000/runs/$run_id/analysis"
curl -fsS "http://127.0.0.1:8000/runs/$run_id"
```

Для локального запуска без Docker на SQLite (`alembic upgrade head` и `uvicorn sweetsoft.api:app`) не используйте `demo_transfer` (она требует PostgreSQL), а для `arena_sync` задайте `SWEETSOFT_ARENA_BASE_URL` на локальный fake-сервер, иначе запрос уйдёт на `https://aiarena.net`.

Принятие фиксирует только согласие оператора. Исходный `GET /runs/$run_id` не меняется, повторный запуск `arena_sync` не выполняется.

В журнале (`docker compose logs api`) запрос анализа и решение оператора имеют разные `correlation_id`, но общие `job_id` и `proposal_id` (события `analysis_proposal_created`, `analysis_proposal_returned`, `analysis_decision_saved`, при отказе — `analysis_rejected` с полем `reason`, при конфликте — `analysis_decision_conflict`, подробнее в [docs/logging.md](docs/logging.md)). Секреты и текст комментария оператора в журнал не пишутся.

Для запуска только тестов практики 8:

```bash
python -m pytest tests/test_analysis_models.py tests/test_analysis_mock.py tests/test_analysis_api.py
```

## Запуск тестов

Нужен Python 3.10 или новее. Один раз ставим зависимости, потом запускаем тесты одной командой:

```bash
make install
make test
```

Если `make` нет (например, на Windows без Git Bash), то же самое без него:

```bash
python -m pip install -e ".[dev]"
python -m pytest
```

Ядро лежит в `src/sweetsoft/core`, тесты в `tests`. Интеграционные тесты применяют миграции к временной базе SQLite. Чтобы включить проверки PostgreSQL, перед запуском тестов задайте `SWEETSOFT_TEST_POSTGRES_URL` с URL тестовой базы. Пользователю этой базы понадобится право создавать схемы. Тесты создают отдельную временную схему и удаляют её после проверки.

### Тесты интеграции с AI Arena

После установки dev-зависимостей запустите из корня проекта:

```bash
python -m pytest tests/test_arena_sync.py
```

Тесты запускают локальный fake HTTP-сервиса и временную SQLite. Токен AI Arena не нужен. Команда также запускается в GitHub Actions. Настройки таймаутов и правила повторов описаны в [контракте ответа AI Arena](docs/arena-response.md#таймауты-и-повторы).

## Покрытие кода

После установки dev-зависимостей запустите `make coverage`. На Windows без `make` выполните те же две команды из корня проекта.

```bash
python -m pytest --cov
python -m coverage report --fail-under=100 src/sweetsoft/core/job.py src/sweetsoft/core/dispatcher.py
```

Настройки coverage.py в `pyproject.toml` включают покрытие ветвей и задают порог 85% по `sweetsoft.core`. Второй отчёт отдельно проверяет порог 100% для `job.py` и `dispatcher.py`.

Проверка GitHub Actions `core-coverage` запускает `make coverage` для каждого PR, на `main` и в очереди слияния. В CI тесты PostgreSQL используют отдельную временную БД. Чтобы падение проверки блокировало слияние в `main`, администратор репозитория должен добавить `core-coverage` в обязательные статус-проверки этой ветки.
