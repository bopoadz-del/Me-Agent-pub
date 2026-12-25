"""The cost gate reads the owner's price, and the tool-call meter counts the
tool work a step did.

Before: every plan step was priced at a constant 0.05 USD no one had set, and
the child ran the calculator over every numeric token of the evidence, result
discarded, to make tool_calls (a billable unit) look busy.

Blocks, documents and formulas here are made up for the test; no kit is named.
"""
from __future__ import annotations

import pytest

from agent.orchestrator.engine import HeadlessOrchestrator
from agent.swarm import spawner
from agent.swarm.grounding import apply_formulas, chunk_evidence, parse_reply
from agent.swarm.registry import BlockRegistry
from common.models.schemas import BlockDef, MissionProfile


def _orchestrator(names: list[str]) -> HeadlessOrchestrator:
    registry = BlockRegistry()
    for index, name in enumerate(names):
        registry.register(BlockDef(
            block_id=name, name=f"probe {name}", domain="probe", input_schema={"type": "object"},
            output_json_schema={"type": "object"}, system_prompt_template="probe",
            dependencies=[names[index - 1]] if index else [],
        ))
    return HeadlessOrchestrator(registry, None, None, None)


def _names(count: int) -> list[str]:
    """Block names no one of which is the start of another."""
    return [f"unit{chr(97 + i // 26)}{chr(97 + i % 26)}x" for i in range(count)]


def _plan(names: list[str], cap: float):
    profile = MissionProfile(natural_language="run " + " ".join(names), domain_hint="probe", max_cost_usd=cap)
    return _orchestrator(names).resolve(profile)


@pytest.mark.parametrize("steps, cap", [(1, 0.01), (3, 0.0), (30, 1.0)])
def test_with_no_price_set_no_mission_is_refused_for_cost(monkeypatch, steps, cap):
    monkeypatch.delenv("STEP_COST_USD", raising=False)
    names = _names(steps)
    plan = _plan(names, cap)
    assert [s.block_id for s in plan.steps] == names
    assert {s.estimated_cost_usd for s in plan.steps} == {0.0}


@pytest.mark.parametrize(
    "price, steps, cap, refused",
    [("0.5", 2, 1.0, False), ("0.5", 3, 1.0, True), ("0.01", 4, 0.03, True), ("0.01", 3, 0.03, False),
     ("2", 1, 1.0, True)],
)
def test_the_owners_price_decides_the_cost_gate(monkeypatch, price, steps, cap, refused):
    monkeypatch.setenv("STEP_COST_USD", price)
    names = _names(steps)
    plan = _plan(names, cap)
    if refused:
        assert [(s.block_id, s.prompt_scope) for s in plan.steps] == [("__refusal__", "cost")]
    else:
        assert [s.estimated_cost_usd for s in plan.steps] == [float(price)] * steps


def test_a_negative_price_is_no_price(monkeypatch):
    monkeypatch.setenv("STEP_COST_USD", "-3")
    assert {s.estimated_cost_usd for s in _plan(["a1", "b2"], 0.0).steps} == {0.0}


# --- the tool-call meter ------------------------------------------------------

@pytest.mark.parametrize("documents", [1, 3])
def test_each_evidence_document_read_is_one_tool_call(tmp_path, monkeypatch, documents):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    root = tmp_path / "evidence" / "m"
    root.mkdir(parents=True)
    paths = []
    for index in range(documents):
        path = root / f"doc{index}.txt"
        # Many numbers on purpose: a number in the evidence is not a tool call.
        path.write_text("rate 12 per hour\nlimit 48 hours\ncode 7 9 11 13\n", encoding="utf-8")
        paths.append(str(path))
    usage = {"tool_calls": 0, "model_calls": 0}
    read = spawner._read_evidence(paths + [str(root / "absent.txt")], usage)
    assert [name for name, _text in read] == [f"doc{i}.txt" for i in range(documents)]
    assert usage == {"tool_calls": documents, "model_calls": 0}


CHUNKS = chunk_evidence([("sheet.txt", "width 4\nheight 6\ndepth 2\n")])


@pytest.mark.parametrize(
    "formulas, result, calls, computed",
    [
        ({"area": "width * height"}, {"area": 0}, 1, {"area": 24}),
        ({"area": "width * height", "volume": "width * height * depth"}, {"area": 0, "volume": 0}, 2,
         {"area": 24, "volume": 48}),
        # An operand the evidence does not hold: nothing is computed, nothing is counted.
        ({"area": "width * length"}, {"area": 5}, 0, {"area": 5}),
        # A formula for a field the reply does not carry is not evaluated.
        ({"area": "width * height"}, {"other": 1}, 0, {"other": 1}),
        ({}, {"area": 3}, 0, {"area": 3}),
    ],
)
def test_only_a_value_the_step_computed_counts_as_a_calculator_call(formulas, result, calls, computed):
    meter = {"tool_calls": 0}
    assert apply_formulas(result, CHUNKS, formulas, None, meter) == computed
    assert meter == {"tool_calls": calls}


def test_parse_reply_meters_the_formulas_it_applies():
    meter = {"tool_calls": 2}
    result, _citations, _unheld = parse_reply(
        {"result": {"area": 1}, "citations": [1, 2]}, CHUNKS, {"type": "object", "properties": {}},
        {"area": "width * height"}, None, meter=meter,
    )
    assert result["area"] == 24 and meter == {"tool_calls": 3}


def test_the_child_no_longer_runs_the_calculator_over_the_evidence():
    import inspect

    source = inspect.getsource(spawner._child_worker)
    assert "calculator" not in source
    assert "_read_evidence(evidence_paths, usage)" in source and "meter=usage" in source
