"""Embeddings kept beside memory deltas (spec section 5).

``memories_vec`` is a sqlite-vec table whose rows share the rowid of the
``memory_deltas`` row they describe. The hive and the agent both keep it, and
both go through here: one size check (a wrong-sized vector is a hard error,
never a silent cast), one way to store, read back and search.
"""
from __future__ import annotations

import json
import sqlite3
import struct
from typing import Any, Optional

from common.storage.db import embedding_dim

#: sqlite-vec answers at most this many neighbours to one query.
MAX_NEIGHBOURS = 4096


def checked(embedding: Any) -> list[float]:
    """``embedding`` as floats when it is a vector of the configured size;
    ValueError otherwise."""
    size = len(embedding) if isinstance(embedding, (list, tuple)) else None
    if size != embedding_dim():
        raise ValueError(f"embedding dimension mismatch: got {size}, expected {embedding_dim()}")
    if not all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in embedding):
        raise ValueError("embedding must be a list of numbers")
    return [float(x) for x in embedding]


def put(conn: sqlite3.Connection, rowid: int, embedding: Any) -> None:
    """Make ``embedding`` the vector of the delta at ``rowid``, replacing one
    already there. Does not commit: a delta and its vector land together."""
    vector = checked(embedding)
    conn.execute("DELETE FROM memories_vec WHERE rowid = ?", (int(rowid),))
    conn.execute("INSERT INTO memories_vec(rowid, embedding) VALUES (?, ?)", (int(rowid), json.dumps(vector)))


def drop(conn: sqlite3.Connection, rowid: int) -> None:
    """Forget the vector of the delta at ``rowid``, if it has one. Does not commit."""
    removed = conn.execute("DELETE FROM memories_vec WHERE rowid = ?", (int(rowid),))
    removed.close()


def get(conn: sqlite3.Connection, rowid: int) -> Optional[list[float]]:
    """The vector stored for the delta at ``rowid``, or None when it has none."""
    row = conn.execute("SELECT embedding FROM memories_vec WHERE rowid = ?", (int(rowid),)).fetchone()
    if row is None:
        return None
    blob = bytes(row[0])
    return list(struct.unpack(f"<{len(blob) // 4}f", blob))


def nearest(conn: sqlite3.Connection, query: Any, limit: int) -> list[dict[str, Any]]:
    """The stored memories closest to ``query``, nearest first, at most ``limit``.

    Only what a key holds now can be found: a delta that a later delta for the
    same key has replaced or deleted is left out. ValueError for a query of
    the wrong size or a limit below 1. The search looks at the MAX_NEIGHBOURS
    nearest stored vectors."""
    vector = checked(query)
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        raise ValueError("limit must be a whole number, 1 or more")
    stored = conn.execute("SELECT count(*) FROM memories_vec").fetchone()[0]
    cur = conn.cursor()
    cur.row_factory = sqlite3.Row  # this query only; the shared connection is untouched
    rows = cur.execute(
        """
        SELECT m.delta_id, m.key, m.value, v.distance
        FROM memories_vec v
        JOIN memory_deltas m ON m.rowid = v.rowid
        WHERE v.embedding MATCH ? AND k = ?
          AND m.operation = 'upsert'
          AND NOT EXISTS (
              SELECT 1 FROM memory_deltas n
              WHERE n.key = m.key
                AND (n.timestamp > m.timestamp OR (n.timestamp = m.timestamp AND n.rowid > m.rowid))
          )
        ORDER BY v.distance
        """,
        (json.dumps(vector), min(int(stored), MAX_NEIGHBOURS)),
    ).fetchall()
    return [
        {"delta_id": row["delta_id"], "key": row["key"],
         "value": json.loads(row["value"]) if row["value"] is not None else None,
         "distance": float(row["distance"])}
        for row in rows[:limit]
    ]
