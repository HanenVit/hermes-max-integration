# Предупреждение о чужой webhook-подписке — Micro-Spec

[English version](20261213-webhook-foreign-subscriptions.md)

Источник: сообщение оператора 2026-12-10 — у бота, чей временный туннель давно заменили, старая подписка всё ещё оставалась в `GET /subscriptions`, причём её хост уже не резолвился. База: `7e8d11ff72d34678c208073667022d6caf4d59b0`.

## Область и контракты

Webhook startup уже регистрирует собственный URL адаптера. MAX хранит *список* подписок бота, поэтому регистрация нового URL не удаляет старую запись, а запись с переставшим отвечать endpoint может оставаться зарегистрированной. Это изменение делает каждую чужую подписку видимой один раз за webhook-start. Ничего не удаляется: удаление подписки — внешнее изменение состояния и остаётся явным решением оператора. Это сознательно отличается от long-polling startup, который найденные подписки удаляет: polling и webhook-доставка взаимоисключающи, и оставшаяся подписка заглушает polling.

| ID | Условие | Наблюдаемый результат | Приёмка | Реализация | Проверка |
|---|---|---|---|---|---|
| MS-WH-FOREIGN-001 | Webhook start, в списке есть запись с URL, отличным от настроенного | Один WARNING на каждую чужую запись с её URL и временем создания | `tests/test_webhook_foreign_subscriptions.py::test_foreign_subscription_is_reported_and_kept` | `WebhookMixin._warn_foreign_subscriptions`, планирование из `_start_webhook` | 29 passed |
| MS-WH-FOREIGN-002 | Webhook start, в списке только собственный URL адаптера | Предупреждения нет | `test_own_subscription_only_is_silent` | то же | 29 passed |
| MS-WH-FOREIGN-003 | Любой webhook start | Webhook startup не отправляет `DELETE /subscriptions` | `assert not [c for c in calls if c[0] == "DELETE"]` в каждом тесте нового файла | только чтение `GET /subscriptions` | 29 passed |
| MS-WH-FOREIGN-004 | Запрос списка падает, отвечает не 200, не-JSON, телом не-списком, некорректными записями или транспортной ошибкой | Startup всё равно успешен и остаётся ready; диагностика не фатальна | `test_unusable_list_never_breaks_startup` (5 случаев) | `except Exception` → `logger.debug` | 29 passed |
| MS-WH-FOREIGN-005 | Чужая запись без пригодного значения `time` | Запись всё равно сообщается; время создания выводится как `unknown` | `test_entry_without_time_is_still_reported`, `test_unusable_time_never_breaks_startup` | `_format_subscription_time` | 29 passed |
| MS-WH-FOREIGN-006 | Чужая запись, URL которой содержит userinfo, query или fragment | В лог попадают схема, хост (IPv6 — в квадратных скобках), порт и путь; userinfo, query и fragment удаляются. Сам путь не маскируется, поэтому секрет, зашитый в путь, всё равно попадёт в лог — не держите секреты в пути webhook. Исходное значение используется только для сравнения «своя/чужая» | `test_foreign_url_is_logged_without_userinfo_query_or_fragment`, `test_safe_subscription_url_drops_userinfo_query_and_fragment` | `_safe_subscription_url` | 29 passed |
| MS-WH-FOREIGN-007 | Любой сбой внутри диагностики, включая исключение при разборе значения | Исключение никогда не выходит в `_start_webhook`; в лог пишется только его тип, не текст | `test_format_subscription_time_never_raises`, `test_unusable_list_never_breaks_startup` | всё тело внутри `try`, `except Exception` пишет `type(exc).__name__` | 29 passed |
| MS-WH-FOREIGN-008 | Список подписок отвечает медленно | `_start_webhook()` возвращается, и адаптер готов, не дожидаясь проверки; проверка завершается в отслеживаемой фоновой задаче и отменяется при shutdown | `test_check_never_delays_readiness` | `asyncio.create_task` после `_mark_connected()`, регистрация в `_background_tasks`, `asyncio.timeout(5.0)` | 29 passed |
| MS-WH-FOREIGN-009 | Webhook start с несколькими чужими записями | Ровно один `GET /subscriptions` и ровно один WARNING на каждую чужую запись | `test_every_foreign_entry_gets_its_own_warning`, проверка GET в `test_foreign_subscription_is_reported_and_kept` | одно чтение, один проход по списку | 29 passed |

## Доказательства и передача

Проверка выполняется после успешного `POST /subscriptions` и один раз читает `GET /subscriptions` в фоновой задаче, которая стартует только после `_mark_connected()`. Официальная схема `Subscription` объявляет `url` и `time` (Unix-миллисекунды); `time` выводится в UTC ISO-8601, а отсутствующее или непригодное значение — как `unknown`, потому что живой ответ 2026-12-10 содержал `url` и `update_types` без `time`. URL в логе выводится через `_safe_subscription_url`, которая оставляет схему, хост, порт и путь и отбрасывает userinfo, query и fragment, как требует `docs/security.md` для URL в логах; неразбираемое значение даёт `[invalid-url]`.

Обработка сбоев намеренно узкая: ответы не 200, не-JSON тела, отсутствующее или не-список поле `subscriptions` и транспортные ошибки пишутся на уровне debug — только тип исключения, никогда его текст — и никогда не влияют на readiness. Записи, которые не являются dict или не содержат URL, пропускаются **молча**, без строки в логе.

База и кандидат запускались в одном изолированном окружении на одном интерпретаторе и на одном Core checkout `2e0157dd930767521e3f9ed1a7f61a7b59a0576d`: база `19 failed, 1499 passed` (1518 всего), кандидат `18 failed, 1529 passed` (1547 всего), то есть ровно 29 тестов, которые добавляет этот файл. Единственный node ID, который расходится между полными прогонами (`test_session_routing_diagnostics.py::test_installed_profile_cli_matrix`; в более раннем прогоне менялся `test_host_target_refs.py::test_scoped_destination_through_core_cli`), проходит изолированно на **обоих** деревьях, значит разница — флейк окружения, а не регрессия. `tests/test_core_send_router.py` исключён из обоих прогонов, потому что в этом локальном окружении он обрывает процесс pytest и на нетронутой базе; из-за этого исключения собирается 1563 теста, а выполняется 1547.

Для этого изменения не выполнялись живой вызов MAX, перезапуск gateway и установка в работающий gateway. Exact-head CI на поддерживаемых версиях остаётся проверкой совместимости.
