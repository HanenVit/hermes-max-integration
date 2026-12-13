from __future__ import annotations

import asyncio
import json
import logging
import socket as _socket
import time
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import httpx

from .base import MaxBaseMixin, _http_body_snippet, _is_retryable_http_status

logger = logging.getLogger(__name__)

# ── Constants ────────────────────────────────────────────────────────────

MAX_API_BASE = "https://platform-api2.max.ru"
WEBHOOK_MAX_BODY_BYTES = 1_048_576  # 1 MB
WEBHOOK_SECRET_HEADER = "X-Max-Bot-Api-Secret"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", "[::1]"})


def _is_loopback_host(host: str | None) -> bool:
    """Return whether *host* is an explicit loopback bind address."""
    return bool(host and str(host).strip().lower() in LOOPBACK_HOSTS)


def _format_subscription_time(value: Any) -> str:
    """Render a subscription's Unix-millisecond ``time`` as UTC ISO-8601.

    Never raises: any unusable value (missing, non-numeric, infinite, out of
    range) renders as ``unknown`` so a diagnostic can never break startup.
    """
    try:
        ms = int(value)
        return datetime.fromtimestamp(ms / 1000, tz=UTC).isoformat()
    except Exception:  # noqa: BLE001 — a diagnostic must never raise
        return "unknown"


def _safe_subscription_url(url: str) -> str:
    """Render a subscription URL for logs without userinfo, query or fragment.

    ``docs/security.md`` requires URLs in logs to carry neither query nor
    userinfo; the raw value is still used for the own/foreign comparison.
    An IPv6 host keeps its brackets, so a host with a port stays unambiguous.
    """
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
    except ValueError:
        return "[invalid-url]"
    if not parts.scheme or not host:
        return "[invalid-url]"
    host = f"[{host}]" if ":" in host else host
    netloc = host if port is None else f"{host}:{port}"
    return f"{parts.scheme}://{netloc}{parts.path or '/'}"


def _verify_raw_secret(body: bytes, secret: str, secret_header: str | None) -> bool:
    """Constant-time comparison of webhook secret.

    Max sends the raw secret in X-Max-Bot-Api-Secret header (not HMAC).
    Uses secrets.compare for timing-safe string comparison.
    """
    import secrets
    del body  # kept for API compatibility
    if not secret or not secret_header:
        return False
    return secrets.compare_digest(str(secret), str(secret_header))


class WebhookMixin(MaxBaseMixin):
    """
    Mixin for aiohttp webhook server logic.
    """

    def _build_webhook_app(self, web: Any) -> Any:
        """Build the aiohttp application serving the webhook endpoint.

        Split out of :meth:`_start_webhook` so the routing and authentication
        logic can be exercised without binding a socket.
        """
        secret = self._webhook_secret
        insecure_dev = bool(getattr(self, "_webhook_insecure_dev", False))

        app = web.Application()

        async def metrics_handler(req: web.Request) -> web.Response:
            """Expose backpressure and ingress telemetry."""
            return web.json_response({"status": "ok", "backpressure": self.backpressure_stats()})

        async def health_handler(req: web.Request) -> web.Response:
            """Liveness probe. Strict base contract returns {"status": "ok"}.
            Extended backpressure telemetry is available via query (?backpressure=1 or ?metrics=1) or /metrics.
            """
            if req.query.get("backpressure") == "1" or req.query.get("metrics") == "1":
                return web.json_response({"status": "ok", "backpressure": self.backpressure_stats()})
            return web.json_response({"status": "ok"})

        async def readiness_handler(req: web.Request) -> web.Response:
            """Readiness: MAX actually routes updates to this server.

            Answers 503 while the subscription is unregistered/rejected, so a
            probe can never read "healthy" from a bot that receives nothing.
            Includes backpressure telemetry.
            """
            if self._webhook_ready:
                return web.json_response({"status": "ready", "backpressure": self.backpressure_stats()})
            return web.json_response(
                {"status": "not_ready", "reason": self._webhook_ready_reason or "registering", "backpressure": self.backpressure_stats()},
                status=503,
            )

        # Rate limiter for webhook (per-IP, in-memory, cleaned every 5 min)
        _webhook_hits: dict[str, list] = {}
        _WEBHOOK_LIMIT = 30   # max requests
        _WEBHOOK_WINDOW = 10  # per 10 seconds

        async def webhook_handler(req: web.Request) -> web.Response:
            nonlocal _webhook_hits
            # Simple per-IP rate limiting
            now = time.monotonic()
            peer = req.remote or "unknown"
            hits = _webhook_hits.get(peer, [])
            hits[:] = [t for t in hits if now - t < _WEBHOOK_WINDOW]
            if len(hits) >= _WEBHOOK_LIMIT:
                logger.warning("MAX: webhook rate limit exceeded for %s", peer)
                return web.Response(status=429)
            hits.append(now)
            _webhook_hits[peer] = hits
            # Periodic cleanup
            if len(_webhook_hits) > 1000:
                _webhook_hits = {k: v for k, v in _webhook_hits.items()
                                 if any(now - t < _WEBHOOK_WINDOW for t in v)}

            # ── Authenticate BEFORE reading or parsing the body ──────────
            # The header is checked first so an unauthenticated caller never
            # makes the server buffer or parse attacker-controlled JSON.
            if secret:
                if not _verify_raw_secret(
                    b"", secret, req.headers.get(WEBHOOK_SECRET_HEADER)
                ):
                    logger.warning("MAX: webhook secret verification failed")
                    return web.Response(status=403, text="forbidden")
            elif not insecure_dev:
                # Defence in depth: _start_webhook refuses to serve this case,
                # but never accept an unauthenticated event even if reached.
                logger.error("MAX: webhook request rejected — no secret configured")
                return web.Response(
                    status=503, text="webhook is not configured with a secret"
                )

            # ── Body: bounded read, parsed only after authentication ─────
            length = req.content_length
            if length is not None and length > WEBHOOK_MAX_BODY_BYTES:
                return web.Response(status=413, text="payload too large")
            body = await req.content.read(WEBHOOK_MAX_BODY_BYTES + 1)
            if len(body) > WEBHOOK_MAX_BODY_BYTES:
                return web.Response(status=413, text="payload too large")
            try:
                payload = json.loads(body)
            except (json.JSONDecodeError, TypeError, ValueError):
                return web.Response(status=400, text="invalid json")

            event = await self._build_event(payload)
            if event is not None:
                self._enqueue_event(event)
            return web.Response(text="ok")

        app.router.add_get("/health", health_handler)
        app.router.add_get("/ready", readiness_handler)
        app.router.add_get("/metrics", metrics_handler)
        app.router.add_post(self._webhook_path, webhook_handler)
        return app

    async def _start_webhook(self) -> bool:
        """Start aiohttp webhook server."""
        try:
            from aiohttp import web
        except ImportError:
            self._webhook_ready_reason = "aiohttp not installed"
            self._set_fatal_error("no_aiohttp", "aiohttp not installed", retryable=False)
            return False

        # Port-in-use check
        try:
            with _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM) as sock:
                sock.settimeout(1)
                sock.connect(("127.0.0.1", self._webhook_port))
            self._webhook_ready_reason = f"port {self._webhook_port} already in use"
            self._set_fatal_error("port_in_use", f"Port {self._webhook_port} already in use", retryable=False)
            return False
        except (ConnectionRefusedError, OSError):
            pass  # Port is free

        secret = self._webhook_secret
        insecure_dev = bool(getattr(self, "_webhook_insecure_dev", False))
        path = self._webhook_path

        # ── Fail closed before binding anything ─────────────────────────
        if not secret:
            if insecure_dev and not _is_loopback_host(self._webhook_host):
                self._webhook_ready_reason = "webhook secret required for non-loopback bind"
                self._set_fatal_error(
                    "webhook_insecure_dev_non_loopback",
                    f"MAX_WEBHOOK_INSECURE_DEV is set but MAX_WEBHOOK_HOST="
                    f"{self._webhook_host!r} is not a loopback address; refusing to "
                    "expose a secretless endpoint beyond 127.0.0.1. Use long-polling "
                    "for development, or set a webhook secret.",
                    retryable=False,
                )
                logger.error(
                    "MAX: refusing secretless webhook on non-loopback host %r",
                    self._webhook_host,
                )
                return False
            if not _is_loopback_host(self._webhook_host):
                self._webhook_ready_reason = "webhook secret required for non-loopback bind"
                self._set_fatal_error(
                    "webhook_secret_required",
                    "MAX_WEBHOOK_SECRET is required in webhook mode; refusing to "
                    "start a secretless endpoint that would accept forged events. "
                    "Set MAX_WEBHOOK_SECRET, or for local development only set "
                    "MAX_WEBHOOK_INSECURE_DEV=true with MAX_WEBHOOK_HOST=127.0.0.1.",
                    retryable=False,
                )
                logger.error("MAX: refusing to start webhook without a secret (%s)", self._webhook_url or f"{self._webhook_host}:{self._webhook_port}{path}")
                return False
            logger.warning(
                "MAX: webhook started WITHOUT a secret on loopback %s "
                "— development only; do not expose this port.",
                self._webhook_url or f"{self._webhook_host}:{self._webhook_port}{path}",
            )

        app = self._build_webhook_app(web)

        self._webhook_ready = False
        self._webhook_ready_reason = "registering"
        self._webhook_app = app
        self._webhook_runner = web.AppRunner(app)
        await self._webhook_runner.setup()
        site = web.TCPSite(self._webhook_runner, self._webhook_host, self._webhook_port)
        await site.start()
        self._webhook_site = site
        logger.info("MAX: webhook on %s:%s%s", self._webhook_host, self._webhook_port, path)

        # Auto-register webhook if URL is set. A failed registration means MAX
        # will never deliver a single update here, so it must fail connect()
        # (and release the port) instead of reporting "connected".
        if self._webhook_url:
            ok, reason, retryable = await self._register_webhook(secret)
            if not ok:
                self._webhook_ready_reason = reason
                await self._teardown_webhook_server()
                self._set_fatal_error("webhook_register_failed", reason, retryable=retryable)
                logger.error("MAX: webhook registration failed, not connected: %s", reason)
                return False

        self._webhook_ready = True
        self._webhook_ready_reason = ""

        # Start poll loop for draining the queue
        self._poll_task = asyncio.create_task(self._queue_poll_loop())
        self._mark_connected()

        if self._webhook_url:
            # Read-only and deliberately off the critical path: readiness and
            # the queue-drain loop must never wait for the subscription list.
            # The task is tracked like the others, so `_shutdown_transport`
            # cancels it before the HTTP client is closed.
            self._foreign_subs_task = asyncio.create_task(self._warn_foreign_subscriptions())
            self._foreign_subs_task.add_done_callback(self._background_tasks.discard)
            self._background_tasks.add(self._foreign_subs_task)
        return True

    async def _register_webhook(self, secret: str) -> tuple[bool, str, bool]:
        """Register the webhook subscription with the MAX API.

        Returns ``(ok, reason, retryable)``. Registration counts as successful
        only when the transport completed, the status is 200 AND the body
        reports success — MAX answers 200 with ``{"success": false}`` for a
        rejected URL/secret, which must not be treated as connected.
        """
        body: dict[str, Any] = {
            "url": self._webhook_url,
            "update_types": ["message_created", "message_callback", "bot_started", "bot_added"],
        }
        if secret:
            body["secret"] = secret
        try:
            resp = await self._http_client.post(
                f"{MAX_API_BASE}/subscriptions",
                json=body,
                timeout=httpx.Timeout(10.0),
            )
        except Exception as e:  # noqa: BLE001 — transport error, adapter must not crash
            return False, f"webhook registration transport error: {type(e).__name__}: {e}", True

        if resp.status_code != 200:
            detail = (
                f"webhook registration returned HTTP {resp.status_code}"
                f"{_http_body_snippet(resp)}"
            )
            return False, detail, _is_retryable_http_status(resp.status_code)

        try:
            payload = resp.json()
        except ValueError:
            return False, "webhook registration returned a non-JSON body", False

        if not isinstance(payload, dict) or not payload.get("success"):
            detail = payload.get("message") if isinstance(payload, dict) else None
            return False, f"webhook registration rejected: {detail or 'success=false'}", False

        logger.info("MAX: webhook registered: %s", self._webhook_url)
        return True, "", False

    async def _warn_foreign_subscriptions(self) -> None:
        """Log webhook subscriptions that are not this adapter's own endpoint.

        MAX stores a *list* of subscriptions per bot: registering a new URL
        does not remove an older entry, and an entry whose endpoint stopped
        answering can stay registered for a long time. Such an entry stays
        invisible until someone lists the subscriptions, so webhook startup
        reads the list once and reports every foreign entry.

        Read-only by design: nothing is deleted here — removing a subscription
        is an external state change and stays an explicit operator decision
        (long-polling startup is the one place that cleans them, because the
        two modes are mutually exclusive).

        This diagnostic must never affect readiness: every failure is swallowed
        and only the exception *type* is logged, so no transport text (which may
        carry a URL) reaches the log. Reported URLs are rendered without
        userinfo, query and fragment, as ``docs/security.md`` requires; the raw
        value is used only for the own/foreign comparison. The whole check is
        bounded by a single deadline, so a slow API cannot hold the task open.
        """
        try:
            async with asyncio.timeout(5.0):
                client = self._http_client
                if client is None:
                    return
                resp = await client.get(
                    f"{MAX_API_BASE}/subscriptions",
                    timeout=httpx.Timeout(5.0),
                )
                if resp.status_code != 200:
                    logger.debug(
                        "MAX: foreign subscription check returned HTTP %s", resp.status_code
                    )
                    return
                payload = resp.json()

                subs = payload.get("subscriptions") if isinstance(payload, dict) else None
                if not isinstance(subs, list):
                    logger.debug(
                        "MAX: foreign subscription check found no usable subscription list"
                    )
                    return

                own = str(self._webhook_url or "").strip()
                for sub in subs:
                    if not isinstance(sub, dict):
                        continue
                    url = str(sub.get("url") or "").strip()
                    if not url or url == own:
                        continue
                    logger.warning(
                        "MAX: foreign webhook subscription is still registered: %s (created %s). "
                        "It is not this adapter's endpoint; inspect it and remove it manually "
                        "if it is no longer yours.",
                        _safe_subscription_url(url),
                        _format_subscription_time(sub.get("time")),
                    )
        except Exception as exc:  # noqa: BLE001 — a diagnostic must never break connect()
            logger.debug(
                "MAX: foreign subscription check skipped (non-fatal): %s", type(exc).__name__
            )

    async def _teardown_webhook_server(self) -> None:
        """Stop the aiohttp server, release the port. Idempotent."""
        self._webhook_ready = False
        runner, self._webhook_runner = self._webhook_runner, None
        self._webhook_site = None
        self._webhook_app = None
        if runner is None:
            return
        try:
            await runner.cleanup()
        except Exception as exc:  # noqa: BLE001 — cleanup must not raise
            logger.debug("MAX: webhook teardown error: %s", exc)
