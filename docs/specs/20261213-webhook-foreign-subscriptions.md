# Foreign webhook subscription warning — Micro-Spec

[Russian version](20261213-webhook-foreign-subscriptions_RU.md)

Source: operator report 2026-12-10 — a bot whose temporary-tunnel webhook had been replaced still carried the old subscription in `GET /subscriptions`, and the entry stayed registered while its host no longer resolved. Baseline: `7e8d11ff72d34678c208073667022d6caf4d59b0`.

## Scope and contracts

Webhook startup already registers this adapter's own URL. MAX stores a *list* of subscriptions per bot, so registering a new URL does not remove an older entry, and an entry whose endpoint stopped answering can stay registered. This change makes every foreign subscription visible once per webhook start. Nothing is deleted: removing a subscription is an external state change and stays an explicit operator decision. This deliberately differs from long-polling startup, which does delete the discovered subscriptions, because polling and webhook delivery are mutually exclusive and a leftover subscription would silence polling.

| ID | Trigger | Observable result | Acceptance | Implementation | Verification |
|---|---|---|---|---|---|
| MS-WH-FOREIGN-001 | Webhook start, subscription list contains an entry whose URL differs from the configured one | One WARNING per foreign entry with its URL and creation time | `tests/test_webhook_foreign_subscriptions.py::test_foreign_subscription_is_reported_and_kept` | `WebhookMixin._warn_foreign_subscriptions` scheduled from `_start_webhook` | 29 passed |
| MS-WH-FOREIGN-002 | Webhook start, list contains only this adapter's own URL | No warning | `test_own_subscription_only_is_silent` | same | 29 passed |
| MS-WH-FOREIGN-003 | Any webhook start | No `DELETE /subscriptions` request is issued by webhook startup | `assert not [c for c in calls if c[0] == "DELETE"]` in every test of the new file | read-only `GET /subscriptions` | 29 passed |
| MS-WH-FOREIGN-004 | List request fails, returns non-200, non-JSON, a non-list body, malformed entries or raises a transport error | Startup still succeeds and stays ready; the diagnostic is non-fatal | `test_unusable_list_never_breaks_startup` (5 cases) | `except Exception` → `logger.debug` | 29 passed |
| MS-WH-FOREIGN-005 | Foreign entry without a usable `time` value | The entry is still reported; the creation time renders as `unknown` | `test_entry_without_time_is_still_reported`, `test_unusable_time_never_breaks_startup` | `_format_subscription_time` | 29 passed |
| MS-WH-FOREIGN-006 | Foreign entry whose URL carries userinfo, query or fragment | The log line carries scheme, host (IPv6 in brackets) and port, plus the path; userinfo, query and fragment are removed. The path itself is not redacted, so a secret embedded in the path still appears — keep secrets out of webhook paths. The raw value is used only for the own/foreign comparison | `test_foreign_url_is_logged_without_userinfo_query_or_fragment`, `test_safe_subscription_url_drops_userinfo_query_and_fragment` | `_safe_subscription_url` | 29 passed |
| MS-WH-FOREIGN-007 | Any failure inside the diagnostic, including an exception raised while rendering a value | The exception never escapes into `_start_webhook`; only its type is logged, never its text | `test_format_subscription_time_never_raises`, `test_unusable_list_never_breaks_startup` | whole body inside `try`, `except Exception` logs `type(exc).__name__` | 29 passed |
| MS-WH-FOREIGN-008 | A subscription list that answers slowly | `_start_webhook()` returns and the adapter is ready without waiting; the check finishes in a tracked background task and is cancelled on shutdown | `test_check_never_delays_readiness` | `asyncio.create_task` after `_mark_connected()`, registered in `_background_tasks`, `asyncio.timeout(5.0)` | 29 passed |
| MS-WH-FOREIGN-009 | Webhook start with several foreign entries | Exactly one `GET /subscriptions` and exactly one WARNING per foreign entry | `test_every_foreign_entry_gets_its_own_warning`, GET assertion in `test_foreign_subscription_is_reported_and_kept` | single read, one iteration over the list | 29 passed |

## Evidence and handoff

The check runs after a successful `POST /subscriptions` and reads `GET /subscriptions` once, in a background task that starts only after `_mark_connected()`. The official `Subscription` schema declares `url` and `time` (Unix milliseconds); `time` is rendered as UTC ISO-8601 and an absent or unusable value renders as `unknown`, because a live response on 2026-12-10 carried `url` and `update_types` without `time`. Reported URLs are rendered through `_safe_subscription_url`, which keeps scheme, host, port and path and drops userinfo, query and fragment, as `docs/security.md` requires for logged URLs; a value that does not parse yields `[invalid-url]`.

Failure handling is deliberately narrow: non-200 responses, non-JSON bodies, a missing or non-list `subscriptions` field and transport errors are logged at debug level — with the exception type only, never its text — and never affect readiness. Entries that are not dicts or carry no URL are skipped **silently**, without any log line.

Baseline and candidate were both run in the same isolated environment with the same interpreter and the same Core checkout `2e0157dd930767521e3f9ed1a7f61a7b59a0576d`: base `19 failed, 1499 passed` (1518 total), candidate `18 failed, 1529 passed` (1547 total), i.e. exactly the 29 tests this file adds. The single node ID that differs between the two full runs (`test_session_routing_diagnostics.py::test_installed_profile_cli_matrix`; `test_host_target_refs.py::test_scoped_destination_through_core_cli` flipped in an earlier run) passes in isolation on **both** trees, so the difference is environment flakiness, not a regression. `tests/test_core_send_router.py` was excluded from both runs because it terminates the pytest process in this local environment on the untouched base as well; that exclusion is also why 1563 tests are collected while 1547 run.

No live MAX call, no gateway restart and no installation into the running gateway were performed for this change. Supported-version exact-head CI remains the compatibility gate.
