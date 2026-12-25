"""Lending, slice 2 (docs/LENDING.md, issue #19): grants held by the hive.

An admin lends one enrolled agent. The grant row names the agent; the one-time
redeem code is stored only as its hash. Redeeming signs a borrower token with
a key derived from THAT agent's enrolment secret (common/lending_tokens.py):
the agent can verify it, no other agent can, and no agent holds the hive's
key. Revoking advances the grant's epoch. Field rules and bounds are shared
with agent-held grants; the lifecycle itself is common/lending_grants.py.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any, Optional

from common import lending_grants
from common.lending_grants import GrantRefused  # noqa: F401  (the one refusal, re-exported for callers)

#: Where the hive keeps the grants it lends.
TABLE = "hive_grants"


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS hive_grants (
            grant_id TEXT PRIMARY KEY,
            agent_id TEXT NOT NULL,
            borrower TEXT NOT NULL,
            scopes TEXT NOT NULL,
            domains TEXT NOT NULL,
            not_before TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            max_missions INTEGER NOT NULL,
            redeem_hash TEXT NOT NULL UNIQUE,
            redeemed INTEGER NOT NULL DEFAULT 0,
            epoch INTEGER NOT NULL DEFAULT 0,
            revoked_at TEXT
        )
        """
    )
    conn.commit()


def _known_domains(conn: sqlite3.Connection) -> Optional[set[str]]:
    """The kit domains of the blocks the hive serves; None while it serves none."""
    domains = {json.loads(row[0]).get("domain") for row in conn.execute("SELECT def_json FROM block_registry")}
    domains.discard(None)
    return domains or None


def create_grant(
    conn: sqlite3.Connection,
    *,
    agent_id: str,
    borrower: str,
    scopes: list[str],
    domains: list[str],
    ttl_seconds: int,
    max_missions: int,
) -> dict[str, str]:
    """Store a grant for an enrolled agent; return its id, agent, the one-time
    redeem code and its expiry. ValueError for an unknown agent or a field
    outside its rule."""
    if conn.execute("SELECT 1 FROM agents WHERE agent_id = ?", (agent_id,)).fetchone() is None:
        raise ValueError(f"agent is not enrolled: {agent_id}")
    ensure_schema(conn)
    stored = lending_grants.store(
        conn, TABLE, borrower=borrower, scopes=scopes, domains=domains, ttl_seconds=ttl_seconds,
        max_missions=max_missions, known_domains=_known_domains(conn), extra={"agent_id": agent_id},
    )
    return {"grant_id": stored["grant_id"], "agent_id": agent_id, "redeem_code": stored["redeem_code"],
            "expires_at": stored["expires_at"]}


def redeem(conn: sqlite3.Connection, code: str) -> dict[str, str]:
    """Turn a one-time code into a borrower token for the grant's agent.
    GrantRefused for an unknown, used, revoked or out-of-window code."""
    ensure_schema(conn)
    at = lending_grants.now()
    row = lending_grants.live_for_code(conn, TABLE, code, at)
    agent = conn.execute("SELECT secret FROM agents WHERE agent_id = ?", (row["agent_id"],)).fetchone()
    if agent is None:
        raise GrantRefused("the grant's agent is no longer enrolled")
    lending_grants.take_code(conn, TABLE, row)
    return lending_grants.sign_token(
        row, str(agent["secret"]), at,
        {"agent": row["agent_id"], "borrower": row["borrower"], "max_missions": row["max_missions"]},
    )


def grant_state(conn: sqlite3.Connection, agent_id: str) -> dict[str, dict[str, Any]]:
    """What ``agent_id`` needs to honour its borrowers' tokens: epoch, revoked
    and expiry of every unexpired grant naming it, keyed by grant id."""
    ensure_schema(conn)
    rows = conn.execute(
        "SELECT grant_id, epoch, revoked_at, expires_at FROM hive_grants WHERE agent_id = ? AND expires_at > ?",
        (agent_id, lending_grants.now().isoformat()),
    ).fetchall()
    return {
        row["grant_id"]: {"epoch": row["epoch"], "revoked": row["revoked_at"] is not None,
                          "expires_at": row["expires_at"]}
        for row in rows
    }


def revoke(conn: sqlite3.Connection, grant_id: str) -> bool:
    """End a grant and every token it issued; False when there is no such grant."""
    ensure_schema(conn)
    return lending_grants.revoke(conn, TABLE, grant_id)
