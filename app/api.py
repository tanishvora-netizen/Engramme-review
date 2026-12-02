"""HTTP routes, exactly as starter-kit/API.md describes them.

A write handler runs one Store transaction and replies 200 only once it has returned, i.e.
committed. Then it tells the engine about any work the write left (an item to extract, topics
to consolidate). The engine only queues it in memory, so if the process dies first, the
startup scan finds the same work in Postgres.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass

from aiohttp import web
from memkit.core import cosine, embed

from app.engine import Engine
from app.model import ID_FIELDS, Event, check_id, check_storable
from app.store import Store

log = logging.getLogger(__name__)

RECALL_K = (10, 1, 100)  # default, lowest, highest
LIST_LIMIT = (500, 1, 1000)
MAX_BODY_BYTES = 16 * 2**20  # aiohttp's default is 1 MiB, and a 413 would be fatal to the harness
OK = {"ok": True}


@dataclass
class AppState:
    store: Store | None = None
    engine: Engine | None = None
    ready: bool = False  # set once startup finished; until then every route answers 503


STATE = web.AppKey("state", AppState)


def build_app(state: AppState) -> web.Application:
    app = web.Application(middlewares=[_guard], client_max_size=MAX_BODY_BYTES)
    app[STATE] = state
    app.add_routes([
        web.get("/v1/health", health),
        web.post("/v1/events", post_event),
        web.delete("/v1/users/{user_id}/items/{source_id}/{item_id}", forget_item),
        web.post("/v1/users/{user_id}/sources/{source_id}/disconnect", disconnect),
        web.post("/v1/users/{user_id}/sources/{source_id}/connect", connect),
        web.get("/v1/users/{user_id}/recall", recall),
        web.get("/v1/users/{user_id}/memories", list_memories),
        web.get("/v1/users/{user_id}/memories/{memory_id}", get_memory),
    ])
    return app


@web.middleware
async def _guard(request: web.Request, handler) -> web.StreamResponse:
    """503 until ready (the harness retries it). An unexpected error is a JSON 500, never a 4xx:
    the harness treats a 4xx other than 429 as final."""
    if not request.app[STATE].ready and request.path != "/v1/health":
        return _error(503, "starting up")
    try:
        return await handler(request)
    except web.HTTPException:
        raise
    except Exception:
        log.exception("%s %s failed", request.method, request.path)
        return _error(500, "internal error")


# --- writes ---------------------------------------------------------------------------------------


async def post_event(request: web.Request) -> web.Response:
    state = request.app[STATE]
    try:
        event = Event.parse(json.loads(await request.read()))
    except (ValueError, RecursionError) as exc:  # bad JSON, bad UTF-8, too deeply nested, or not a valid event
        raise _bad_request(f"invalid event: {exc}") from None
    result = await state.store.ingest(event)
    if result.pending:
        state.engine.notify_item(event.key)
    if result.dirty_topics:
        state.engine.notify_topics(event.user_id, result.dirty_topics)
    return web.json_response(OK)


async def forget_item(request: web.Request) -> web.Response:
    state = request.app[STATE]
    user_id, source_id, item_id = _path(request, "user_id", "source_id", "item_id")
    dirty = await state.store.forget_item((user_id, source_id, item_id))
    if dirty:
        state.engine.notify_topics(user_id, dirty)
    return web.json_response(OK)


async def disconnect(request: web.Request) -> web.Response:
    return await _set_connected(request, False)


async def connect(request: web.Request) -> web.Response:
    return await _set_connected(request, True)


async def _set_connected(request: web.Request, connected: bool) -> web.Response:
    state = request.app[STATE]
    user_id, source_id = _path(request, "user_id", "source_id")
    dirty = await state.store.set_connected(user_id, source_id, connected)
    if dirty:
        state.engine.notify_topics(user_id, dirty)
    return web.json_response(OK)


# --- reads ----------------------------------------------------------------------------------------


async def recall(request: web.Request) -> web.Response:
    """The top k visible memories by cosine with embed(q), ties by id. embed() returns unit vectors,
    or all zeros for a query with no word tokens, which scores 0.0 against everything."""
    state = request.app[STATE]
    [user_id] = _path(request, "user_id")
    q = request.query.get("q")
    if q is None:
        raise _bad_request("q is required")
    k = _int_query(request, "k", *RECALL_K)
    query = embed(q)
    scored = [(cosine(query, m.embedding), m) for m in await state.store.visible_memories(user_id)]
    scored.sort(key=lambda sm: (-sm[0], sm[1].id))
    return web.json_response({"memories": [m.to_json(score) for score, m in scored[:k]]})


async def list_memories(request: web.Request) -> web.Response:
    """Keyset pagination by id: a page holds the memories after the cursor, and next_cursor is
    its last id, or null when no memory comes after it."""
    state = request.app[STATE]
    [user_id] = _path(request, "user_id")
    limit = _int_query(request, "limit", *LIST_LIMIT)
    cursor = request.query.get("cursor")
    memories = sorted(await state.store.visible_memories(user_id), key=lambda m: m.id)
    if cursor:
        memories = [m for m in memories if m.id > cursor]
    page = memories[:limit]
    next_cursor = page[-1].id if len(memories) > limit else None
    return web.json_response({"memories": [m.to_json() for m in page], "next_cursor": next_cursor})


async def get_memory(request: web.Request) -> web.Response:
    state = request.app[STATE]
    user_id, memory_id = _path(request, "user_id", "memory_id")
    memory = await state.store.get_memory(user_id, memory_id)
    if memory is None:
        return _error(404, "not found")
    return web.json_response(memory.to_json())


async def health(request: web.Request) -> web.Response:
    return web.json_response(OK) if request.app[STATE].ready else _error(503, "starting up")


# --- helpers --------------------------------------------------------------------------------------


def _error(status: int, message: str) -> web.Response:
    return web.json_response({"error": message}, status=status)


def _bad_request(message: str) -> web.HTTPBadRequest:
    return web.HTTPBadRequest(text=json.dumps({"error": message}), content_type="application/json")


def _path(request: web.Request, *names: str) -> list[str]:
    """The named path parameters, already percent-decoded. 400 for an ID outside the API.md grammar,
    or a memory ID Postgres cannot store."""
    values = [request.match_info[name] for name in names]
    try:
        for name, value in zip(names, values):
            if name in ID_FIELDS:
                check_id(name, value)
            else:
                check_storable(name, value)  # a memory ID is ours, and any other string is just not found
    except ValueError as exc:
        raise _bad_request(str(exc)) from None
    return values


def _int_query(request: web.Request, name: str, default: int, lowest: int, highest: int) -> int:
    """An integer query parameter, clamped to [lowest, highest]. 400 if it is not an integer."""
    raw = request.query.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise _bad_request(f"{name} must be an integer") from None
    return max(lowest, min(highest, value))
