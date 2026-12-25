"""Block registry updates from the hive (spec Section 8.6): the higher
version_clock wins, and a block a running mission was planned on is never
swapped under it. The mission finishes on the old version, with a WARNING,
and the registry reloads afterwards.

Blocks and missions here are made up for the test; no kit is named.
"""
from __future__ import annotations

from typing import Any

import pytest

from agent import comms as comms_module
from agent.comms import CommsLink
from agent.memory import LocalStore, SyncEngine
from agent.orchestrator.engine import HeadlessOrchestrator
from agent.swarm.registry import BlockRegistry
from common.models.schemas import BlockDef, MissionProfile, StepOutput


def _block(name: str, version: int, depends_on: str | None = None, prompt: str = "probe") -> BlockDef:
    return BlockDef(
        block_id=name,
        name=f"probe {name}",
        domain="probe",
        input_schema={"type": "object"},
        output_json_schema={"type": "object"},
        system_prompt_template=prompt,
        dependencies=[depends_on] if depends_on else [],
        version_clock=version,
    )


class _Spawner:
    """Records the version each step ran on; `during` runs inside a named step."""

    def __init__(self, registry: BlockRegistry) -> None:
        self.registry = registry
        self.versions: dict[str, int] = {}
        self.during: dict[str, Any] = {}

    def run_block(self, step, upstream, evidence_paths) -> StepOutput:
        hook = self.during.get(step.block_id)
        if hook is not None:
            hook()
        self.versions[step.block_id] = self.registry.get(step.block_id).version_clock
        return StepOutput(step_id=step.step_id, block_id=step.block_id, output={},
                          validation_status="passed", execution_time_ms=1)


@pytest.fixture
def rig(tmp_path, monkeypatch):
    store = LocalStore(str(tmp_path / "agent.db"))
    registry = BlockRegistry()
    spawner = _Spawner(registry)
    link = CommsLink(HeadlessOrchestrator(registry, None, spawner, store))
    warnings: list[str] = []
    monkeypatch.setattr(comms_module._logger, "warning", warnings.append)
    return {"store": store, "registry": registry, "spawner": spawner, "link": link, "warnings": warnings}


def _stored(store: LocalStore) -> dict[str, int]:
    return {b.block_id: b.version_clock for b in store.load_blocks()}


def _run(rig, names: list[str]) -> str:
    profile = MissionProfile(natural_language="run " + " ".join(names), domain_hint="probe")
    assert rig["link"].enqueue(profile)
    rig["link"]._run_one(rig["link"].queue.popleft())
    return profile.mission_id


@pytest.mark.parametrize("held, incoming, kept", [(3, 4, 4), (3, 3, 3), (3, 2, 3), (7, 1, 7), (1, 9, 9)])
def test_only_a_higher_version_clock_replaces_a_block(rig, held, incoming, kept):
    rig["link"].update_blocks([_block("alpha", held, prompt="held")])
    rig["link"].update_blocks([_block("alpha", incoming, prompt="incoming")])
    assert rig["registry"].get("alpha").version_clock == kept
    assert rig["registry"].get("alpha").system_prompt_template == ("incoming" if kept != held else "held")
    assert _stored(rig["store"]) == {"alpha": kept}


def test_a_block_the_agent_has_never_held_is_loaded(rig):
    rig["link"].update_blocks([_block("alpha", 1), _block("bravo", 5)])
    assert {b.block_id: b.version_clock for b in rig["registry"].all_blocks()} == {"alpha": 1, "bravo": 5}


@pytest.mark.parametrize("names, updated", [(["alpha", "bravo"], "bravo"), (["north", "east", "south"], "north")])
def test_a_running_mission_finishes_on_the_old_version_then_the_block_reloads(rig, names, updated):
    link, registry, spawner = rig["link"], rig["registry"], rig["spawner"]
    link.update_blocks([_block(n, 2, names[i - 1] if i else None) for i, n in enumerate(names)])
    depends_on = names[names.index(updated) - 1] if names.index(updated) else None
    # The update arrives while the mission's first step is running.
    spawner.during[names[0]] = lambda: link.update_blocks([_block(updated, 3, depends_on)])

    mission_id = _run(rig, names)

    assert spawner.versions == {n: 2 for n in names}, "the mission ran on a block swapped under it"
    assert rig["store"].get_mission_result(mission_id)["status"] == "success"
    assert registry.get(updated).version_clock == 3, "the block did not reload after the mission"
    assert _stored(rig["store"])[updated] == 3
    assert len(rig["warnings"]) == 1 and updated in rig["warnings"][0]

    # The next mission is planned and run on the new version.
    spawner.during.clear()
    _run(rig, names)
    assert spawner.versions[updated] == 3


def test_a_block_the_running_mission_does_not_use_is_loaded_at_once(rig):
    link, registry, spawner = rig["link"], rig["registry"], rig["spawner"]
    link.update_blocks([_block("alpha", 1), _block("zulu", 1)])
    seen: dict[str, int] = {}

    def arrive() -> None:
        link.update_blocks([_block("zulu", 2)])
        seen["zulu"] = registry.get("zulu").version_clock

    spawner.during["alpha"] = arrive
    _run(rig, ["alpha"])
    assert seen == {"zulu": 2}
    assert rig["warnings"] == []


def test_the_newest_of_several_updates_that_waited_is_the_one_loaded(rig):
    link, registry, spawner = rig["link"], rig["registry"], rig["spawner"]
    link.update_blocks([_block("alpha", 1)])

    def arrive() -> None:
        link.update_blocks([_block("alpha", 5)])
        link.update_blocks([_block("alpha", 4)])

    spawner.during["alpha"] = arrive
    _run(rig, ["alpha"])
    assert spawner.versions == {"alpha": 1}
    assert registry.get("alpha").version_clock == 5
    assert _stored(rig["store"]) == {"alpha": 5}


def test_a_mission_the_agent_fails_on_still_releases_the_blocks_that_waited(rig):
    link, registry, spawner = rig["link"], rig["registry"], rig["spawner"]
    link.update_blocks([_block("alpha", 1)])

    def arrive() -> None:
        link.update_blocks([_block("alpha", 2)])
        raise RuntimeError("the step broke")

    spawner.during["alpha"] = arrive
    mission_id = _run(rig, ["alpha"])
    assert rig["store"].get_mission_result(mission_id)["status"] == "failure"
    assert registry.get("alpha").version_clock == 2


def test_the_hives_block_update_message_goes_through_the_version_rule(rig):
    engine = SyncEngine(rig["store"], "agent-x", "http://hive.invalid", "token", comms=rig["link"])
    rig["link"].update_blocks([_block("alpha", 6)])
    message = {"msg_type": "block_update", "session_id": "admin", "vector_clock": {},
               "payload": {"blocks": [_block("alpha", 2).model_dump(mode="json"),
                                      _block("bravo", 1).model_dump(mode="json")]}}
    engine._handle_message(message)
    assert {b.block_id: b.version_clock for b in rig["registry"].all_blocks()} == {"alpha": 6, "bravo": 1}
    assert _stored(rig["store"]) == {"alpha": 6, "bravo": 1}
