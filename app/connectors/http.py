"""HTTP transport with retry/backoff + jitter, shared by live connectors.

Uses httpx when available, falls back to urllib. Maps status codes onto the
typed error taxonomy so `core.errors.call` can decide to retry or give up.
"""
from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
from typing import Any

from app.core.errors import PermanentError, RetryableError

log = logging.getLogger("jpa.http")

try:  # pragma: no cover - optional dependency
    import httpx
except Exception:  # pragma: no cover
    httpx = None  # type: ignore[assignment]


RETRY_STATUS = (408, 425, 429, 500, 502, 503, 504)


class HttpTransport:
    def __init__(self, *, timeout: float = 15.0, user_agent: str = "JobPlacementAssistant/1.0",
                 retry_on_status: tuple[int, ...] = RETRY_STATUS) -> None:
        self.timeout = timeout
        self.user_agent = user_agent
        self.retry_on_status = retry_on_status
        self._client = httpx.Client(timeout=timeout, follow_redirects=True) if httpx else None

    def close(self) -> None:
        if self._client is not None:
            self._client.close()

    # ------------------------------------------------------------------ core
    def request(self, method: str, url: str, *, headers: dict[str, str] | None = None,
                params: dict[str, Any] | None = None, json_body: Any = None,
                data: Any = None, files: Any = None, form: bool = False) -> dict[str, Any]:
        hdrs = {"User-Agent": self.user_agent, "Accept": "application/json"}
        if headers:
            hdrs.update(headers)
        if json_body is not None and not form:
            hdrs.setdefault("Content-Type", "application/json")
        try:
            if self._client is not None:
                resp = self._client.request(
                    method, url, headers=hdrs, params=params,
                    json=json_body if not form else None,
                    data=data if form else None, files=files,
                )
                status, text = resp.status_code, resp.text
            else:  # pragma: no cover - urllib fallback
                body = None
                if json_body is not None:
                    body = json.dumps(json_body).encode()
                    hdrs.setdefault("Content-Type", "application/json")
                if form and data:
                    import urllib.parse
                    body = urllib.parse.urlencode(data).encode()
                    hdrs["Content-Type"] = "application/x-www-form-urlencoded"
                req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    status, text = r.status, r.read().decode()
        except urllib.error.HTTPError as exc:  # pragma: no cover
            status, text = exc.code, exc.read().decode(errors="ignore")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise RetryableError(f"network error calling {url}: {exc}") from exc
        except Exception as exc:  # httpx transport errors
            name = type(exc).__name__
            if "Timeout" in name or "Connect" in name:
                raise RetryableError(f"transport error calling {url}: {exc}") from exc
            raise

        if 200 <= status < 300:
            if not text:
                return {}
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return {"raw": text}
        snippet = text[:400]
        if status in self.retry_on_status:
            raise RetryableError(f"HTTP {status} from {url}: {snippet}")
        raise PermanentError(f"HTTP {status} from {url}: {snippet}")

    def get(self, url: str, **kw: Any) -> dict[str, Any]:
        return self.request("GET", url, **kw)

    def post(self, url: str, **kw: Any) -> dict[str, Any]:
        return self.request("POST", url, **kw)

    def patch(self, url: str, **kw: Any) -> dict[str, Any]:
        return self.request("PATCH", url, **kw)

    def put(self, url: str, **kw: Any) -> dict[str, Any]:
        return self.request("PUT", url, **kw)

    def delete(self, url: str, **kw: Any) -> dict[str, Any]:
        return self.request("DELETE", url, **kw)
