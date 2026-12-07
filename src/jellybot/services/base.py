"""Shared HTTP client base for all external services.

* bounded timeouts and retries (idempotent methods only)
* errors surface as ServiceError with a sanitized message and a stable code
* secrets are registered for redaction on construction
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx

from ..sanitize import redact, register_secret

log = logging.getLogger(__name__)

RETRY_METHODS = frozenset({"GET", "HEAD"})


class ServiceError(Exception):
    """code: unreachable | timeout | auth | not_found | conflict | rate_limited | http_<status> | bad_response"""

    def __init__(self, service: str, code: str, message: str = "", status: int | None = None):
        self.service = service
        self.code = code
        self.status = status
        self.message = redact(message, limit=300)
        super().__init__(f"{service}: {code} {self.message}".strip())


class BaseClient:
    service = "service"

    def __init__(self, base_url: str, *, headers: dict[str, str] | None = None, timeout: float = 15.0,
                 retries: int = 2, secrets: tuple[str, ...] = (), transport: httpx.AsyncBaseTransport | None = None,
                 follow_redirects: bool = False):
        for s in secrets:
            register_secret(s)
        self.base_url = base_url.rstrip("/")
        self.retries = retries
        self._client = httpx.AsyncClient(
            base_url=self.base_url, headers=headers or {}, timeout=httpx.Timeout(timeout),
            transport=transport, follow_redirects=follow_redirects,
        )

    @property
    def configured(self) -> bool:
        return bool(self.base_url)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def request(self, method: str, path: str, *, expect_json: bool = True, **kw: Any) -> Any:
        method = method.upper()
        attempts = 1 + (self.retries if method in RETRY_METHODS else 0)
        last: ServiceError | None = None
        for i in range(attempts):
            try:
                resp = await self._client.request(method, path, **kw)
            except httpx.TimeoutException as e:
                last = ServiceError(self.service, "timeout", str(e))
            except httpx.TransportError as e:
                last = ServiceError(self.service, "unreachable", str(e))
            else:
                if resp.status_code < 400:
                    if not expect_json:
                        return resp
                    if not resp.content:
                        return None
                    try:
                        return resp.json()
                    except ValueError as e:
                        raise ServiceError(self.service, "bad_response", "invalid JSON") from e
                code = {401: "auth", 403: "auth", 404: "not_found", 409: "conflict", 429: "rate_limited"}.get(
                    resp.status_code, f"http_{resp.status_code}")
                err = ServiceError(self.service, code, resp.text[:300], resp.status_code)
                if resp.status_code < 500 and resp.status_code != 429:
                    raise err
                last = err
            if i + 1 < attempts:
                await asyncio.sleep(min(2.0 * (2**i), 10.0))
        assert last is not None
        raise last

    async def get(self, path: str, **kw: Any) -> Any:
        return await self.request("GET", path, **kw)

    async def post(self, path: str, **kw: Any) -> Any:
        return await self.request("POST", path, **kw)

    async def put(self, path: str, **kw: Any) -> Any:
        return await self.request("PUT", path, **kw)
