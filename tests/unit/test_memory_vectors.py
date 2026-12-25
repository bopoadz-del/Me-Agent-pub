"""An embedding travels with its memory delta and can be searched on the agent.

Before: the hive stored embeddings and never sent them, the agent dropped any
it was given, and vector_search answered a failed search with the first rows
of the table. Vectors here are made up from the configured size.
"""
from __future__ import annotations

import json
import sqlite3

import pytest

from agent.memory import LocalStore, SyncEngine
from agent.swarm.tools import vector_search
from common.models.schemas import MemoryDelta
from common.storage import vectors
from common.storage.db import embedding_dim, open_db
from hive import sync as hive_sync
from hive.auth import _load_memory_dump


@pytest.fixture(params=[3, 16])
def size(request, monkeypatch):
    monkeypatch.setenv("EMBEDDING_DIM", str(request.param))
    assert embedding_dim() == request.param
    return request.param


def _axis(size: int, index: int, lean: float = 0.0) -> list[float]:
    """The unit vector on one axis, leaning a little towards the next."""
    vector = [0.0] * size
    vector[index] = 1.0
    vector[(index + 1) % size] = lean
    return vector


def _hive_with(conn, rows) -> None:
    for number, (key, value, operation, embedding) in enumerate(rows, start=1):
        hive_sync.insert_delta(conn, key=key, value=value, origin="hive", vector_clock={"hive": number},
                               operation=operation, embedding=embedding)


def _agent(tmp_path, name="agent.db"):
    path = str(tmp_path / name)
    store = LocalStore(path)
    return store, SyncEngine(store, "a1", "http://hive", "token"), path


def _keys(path, query, limit=5):
    return [hit["key"] for hit in vector_search(query, path, limit)]


def _beat(hive, engine) -> None:
    for message in hive_sync.heartbeat_response(hive, "a1", {}):
        engine._handle_message(json.loads(message.model_dump_json()))


def test_memories_sent_on_a_heartbeat_are_searchable_nearest_first(tmp_path, size):
    hive = open_db(str(tmp_path / "hive.db"))
    _hive_with(hive, [("north", {"n": 1}, "upsert", _axis(size, 0)),
                      ("east", {"n": 2}, "upsert", _axis(size, 1)),
                      ("plain", {"n": 3}, "upsert", None)])
    store, engine, path = _agent(tmp_path)
    _beat(hive, engine)
    assert _keys(path, _axis(size, 0, 0.1)) == ["north", "east"]
    assert _keys(path, _axis(size, 1, 0.1)) == ["east", "north"]
    assert _keys(path, _axis(size, 1), limit=1) == ["east"]
    hit = vector_search(_axis(size, 0), path, 1)[0]
    assert hit["value"] == {"n": 1} and hit["distance"] == pytest.approx(0.0, abs=1e-6)


def test_the_login_dump_carries_embeddings(tmp_path, size):
    hive = open_db(str(tmp_path / "hive.db"))
    _hive_with(hive, [("north", {"n": 1}, "upsert", _axis(size, 0)), ("plain", {"n": 2}, "upsert", None)])
    dump = _load_memory_dump(hive)
    assert [d.embedding for d in dump] == [_axis(size, 0), None]
    store, _engine, path = _agent(tmp_path)
    store.apply_memory_dump(dump)
    assert _keys(path, _axis(size, 0)) == ["north"]


def test_a_delta_delivered_twice_is_one_memory(tmp_path, size):
    hive = open_db(str(tmp_path / "hive.db"))
    _hive_with(hive, [("north", {"n": 1}, "upsert", _axis(size, 0))])
    store, engine, path = _agent(tmp_path)
    store.apply_memory_dump(_load_memory_dump(hive))
    _beat(hive, engine)
    _beat(hive, engine)
    assert store.conn.execute("SELECT COUNT(*) FROM memory_deltas").fetchone()[0] == 1
    assert _keys(path, _axis(size, 0)) == ["north"]


def test_only_what_a_key_holds_now_is_found(tmp_path, size):
    hive = open_db(str(tmp_path / "hive.db"))
    _hive_with(hive, [("moved", {"at": "old"}, "upsert", _axis(size, 0)),
                      ("moved", {"at": "new"}, "upsert", _axis(size, 1)),
                      ("gone", {"at": "x"}, "upsert", _axis(size, 0)),
                      ("gone", None, "delete", None)])
    _store, engine, path = _agent(tmp_path)
    _beat(hive, engine)
    hits = vector_search(_axis(size, 0), path, 5)
    assert [(h["key"], h["value"]) for h in hits] == [("moved", {"at": "new"})]


def test_an_agents_own_embedded_write_comes_back_searchable(tmp_path, size):
    hive = open_db(str(tmp_path / "hive.db"))
    _store, engine, path = _agent(tmp_path)
    for number, key in enumerate(("first", "second"), start=1):
        reply = hive_sync.handle_agent_delta(
            hive, "a1", {"key": key, "value": {"k": key}, "embedding": _axis(size, number)}, {"a1": number})
        for message in reply:
            engine._handle_message(json.loads(message.model_dump_json()))
    assert _keys(path, _axis(size, 2))[0] == "second"


@pytest.mark.parametrize("off", [-1, 1])
def test_a_wrong_sized_embedding_is_refused_with_a_reason_and_stores_nothing(tmp_path, size, off):
    hive = open_db(str(tmp_path / "hive.db"))
    reply = hive_sync.handle_agent_delta(
        hive, "a1", {"key": "k", "value": {"v": 1}, "embedding": [0.5] * (size + off)}, {"a1": 1})
    assert [m.msg_type for m in reply] == ["ack"] and "dimension mismatch" in reply[0].payload["refused"]
    assert hive.execute("SELECT COUNT(*) FROM memory_deltas").fetchone()[0] == 0
    store, _engine, _path = _agent(tmp_path)
    good = MemoryDelta(origin="hive", vector_clock={"hive": 1}, operation="upsert", key="good", value={})
    bad = good.model_copy(update={"delta_id": "bad", "key": "bad", "embedding": [0.5] * (size + off)})
    with pytest.raises(ValueError, match="dimension mismatch"):
        store.apply_memory_dump([good, bad])
    assert store.conn.execute("SELECT COUNT(*) FROM memory_deltas").fetchone()[0] == 0


def test_a_search_that_cannot_run_raises_instead_of_answering(tmp_path, size):
    store, _engine, path = _agent(tmp_path)
    store.apply_memory_dump([MemoryDelta(origin="hive", vector_clock={"hive": 1}, operation="upsert",
                                         key="k", value={"v": 1}, embedding=_axis(size, 0))])
    with pytest.raises(ValueError, match="dimension mismatch"):
        vector_search([1.0] * (size + 1), path)
    with pytest.raises(ValueError, match="limit"):
        vector_search(_axis(size, 0), path, 0)
    with pytest.raises(FileNotFoundError):
        vector_search(_axis(size, 0), str(tmp_path / "absent.db"))
    store.conn.execute("DROP TABLE memories_vec")
    store.conn.commit()
    with pytest.raises(sqlite3.Error):
        vector_search(_axis(size, 0), path)


def test_a_replaced_vector_leaves_no_old_one_behind(tmp_path, size):
    conn = open_db(str(tmp_path / "x.db"))
    vectors.put(conn, 7, _axis(size, 0))
    vectors.put(conn, 7, _axis(size, 1))
    assert vectors.get(conn, 7) == _axis(size, 1)
    vectors.drop(conn, 7)
    assert vectors.get(conn, 7) is None


@pytest.mark.parametrize("with_column", [True, False])
def test_preloaded_memories_keep_their_embedding_and_time(tmp_path, monkeypatch, size, with_column):
    from agent import bootstrapper

    preload = tmp_path / "preload"
    preload.mkdir()
    src = sqlite3.connect(str(preload / "memory.sqlite"))
    src.execute("CREATE TABLE memory_deltas (delta_id TEXT, key TEXT, value TEXT, origin TEXT, vector_clock TEXT, "
                "operation TEXT, timestamp TEXT" + (", embedding TEXT)" if with_column else ")"))
    row = ["d1", "north", '{"n": 1}', "hive", '{"hive": 1}', "upsert", "2026-01-02T03:04:05+00:00"]
    if with_column:
        row.append(json.dumps(_axis(size, 0)))
    src.execute(f"INSERT INTO memory_deltas VALUES ({', '.join('?' for _ in row)})", row)
    src.commit()
    src.close()
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("PRELOAD_DIR", str(preload))
    store, _engine, path = _agent(tmp_path)
    bootstrapper._load_preload(store)
    assert store.conn.execute("SELECT timestamp FROM memory_deltas").fetchone()[0] == row[6]
    assert _keys(path, _axis(size, 0)) == (["north"] if with_column else [])


UNSTORABLE = [float("nan"), float("inf"), float("-inf"), 1e300, 10**400]


@pytest.mark.parametrize("number", UNSTORABLE, ids=["nan", "inf", "minus-inf", "1e300", "huge-int"])
def test_a_number_that_cannot_be_stored_is_refused(tmp_path, size, number):
    hive = open_db(str(tmp_path / "hive.db"))
    reply = hive_sync.handle_agent_delta(
        hive, "a1", {"key": "k", "value": {"v": 1}, "embedding": [number] + [0.0] * (size - 1)}, {"a1": 1})
    assert [m.msg_type for m in reply] == ["ack"] and reply[0].payload["refused"]
    assert hive.execute("SELECT COUNT(*) FROM memory_deltas").fetchone()[0] == 0
    with pytest.raises(ValueError):
        vectors.nearest(hive, [number] + [0.0] * (size - 1), 1)


@pytest.mark.parametrize("number", [float("nan"), float("inf")])
def test_a_bad_vector_already_stored_does_not_stop_logins_heartbeats_or_searches(tmp_path, monkeypatch, size, number):
    """Databases written before the refusal can hold one."""
    import hashlib
    import hmac
    import struct

    from fastapi.testclient import TestClient

    from hive import admin_cli
    from hive.main import create_app

    db = str(tmp_path / "hive.db")
    secret = admin_cli.enroll_agent("a1", db_path=db)
    hive = open_db(db)
    _hive_with(hive, [("bad", {"n": 1}, "upsert", None), ("good", {"n": 2}, "upsert", _axis(size, 0))])
    rowid = hive.execute("SELECT rowid FROM memory_deltas WHERE key = 'bad'").fetchone()[0]
    hive.execute("INSERT INTO memories_vec(rowid, embedding) VALUES (?, ?)",
                 (rowid, struct.pack(f"<{size}f", number, *[0.0] * (size - 1))))
    hive.commit()

    for name in ("HIVE_DB_PATH", "HIVE_JWT_KEY", "DATA_DIR"):
        monkeypatch.setenv(name, str(tmp_path))  # create_app sets these; put them back afterwards
    client = TestClient(create_app(db_path=db, jwt_key="k" * 40))
    nonce = client.get("/auth/challenge", params={"agent_id": "a1"}).json()["nonce"]
    proof = hmac.new(secret.encode(), nonce.encode(), hashlib.sha256).hexdigest()
    login = client.post("/auth/prove", json={"agent_id": "a1", "nonce": nonce, "proof": proof})
    assert login.status_code == 200
    sent = {d["key"]: d["embedding"] for d in login.json()["memory_dump"]}
    assert sent == {"bad": None, "good": _axis(size, 0)}

    store, engine, path = _agent(tmp_path)
    _beat(hive, engine)
    assert store.conn.execute("SELECT COUNT(*) FROM memory_deltas").fetchone()[0] == 2
    assert _keys(path, _axis(size, 0)) == ["good"]
    assert [hit["key"] for hit in vectors.nearest(hive, _axis(size, 0), 5)] == ["good"]
