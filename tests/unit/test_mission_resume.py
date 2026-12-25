"""Crash recovery (spec Section 7 step 5): a mission accepted before the agent
died is run to its end by the next boot, from its checkpoint.

The blocks, the mission text and the outputs here are made up for the test; no
kit is named. "Killed" is a worker that dies inside a step: the process is gone
before the step's output is checkpointed, which is what a kill leaves behind.
"""
from __future__ import annotations

import json
import time
from typing import Any

import pytest

from agent import bootstrapper, lending, metering
from agent.comms import CommsLink
from agent.memory import LocalStore
from agent.orchestrator.engine import HeadlessOrchestrator
from agent.swarm.registry import BlockRegistry
from common.logging import OPERATIONAL_CONSTRAINTS
from common.models.schemas import BlockDef, MissionProfile, StepOutput


class _Killed(BaseException):
    """The process dying: nothing in the agent catches it."""


def _chain(names: list[str]) -> list[BlockDef]:
    """Blocks that each depend on the one before, all named by the mission."""
    blocks = []
    for index, name in enumerate(names):
        blocks.append(
            BlockDef(
                block_id=name,
                name=f"probe {name}",
                domain="probe",
                input_schema={"type": "object"},
                output_json_schema={"type": "object"},
                system_prompt_template="probe",
                dependencies=[names[index - 1]] if index else [],
            )
        )
    return blocks


class _Spawner:
    """Runs a block by recording it; dies inside the block named in die_on."""

    def __init__(self, die_on: str | None = None) -> None:
        self.ran: list[str] = []
        self.saw: dict[str, dict[str, Any]] = {}
        self.die_on = die_on

    def run_block(self, step, upstream, evidence_paths) -> StepOutput:
        if step.block_id == self.die_on:
            raise _Killed(step.block_id)
        self.ran.append(step.block_id)
        self.saw[step.block_id] = dict(upstream)
        return StepOutput(
            step_id=step.step_id,
            block_id=step.block_id,
            output={"made_by": step.block_id, "citations": [{"source": "doc", "excerpt": step.block_id}]},
            validation_status="passed",
            execution_time_ms=1,
            usage={"tool_calls": 1, "model_calls": 1},
        )


def _runtime(db_path: str, names: list[str], spawner: _Spawner) -> dict[str, Any]:
    store = LocalStore(db_path)
    registry = BlockRegistry()
    for block in _chain(names):
        registry.register(block)
    orchestrator = HeadlessOrchestrator(registry, None, spawner, store)
    published: list[dict] = []
    comms = CommsLink(orchestrator, publish_fn=published.append)
    return {"store": store, "registry": registry, "orchestrator": orchestrator, "comms": comms,
            "sync_engine": object(), "published": published}


def _mission(names: list[str]) -> MissionProfile:
    return MissionProfile(natural_language="run " + " ".join(names), domain_hint="probe")


def _kill_inside(db_path: str, names: list[str], die_on: str) -> MissionProfile:
    """Accept a mission and die inside one of its steps."""
    runtime = _runtime(db_path, names, _Spawner(die_on=die_on))
    profile = _mission(names)
    assert runtime["comms"].enqueue(profile)
    with pytest.raises(_Killed):
        runtime["comms"]._run_one(runtime["comms"].queue.popleft())
    runtime["store"].conn.close()
    return profile


def _drain(runtime: dict[str, Any]) -> None:
    comms = runtime["comms"]
    while comms.queue:
        comms._run_one(comms.queue.popleft())


def _boot_and_drain(runtime: dict[str, Any], online: bool = True) -> None:
    bootstrapper._recover_missions(runtime, online=online)
    _drain(runtime)


@pytest.mark.parametrize(
    "names, die_on",
    [(["alpha", "bravo", "charlie"], "bravo"), (["north", "east", "south", "west"], "west")],
)
def test_a_mission_killed_mid_run_resumes_from_its_first_unfinished_step(tmp_path, names, die_on):
    db = str(tmp_path / "agent.db")
    profile = _kill_inside(db, names, die_on)
    before = names[: names.index(die_on)]

    spawner = _Spawner()
    runtime = _runtime(db, names, spawner)
    _boot_and_drain(runtime)

    # Only the steps that had not finished run again, each on its upstream's output.
    assert spawner.ran == names[names.index(die_on):]
    assert spawner.saw[die_on] == ({before[-1]: {"made_by": before[-1], "citations": [
        {"source": "doc", "excerpt": before[-1]}]}} if before else {})
    result = runtime["store"].get_mission_result(profile.mission_id)
    assert result["status"] == "success"
    assert [o["block_id"] for o in result["outputs"]] == names
    assert [c["excerpt"] for c in result["citations"]] == names
    row = runtime["store"].conn.execute(
        "SELECT resumed_from, checkpoint FROM missions WHERE mission_id = ?", (profile.mission_id,)
    ).fetchone()
    resumed_step = next(o["step_id"] for o in result["outputs"] if o["block_id"] == die_on)
    assert row["resumed_from"] == resumed_step


def test_a_mission_still_queued_at_the_kill_runs_after_the_restart(tmp_path):
    db = str(tmp_path / "agent.db")
    names = ["alpha", "bravo"]
    first = _runtime(db, names, _Spawner())
    waiting = [_mission(names), _mission(names)]
    for profile in waiting:
        assert first["comms"].enqueue(profile)
    first["store"].conn.close()

    spawner = _Spawner()
    runtime = _runtime(db, names, spawner)
    bootstrapper._recover_missions(runtime, online=True)

    # Back on the queue in the order they were accepted, and the hive is told.
    assert [p.mission_id for p in runtime["comms"].queue] == [p.mission_id for p in waiting]
    told = [m["payload"] for m in runtime["published"] if m["msg_type"] == "command"]
    assert told == [{"action": "resume", "mission_id": p.mission_id} for p in waiting]
    _drain(runtime)
    for profile in waiting:
        assert runtime["store"].get_mission_result(profile.mission_id)["status"] == "success"
    assert spawner.ran == names * 2


def test_an_airgapped_boot_resumes_without_telling_a_hive(tmp_path):
    db = str(tmp_path / "agent.db")
    profile = _kill_inside(db, ["alpha", "bravo"], "bravo")
    runtime = _runtime(db, ["alpha", "bravo"], _Spawner())
    _boot_and_drain(runtime, online=False)
    assert runtime["store"].get_mission_result(profile.mission_id)["status"] == "success"
    assert [m for m in runtime["published"] if m["msg_type"] == "command"] == []


def test_a_finished_mission_is_not_run_again(tmp_path):
    db = str(tmp_path / "agent.db")
    names = ["alpha", "bravo"]
    first = _runtime(db, names, _Spawner())
    assert first["comms"].enqueue(_mission(names))
    first["comms"]._run_one(first["comms"].queue.popleft())
    first["store"].conn.close()

    spawner = _Spawner()
    runtime = _runtime(db, names, spawner)
    _boot_and_drain(runtime)
    assert spawner.ran == []


def test_a_step_that_failed_before_the_kill_is_run_again_and_so_is_every_step_after_it(tmp_path):
    db = str(tmp_path / "agent.db")
    names = ["alpha", "bravo", "charlie"]
    profile = _kill_inside(db, names, "charlie")
    store = LocalStore(db)
    checkpoint = store.unfinished_missions()[0][0].checkpoint
    bravo = next(k for k, v in checkpoint.items() if v["block_id"] == "bravo")
    alpha = next(k for k, v in checkpoint.items() if v["block_id"] == "alpha")
    # alpha's output is the one that did not pass; bravo's passed on top of it.
    checkpoint[alpha]["validation_status"] = "failed"
    assert checkpoint[bravo]["validation_status"] == "passed"
    store.conn.execute("UPDATE missions SET checkpoint = json(?) WHERE mission_id = ?",
                       (json.dumps(checkpoint), profile.mission_id))
    store.conn.commit()
    store.conn.close()

    spawner = _Spawner()
    runtime = _runtime(db, names, spawner)
    _boot_and_drain(runtime)
    assert spawner.ran == names


def test_a_mission_with_no_stored_profile_ends_as_the_agents_failure(tmp_path):
    db = str(tmp_path / "agent.db")
    store = LocalStore(db)
    # A row as an agent before this change left it: running, profile never stored.
    store.conn.execute("INSERT INTO missions(mission_id, status, checkpoint, profile_json) "
                       "VALUES ('old-1', 'running', '{}', '{}')")
    store.conn.commit()
    store.conn.close()

    spawner = _Spawner()
    runtime = _runtime(db, ["alpha"], spawner)
    _boot_and_drain(runtime)
    result = runtime["store"].get_mission_result("old-1")
    assert result["status"] == "failure"
    assert result["outputs"][-1]["output"]["cause"] == "agent"
    assert spawner.ran == []
    assert runtime["store"].unfinished_missions() == []


def test_a_mission_the_agent_keeps_dying_on_is_given_up_after_the_limit(tmp_path):
    db = str(tmp_path / "agent.db")
    names = ["alpha", "bravo"]
    limit = int(OPERATIONAL_CONSTRAINTS["max_mission_resumes"])
    profile = _kill_inside(db, names, "bravo")
    for _ in range(limit):
        runtime = _runtime(db, names, _Spawner(die_on="bravo"))
        with pytest.raises(_Killed):
            _boot_and_drain(runtime)
        assert runtime["store"].get_mission_result(profile.mission_id) is None
        runtime["store"].conn.close()

    runtime = _runtime(db, names, _Spawner(die_on="bravo"))
    _boot_and_drain(runtime)
    result = runtime["store"].get_mission_result(profile.mission_id)
    assert result["status"] == "failure"
    assert result["outputs"][-1]["output"]["cause"] == "agent"


def test_a_borrowed_mission_killed_mid_run_is_metered_once_when_it_resumes(tmp_path):
    db = str(tmp_path / "agent.db")
    names = ["alpha", "bravo"]
    first = _runtime(db, names, _Spawner(die_on="bravo"))
    conn = first["store"].conn
    grant = lending.create_grant(conn, borrower="b", scopes=["mission:submit"], domains=["probe"],
                                 ttl_seconds=600, max_missions=2, known_domains={"probe"})
    profile = _mission(names)
    assert lending.claim_mission(conn, grant["grant_id"], profile.mission_id)
    assert first["comms"].enqueue(profile)
    with pytest.raises(_Killed):
        first["comms"]._run_one(first["comms"].queue.popleft())
    conn.close()

    runtime = _runtime(db, names, _Spawner())
    _boot_and_drain(runtime)
    rows = metering.usage(runtime["store"].conn, grant["grant_id"])
    assert [(r["mission_id"], r["outcome"], r["steps"], r["counted"]) for r in rows] == [
        (profile.mission_id, "completed", len(names), True)
    ]
    # The steps before the kill are in the record: one tool and one model call each.
    assert (rows[0]["tool_calls"], rows[0]["model_calls"]) == (len(names), len(names))


def test_the_queue_limit_does_not_turn_a_recovered_mission_away(tmp_path, monkeypatch):
    db = str(tmp_path / "agent.db")
    names = ["alpha"]
    first = _runtime(db, names, _Spawner())
    accepted = [_mission(names) for _ in range(3)]
    for profile in accepted:
        assert first["comms"].enqueue(profile)
    first["store"].conn.close()

    monkeypatch.setenv("MISSION_QUEUE_MAX_DEPTH", "1")
    runtime = _runtime(db, names, _Spawner())
    bootstrapper._recover_missions(runtime, online=False)
    assert len(runtime["comms"].queue) == len(accepted)
    assert not runtime["comms"].enqueue(_mission(names))


# --- queue order (spec 8.2) ---------------------------------------------------

@pytest.mark.parametrize(
    "priorities, order",
    [([5, 5, 5], [0, 1, 2]), ([5, 1, 3], [1, 2, 0]), ([9, 2, 2, 1], [3, 1, 2, 0]), ([10, 1], [1, 0])],
)
def test_the_worker_takes_the_most_urgent_mission_and_the_earliest_among_equals(tmp_path, priorities, order):
    names = ["alpha"]
    runtime = _runtime(str(tmp_path / "agent.db"), names, _Spawner())
    comms = runtime["comms"]
    accepted = []
    for priority in priorities:
        profile = MissionProfile(natural_language="run alpha", domain_hint="probe", priority=priority)
        assert comms.enqueue(profile)
        accepted.append(profile.mission_id)
    finished: list[str] = []
    comms.publish_fn = lambda message: finished.append(message["payload"]["mission_id"])
    comms.start()
    try:
        deadline = time.time() + 10
        while len(finished) < len(accepted) and time.time() < deadline:
            time.sleep(0.02)
    finally:
        comms.stop()
    assert finished == [accepted[i] for i in order]
