"""Comms link — hive commands and mission completion reporting."""
from __future__ import annotations

import os
import threading
from collections import deque
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from common.logging import OPERATIONAL_CONSTRAINTS, get_logger
from agent.orchestrator.engine import disk_over_limit
from agent.swarm.tools import intake_evidence
from common.models.schemas import ExecutionResult, MissionProfile, StepOutput

_logger = get_logger("agent.comms")


def mission_queue_max_depth() -> int:
    """The most missions that may wait: MISSION_QUEUE_MAX_DEPTH, else the
    mission_queue_max_depth constraint. Read when asked, so it can change."""
    raw = os.environ.get("MISSION_QUEUE_MAX_DEPTH")
    if raw is not None and str(raw).strip() != "":
        return max(0, int(raw))
    return int(OPERATIONAL_CONSTRAINTS["mission_queue_max_depth"])


def _agent_failure(mission_id: str, step: str, reason: str) -> ExecutionResult:
    """A mission the agent itself could not carry through: a failure whose
    cause is the agent, never the caller's input."""
    failed = StepOutput(
        step_id=step,
        block_id=step,
        output={"reason": reason, "cause": "agent"},
        validation_status="failed",
        execution_time_ms=0,
    )
    return ExecutionResult(mission_id=mission_id, status="failure", outputs=[failed], citations=[], confidence=0.0)


class CommsLink:
    def __init__(
        self,
        orchestrator: Any,
        publish_fn: Optional[Callable[[dict[str, Any]], None]] = None,
        model_gate: Any = None,
        poll_seconds: float = 5.0,
    ) -> None:
        self.orchestrator = orchestrator
        self.publish_fn = publish_fn
        # agent.model_server.ModelServerGate: a mission waits while the shared
        # Ollama server is busy with another model, and never evicts it.
        self.model_gate = model_gate
        self._poll_seconds = poll_seconds
        self._waiting: dict[str, str] = {}
        # Mission id -> the checkpoint a recovered mission resumes from.
        self._resume: dict[str, dict[str, Any]] = {}
        # The blocks the mission now running was planned on, and the newer
        # versions of them that wait for it to finish (spec Section 8.6).
        self._in_use: set[str] = set()
        self._pending_blocks: dict[str, Any] = {}
        self._max_depth = mission_queue_max_depth()
        # Manual capacity check — refuse rather than silently drop (deque maxlen).
        self.queue: deque[MissionProfile] = deque()
        self._lock = threading.Lock()
        self._worker: Optional[threading.Thread] = None
        self._stop = threading.Event()

    def start(self) -> None:
        if self._worker and self._worker.is_alive():
            return
        self._worker = threading.Thread(target=self._process_loop, name="comms-worker", daemon=True)
        self._worker.start()

    def stop(self) -> None:
        self._stop.set()
        if self._worker:
            self._worker.join(timeout=5.0)

    def enqueue(self, profile: MissionProfile) -> bool:
        with self._lock:
            if len(self.queue) >= self._max_depth:
                return False
            # Stored before it is queued: an accepted mission outlives a restart.
            saver = getattr(getattr(self.orchestrator, "store", None), "save_mission_profile", None)
            if saver is not None:
                saver(profile)
            self.queue.append(profile)
            return True

    def requeue(self, profile: MissionProfile, checkpoint: dict[str, Any], notify: bool = False) -> None:
        """Queue again a mission accepted before a restart. It was admitted
        then, so the depth limit does not turn it away; it resumes from its
        checkpoint. ``notify`` tells the hive (spec Section 7 step 5)."""
        with self._lock:
            self._resume[profile.mission_id] = dict(checkpoint)
            self.queue.append(profile)
        if notify:
            self._publish(
                {"msg_type": "command", "payload": {"action": "resume", "mission_id": profile.mission_id}}
            )

    def update_blocks(self, blocks: list[Any]) -> None:
        """A block registry update from the hive (spec Section 8.6). A block
        replaces the one held only when its version_clock is higher. A newer
        version of a block the running mission was planned on waits: the
        mission finishes on the old one, then the registry reloads."""
        registry = self.orchestrator.registry
        store = getattr(self.orchestrator, "store", None)
        with self._lock:
            newer = []
            for block in blocks:
                held = self._pending_blocks.get(block.block_id) or registry.get(block.block_id)
                if held is None or block.version_clock > held.version_clock:
                    newer.append(block)
            if newer and store is not None:
                store.apply_blocks(newer)
            for block in newer:
                if block.block_id in self._in_use:
                    self._pending_blocks[block.block_id] = block
                    _logger.warning(
                        f"block {block.block_id} version {block.version_clock} arrived while a mission "
                        "runs on the older version; the mission finishes on it, then the block reloads"
                    )
                else:
                    registry.register(block)

    def _release_blocks(self) -> None:
        """The mission is over: load the block versions that waited for it."""
        with self._lock:
            self._in_use = set()
            waited, self._pending_blocks = self._pending_blocks, {}
            for block in waited.values():
                self.orchestrator.registry.register(block)

    def abandon(self, mission_id: str, reason: str) -> None:
        """End, as the agent's own failure, a mission that cannot be resumed."""
        now = datetime.now(timezone.utc).isoformat()
        self._finish(mission_id, now, now, _agent_failure(mission_id, "recovery", reason))

    def waiting_reason(self, mission_id: str) -> Optional[str]:
        """Why a queued mission has not started yet, while it waits."""
        with self._lock:
            return self._waiting.get(mission_id)

    def is_queued(self, mission_id: str) -> bool:
        with self._lock:
            return mission_id in self._waiting or any(p.mission_id == mission_id for p in self.queue)

    def _mission_id_in_use(self, mission_id: str) -> bool:
        if self.is_queued(mission_id):
            return True
        store = getattr(self.orchestrator, "store", None)
        exists = getattr(store, "mission_exists", None)
        return bool(exists is not None and exists(mission_id))

    def queue_depth(self) -> int:
        with self._lock:
            return len(self.queue)

    def handle_command(self, payload: dict[str, Any]) -> None:
        action = payload.get("action")
        if action == "run_mission":
            raw = payload.get("profile") or payload
            profile = MissionProfile.model_validate(raw)
            try:
                # The disk limit POST /mission applies holds for a hive-sent mission too.
                if disk_over_limit(os.environ.get("DATA_DIR", "/data")):
                    raise PermissionError("disk limit exceeded")
                # A new mission takes a new id: reusing one would overwrite that
                # mission's state, result and evidence directory.
                if self._mission_id_in_use(profile.mission_id):
                    raise PermissionError(f"mission id already used: {profile.mission_id}")
                # Ruling 1: hive-sent evidence enters the whitelist the same way.
                profile.attached_evidence = intake_evidence(
                    profile.attached_evidence, profile.mission_id
                )
            except PermissionError as exc:
                _logger.warning(f"mission {profile.mission_id} refused at intake: {exc}")
                self._emit_block_update(
                    ExecutionResult(
                        mission_id=profile.mission_id,
                        status="failure",
                        outputs=[
                            StepOutput(
                                step_id="intake",
                                block_id="intake",
                                output={"reason": str(exc)},
                                validation_status="failed",
                                execution_time_ms=0,
                            )
                        ],
                        citations=[],
                        confidence=0.0,
                    )
                )
                return
            if not self.enqueue(profile):
                _logger.warning("mission queue saturated")
                return
        elif action == "status":
            status = {"queue_depth": self.queue_depth()}
            self._publish({"msg_type": "ack", "payload": status})

    def _process_loop(self) -> None:
        while not self._stop.is_set():
            profile: Optional[MissionProfile] = None
            with self._lock:
                if self.queue:
                    # Spec 8.2: the most urgent waiting mission (1 = highest),
                    # and among equals the one accepted first.
                    profile = min(self.queue, key=lambda waiting: waiting.priority)
                    self.queue.remove(profile)
            if profile is None:
                self._stop.wait(0.1)
                continue
            if not self._wait_for_model_server(profile.mission_id):
                return
            self._run_one(profile)

    def _run_one(self, profile: MissionProfile) -> None:
        """Run one mission to a terminal result, store and report it, and write
        its usage row if it was borrowed. A mission the agent itself crashes on
        ends as a failure, not as a dead worker."""
        started = datetime.now(timezone.utc).isoformat()
        with self._lock:
            checkpoint = self._resume.pop(profile.mission_id, None)
        try:
            with self._lock:
                # Planned and marked in use in one step: no update lands between.
                plan = self.orchestrator.resolve(profile)
                self._in_use = {step.block_id for step in plan.steps}
            if checkpoint is None:
                result = self.orchestrator.execute(plan)
            else:
                result = self.orchestrator.execute(plan, completed=checkpoint)
        except Exception as exc:  # noqa: BLE001 - the worker must outlive one mission
            _logger.error(f"mission {profile.mission_id} failed in the agent: {exc}")
            result = _agent_failure(profile.mission_id, "worker", f"the agent failed: {exc}")
        finally:
            self._release_blocks()
        self._finish(profile.mission_id, started, datetime.now(timezone.utc).isoformat(), result)

    def _finish(self, mission_id: str, started: str, ended: str, result: ExecutionResult) -> None:
        self._persist_result(result)
        self._emit_block_update(result)
        self._record_usage(mission_id, started, ended, result)

    def _record_usage(self, mission_id: str, started: str, ended: str, result: ExecutionResult) -> None:
        conn = getattr(getattr(self.orchestrator, "store", None), "conn", None)
        if conn is None:
            return
        try:
            from agent import lending, metering

            grant_id = lending.mission_grant(conn, mission_id)
            if grant_id is not None:
                metering.record(conn, grant_id=grant_id, mission_id=mission_id, started_at=started,
                                ended_at=ended, result=result)
        except Exception as exc:  # noqa: BLE001 - a bad write must not kill the worker
            _logger.error(f"failed to record usage for mission {mission_id}: {exc}")

    def _wait_for_model_server(self, mission_id: str) -> bool:
        """Hold the mission while the model server is busy. False when stopping."""
        if self.model_gate is None:
            return True
        while not self._stop.is_set():
            reason = self.model_gate.busy()
            if reason is None:
                with self._lock:
                    self._waiting.pop(mission_id, None)
                return True
            with self._lock:
                first = mission_id not in self._waiting
                self._waiting[mission_id] = reason
            if first:
                _logger.info(f"mission {mission_id}: {reason}")
            self._stop.wait(self._poll_seconds)
        return False

    def _persist_result(self, result: ExecutionResult) -> None:
        """Store the terminal result so the agent API can report it (Section 11.4 step 7).

        Publishing to the Hive alone left the agent unable to answer for its own
        missions. A store that cannot persist must not kill the worker thread.
        """
        store = getattr(self.orchestrator, "store", None)
        saver = getattr(store, "save_mission_result", None)
        if saver is None:
            return
        try:
            saver(result)
        except Exception as exc:  # noqa: BLE001 - worker must survive a bad write
            _logger.error(f"failed to persist mission result {result.mission_id}: {exc}")

    def _emit_block_update(self, result: ExecutionResult) -> None:
        # Payload MUST be a full ExecutionResult dump (schemas.py) — not a blocks registry push.
        payload = result.model_dump(mode="json")
        message = {
            "msg_type": "block_update",
            "session_id": "-",
            "payload": {
                "mission_id": payload["mission_id"],
                "status": payload["status"],
                "outputs": payload["outputs"],
                "citations": payload["citations"],
                "confidence": payload["confidence"],
            },
            "vector_clock": {},
        }
        self._publish(message)

    def _publish(self, message: dict[str, Any]) -> None:
        if self.publish_fn is not None:
            self.publish_fn(message)
