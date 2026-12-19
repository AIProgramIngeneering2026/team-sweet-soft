# Отказ AI Arena при синхронизации матчей

## Воспроизведение

После [установки dev-зависимостей](../README.md#запуск-тестов) выполните из корня проекта

```bash
python -m pytest -s "tests/test_arena_sync.py::test_arena_sync_stops_after_retry_budget[http-500]"
```

Тест создаёт временную SQLite, применяет миграции и запускает [HTTP fake](../tests/fake_arena.py), который на каждый запрос матчей отвечает HTTP 500. Через `POST /runs` создаётся Job `arena_sync` для бота 1234. Тест опрашивает адрес из `Location`, проверяет число запросов к fake, статус Job, код ошибки, отсутствие результата и пустую таблицу матчей. Флаг `-s` выводит события в терминал.

## События одного запуска

Выборка из stdout по `job_id`. Оставлены создание, начало Job, ответы на три попытки, итог и последнее чтение состояния. При новом запуске идентификаторы и время изменятся.

```jsonl
{"timestamp":"2026-12-19T14:13:05.880514+00:00","level":"INFO","event":"http_response","correlation_id":"071d1a16-8c2d-4cbc-8696-70f6aa9742e7","job_id":"f6f1d332-1cd6-4aa7-9067-436f6175db12","method":"POST","route":"/runs","http_status":201,"error_code":null}
{"timestamp":"2026-12-19T14:13:05.901642+00:00","level":"INFO","event":"job_started","job_id":"f6f1d332-1cd6-4aa7-9067-436f6175db12","tool":"arena_sync","correlation_id":"071d1a16-8c2d-4cbc-8696-70f6aa9742e7","status":"running"}
{"timestamp":"2026-12-19T14:13:05.980084+00:00","level":"WARNING","event":"arena_attempt_finished","job_id":"f6f1d332-1cd6-4aa7-9067-436f6175db12","correlation_id":"071d1a16-8c2d-4cbc-8696-70f6aa9742e7","tool":"arena_sync","attempt":1,"outcome":"response","http_status":500}
{"timestamp":"2026-12-19T14:13:05.991591+00:00","level":"WARNING","event":"arena_attempt_finished","job_id":"f6f1d332-1cd6-4aa7-9067-436f6175db12","correlation_id":"071d1a16-8c2d-4cbc-8696-70f6aa9742e7","tool":"arena_sync","attempt":2,"outcome":"response","http_status":500}
{"timestamp":"2026-12-19T14:13:06.006268+00:00","level":"WARNING","event":"arena_attempt_finished","job_id":"f6f1d332-1cd6-4aa7-9067-436f6175db12","correlation_id":"071d1a16-8c2d-4cbc-8696-70f6aa9742e7","tool":"arena_sync","attempt":3,"outcome":"response","http_status":500}
{"timestamp":"2026-12-19T14:13:06.019451+00:00","level":"ERROR","event":"job_finished","job_id":"f6f1d332-1cd6-4aa7-9067-436f6175db12","tool":"arena_sync","correlation_id":"071d1a16-8c2d-4cbc-8696-70f6aa9742e7","status":"failed","error_code":"external_unavailable"}
{"timestamp":"2026-12-19T14:13:06.028432+00:00","level":"INFO","event":"http_response","correlation_id":"de399450-0502-4e13-ac90-cf2c56e9c5d6","job_id":"f6f1d332-1cd6-4aa7-9067-436f6175db12","method":"GET","route":"/runs/{run_id}","http_status":200,"error_code":null}
```

## Что подтверждает журнал

API принял запрос с HTTP 201. Диспетчер начал выполнение, адаптер получил три ответа HTTP 500 и исчерпал [лимит попыток](arena-response.md#таймауты-и-повторы). Итог Job — `failed` с кодом `external_unavailable`. Эти события объединяет `correlation_id` запроса создания. У последующего GET свой `correlation_id` и тот же `job_id`. HTTP 200 означает успешное чтение состояния. Сведения о результате и строках в БД подтверждают отдельные проверки теста.

## Гипотеза и проверка

В этом эксперименте статус 500 задан в fake. При таком же наборе событий в рабочем окружении возможны сбой обработчика матчей или ошибка на промежуточном шлюзе. По журналу клиента нельзя установить, какой компонент сформировал ответ и дошёл ли запрос до обработчика. Для проверки нужны журналы шлюза и провайдера за тот же интервал UTC. По переданному `X-Correlation-ID` запроса создания можно найти обращения, сопоставить статусы шлюза и upstream и проверить наличие исключения в обработчике.
