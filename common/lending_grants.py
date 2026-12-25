"""The life of a grant, the same wherever it is held (docs/LENDING.md).

The agent keeps its own grants in ``grants``; the hive keeps the ones it
lends in ``hive_grants``. Both follow one lifecycle, written once here: a row
is stored with only the hash of its one-time redeem code, the code is taken
once while the grant is live, a short-lived borrower token is signed for it,
and a revoke ends it and every token it issued by advancing its epoch.
"""
from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Optional

from common import lending_tokens
from common.logging import OPERATIONAL_CONSTRAINTS

#: The tables that hold grants. A table name is never taken from a request.
GRANT_TABLES = ("grants", "hive_grants")


class GrantRefused(Exception):
    """A code or token that does not stand for a live grant."""


def now() -> datetime:
    stamp = datetime.now(timezone.utc)
    return stamp


def hash_code(code: str) -> str:
    digest = hashlib.sha256(code.encode("utf-8"))
    return digest.hexdigest()


def _table(table: str) -> str:
    if table not in GRANT_TABLES:
        raise ValueError(f"not a grant table: {table}")
    return table


def is_live(row: Any, at: datetime) -> bool:
    """Whether a grant row exists, is unrevoked and is inside its window."""
    if row is None or row["revoked_at"] is not None:
        return False
    return datetime.fromisoformat(row["not_before"]) <= at < datetime.fromisoformat(row["expires_at"])


def find(conn: sqlite3.Connection, table: str, column: str, value: str) -> Any:
    """The grant row whose id or redeem hash is ``value``, or None."""
    if column not in ("grant_id", "redeem_hash"):
        raise ValueError(f"not a grant lookup column: {column}")
    cur = conn.cursor()
    cur.row_factory = sqlite3.Row  # this query only; the shared connection is untouched
    return cur.execute(f"SELECT * FROM {_table(table)} WHERE {column} = ?", (value,)).fetchone()


def store(
    conn: sqlite3.Connection,
    table: str,
    *,
    borrower: str,
    scopes: list[str],
    domains: list[str],
    ttl_seconds: int,
    max_missions: int,
    known_domains: Optional[set[str]] = None,
    extra: Optional[Mapping[str, str]] = None,
) -> dict[str, str]:
    """Check a grant's fields and store it; return its id, the one-time redeem
    code and its expiry. ``extra`` holds the columns only one holder keeps.
    ValueError when a field is outside its rule or bound."""
    lending_tokens.check_fields(scopes, domains, ttl_seconds, max_missions, known_domains)
    start = now()
    code = secrets.token_urlsafe(24)
    expires_at = start + timedelta(seconds=int(ttl_seconds))
    columns: dict[str, Any] = {
        "grant_id": uuid.uuid4().hex,
        **dict(extra or {}),
        "borrower": borrower,
        "scopes": json.dumps(sorted(set(scopes))),
        "domains": json.dumps(domains),
        "not_before": start.isoformat(),
        "expires_at": expires_at.isoformat(),
        "max_missions": int(max_missions),
        "redeem_hash": hash_code(code),
    }
    if not all(name.isidentifier() for name in columns):
        raise ValueError("grant column names must be plain identifiers")
    conn.execute(
        f"INSERT INTO {_table(table)}({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})",
        tuple(columns.values()),
    )
    conn.commit()
    return {"grant_id": columns["grant_id"], "redeem_code": code, "expires_at": columns["expires_at"]}


def live_for_code(conn: sqlite3.Connection, table: str, code: str, at: datetime) -> Any:
    """The live grant row a redeem code stands for; GrantRefused otherwise."""
    row = find(conn, table, "redeem_hash", hash_code(code))
    if not is_live(row, at):
        raise GrantRefused("code does not stand for a live grant")
    return row


def take_code(conn: sqlite3.Connection, table: str, row: Any) -> None:
    """Spend a grant's one-time code. The write re-checks what the read saw:
    a second redeem, or a revoke landing in between, is refused."""
    took = conn.execute(
        f"UPDATE {_table(table)} SET redeemed = 1 "
        "WHERE grant_id = ? AND redeemed = 0 AND revoked_at IS NULL AND epoch = ?",
        (row["grant_id"], row["epoch"]),
    ).rowcount
    conn.commit()
    if took != 1:
        raise GrantRefused("code already redeemed or revoked")


def sign_token(row: Any, secret: str, at: datetime, claims: Optional[Mapping[str, Any]] = None) -> dict[str, str]:
    """A borrower token for a grant row, signed with ``secret``'s derived key.
    It ends at the token lifetime or the grant's expiry, whichever is first."""
    ttl = int(OPERATIONAL_CONSTRAINTS["borrower_token_ttl_seconds"])
    exp = min(at + timedelta(seconds=ttl), datetime.fromisoformat(row["expires_at"]))
    token = lending_tokens.encode(
        {
            "sub": f"grant:{row['grant_id']}",
            "grant": row["grant_id"],
            "scope": json.loads(row["scopes"]),
            "domains": json.loads(row["domains"]),
            "epoch": row["epoch"],
            **dict(claims or {}),
            "jti": uuid.uuid4().hex,
            "iat": int(at.timestamp()),
            "exp": int(exp.timestamp()),
        },
        secret,
    )
    return {"token": token, "expires_at": exp.isoformat()}


def revoke(conn: sqlite3.Connection, table: str, grant_id: str) -> bool:
    """End a grant and every token it issued; False when there is no such
    grant. The time of the first revoke is kept."""
    changed = conn.execute(
        f"UPDATE {_table(table)} SET revoked_at = COALESCE(revoked_at, ?), epoch = epoch + 1 WHERE grant_id = ?",
        (now().isoformat(), grant_id),
    ).rowcount
    conn.commit()
    return changed == 1
