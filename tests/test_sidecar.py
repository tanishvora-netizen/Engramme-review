import asyncio
import contextlib
import random
import statistics
import time

import pytest
from aiohttp import web

from app.sidecar import InvalidRequestError, RetryableError, SidecarClient, backoff_delay
from tests.helpers import A, B, C, admin_config, admin_reset_stats, admin_stats, facts


async def test_extract_and_consolidate(sidecar_url):
    await admin_config(sidecar_url, failure_rate=0.0)
    c = SidecarClient(sidecar_url)
    try:
        [f] = await c.extract("Ana is leading the Atlas project. Thanks for the update.")
        assert f.topic == "project:atlas" and f.text == "Ana is leading the Atlas project."
        three = await c.extract(
            "Ana joined the Atlas project. Ben joined the Atlas project. The Atlas project deadline is March 3."
        )
        assert (await c.consolidate(three)).startswith("Project Atlas: ")
    finally:
        await c.close()


async def test_calls_do_not_wait_for_a_delayed_ack(sidecar_url):
    """The kit's sidecar (http.server) writes a reply's headers and body in two sends, with Nagle
    on. On a reused connection the client delays its ACK of the headers (40 ms on Linux), and the
    body waits for that ACK. With a zero-latency sidecar a call must take far less.

    This guards the regression only on Linux, whose delayed ACK causes the stall (the app runs
    on Linux in Docker). Where the delayed ACK is shorter or absent, it passes either way."""
    await admin_config(sidecar_url, latency_min_ms=0, latency_max_ms=0, failure_rate=0.0)
    c = SidecarClient(sidecar_url)
    took = []
    try:
        for _ in range(20):
            started = time.perf_counter()
            await c.extract("Ana is leading the Atlas project.")
            took.append(time.perf_counter() - started)
    finally:
        await c.close()
    assert statistics.median(took) < 0.02, took


async def test_transient_failures_are_retryable(sidecar_url):
    await admin_config(sidecar_url, failure_rate=1.0)
    c = SidecarClient(sidecar_url)
    try:
        with pytest.raises(RetryableError):
            await c.extract("x")
    finally:
        await c.close()


async def test_rate_limit_is_retryable(sidecar_url):
    await admin_config(sidecar_url, max_concurrency=0)
    c = SidecarClient(sidecar_url)
    try:
        with pytest.raises(RetryableError):
            await c.extract("x")
    finally:
        await c.close()


async def test_bad_input_is_invalid(sidecar_url):
    c = SidecarClient(sidecar_url)
    try:
        with pytest.raises(InvalidRequestError):
            await c.consolidate([])
    finally:
        await c.close()


async def test_unreachable_is_retryable():
    c = SidecarClient("http://127.0.0.1:1")
    try:
        with pytest.raises(RetryableError):
            await c.extract("x")
    finally:
        await c.close()


async def test_timeout_is_retryable(sidecar_url):
    await admin_config(sidecar_url, latency_min_ms=500, latency_max_ms=500)
    c = SidecarClient(sidecar_url, timeout_s=0.1)
    try:
        with pytest.raises(RetryableError):
            await c.extract("x")
    finally:
        await c.close()


async def test_keeps_max_inflight_calls_in_flight(sidecar_url):
    await admin_config(sidecar_url, max_concurrency=1000, latency_min_ms=500, latency_max_ms=500, failure_rate=0.0)
    await admin_reset_stats(sidecar_url)
    n = 100
    c = SidecarClient(sidecar_url, max_inflight=n)
    try:
        await asyncio.gather(*(c.extract("x") for _ in range(n)))
    finally:
        await c.close()
    assert (await admin_stats(sidecar_url))["peak_concurrency"] >= n


def test_backoff_bounds():
    rng = random.Random(0)
    assert 0.025 <= backoff_delay(0, rng) <= 0.075 and backoff_delay(20, rng) <= 3.0


@contextlib.asynccontextmanager
async def stub_sidecar(body: bytes):
    async def reply(request: web.Request) -> web.Response:
        return web.Response(body=body, content_type="application/json")

    app = web.Application()
    app.router.add_post("/v1/extract", reply)
    app.router.add_post("/v1/consolidate", reply)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        host, port = runner.addresses[0][:2]
        yield f"http://{host}:{port}"
    finally:
        await runner.cleanup()


@pytest.mark.parametrize(
    "call, body",
    [
        ("extract", b"not json"),
        ("extract", b""),
        ("extract", b"[]"),
        ("extract", b"{}"),
        ("extract", b'{"memories": "x"}'),
        ("extract", b'{"memories": [{"fact_key": "k", "topic": "t"}]}'),
        ("extract", b'{"memories": [{"fact_key": 1, "topic": "t", "text": "x"}]}'),
        ("extract", b'{"memories": [{"fact_key": "k", "topic": "t", "text": "\xff"}]}'),
        ("consolidate", b"not json"),
        ("consolidate", b"{}"),
        ("consolidate", b'{"summary": "x"}'),
        ("consolidate", b'{"summary": {"text": null}}'),
        ("consolidate", b'{"summary": {"topic": "t", "text": "\xff"}}'),
    ],
)
async def test_malformed_response_is_retryable(call, body):
    async with stub_sidecar(body) as url:
        c = SidecarClient(url)
        try:
            with pytest.raises(RetryableError):
                if call == "extract":
                    await c.extract("x")
                else:
                    await c.consolidate(facts(A, B, C))
        finally:
            await c.close()
