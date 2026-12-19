# Журнал Sweet Soft

При запуске API через Uvicorn события приложения поступают в stdout в формате JSONL. В каждой записи есть `timestamp` (UTC), `level` и `event`.

| Событие | Дополнительные поля |
| --- | --- |
| `http_response` | `correlation_id` HTTP-запроса, `job_id` (если определён), `method`, шаблон `route`, `http_status`, `error_code` |
| `job_started` | `correlation_id` запроса создания, `job_id`, `tool`, `status=running` |
| `job_finished` | Те же идентификаторы, `tool`, конечный `status`, `error_code` при отказе |
| `job_outcome_discarded` | Идентификаторы и сохранённый статус, когда результат Tool не удалось принять после отмены Job |
| `arena_attempt_started` / `arena_attempt_finished` | Те же идентификаторы, `tool=arena_sync`, `attempt` в пределах запроса страницы, `outcome` завершённой попытки и `http_status` при наличии HTTP-ответа |

API возвращает клиенту `X-Correlation-ID`, генерируя новый UUID для каждого запроса без допустимого входного ID. Если клиент задаёт ID сам, он должен использовать новый идентификатор для каждого отдельного запроса. Для связывания запроса чтения с созданием и выполнением используется `job_id`. При вызове AI Arena передаётся `X-Correlation-ID` запроса создания.

Фиксируются только технические поля события. В журнал не включаются заголовки авторизации, ключи идемпотентности, тело HTTP-запроса, содержимое реплеев, параметры Job, текст исключения и сырые URL. Стандартный access log Uvicorn и диагностика HTTP-клиента и SC2Reader отключены при работе сервиса.

## Проверки пунктов 7.1 и 7.2

Из корня проекта с dev-зависимостями запустите тесты.

```bash
python -m pytest tests/test_event_log.py
```

Тесты поднимают локальный fake AI Arena и временную SQLite. Проверяются JSON-события успешной и неуспешной Job, отдельные correlation ID запросов чтения, связь с попытками внешнего вызова, передача ID адаптеру и отсутствие искусственного секрета в журнале. При отказах fake с HTTP 500 ожидаются три попытки и `job_finished` с `status=failed` и `error_code=external_unavailable`.

Дополнительно при локальном запуске Uvicorn с fake проверены три ответа 500 и конечный статус Job. Ниже три строки из фактической выгрузки stdout.

```jsonl
{"timestamp": "2026-12-19T13:45:41.614532+00:00", "level": "INFO", "event": "http_response", "correlation_id": "smoke-create", "job_id": "60df9554-b455-4419-90b5-876ef4738fc3", "method": "POST", "route": "/runs", "http_status": 201, "error_code": null}
{"timestamp": "2026-12-19T13:45:41.622031+00:00", "level": "INFO", "event": "job_started", "job_id": "60df9554-b455-4419-90b5-876ef4738fc3", "tool": "arena_sync", "correlation_id": "smoke-create", "status": "running"}
{"timestamp": "2026-12-19T13:45:41.703731+00:00", "level": "ERROR", "event": "job_finished", "job_id": "60df9554-b455-4419-90b5-876ef4738fc3", "tool": "arena_sync", "correlation_id": "smoke-create", "status": "failed", "error_code": "external_unavailable"}
```
