"""Async client for the memkit sidecar's extract and consolidate calls.

The client never retries. It sorts every failure into RetryableError (try again after
backoff_delay) or InvalidRequestError (the same call will fail again); the engine retries.
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import Sequence

import aiohttp

from app.model import Fact

CONNECTION_LIMIT = 64  # above the sidecar's 20 slots, so the engine's own limit is the one that binds


class RetryableError(Exception):
    """429, 503, other 5xx, connection errors, timeouts and malformed 200 bodies."""


class InvalidRequestError(Exception):
    """400 (and any other 4xx): the input is bad and retrying will not help."""


def backoff_delay(attempt: int, rng: random.Random) -> float:
    """Seconds to wait before retry number `attempt` (0-based): 50 ms doubling to 2 s, jitter x[0.5, 1.5].

    The exponent is capped so a very long outage cannot overflow the float conversion.
    """
    return min(2.0, 0.05 * 2 ** min(attempt, 6)) * rng.uniform(0.5, 1.5)


class SidecarClient:
    def __init__(self, base_url: str, timeout_s: float = 30.0):
        self._base_url = base_url.rstrip("/")
        self._timeout = aiohttp.ClientTimeout(total=timeout_s)
        self._session: aiohttp.ClientSession | None = None  # created on first call, inside the loop

    async def extract(self, content: str) -> list[Fact]:
        body = await self._post("/v1/extract", {"content": content})
        memories = body.get("memories")
        if not isinstance(memories, list) or not all(_is_fact(m) for m in memories):
            raise RetryableError(f"/v1/extract: malformed response {body!r:.200}")
        return [Fact.from_dict(m) for m in memories]

    async def consolidate(self, facts: Sequence[Fact]) -> str:
        """The summary text for facts that all share one topic (at least 3 of them)."""
        body = await self._post("/v1/consolidate", {"memories": [f.to_dict() for f in facts]})
        summary = body.get("summary")
        text = summary.get("text") if isinstance(summary, dict) else None
        if not isinstance(text, str):
            raise RetryableError(f"/v1/consolidate: malformed response {body!r:.200}")
        return text

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def _post(self, path: str, payload: dict) -> dict:
        """The JSON object of a 200 reply. A 200 whose body is not a JSON object is retryable:
        the call is deterministic, so a garbled reply was a transport fault."""
        if self._session is None:
            # force_close: a fresh connection per call. The kit's sidecar (http.server) sends a
            # reply's headers and body in two writes with Nagle on. On a reused connection Linux
            # delays the ACK of the headers by up to 40 ms and the body waits for it, which made
            # calls average 166 ms instead of 125 ms. A new connection ACKs at once (H1 in
            # docs/verification.md).
            self._session = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(limit=CONNECTION_LIMIT, force_close=True), timeout=self._timeout
            )
        try:
            async with self._session.post(self._base_url + path, json=payload) as resp:
                if resp.status == 200:
                    try:
                        body = await resp.json(content_type=None)
                    except ValueError as exc:  # not JSON, or not UTF-8
                        raise RetryableError(f"{path}: response is not JSON: {exc}") from exc
                    if not isinstance(body, dict):
                        raise RetryableError(f"{path}: response is not a JSON object: {body!r:.200}")
                    return body
                detail = f"{path} -> {resp.status}: {await resp.text()}"
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise RetryableError(f"{path}: {exc!r}") from exc
        if resp.status == 429 or resp.status >= 500:
            raise RetryableError(detail)
        raise InvalidRequestError(detail)


def _is_fact(m: object) -> bool:
    return isinstance(m, dict) and all(isinstance(m.get(k), str) for k in ("fact_key", "topic", "text"))
