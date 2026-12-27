# Журнал Sweet Soft

При запуске API через Uvicorn события приложения поступают в stdout в формате JSONL. В каждой записи есть `timestamp` (UTC), `level` и `event`.

| Событие | Дополнительные поля |
| --- | --- |
| `http_response` | Серверный `correlation_id` HTTP-запроса, `client_correlation_id` (допустимое значение входного заголовка или `null`), `job_id` (если определён), `proposal_id` (если определён для запросов анализа/решения), `method`, шаблон `route`, `http_status`, `error_code` |
| `job_started` | `correlation_id` запроса создания, `job_id`, `tool`, `status=running` |
| `job_finished` | Те же идентификаторы, `tool`, конечный `status`, `error_code` при отказе |
| `job_outcome_discarded` | Идентификаторы и сохранённый статус, когда результат Tool не удалось принять после отмены Job |
| `arena_attempt_started` / `arena_attempt_finished` | Те же идентификаторы, `tool=arena_sync`, `attempt` в пределах запроса страницы, `outcome` завершённой попытки и `http_status` при наличии HTTP-ответа |
| `analysis_proposal_created` / `analysis_proposal_returned` | `correlation_id` запроса анализа, `job_id`, `proposal_id`, `action`, `replayed` (`false` при создании, `true` при повторе) |
| `analysis_rejected` | `correlation_id` запроса анализа, `job_id`, `error_code`, `reason` |
| `analysis_decision_saved` | `correlation_id` запроса решения, `job_id`, `proposal_id`, `choice`, `replayed` |
| `analysis_decision_conflict` | `correlation_id` запроса решения, `job_id`, `proposal_id`, `error_code=decision_conflict` |

API генерирует новый UUID для каждого HTTP-запроса и возвращает его в `X-Correlation-ID` ответа. Если во входном заголовке передан допустимый клиентский ID, он сохраняется в `client_correlation_id` события `http_response` и может повторяться. Входное значение должно быть техническим идентификатором без секретов. При отсутствующем или недопустимом значении поле равно `null`. Для связывания запроса чтения с созданием и выполнением используется `job_id`. При вызове AI Arena передаётся серверный `X-Correlation-ID` запроса создания.

Фиксируются только технические поля события. В журнал не включаются заголовки авторизации, ключи идемпотентности, тело HTTP-запроса, содержимое реплеев, параметры Job, текст исключения и сырые URL. Стандартный access log Uvicorn и диагностика HTTP-клиента и SC2Reader отключены при работе сервиса.

## Проверки пунктов 7.1 и 7.2

Из корня проекта с dev-зависимостями запустите тесты.

```bash
python -m pytest tests/test_event_log.py
```

Тесты поднимают локальный fake AI Arena и временную SQLite. Проверяются JSON-события успешной и неуспешной Job, отдельные correlation ID запросов чтения, связь с попытками внешнего вызова, передача ID адаптеру и отсутствие искусственного секрета в журнале. При отказах fake с HTTP 500 ожидаются три попытки и `job_finished` с `status=failed` и `error_code=external_unavailable`.

Дополнительно при локальном запуске Uvicorn с fake проверены три ответа 500 и конечный статус Job. Для запроса создания и двух последующих запросов чтения был передан один входной ID `same-id`. В фактической выгрузке stdout у этих запросов три разных UUID, а у фоновых событий UUID запроса создания.

```jsonl
{"timestamp": "2026-12-19T14:15:32.189071+00:00", "level": "INFO", "event": "http_response", "correlation_id": "9c30ec04-70d0-4bbb-a3e2-12777fca268a", "client_correlation_id": "same-id", "job_id": "a317ed6f-3efb-4a2b-9005-95f9889ca0de", "method": "POST", "route": "/runs", "http_status": 201, "error_code": null}
{"timestamp": "2026-12-19T14:15:32.196737+00:00", "level": "INFO", "event": "job_started", "job_id": "a317ed6f-3efb-4a2b-9005-95f9889ca0de", "tool": "arena_sync", "correlation_id": "9c30ec04-70d0-4bbb-a3e2-12777fca268a", "status": "running"}
{"timestamp": "2026-12-19T14:15:32.286130+00:00", "level": "ERROR", "event": "job_finished", "job_id": "a317ed6f-3efb-4a2b-9005-95f9889ca0de", "tool": "arena_sync", "correlation_id": "9c30ec04-70d0-4bbb-a3e2-12777fca268a", "status": "failed", "error_code": "external_unavailable"}
{"timestamp": "2026-12-19T14:15:32.316159+00:00", "level": "INFO", "event": "http_response", "correlation_id": "69d99da3-7e7c-4766-8168-18471eac0db9", "client_correlation_id": "same-id", "job_id": "a317ed6f-3efb-4a2b-9005-95f9889ca0de", "method": "GET", "route": "/runs/{run_id}", "http_status": 200, "error_code": null}
{"timestamp": "2026-12-19T14:15:32.319659+00:00", "level": "INFO", "event": "http_response", "correlation_id": "dceb85b7-1024-4aeb-a728-5cb827454572", "client_correlation_id": "same-id", "job_id": "a317ed6f-3efb-4a2b-9005-95f9889ca0de", "method": "GET", "route": "/runs/{run_id}", "http_status": 200, "error_code": null}
```
