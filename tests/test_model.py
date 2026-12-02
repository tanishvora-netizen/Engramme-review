from types import SimpleNamespace

import pytest
from harness_lib.scenarios import SCENARIOS, Run
from harness_lib.workload import SOURCES

from app.model import (
    PERMANENT,
    RESTORES,
    Action,
    Event,
    Fact,
    ItemState,
    Memory,
    atomic_id,
    decide_event,
    diff_facts,
    summary_id,
)
from tests.helpers import INVALID_IDS, VALID_IDS

ID_FIELDS = ("user_id", "source_id", "item_id")


def upsert(**patch) -> dict:
    return {"user_id": "u1", "source_id": "s", "item_id": "i", "version": 1, "kind": "upsert", "content": "x"} | patch


def test_parse_valid_upsert_and_delete():
    e = Event.parse({"user_id": "u1", "source_id": "gmail", "item_id": "i-1", "version": 3,
                     "kind": "upsert", "content": "x", "occurred_at": "2026-01-01T00:00:00Z"})
    assert e.key == ("u1", "gmail", "i-1") and e.version == 3 and e.content == "x"
    d = Event.parse({"user_id": "u1", "source_id": "gmail", "item_id": "i-1", "version": 4, "kind": "delete"})
    assert d.kind == "delete" and d.content is None


@pytest.mark.parametrize("patch", [{"version": 0}, {"version": -1}, {"version": "3"}, {"version": True},
    {"version": 1.5}, {"version": 2**63}, {"kind": "patch"}, {"content": None}, {"user_id": 7}, {"item_id": ""}])
def test_parse_rejects(patch):
    body = {"user_id": "u1", "source_id": "s", "item_id": "i", "version": 1, "kind": "upsert", "content": "x"} | patch
    with pytest.raises(ValueError):
        Event.parse(body)


@pytest.mark.parametrize("patch", [{"content": "a\x00b"}, {"content": "lone \ud800 surrogate"},
    {"user_id": "u\x00"}, {"source_id": "\udfff"}, {"item_id": "i-\ud83d"}])
def test_parse_rejects_text_postgres_cannot_store(patch):   # R11: NUL and lone surrogates are a 400, not a DB error
    body = {"user_id": "u1", "source_id": "s", "item_id": "i", "version": 1, "kind": "upsert", "content": "x"} | patch
    with pytest.raises(ValueError):
        Event.parse(body)


def test_parse_accepts_any_other_unicode():
    body = {"user_id": "u-é", "source_id": "s", "item_id": "i", "version": 1, "kind": "upsert",
            "content": "Ana \U0001f469\u200d\U0001f4bb \u2028 tab\there"}
    assert Event.parse(body).content == "Ana \U0001f469\u200d\U0001f4bb \u2028 tab\there"


@pytest.mark.parametrize("value", VALID_IDS)
def test_parse_accepts_ids_in_the_api_grammar(value):   # R21
    for field in ID_FIELDS:
        assert getattr(Event.parse(upsert(**{field: value})), field) == value


@pytest.mark.parametrize("value", INVALID_IDS)
def test_parse_rejects_ids_outside_the_api_grammar(value):   # R21
    for field in ID_FIELDS:
        with pytest.raises(ValueError, match=field):
            Event.parse(upsert(**{field: value}))


@pytest.mark.parametrize("scenario", sorted(SCENARIOS))
def test_parse_accepts_every_id_the_harness_generates(scenario):   # R21
    run = Run(SimpleNamespace(seed=999_999, policy=PERMANENT, service=None), scenario)
    for user_id in run.users(10):
        for source_id in SOURCES:
            key = run.workload.new_item_key(user_id, source_id)
            assert Event.parse(upsert(**dict(zip(ID_FIELDS, key)))).key == key


def test_parse_accepts_the_largest_bigint_version():   # R6: versions are stored as BIGINT
    body = {"user_id": "u1", "source_id": "s", "item_id": "i", "version": 2**63 - 1, "kind": "upsert", "content": "x"}
    assert Event.parse(body).version == 2**63 - 1


@pytest.mark.parametrize("current,version,policy,expected", [
    (None, 1, PERMANENT, Action.APPLY),
    (ItemState(3, None), 3, PERMANENT, Action.IGNORE),
    (ItemState(3, None), 2, PERMANENT, Action.IGNORE),
    (ItemState(3, None), 4, PERMANENT, Action.APPLY),
    (ItemState(3, 3), 9, PERMANENT, Action.IGNORE),
    (ItemState(3, 3), 3, RESTORES, Action.IGNORE),
    (ItemState(3, 3), 4, RESTORES, Action.RESTORE),
    (ItemState(0, 0), 1, RESTORES, Action.RESTORE),   # user forgot an item we never saw
    (ItemState(0, 0), 1, PERMANENT, Action.IGNORE),
])
def test_decide_event_matches_reference(current, version, policy, expected):
    assert decide_event(current, version, policy) is expected


def test_diff_facts_by_key_and_dedupes():
    a, b, c = Fact("ka", "t", "A."), Fact("kb", "t", "B."), Fact("kc", "t", "C.")
    removed, added = diff_facts([a, b], [b, c, c])
    assert removed == [a] and added == [c]
    assert diff_facts([a], [a]) == ([], [])


def test_ids_are_stable_and_scoped_by_user():
    assert atomic_id("u1", "k") == atomic_id("u1", "k") != atomic_id("u2", "k")
    assert atomic_id("u1", "k").startswith("mem_a_") and len(atomic_id("u1", "k")) == 26
    assert summary_id("u1", "project:atlas").startswith("mem_s_")


def test_memory_to_json_shapes():
    atom = Memory("mem_a_1", "atomic", "project:atlas", "A.", "ka", (("gmail", "i1"),), (), (0.0,) * 64)
    j = atom.to_json(score=0.5)
    assert j == {"id": "mem_a_1", "kind": "atomic", "topic": "project:atlas", "text": "A.", "fact_key": "ka",
                 "lineage": {"items": [{"source_id": "gmail", "item_id": "i1"}], "memories": []}, "score": 0.5}
    summ = Memory("mem_s_1", "summary", "project:atlas", "Project Atlas: A.", None, (), ("mem_a_1",), (0.0,) * 64)
    assert "fact_key" not in summ.to_json() and summ.to_json()["lineage"]["memories"] == ["mem_a_1"]
