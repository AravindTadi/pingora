"""The one place that talks HTTP to Clover.

Every request names its operation and says whether it is safe to repeat. Safe requests
(reads, and the atomic checkout, which creates nothing) are retried a few times on
throttling and transient failures. Everything else is sent exactly once, and a failure
says whether Clover can have carried it out (``Execution``), because a second
``POST atomic_order/orders`` is a second order in the restaurant's kitchen.

Limits (https://docs.clover.com/dev/docs/api-usage-rate-limits): 50 requests/s and 10
concurrent per app, 16/s and 5 concurrent per token; a 429 may carry ``retry-after`` in
seconds. This client stays under the concurrency limits with in-process semaphores, which
is enough while the API runs as one process.
"""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import quote

import httpx

from app.integrations.pos.clover.config import CloverConfig
from app.integrations.pos.types import Execution, PosAuthError, PosError
from app.logging_config import get_logger

log = get_logger(__name__)

SAFE_ATTEMPTS = 3
MAX_BACKOFF_SECONDS = 8.0
PAGE_SIZE = 200  # Clover's default is 100 and its hard limit 1000
MAX_PAGES = 100
# Response headers kept on an error: nothing else from a response is ever attached or logged.
_KEPT_HEADERS = ("retry-after", "x-clover-recovery-available")

Sleep = Callable[[float], Awaitable[None]]


def merchant_path(merchant_id: str, *parts: str) -> str:
    """``/v3/merchants/{id}/...`` with every segment percent-encoded."""
    return "/v3/merchants/" + "/".join(quote(p, safe="") for p in (merchant_id, *parts))


def elements(value: Any) -> list[dict[str, Any]]:
    """The rows of a Clover collection: ``{"elements": [...]}`` or, in places, a plain list."""
    if isinstance(value, dict):
        value = value.get("elements")
    if not isinstance(value, list):
        return []
    return [row for row in value if isinstance(row, dict)]


class CloverClient:
    def __init__(
        self,
        config: CloverConfig,
        http: httpx.AsyncClient | None = None,
        *,
        sleep: Sleep = asyncio.sleep,
        app_concurrency: int = 7,
        token_concurrency: int = 3,
    ) -> None:
        self.config = config
        # Redirects are never followed: a bearer token must not travel to another URL.
        self._http = http or httpx.AsyncClient(
            timeout=httpx.Timeout(config.timeout_seconds, connect=min(5.0, config.timeout_seconds)),
            follow_redirects=False,
        )
        self._sleep = sleep
        self._app_limit = asyncio.Semaphore(app_concurrency)
        self._token_concurrency = token_concurrency
        self._token_limits: dict[str, asyncio.Semaphore] = {}

    async def aclose(self) -> None:
        await self._http.aclose()

    def _token_limit(self, key: str) -> asyncio.Semaphore:
        limit = self._token_limits.get(key)
        if limit is None:
            limit = self._token_limits[key] = asyncio.Semaphore(self._token_concurrency)
        return limit

    async def request(
        self,
        method: str,
        path: str,
        *,
        operation: str,
        safe: bool,
        token: str | None = None,
        limit_key: str = "",
        params: list[tuple[str, str]] | None = None,
        json: dict[str, Any] | None = None,
    ) -> Any:
        """Send one request and return the decoded JSON body. Raises ``PosError``."""
        attempts = SAFE_ATTEMPTS if safe else 1
        for attempt in range(1, attempts + 1):
            try:
                async with self._app_limit, self._token_limit(limit_key):
                    return await self._send(method, path, operation, token, params, json)
            except PosError as exc:
                if not (safe and exc.retryable and attempt < attempts):
                    raise
                delay = exc.retry_after if exc.retry_after is not None else 2 ** (attempt - 1) + random.random()
                await self._sleep(min(delay, MAX_BACKOFF_SECONDS))
        raise AssertionError("unreachable")  # pragma: no cover

    async def _send(
        self,
        method: str,
        path: str,
        operation: str,
        token: str | None,
        params: list[tuple[str, str]] | None,
        json: dict[str, Any] | None,
    ) -> Any:
        headers = {"Accept": "application/json", "User-Agent": self.config.user_agent}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        started = time.monotonic()
        try:
            # httpx sets Content-Type: application/json itself when a JSON body is given.
            response = await self._http.request(
                method,
                self.config.api_base_url + path,
                params=tuple(params) if params else None,
                json=json,
                headers=headers,
            )
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            # Nothing was sent, so nothing can have happened on Clover's side.
            raise self._failed(
                operation, started, "NETWORK_CONNECT", "Could not connect to Clover", retryable=True
            ) from exc
        except httpx.TimeoutException as exc:
            raise self._failed(
                operation, started, "NETWORK_TIMEOUT", "Clover did not answer in time", unknown=True, retryable=True
            ) from exc
        except httpx.HTTPError as exc:
            raise self._failed(
                operation, started, "NETWORK_ERROR", "The connection to Clover failed", unknown=True, retryable=True
            ) from exc

        status = response.status_code
        if 200 <= status < 300:
            try:
                body = response.json()
            except ValueError as exc:
                # Clover accepted the request; only its answer is unreadable.
                raise self._failed(
                    operation, started, "MALFORMED_RESPONSE", "Clover's answer was not valid JSON", status, unknown=True
                ) from exc
            log.info("clover.request", operation=operation, status=status, ms=_ms(started))
            return body

        kept = {name: response.headers[name] for name in _KEPT_HEADERS if name in response.headers}
        if status in (401, 403):
            log.warning("clover.request_failed", operation=operation, status=status, ms=_ms(started))
            code, message = (
                ("UNAUTHORIZED", "Clover rejected the access token")
                if status == 401
                else ("FORBIDDEN", "The Clover app lacks a permission, or the merchant removed it")
            )
            raise PosAuthError(code, message, http_status=status, headers=kept)
        if status == 429:
            raise self._failed(
                operation,
                started,
                "RATE_LIMITED",
                "Clover is throttling requests",
                status,
                retryable=True,
                retry_after=_seconds(kept.get("retry-after")),
                headers=kept,
            )
        if status >= 500:
            raise self._failed(
                operation,
                started,
                "PROVIDER_ERROR",
                f"Clover answered HTTP {status}",
                status,
                unknown=True,
                retryable=True,
            )
        if status == 404:
            raise self._failed(operation, started, "NOT_FOUND", "Clover does not know this object", status)
        if 300 <= status < 400:
            raise self._failed(operation, started, "UNEXPECTED_REDIRECT", "Clover answered with a redirect", status)
        raise self._failed(
            operation, started, "REJECTED", f"Clover refused the request (HTTP {status})", status, headers=kept
        )

    @staticmethod
    def _failed(
        operation: str,
        started: float,
        code: str,
        message: str,
        status: int | None = None,
        *,
        unknown: bool = False,
        retryable: bool = False,
        retry_after: float | None = None,
        headers: dict[str, str] | None = None,
    ) -> PosError:
        # Only the code and status are logged: never a body, a header or an identifier.
        log.warning("clover.request_failed", operation=operation, status=status, code=code, ms=_ms(started))
        return PosError(
            code,
            message,
            http_status=status,
            execution=Execution.UNKNOWN if unknown else Execution.NOT_EXECUTED,
            retryable=retryable,
            retry_after=retry_after,
            headers=headers,
        )

    async def get_all(
        self,
        path: str,
        *,
        operation: str,
        token: str,
        limit_key: str = "",
        params: list[tuple[str, str]] | None = None,
        page_size: int = PAGE_SIZE,
        max_pages: int = MAX_PAGES,
    ) -> list[dict[str, Any]]:
        """Every row of a paginated collection, by ``offset`` and ``limit``.

        Clover documents no "has more" flag, so a page shorter than ``limit`` is the end.
        Rows are deduplicated by id (a row can move between pages while we read). Reaching
        ``max_pages`` raises instead of returning a partial list.
        """
        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        for page in range(max_pages):
            query = [*(params or []), ("limit", str(page_size)), ("offset", str(page * page_size))]
            body = await self.request(
                "GET", path, operation=operation, safe=True, token=token, limit_key=limit_key, params=query
            )
            batch = elements(body)
            for row in batch:
                row_id = row.get("id")
                if isinstance(row_id, str):
                    if row_id in seen:
                        continue
                    seen.add(row_id)
                rows.append(row)
            if len(batch) < page_size:
                return rows
        raise PosError("INCOMPLETE_LIST", f"{operation}: more than {max_pages} pages; refusing a partial result")


def _ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


def _seconds(value: str | None) -> float | None:
    try:
        return max(0.0, float(value)) if value is not None else None
    except ValueError:
        return None
