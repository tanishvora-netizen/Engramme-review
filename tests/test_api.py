import asyncio
import contextlib
import json
import secrets
import socket
import time
from urllib.parse import quote, urlencode, urlsplit

import aiohttp
import asyncpg
import pytest

from app.__main__ import serve
from app.api import STATE
from app.config import Config
from app.db import create_pool
from app.engine import Engine
from app.model import PERMANENT
from tests.helpers import A, B, C, D, INVALID_IDS, TEST_DATABASE_URL, VALID_IDS, seed, summarize

ITEM = ("u1", "gmail", "i1")
BASE = {"user_id": "u1", "source_id": "gmail", "item_id": "i1", "version": 1, "kind": "upsert",
        "content": A, "occurred_at": "2026-01-01T00:00:12Z"}


def event(item_id: str, content: str, version: int = 1, source_id: str = "gmail") -> dict:
    return BASE | {"item_id": item_id, "content": content, "version": version, "source_id": source_id}


async def list_all(client, user_id: str = "u1") -> list[dict]:
    r = await client.get(f"/v1/users/{user_id}/memories")
    assert r.status == 200
    page = await r.json()
    assert page["next_cursor"] is None
    return page["memories"]


async def test_event_roundtrip_and_recall(client, engine):
    r = await client.post("/v1/events", json=BASE)
    assert r.status == 200 and await r.json() == {"ok": True}
    assert await engine.drain(10)

    r = await client.get("/v1/users/u1/recall", params={"q": A})
    assert r.status == 200
    top = (await r.json())["memories"][0]
    assert top["text"] == A and top["kind"] == "atomic" and top["score"] > 0.99
    assert top["lineage"] == {"items": [{"source_id": "gmail", "item_id": "i1"}], "memories": []}
    stored = {k: v for k, v in top.items() if k != "score"}
    assert await list_all(client) == [stored]
    r = await client.get(f"/v1/users/u1/memories/{top['id']}")
    assert r.status == 200 and await r.json() == stored


async def test_recall_ranks_by_cosine_then_id(client, store):
    await seed(store, ITEM, A, B, C)
    await summarize(store)
    r = await client.get("/v1/users/u1/recall", params={"q": B, "k": "100"})
    memories = (await r.json())["memories"]
    assert len(memories) == 4 and memories[0]["text"] == B
    order = [(-m["score"], m["id"]) for m in memories]
    assert order == sorted(order)
    assert {m["kind"] for m in memories} == {"atomic", "summary"}


async def test_malformed_events_are_400(client, engine, pg):   # Review Focus 1, R11
    no_content = {k: v for k, v in BASE.items() if k != "content"}
    bodies = [json.dumps(BASE | patch) for patch in [
        {"version": "3"}, {"version": True}, {"version": 1.5}, {"version": 0}, {"version": 2**63},
        {"kind": "patch"}, {"content": None}, {"user_id": None}, {"item_id": ""},
        {"content": "a\x00b"}, {"content": "lone \ud800"}, {"item_id": "i\x00"}, {"source_id": "\udfff"},
    ]]
    bodies += [json.dumps(no_content), "not json", "", "[1, 2]", "{", b'{"user_id": "\xff"}']
    for body in bodies:
        r = await client.post("/v1/events", data=body)
        assert r.status == 400, body
        assert isinstance((await r.json())["error"], str)
    assert await engine.drain(5)
    assert await pg.fetchval("SELECT count(*) FROM items") == 0
    assert await pg.fetchval("SELECT count(*) FROM sources") == 0


async def test_recall_with_tokenless_query_and_bad_k(client, store):   # Review Focus 2
    await seed(store, ITEM, A, B)
    for q in ["!!!", ""]:
        r = await client.get("/v1/users/u1/recall", params={"q": q})
        assert r.status == 200
        memories = (await r.json())["memories"]
        assert [m["score"] for m in memories] == [0.0, 0.0]   # a zero query vector scores 0.0, never NaN
        assert [m["id"] for m in memories] == sorted(m["id"] for m in memories)   # ties by id
    assert (await client.get("/v1/users/u1/recall?q=!!!")).status == 200
    for k, expected in [("0", 1), ("-5", 1), ("1", 1), ("1000", 2)]:   # clamped to 1..100
        r = await client.get("/v1/users/u1/recall", params={"q": "x", "k": k})
        assert r.status == 200 and len((await r.json())["memories"]) == expected, k
    for query in ["q=x&k=abc", "q=x&k=1.5", "q=x&k=", "k=3", ""]:   # junk k or no q
        r = await client.get(f"/v1/users/u1/recall?{query}")
        assert r.status == 400, query
        assert "error" in await r.json()
    r = await client.get("/v1/users/nobody/recall", params={"q": A})
    assert r.status == 200 and await r.json() == {"memories": []}


async def test_list_pagination_visits_every_memory_once(client, store):
    await seed(store, ITEM, A, B, C, D)
    await summarize(store)
    everything = await list_all(client)
    assert len(everything) == 5 and sum(m["kind"] == "summary" for m in everything) == 1

    seen, sizes, cursor = [], [], None
    while True:
        r = await client.get("/v1/users/u1/memories", params={"limit": "2"} | ({"cursor": cursor} if cursor else {}))
        assert r.status == 200
        page = await r.json()
        sizes.append(len(page["memories"]))
        seen += page["memories"]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert sizes == [2, 2, 1]
    assert sorted(seen, key=lambda m: m["id"]) == sorted(everything, key=lambda m: m["id"])

    r = await client.get("/v1/users/u1/memories", params={"limit": "0"})   # clamped to 1
    page = await r.json()
    assert len(page["memories"]) == 1 and page["next_cursor"] == page["memories"][0]["id"]
    r = await client.get("/v1/users/u1/memories", params={"limit": "5"})   # exactly the last page
    assert (await r.json())["next_cursor"] is None
    for limit in ["abc", "2.0", ""]:
        r = await client.get("/v1/users/u1/memories", params={"limit": limit})
        assert r.status == 400 and "error" in await r.json()
    assert await list_all(client, "nobody") == []


async def test_get_memory_404_after_forget(client, store):
    await seed(store, ITEM, A)
    [memory] = await list_all(client)
    r = await client.get(f"/v1/users/u1/memories/{memory['id']}")
    assert r.status == 200 and await r.json() == memory

    r = await client.delete("/v1/users/u1/items/gmail/i1")
    assert r.status == 200 and await r.json() == {"ok": True}
    for path in [f"/v1/users/u1/memories/{memory['id']}", f"/v1/users/u2/memories/{memory['id']}",
                 "/v1/users/u1/memories/mem_a_0000", "/v1/users/u1/memories/bogus"]:
        r = await client.get(path)
        assert r.status == 404 and await r.json() == {"error": "not found"}, path


async def test_delete_disconnect_connect_are_idempotent_2xx(client, store):
    await seed(store, ITEM, A)
    for _ in range(2):
        r = await client.delete("/v1/users/u1/items/gmail/never-seen")
        assert r.status == 200 and await r.json() == {"ok": True}
    for _ in range(2):
        r = await client.post("/v1/users/u1/sources/gmail/disconnect", json={})
        assert r.status == 200 and await r.json() == {"ok": True}
    assert await list_all(client) == []
    for _ in range(2):
        r = await client.post("/v1/users/u1/sources/gmail/connect")   # empty body is fine too
        assert r.status == 200 and await r.json() == {"ok": True}
    assert [m["text"] for m in await list_all(client)] == [A]
    r = await client.post("/v1/users/u1/sources/never-seen/disconnect", json={})
    assert r.status == 200


async def test_writes_notify_the_engine_after_commit(client, engine, store):
    """Every write that leaves work behind tells the engine, so nothing waits for a restart."""

    async def settled():
        assert await engine.drain(15)
        assert await store.pending_items() == [] and await store.dirty_topics() == []

    for n, text in enumerate([A, B, C]):
        assert (await client.post("/v1/events", json=event(f"i{n}", text))).status == 200
    await settled()
    assert sum(m["kind"] == "summary" for m in await list_all(client)) == 1
    assert (await client.post("/v1/events", json=event("i0", "Thanks!", version=2))).status == 200
    await settled()   # the edit removed A: the summary went with it
    assert {m["text"] for m in await list_all(client)} == {B, C}
    assert (await client.post("/v1/events", json=event("i3", A, source_id="gcal"))).status == 200
    await settled()
    assert (await client.post("/v1/users/u1/sources/gcal/disconnect", json={})).status == 200
    await settled()
    assert (await client.post("/v1/users/u1/sources/gcal/connect", json={})).status == 200
    await settled()
    assert (await client.delete("/v1/users/u1/items/gmail/i1")).status == 200
    await settled()
    assert {m["text"] for m in await list_all(client)} == {A, C}
    assert (await client.post("/v1/events", json=BASE | {"item_id": "i2", "kind": "delete", "version": 9})).status == 200
    await settled()
    assert [m["text"] for m in await list_all(client)] == [A]


async def test_path_ids_postgres_cannot_store_are_400(client):   # R11, for IDs in the path
    for method, path in [("DELETE", "/v1/users/u%001/items/gmail/i1"), ("DELETE", "/v1/users/u1/items/gmail/i%00"),
                         ("POST", "/v1/users/u1/sources/s%00/disconnect"), ("GET", "/v1/users/u%00/memories"),
                         ("GET", "/v1/users/u%00/recall?q=x"), ("GET", "/v1/users/u1/memories/mem_a_%00")]:
        r = await client.request(method, path)
        assert r.status == 400 and "error" in await r.json(), path


# Past Postgres's btree row limit (about 2,700 bytes), and random, so it does not compress below it.
HUGE_ID = secrets.token_hex(2000)
ID_ROUTES = [("DELETE", "/v1/users/{}/items/gmail/i1"), ("DELETE", "/v1/users/u1/items/{}/i1"),
             ("DELETE", "/v1/users/u1/items/gmail/{}"), ("POST", "/v1/users/{}/sources/gmail/disconnect"),
             ("POST", "/v1/users/u1/sources/{}/connect"), ("GET", "/v1/users/{}/recall?q=x"),
             ("GET", "/v1/users/{}/memories"), ("GET", "/v1/users/{}/memories/mem_a_1")]


async def test_ids_outside_the_api_grammar_are_400(client, engine, pg):   # R21
    for value in INVALID_IDS + [HUGE_ID]:
        for field in ("user_id", "source_id", "item_id"):
            r = await client.post("/v1/events", data=json.dumps(BASE | {field: value}))
            assert r.status == 400 and "error" in await r.json(), (field, value[:20])
        if value in ("", "\ud800"):
            continue   # no route matches an empty segment, and a lone surrogate has no percent-encoding
        for method, route in ID_ROUTES:
            path = route.format(quote(value, safe=""))
            r = await client.request(method, path)
            assert r.status == 400 and "error" in await r.json(), (method, path[:80])
    assert await engine.drain(5)
    assert await pg.fetchval("SELECT count(*) FROM items") == 0
    assert await pg.fetchval("SELECT count(*) FROM sources") == 0


async def test_ids_in_the_api_grammar_are_accepted(client, store):   # R21, R38
    for value in VALID_IDS:
        r = await client.post("/v1/events", json=BASE | {"user_id": value, "source_id": value, "item_id": value})
        assert r.status == 200, value
    async with asyncio.timeout(10):   # each extraction writes the item's backer row, the widest key
        while await store.pending_items():
            await asyncio.sleep(0.01)
    for value in VALID_IDS:
        [memory] = await list_all(client, quote(value, safe=""))
        assert memory["lineage"]["items"] == [{"source_id": value, "item_id": value}]
        for method, route in ID_ROUTES:
            path = route.format(quote(value, safe=""))
            r = await client.request(method, path)
            assert r.status == (404 if path.endswith("/mem_a_1") else 200), (method, path[:80])


async def test_health_is_503_until_ready(unready_client):   # Review Focus 4
    r = await unready_client.get("/v1/health")
    assert r.status == 503 and "error" in await r.json()
    for method, path in [("POST", "/v1/events"), ("GET", "/v1/users/u1/recall?q=x"), ("GET", "/v1/users/u1/memories"),
                         ("GET", "/v1/users/u1/memories/mem_a_1"), ("DELETE", "/v1/users/u1/items/gmail/i1"),
                         ("POST", "/v1/users/u1/sources/gmail/connect")]:
        r = await unready_client.request(method, path, json=BASE)
        assert r.status == 503, path   # retryable: the harness tries writes again
    unready_client.server.app[STATE].ready = True
    r = await unready_client.get("/v1/health")
    assert r.status == 200 and await r.json() == {"ok": True}


# --- startup against a database that is not up yet ------------------------------------------------


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def dsn_via(port: int, **query: str) -> str:
    """TEST_DATABASE_URL, but at 127.0.0.1:port."""
    url = urlsplit(TEST_DATABASE_URL)
    return url._replace(netloc=f"{url.username}:{url.password}@127.0.0.1:{port}", query=urlencode(query)).geturl()


@contextlib.asynccontextmanager
async def tcp_proxy(port: int):
    """While the block runs, 127.0.0.1:port forwards to the test database: the database 'comes up'."""
    target = urlsplit(TEST_DATABASE_URL)
    writers: set[asyncio.StreamWriter] = set()

    async def pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while data := await reader.read(65536):
                writer.write(data)
                await writer.drain()
        except ConnectionError:
            pass
        finally:
            writer.close()

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        up_reader, up_writer = await asyncio.open_connection(target.hostname, target.port)
        writers.update((writer, up_writer))
        await asyncio.gather(pipe(reader, up_writer), pipe(up_reader, writer))

    server = await asyncio.start_server(handle, "127.0.0.1", port)
    try:
        yield
    finally:
        server.close()
        for writer in writers:
            writer.close()
        await server.wait_closed()


async def test_create_pool_waits_for_database():   # Review Focus 4, R5
    port = free_port()
    connecting = asyncio.create_task(create_pool(dsn_via(port), timeout_s=30, min_size=1, max_size=2))
    await asyncio.sleep(1.5)
    assert not connecting.done()   # nothing listens on the port yet: still retrying
    async with tcp_proxy(port):
        pool = await asyncio.wait_for(connecting, 10)
        try:
            assert await pool.fetchval("SELECT 1") == 1
        finally:
            await pool.close()


async def wait_for_status(http: aiohttp.ClientSession, url: str, status: int, timeout_s: float) -> int | None:
    """Poll GET url until it answers `status`. Returns the last status seen (None: never reachable)."""
    deadline = time.monotonic() + timeout_s
    seen = None
    while time.monotonic() < deadline:
        with contextlib.suppress(aiohttp.ClientConnectionError):
            async with http.get(url) as r:
                seen = r.status
            if seen == status:
                break
        await asyncio.sleep(0.05)
    return seen


@contextlib.asynccontextmanager
async def fresh_schema():
    """A new schema t_<hex> on the test database, dropped afterwards. Yields (name, admin connection)."""
    schema = "t_" + secrets.token_hex(8)
    admin = await asyncpg.connect(TEST_DATABASE_URL)
    await admin.execute(f"CREATE SCHEMA {schema}")
    try:
        yield schema, admin
    finally:
        await admin.execute(f"DROP SCHEMA {schema} CASCADE")
        await admin.close()


async def test_startup_answers_503_until_the_database_is_up(sidecar_url):   # Review Focus 4
    async with fresh_schema() as (schema, admin), aiohttp.ClientSession() as http:
        db_port, http_port = free_port(), free_port()
        base = f"http://127.0.0.1:{http_port}"
        stop = asyncio.Event()
        service = asyncio.create_task(
            serve(Config(dsn_via(db_port, search_path=schema), sidecar_url, http_port, 4, PERMANENT), stop)
        )
        try:
            assert await wait_for_status(http, base + "/v1/health", 503, 5) == 503   # listening before the DB is up
            await asyncio.sleep(1)
            assert await wait_for_status(http, base + "/v1/health", 200, 0.2) == 503   # still retrying, not crashed
            async with http.post(base + "/v1/events", json=BASE) as r:
                assert r.status == 503
            async with tcp_proxy(db_port):
                assert await wait_for_status(http, base + "/v1/health", 200, 20) == 200
                async with http.post(base + "/v1/events", json=BASE) as r:
                    assert r.status == 200
                stop.set()
                await asyncio.wait_for(service, 15)   # stops cleanly, closing its pool while the DB is up
        finally:
            stop.set()
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait_for(service, 15)
        assert await admin.fetchval(f"SELECT count(*) FROM {schema}.items") == 1


async def test_service_stops_if_the_dispatcher_fails(sidecar_url, monkeypatch):
    """A dead dispatcher would leave a service that acknowledges writes but never extracts them."""

    async def broken_run(self):
        raise RuntimeError("dispatcher bug")

    monkeypatch.setattr(Engine, "run", broken_run)
    async with fresh_schema() as (schema, _):
        config = Config(dsn_via(urlsplit(TEST_DATABASE_URL).port, search_path=schema), sidecar_url, free_port(), 4,
                        PERMANENT)
        service = asyncio.create_task(serve(config, asyncio.Event()))
        done, _ = await asyncio.wait({service}, timeout=15)
        if not done:   # it should have stopped by itself
            service.cancel()
            await asyncio.gather(service, return_exceptions=True)
        assert done, "the service kept running without its dispatcher"
        with pytest.raises(RuntimeError, match="dispatcher bug"):
            service.result()
