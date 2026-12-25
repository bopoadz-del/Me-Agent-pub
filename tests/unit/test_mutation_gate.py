"""Meta-test for scripts/mutation_gate.py (amendment A2).

Hollow module + hollow test (no assertion on return) → mutant survives →
gate exits 1 and names the survivor.
"""
from __future__ import annotations

import importlib.util
import io
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_mutation_gate():
    path = REPO_ROOT / "scripts" / "mutation_gate.py"
    spec = importlib.util.spec_from_file_location("mutation_gate", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_mutation_gate_exits_1_naming_survivor(tmp_path, monkeypatch):
    mg = _load_mutation_gate()

    pkg = tmp_path / "hollowpkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "target.py").write_text(
        "def compute():\n    return 1\n",
        encoding="utf-8",
    )
    tests_dir = tmp_path / "tests_hollow"
    tests_dir.mkdir()
    (tests_dir / "test_hollow.py").write_text(
        "from hollowpkg.target import compute\n"
        "\n"
        "def test_compute_hollow():\n"
        "    compute()  # no assertion on return — mutant survives\n"
        "    assert True\n",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    mg.MUTATION_TESTS["hollowpkg/target.py"] = ["tests_hollow/test_hollow.py"]

    buf = io.StringIO()
    old_err = sys.stderr
    try:
        sys.stderr = buf
        rc = mg.run_gate(["hollowpkg/target.py"])
    finally:
        sys.stderr = old_err
    err = buf.getvalue()
    assert rc == 1, err
    assert "hollowpkg/target.py" in err
    assert "survivor" in err.lower() or "survived" in err.lower()


# --- one function at a time, private ones too --------------------------------------

def _gate_over(tmp_path, monkeypatch, package: str, module_source: str, test_source: str):
    """Run the gate over a made-up one-module package; return (exit code, stdout+stderr)."""
    mg = _load_mutation_gate()
    pkg = tmp_path / package
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "target.py").write_text(module_source, encoding="utf-8")
    tests_dir = tmp_path / f"tests_{package}"
    tests_dir.mkdir()
    (tests_dir / "test_it.py").write_text(test_source, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(mg, "MIN_MUTANT_SECONDS", 5)
    mg.MUTATION_TESTS[f"{package}/target.py"] = [f"tests_{package}/test_it.py"]
    out, err = io.StringIO(), io.StringIO()
    old = sys.stdout, sys.stderr
    try:
        sys.stdout, sys.stderr = out, err
        rc = mg.run_gate([f"{package}/target.py"])
    finally:
        sys.stdout, sys.stderr = old
    return rc, out.getvalue() + err.getvalue()


TWO_FUNCTIONS = (
    "def _scale(n):\n    return n * {factor}\n\n\n"
    "def total(items):\n    return sum(_scale(n) for n in items)\n\n\n"
    "class Box:\n    def _inner(self):\n        return {factor}\n\n"
    "    def size(self):\n        return self._inner() + 1\n"
)


@pytest.mark.parametrize("factor, items, expected", [(2, [1, 2], 6), (5, [3], 15)])
def test_every_function_checked_by_a_test_passes_the_gate(tmp_path, monkeypatch, factor, items, expected):
    rc, text = _gate_over(
        tmp_path, monkeypatch, "solidpkg", TWO_FUNCTIONS.format(factor=factor),
        "from solidpkg.target import Box, total\n\n"
        f"def test_total():\n    assert total({items}) == {expected}\n\n"
        f"def test_size():\n    assert Box().size() == {factor + 1}\n",
    )
    assert rc == 0, text
    for name in ("_scale", "total", "Box._inner", "Box.size"):
        assert f"{name}: killed" in text


def test_a_private_function_no_test_checks_is_named(tmp_path, monkeypatch):
    rc, text = _gate_over(
        tmp_path, monkeypatch, "privpkg",
        "def _audit(event):\n    return {'kept': event}\n\n\n"
        "def handle(event):\n    _audit(event)\n    return event.upper()\n",
        "from privpkg.target import handle\n\ndef test_handle():\n    assert handle('a') == 'A'\n",
    )
    assert rc == 1
    assert "mutant survived: _audit " in text and "handle: killed" in text


def test_a_yes_or_no_function_must_be_caught_saying_yes_to_everything(tmp_path, monkeypatch):
    module = "def allowed(n: int) -> bool:\n    return n < 10\n"
    # The test only ever asks about something that is allowed.
    rc, text = _gate_over(
        tmp_path, monkeypatch, "guardpkg", module,
        "from guardpkg.target import allowed\n\ndef test_small_is_allowed():\n    assert allowed(3) is True\n",
    )
    assert rc == 1 and "mutant survived: allowed [always True]" in text
    assert "allowed: killed" in text  # the deny-everything stub was caught


def test_a_yes_or_no_function_checked_both_ways_passes(tmp_path, monkeypatch):
    rc, text = _gate_over(
        tmp_path, monkeypatch, "guard2pkg", "def allowed(n: int) -> bool:\n    return n < 10\n",
        "from guard2pkg.target import allowed\n\n"
        "def test_both_sides():\n    assert allowed(3) is True and allowed(30) is False\n",
    )
    assert rc == 0, text


def test_tests_that_fail_before_any_mutation_prove_nothing(tmp_path, monkeypatch):
    rc, text = _gate_over(
        tmp_path, monkeypatch, "redpkg", "def compute():\n    return 1\n",
        "from redpkg.target import compute\n\ndef test_wrong():\n    assert compute() == 2\n",
    )
    assert rc == 1 and "do not pass before any mutation" in text


def test_a_mutant_whose_tests_never_finish_counts_as_caught(tmp_path, monkeypatch):
    rc, text = _gate_over(
        tmp_path, monkeypatch, "hangpkg",
        "def ready():\n    return 'yes'\n",
        "from hangpkg.target import ready\n\n"
        "def test_waits_until_ready():\n    while ready() != 'yes':\n        pass\n",
    )
    assert rc == 0, text
    assert "ready: killed" in text
