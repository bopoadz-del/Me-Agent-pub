"""Local memory store, retriever, and sync engine."""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from common.logging import OPERATIONAL_CONSTRAINTS, get_logger
from common.models.schemas import BlockDef, MemoryDelta, MissionState, StepOutput, SyncConflict
from common.storage import vectors
from common.storage.db import connect, migrate

_logger = get_logger("agent.memory")


def _ensure_agent_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS missions (
            mission_id TEXT PRIMARY KEY,
            status TEXT NOT NULL,
            checkpoint TEXT NOT NULL DEFAULT '{}',
            resumed_from TEXT,
            profile_json TEXT,
            result_json TEXT
        );
        CREATE TABLE IF NOT EXISTS agent_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """
    )
    # Agent DBs created before result persistence existed lack result_json.
    columns = {row[1] for row in conn.execute("PRAGMA table_info(missions)")}
    if "result_json" not in columns:
        conn.execute("ALTER TABLE missions ADD COLUMN result_json TEXT")
    if "resumes" not in columns:
        conn.execute("ALTER TABLE missions ADD COLUMN resumes INTEGER NOT NULL DEFAULT 0")
    conn.commit()


class LocalStore:
    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        parent = os.path.dirname(db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self.conn = connect(db_path)
        migrate(self.conn)
        _ensure_agent_tables(self.conn)
        self.last_profile: Any = None

    def apply_memory_dump(self, deltas: list[MemoryDelta]) -> None:
        """Store deltas with their embeddings, all of them or none. A delta
        delivered again replaces itself and keeps its row, which its vector shares."""
        try:
            for delta in deltas:
                row = self.conn.execute(
                    """
                    INSERT INTO memory_deltas
                        (delta_id, key, value, origin, vector_clock, operation, timestamp)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(delta_id) DO UPDATE SET
                        key = excluded.key, value = excluded.value, origin = excluded.origin,
                        vector_clock = excluded.vector_clock, operation = excluded.operation,
                        timestamp = excluded.timestamp
                    RETURNING rowid
                    """,
                    (
                        delta.delta_id,
                        delta.key,
                        json.dumps(delta.value) if delta.value is not None else None,
                        delta.origin,
                        json.dumps(delta.vector_clock),
                        delta.operation,
                        delta.timestamp.isoformat(),
                    ),
                ).fetchall()[0]
                if delta.embedding is None:
                    vectors.drop(self.conn, row[0])
                else:
                    vectors.put(self.conn, row[0], delta.embedding)
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    def apply_blocks(self, blocks: list[BlockDef]) -> None:
        for block in blocks:
            payload = block.model_dump(mode="json")
            self.conn.execute(
                """
                INSERT OR REPLACE INTO block_registry(block_id, def_json, version_clock)
                VALUES (?, ?, ?)
                """,
                (block.block_id, json.dumps(payload), block.version_clock),
            )
        self.conn.commit()

    def load_blocks(self) -> list[BlockDef]:
        rows = self.conn.execute("SELECT def_json FROM block_registry").fetchall()
        return [BlockDef.model_validate(json.loads(r["def_json"])) for r in rows]

    def save_mission_state(self, state: MissionState) -> None:
        # An upsert, not a replace: the stored profile and the row's place in
        # acceptance order (its rowid) outlive every state change.
        self.conn.execute(
            """
            INSERT INTO missions(mission_id, status, checkpoint, resumed_from, profile_json)
            VALUES (?, ?, ?, ?, '{}')
            ON CONFLICT(mission_id) DO UPDATE SET
                status = excluded.status,
                checkpoint = excluded.checkpoint,
                resumed_from = excluded.resumed_from
            """,
            (state.mission_id, state.status, json.dumps(state.checkpoint), state.resumed_from),
        )
        self.conn.commit()

    def save_mission_profile(self, profile: Any) -> None:
        """Store an accepted mission's profile, as queued, so a restart can
        rebuild its plan (spec Section 7 step 5). The profile is the one that
        left intake: its evidence paths are the mission's own copies."""
        self.conn.execute(
            """
            INSERT INTO missions(mission_id, status, checkpoint, resumed_from, profile_json)
            VALUES (?, 'queued', '{}', NULL, ?)
            ON CONFLICT(mission_id) DO UPDATE SET profile_json = excluded.profile_json
            """,
            (profile.mission_id, json.dumps(profile.model_dump(mode="json"))),
        )
        self.conn.commit()

    def unfinished_missions(self) -> list[tuple[MissionState, Optional[dict[str, Any]]]]:
        """Every mission with no stored result that was accepted and not
        finished, in acceptance order, with its stored profile (None when the
        row holds none). A mission is unfinished while it is queued, running or
        paused; one that reached a terminal status without its result being
        stored is unfinished too, when its profile is there to rebuild it."""
        rows = self.conn.execute(
            "SELECT mission_id, status, checkpoint, resumed_from, profile_json FROM missions "
            "WHERE result_json IS NULL ORDER BY rowid"
        ).fetchall()
        out: list[tuple[MissionState, Optional[dict[str, Any]]]] = []
        for row in rows:
            profile = json.loads(row["profile_json"] or "{}") or None
            if row["status"] not in ("queued", "running", "paused") and profile is None:
                continue
            state = MissionState(
                mission_id=row["mission_id"],
                status=row["status"],
                checkpoint=json.loads(row["checkpoint"] or "{}"),
                resumed_from=row["resumed_from"],
            )
            out.append((state, profile))
        return out

    def count_resume(self, mission_id: str) -> int:
        """Record one more boot that found this mission unfinished; the total."""
        self.conn.execute("UPDATE missions SET resumes = resumes + 1 WHERE mission_id = ?", (mission_id,))
        self.conn.commit()
        row = self.conn.execute("SELECT resumes FROM missions WHERE mission_id = ?", (mission_id,)).fetchone()
        return int(row["resumes"]) if row is not None else 0

    def save_mission_result(self, result: Any) -> None:
        """Persist the terminal ExecutionResult so the agent API can report it.

        The worker previously published the result to the Hive and discarded it, which
        left `GET /mission/{id}` unable to expose citations or confidence -- the two
        things spec Section 11.4 step 7 asserts.
        """
        payload = result.model_dump(mode="json")
        self.conn.execute(
            """
            INSERT INTO missions(mission_id, status, checkpoint, resumed_from, profile_json, result_json)
            VALUES (?, ?, '{}', NULL, '{}', ?)
            ON CONFLICT(mission_id) DO UPDATE SET
                status = excluded.status,
                result_json = excluded.result_json
            """,
            (payload["mission_id"], payload["status"], json.dumps(payload)),
        )
        self.conn.commit()

    def mission_exists(self, mission_id: str) -> bool:
        """True when a mission with this id has been stored (any status)."""
        row = self.conn.execute("SELECT 1 FROM missions WHERE mission_id = ?", (mission_id,)).fetchone()
        return row is not None

    def get_mission_result(self, mission_id: str) -> Optional[dict[str, Any]]:
        """Return the stored ExecutionResult dump, or None if the mission has not finished."""
        row = self.conn.execute(
            "SELECT result_json FROM missions WHERE mission_id = ?",
            (mission_id,),
        ).fetchone()
        if row is None or not row["result_json"]:
            return None
        return json.loads(row["result_json"])

    def update_mission_status(self, mission_id: str, status: str) -> None:
        self.conn.execute(
            "UPDATE missions SET status = ? WHERE mission_id = ?",
            (status, mission_id),
        )
        self.conn.commit()

    def checkpoint(self, mission_id: str, step_output: StepOutput) -> None:
        row = self.conn.execute(
            "SELECT checkpoint FROM missions WHERE mission_id = ?",
            (mission_id,),
        ).fetchone()
        data: dict[str, Any] = {}
        if row is not None and row["checkpoint"]:
            data = json.loads(row["checkpoint"])
        data[step_output.step_id] = step_output.model_dump(mode="json")
        self.conn.execute(
            "UPDATE missions SET checkpoint = ?, status = 'running' WHERE mission_id = ?",
            (json.dumps(data), mission_id),
        )
        self.conn.commit()

    def running_missions(self) -> list[MissionState]:
        rows = self.conn.execute(
            "SELECT mission_id, status, checkpoint, resumed_from FROM missions WHERE status = 'running'"
        ).fetchall()
        out: list[MissionState] = []
        for row in rows:
            out.append(
                MissionState(
                    mission_id=row["mission_id"],
                    status=row["status"],
                    checkpoint=json.loads(row["checkpoint"] or "{}"),
                    resumed_from=row["resumed_from"],
                )
            )
        return out

    def pause_running_missions(self) -> None:
        self.conn.execute("UPDATE missions SET status = 'paused' WHERE status = 'running'")
        self.conn.commit()

    def record_conflict(self, conflict: SyncConflict) -> None:
        self.conn.execute(
            """
            INSERT OR REPLACE INTO sync_conflicts
                (conflict_id, key, hive_value, agent_value, hive_clock, agent_clock,
                 winner, resolved_at, replayed)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                conflict.conflict_id,
                conflict.key,
                json.dumps(conflict.hive_value) if conflict.hive_value is not None else None,
                json.dumps(conflict.agent_value) if conflict.agent_value is not None else None,
                json.dumps(conflict.hive_clock),
                json.dumps(conflict.agent_clock),
                conflict.winner,
                conflict.resolved_at.isoformat(),
                1 if conflict.replayed else 0,
            ),
        )
        self.conn.commit()

    def list_conflicts(self) -> list[SyncConflict]:
        rows = self.conn.execute("SELECT * FROM sync_conflicts").fetchall()
        out: list[SyncConflict] = []
        for row in rows:
            out.append(
                SyncConflict(
                    conflict_id=row["conflict_id"],
                    key=row["key"],
                    hive_value=json.loads(row["hive_value"]) if row["hive_value"] else None,
                    agent_value=json.loads(row["agent_value"]) if row["agent_value"] else None,
                    hive_clock=json.loads(row["hive_clock"]),
                    agent_clock=json.loads(row["agent_clock"]),
                    winner=row["winner"],
                    resolved_at=datetime.fromisoformat(row["resolved_at"]),
                    replayed=bool(row["replayed"]),
                )
            )
        return out


@dataclass
class Retriever:
    store: Optional[LocalStore] = None

    def search_blocks(self, query: str) -> list[BlockDef]:
        if self.store is None:
            return []
        blocks = self.store.load_blocks()
        q = query.lower()
        return [b for b in blocks if q in b.domain.lower() or q in b.name.lower()]


class SyncEngine:
    """Background sync with hive; solo mode after threshold days unreachable."""

    def __init__(
        self,
        store: LocalStore,
        agent_id: str,
        hive_url_or_factory: Any,
        session_token_or_url: Optional[str] = None,
        comms: Any = None,
        reauth: Optional[Callable[[], str]] = None,
    ) -> None:
        self.store = store
        #: Logs in again and returns a fresh session token (the JWT expires).
        self.reauth = reauth
        self.agent_id = agent_id
        self.comms = comms
        if callable(hive_url_or_factory):
            self._ws_factory = hive_url_or_factory
            self.hive_url = str(session_token_or_url or "").rstrip("/")
            self.session_token = ""
        else:
            self._ws_factory = None
            self.hive_url = str(hive_url_or_factory).rstrip("/")
            self.session_token = str(session_token_or_url or "")
        self.vector_clock: dict[str, int] = {agent_id: 0}
        self.solo_mode = False
        self._last_success = time.time()
        self._last_warning = 0.0
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._outbound: deque[dict[str, Any]] = deque()
        self._out_lock = threading.Lock()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=asyncio.run, args=(self._async_loop(),), name="sync-engine", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5.0)

    def mark_success(self) -> None:
        self._last_success = time.time()
        self.solo_mode = False

    def mark_failure(self) -> None:
        threshold = OPERATIONAL_CONSTRAINTS["solo_mode_threshold_days"] * 86400
        if time.time() - self._last_success > threshold:
            self.solo_mode = True
            if time.time() - self._last_warning > 86400:
                _logger.warning("solo mode active — hive unreachable")
                self._last_warning = time.time()

    def send_outbound(self, message: dict[str, Any]) -> None:
        with self._out_lock:
            self._outbound.append(message)

    def _drain_outbound(self) -> list[dict[str, Any]]:
        with self._out_lock:
            items = list(self._outbound)
            self._outbound.clear()
        return items

    async def _async_loop(self) -> None:
        import websockets

        ws_url = self.hive_url.replace("http://", "ws://").replace("https://", "wss://") + "/sync"
        while not self._stop.is_set():
            try:
                if self._ws_factory is not None:
                    ws = await self._ws_factory()
                    await self._session(ws)
                else:
                    async with websockets.connect(ws_url) as ws:
                        await self._session(ws)
            except Exception as exc:
                self.mark_failure()
                self._renew_login(exc)
                await asyncio.sleep(2.0)

    def _session_expired(self) -> bool:
        """The session token is past (or within a minute of) its expiry. The
        agent cannot verify the hive's signature; it only reads the expiry."""
        import jwt

        try:
            claims = jwt.decode(self.session_token, options={"verify_signature": False})
        except jwt.PyJWTError:
            return True
        return float(claims.get("exp", 0)) - time.time() < 60

    def _renew_login(self, exc: BaseException) -> None:
        """Log in again when the hive refused the session (close 4401) or the
        token has expired. A failed login leaves the old token; the loop retries."""
        refused = getattr(getattr(exc, "rcvd", None), "code", None) == 4401
        if self.reauth is None or not (refused or self._session_expired()):
            return
        try:
            self.session_token = self.reauth()
        except Exception as err:  # noqa: BLE001 - the hive may be down; retry later
            _logger.warning(f"re-authentication failed: {err}")

    async def _session(self, ws: Any) -> None:
        await ws.send(json.dumps({"auth": self.session_token}))
        accepted = False
        while not self._stop.is_set():
            for outbound in self._drain_outbound():
                frame = {
                    "msg_type": outbound.get("msg_type", "block_update"),
                    "session_id": self.agent_id,
                    "payload": outbound.get("payload", outbound),
                    "vector_clock": outbound.get("vector_clock") or dict(self.vector_clock),
                }
                await ws.send(json.dumps(frame))
            await ws.send(
                json.dumps(
                    {
                        "msg_type": "heartbeat",
                        "session_id": self.agent_id,
                        "payload": {},
                        "vector_clock": dict(self.vector_clock),
                    }
                )
            )
            # Heartbeat may return multiple frames (deltas, commands, ack).
            while not self._stop.is_set():
                raw = await ws.recv()
                msg = json.loads(raw)
                self._handle_message(msg)
                if msg.get("msg_type") == "ack":
                    if not accepted:
                        # Only a reply proves the hive accepted the login.
                        accepted = True
                        self.mark_success()
                    break
            await asyncio.sleep(0.2)

    def _handle_message(self, msg: dict[str, Any]) -> None:
        msg_type = msg.get("msg_type")
        payload = msg.get("payload") or {}
        clock = msg.get("vector_clock") or {}
        if clock:
            for node, val in clock.items():
                self.vector_clock[node] = max(self.vector_clock.get(node, 0), int(val))
        if msg_type == "ack" and "grants" in payload:
            from agent import lending

            lending.record_hive_state(self.store.conn, payload["grants"])
        if msg_type == "memory_delta":
            delta = MemoryDelta(
                key=payload["key"],
                value=payload.get("value"),
                origin=payload.get("origin", "hive"),
                vector_clock=clock or {self.agent_id: self.vector_clock.get(self.agent_id, 0)},
                operation=payload.get("operation", "upsert"),
                embedding=payload.get("embedding"),
                # The hive's own id and time: a delta sent twice is one row, and
                # "the latest for a key" means what it means on the hive.
                **{name: payload[name] for name in ("delta_id", "timestamp") if payload.get(name)},
            )
            self.store.apply_memory_dump([delta])
        elif msg_type == "conflict":
            conflict = SyncConflict(
                conflict_id=payload.get("conflict_id", ""),
                key=payload.get("key", ""),
                hive_value=payload.get("hive_value"),
                agent_value=payload.get("agent_value"),
                hive_clock=clock,
                agent_clock=dict(self.vector_clock),
                winner="hive",
            )
            self.store.record_conflict(conflict)
        elif msg_type == "command" and self.comms is not None:
            self.comms.handle_command(payload)
        elif msg_type == "block_update":
            blocks_raw = payload.get("blocks") or []
            if blocks_raw:
                blocks = [BlockDef.model_validate(b) for b in blocks_raw]
                if self.comms is not None:
                    # Version compare and no swap under a running mission (8.6).
                    self.comms.update_blocks(blocks)
                else:
                    self.store.apply_blocks(blocks)
