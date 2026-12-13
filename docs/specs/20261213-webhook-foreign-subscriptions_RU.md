# Предупреждение о чужой webhook-подписке — Micro-Spec

[English version](20261213-webhook-foreign-subscriptions.md)

Источник: сообщение оператора 2026-12-10 — у бота, чей временный туннель давно заменили, старая подписка всё ещё оставалась в `GET /subscriptions`, причём её хост уже не резолвился. База: `7e8d11ff72d34678c208073667022d6caf4d59b0`.

## Область и контракты

Webhook startup уже регистрирует собственный URL адаптера. MAX хранит *список* подписок бота, поэтому регистрация нового URL не удаляет старую запись, а запись с переставшим отвечать endpoint может оставаться зарегистрированной. Это изменение делает каждую чужую подписку видимой один раз за webhook-start. Ничего не удаляется: удаление подписки — внешнее изменение состояния и остаётся явным решением оператора, ровно как это уже делает long-polling startup.

| ID | Условие | Наблюдаемый результат | Приёмка | Реализация | Проверка |
|---|---|---|---|---|---|
| MS-WH-FOREIGN-001 | Webhook start, в списке есть запись с URL, отличным от настроенного | Один WARNING на каждую чужую запись с её URL и временем создания | `tests/test_webhook_foreign_subscriptions.py::test_foreign_subscription_is_reported_and_kept` | `WebhookMixin._warn_foreign_subscriptions`, вызов из `_start_webhook` | 26 passed |
| MS-WH-FOREIGN-002 | Webhook start, в списке только собственный URL адаптера | Предупреждения нет | `test_own_subscription_only_is_silent` | то же | 26 passed |
| MS-WH-FOREIGN-003 | Любой webhook start | Webhook startup не отправляет `DELETE /subscriptions` | `assert not [c for c in calls if c[0] == "DELETE"]` в каждом тесте нового файла | только чтение `GET /subscriptions` | 26 passed |
| MS-WH-FOREIGN-004 | Запрос списка падает, отвечает не 200, не-JSON, телом не-списком, некорректными записями или транспортной ошибкой | Startup всё равно успешен и остаётся ready; диагностика не фатальна | `test_unusable_list_never_breaks_startup` (5 случаев) | `except Exception` → `logger.debug` | 26 passed |
| MS-WH-FOREIGN-005 | Чужая запись без пригодного значения `time` | Запись всё равно сообщается; время создания выводится как `unknown` | `test_entry_without_time_is_still_reported`, `test_unusable_time_never_breaks_startup` | `_format_subscription_time` | 26 passed |
| MS-WH-FOREIGN-006 | Чужая запись, URL которой содержит userinfo, query или fragment | В лог попадают только схема, хост, порт и путь — без учётных данных, query и fragment; исходное значение используется только для сравнения «своя/чужая» | `test_foreign_url_is_logged_without_userinfo_query_or_fragment`, `test_safe_subscription_url_drops_userinfo_query_and_fragment` | `_safe_subscription_url` | 26 passed |
| MS-WH-FOREIGN-007 | Любой сбой внутри диагностики, включая исключение при разборе значения | Исключение никогда не выходит в `_start_webhook`; в лог пишется только его тип, не текст | `test_format_subscription_time_never_raises`, `test_unusable_list_never_breaks_startup` | всё тело внутри `try`, `except Exception` пишет `type(exc).__name__` | 26 passed |

## Доказательства и передача

Проверка выполняется после успешного `POST /subscriptions` и один раз читает `GET /subscriptions`. Официальная схема `Subscription` объявляет `url` и `time` (Unix-миллисекунды); `time` выводится в UTC ISO-8601, а отсутствующее или непригодное значение — как `unknown`, потому что живой ответ 2026-12-10 содержал `url` и `update_types` без `time`. URL в логе выводится через `_safe_subscription_url`, которая оставляет схему, хост, порт и путь и отбрасывает userinfo, query и fragment, как требует `docs/security.md` для URL в логах; неразбираемое значение даёт `[invalid-url]`. Ответы не 200, не-JSON тела, отсутствующее или не-список поле `subscriptions`, записи не-dict и транспортные ошибки пишутся на уровне debug — только тип исключения, никогда его текст — и никогда не влияют на readiness.

База и кандидат запускались в одном изолированном окружении на одном интерпретаторе: база `19 failed, 1499 passed`, кандидат `19 failed, 1507 passed`, набор падающих node ID идентичен — восемь дополнительных проходов даёт новый файл. `tests/test_core_send_router.py` исключён из обоих прогонов, потому что в этом локальном окружении он обрывает процесс pytest и на нетронутой базе.

Для этого изменения не выполнялись живой вызов MAX, перезапуск gateway и установка в работающий gateway. Exact-head CI на поддерживаемых версиях остаётся проверкой совместимости.
