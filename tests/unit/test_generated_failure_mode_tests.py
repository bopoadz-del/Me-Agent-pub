"""The failure-mode test a kit compiles to runs the kit's refusal.

It used to assert that strings copied from the sheet equalled themselves, and
it gated CI. Now it puts the kit's own compiled blocks behind the orchestrator
and sends a mission with no evidence: the mission must come back refused. A
kit that declares a refusal no block enforces fails its own generated test.
"""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from domain_kits.compiler.engine import compile_sheet

REPO_ROOT = Path(__file__).resolve().parents[2]
SHEETS = sorted((REPO_ROOT / "domain-kits" / "sheets").glob("*.y*ml"))


def _run_generated(path: str) -> dict[str, object]:
    """Run every test function of a generated file; name -> None or its error."""
    scope: dict[str, object] = {}
    exec(compile(Path(path).read_text(encoding="utf-8"), path, "exec"), scope)  # noqa: S102 - our own output
    outcomes: dict[str, object] = {}
    for name, fn in scope.items():
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                outcomes[name] = None
            except AssertionError as exc:
                outcomes[name] = exc
    return outcomes


@pytest.mark.parametrize("sheet", SHEETS, ids=lambda p: p.stem)
def test_every_kits_generated_tests_run_its_refusal_and_pass(sheet, tmp_path):
    out = compile_sheet(sheet, out_dir=tmp_path / "blocks", tests_out_dir=tmp_path / "tests")
    assert out["tests"], "a kit ships at least one failure mode"
    for path in out["tests"]:
        outcomes = _run_generated(path)
        assert any(name.endswith("_a_mission_with_no_evidence_is_refused") for name in outcomes)
        assert all(error is None for error in outcomes.values()), outcomes


def _made_up_sheet(tmp_path: Path, name: str, evidence_standard: str | None) -> Path:
    """A kit invented for the test: one table, one failure mode."""
    table = {"name": "rates", "description": "rates by kind", "columns": [{"name": "kind", "type": "string"}, {"name": "rate", "type": "number"}],
             "rows": [{"kind": "small", "rate": 3}, {"kind": "large", "rate": 8}]}
    if evidence_standard is not None:
        table["evidence_standard"] = evidence_standard
    sheet = {
        "domain": name,
        "version": 1,
        "data_tables": [table],
        "failure_modes": [{
            "name": "missing_rate_evidence",
            "description": "Refuse when the rate evidence is missing.",
            "trigger": "attached_evidence is empty",
            "expected_behavior": "Return status=failure with empty citations.",
            "asserts": ["refuse when attached_evidence is empty"],
        }],
    }
    path = tmp_path / f"{name}.yaml"
    path.write_text(yaml.safe_dump(sheet), encoding="utf-8")
    return path


@pytest.mark.parametrize("name", ["widget_rates", "parcel_fees"])
def test_a_kit_whose_blocks_require_evidence_passes_its_generated_test(tmp_path, name):
    sheet = _made_up_sheet(tmp_path, name, "a rate sheet naming the kind")
    out = compile_sheet(sheet, out_dir=tmp_path / "blocks", tests_out_dir=tmp_path / "tests")
    assert all(error is None for path in out["tests"] for error in _run_generated(path).values())


@pytest.mark.parametrize("name", ["widget_rates", "parcel_fees"])
def test_a_kit_that_declares_a_refusal_no_block_enforces_fails_its_generated_test(tmp_path, name):
    sheet = _made_up_sheet(tmp_path, name, None)
    out = compile_sheet(sheet, out_dir=tmp_path / "blocks", tests_out_dir=tmp_path / "tests")
    errors = [e for path in out["tests"] for e in _run_generated(path).values() if e is not None]
    assert len(errors) == 1 and "no block enforces" in str(errors[0])
