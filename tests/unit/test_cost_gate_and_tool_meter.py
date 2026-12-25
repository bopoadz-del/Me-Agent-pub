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


# --- the model-call meter -----------------------------------------------------

class _ScriptedModel:
    """Answers with the next scripted reply and reports the next token count."""

    def __init__(self, replies, tokens):
        self.replies, self.tokens, self.last_usage = list(replies), list(tokens), None

    def generate(self, prompt, system, format="json"):
        count = self.tokens.pop(0)
        self.last_usage = {"model_tokens": count} if count is not None else None
        return self.replies.pop(0)


@pytest.mark.parametrize(
    "replies, tokens, calls, total",
    [
        ([{"result": {"x": 1}, "cite": []}], [7], 1, 7),
        # A reply that is not an object is asked again: two calls, both counted.
        (["not an object", {"result": {"x": 2}, "cite": []}], [5, 11], 2, 16),
        # A model that reports no token count is still one call; no tokens are invented.
        ([{"result": {"x": 3}, "cite": []}], [None], 1, None),
    ],
)
def test_the_child_counts_each_model_call_and_the_tokens_it_reports(monkeypatch, replies, tokens, calls, total):
    import os
    import queue

    monkeypatch.setattr(spawner, "_child_llm", lambda: _ScriptedModel(replies, tokens))
    block = BlockDef(block_id="probe", name="probe", domain="probe", input_schema={"type": "object"},
                     output_json_schema={"type": "object"}, system_prompt_template="probe")
    step = {"step_id": "s1", "block_id": "probe", "depends_on": [], "prompt_scope": "probe",
            "estimated_cost_usd": 0.0}
    out: queue.Queue = queue.Queue()
    spawner._child_worker(block.model_dump(mode="json"), step, [], {}, dict(os.environ), out)
    reply = out.get_nowait()
    assert reply["ok"] is True and reply["usage"]["model_calls"] == calls
    assert reply["usage"].get("model_tokens") == total


# --- the runner seam's child ----------------------------------------------------

def _raises(exc):
    def runner(_step, _context, _paths):
        raise exc
    return runner


@pytest.mark.parametrize(
    "runner, reply",
    [
        (lambda step, ctx, paths: {"saw": [step.block_id, ctx, paths]},
         {"ok": True, "output": {"saw": ["probe", {"up": 1}, ["a.txt"]]}}),
        (lambda step, ctx, paths: 7, {"ok": True, "output": {"value": 7}}),
        (_raises(ValueError("Broken Part")), {"ok": False, "output": {"reason": "Broken Part"}}),
        (_raises(spawner.AirGapError("Blocked HERE")), {"ok": False, "output": {"reason": "blocked here"}}),
    ],
)
def test_a_runner_child_reports_what_its_runner_did(runner, reply):
    import os
    import queue

    block = BlockDef(block_id="probe", name="probe", domain="probe", input_schema={"type": "object"},
                     output_json_schema={"type": "object"}, system_prompt_template="probe")
    step = {"step_id": "s1", "block_id": "probe", "depends_on": [], "prompt_scope": "probe",
            "estimated_cost_usd": 0.0}
    out: queue.Queue = queue.Queue()
    spawner._child_runner_worker(
        runner, block.model_dump(mode="json"), step, ["a.txt"], {"up": 1}, dict(os.environ), out)
    assert out.get_nowait() == reply
