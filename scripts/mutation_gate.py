#!/usr/bin/env python3
"""Mutation gate — the mapped tests must kill a mutant of every function."""
from __future__ import annotations

import argparse
import ast
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

#: A mutant's tests get this many times what the unmutated run took, and never
#: less than the floor; a run still going after that counts as caught.
MUTANT_TIME_FACTOR = 10
MIN_MUTANT_SECONDS = 60

#: The tests that must catch a hollowed function of each gated module.
MUTATION_TESTS: dict[str, list[str]] = {
    "agent/orchestrator/engine.py": [
        "tests/integration/test_orchestrator_mission.py",
        "tests/integration/test_refusal.py",
        "tests/unit/test_mission_resume.py",
        "tests/unit/test_disk_limit_real_measurement.py",
    ],
    "agent/swarm/spawner.py": [
        "tests/unit/test_spawner.py",
        "tests/unit/test_cost_gate_and_tool_meter.py",
        "tests/unit/test_replay_llm_client.py",
        "tests/integration/test_comms.py",
    ],
    "hive/sync.py": [
        "tests/integration/test_sync.py",
        "tests/unit/test_hive_delta_validation.py",
        "tests/unit/test_memory_vectors.py",
    ],
}


def _functions(tree: ast.AST) -> list[tuple[str, ast.AST]]:
    """Every function in a module, public or private, nested or not, with its
    dotted name (Class.method, outer.inner), in source order."""
    found: list[tuple[str, ast.AST]] = []

    def walk(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                name = f"{prefix}{child.name}"
                if not isinstance(child, ast.ClassDef):
                    found.append((name, child))
                walk(child, f"{name}.")
            else:
                walk(child, prefix)

    walk(tree, "")
    return found


def _hollow_bodies(node: ast.AST) -> list[tuple[str, ast.stmt]]:
    """The bodies a function is hollowed to. Every function: ``return None``.
    One that answers yes or no (``-> bool``) has a second way to be hollow,
    and the more dangerous one: saying yes to everything."""
    bodies: list[tuple[str, ast.stmt]] = [("", ast.Return(value=ast.Constant(value=None)))]
    returns = getattr(node, "returns", None)
    if isinstance(returns, ast.Name) and returns.id == "bool":
        bodies.append((" [always True]", ast.Return(value=ast.Constant(value=True))))
    return bodies


def _mutants(source: str) -> list[tuple[str, str]]:
    """(mutant name, module source with that one function hollowed).

    One function at a time. Nulling them all at once, as this gate first did,
    is caught by any single assertion and says nothing about the rest; and a
    private function is as able to be hollow as a public one."""
    count = len(_functions(ast.parse(source)))
    out: list[tuple[str, str]] = []
    for index in range(count):
        for which in range(len(_hollow_bodies(_functions(ast.parse(source))[index][1]))):
            tree = ast.parse(source)
            name, node = _functions(tree)[index]
            label, body = _hollow_bodies(node)[which]
            node.body = [body]
            ast.fix_missing_locations(tree)
            out.append((name + label, ast.unparse(tree)))
    return out


def _module_name_from_path(rel: str) -> str:
    path = Path(rel)
    parts = list(path.with_suffix("").parts)
    return ".".join(parts)


def run_gate(targets: list[str]) -> int:
    repo = Path(".").resolve()
    failures: list[str] = []
    for rel in targets:
        rel_norm = rel.replace("\\", "/")
        tests = MUTATION_TESTS.get(rel_norm, [])
        if not tests:
            failures.append(f"{rel_norm}: no mutation tests mapped")
            continue
        src_path = repo / rel_norm
        if not src_path.is_file():
            failures.append(f"{rel_norm}: file missing")
            continue
        original = src_path.read_text(encoding="utf-8")
        mod_name = _module_name_from_path(rel_norm)
        with tempfile.TemporaryDirectory() as tmp:
            shadow = Path(tmp)
            # Copy the whole top-level package so shadow wins over repo (regular
            # packages with __init__.py ignore incomplete PYTHONPATH shadows).
            top = Path(rel_norm).parts[0]
            shutil.copytree(
                repo / top,
                shadow / top,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
            out_path = shadow.joinpath(*Path(rel_norm).parts)
            # pytest.ini pythonpath=. would put the repo ahead of PYTHONPATH; override
            # it and pre-import the mutated module so sys.modules is pinned. No
            # bytecode: a mutant written within the same second as the last one
            # must not be served from that one's cache.
            cmd = [
                sys.executable,
                "-B",
                "-c",
                (
                    "import importlib, sys, pytest\n"
                    "shadow, mod_name, *pytest_args = sys.argv[1:]\n"
                    "sys.path.insert(0, shadow)\n"
                    "importlib.invalidate_caches()\n"
                    "importlib.import_module(mod_name)\n"
                    "raise SystemExit(pytest.main(pytest_args))\n"
                ),
                str(shadow),
                mod_name,
                "-o",
                f"pythonpath={shadow}",
                "-p",
                "no:cacheprovider",
                *tests,
                "-q",
                "-x",
                "--tb=no",
            ]
            env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
            # The tests must pass on the code as written, or a failing mutant
            # run proves nothing. That run also sets the time a mutant gets.
            started = time.monotonic()
            clean = subprocess.run(cmd, capture_output=True, text=True, env=env, cwd=str(repo))
            if clean.returncode != 0:
                failures.append(f"{rel_norm}: its tests do not pass before any mutation")
                continue
            limit = max(MIN_MUTANT_SECONDS, (time.monotonic() - started) * MUTANT_TIME_FACTOR)
            for name, mutated in _mutants(original):
                out_path.write_text(mutated, encoding="utf-8")
                try:
                    survived = subprocess.run(
                        cmd, capture_output=True, text=True, env=env, cwd=str(repo), timeout=limit
                    ).returncode == 0
                except subprocess.TimeoutExpired:
                    survived = False  # tests that never finish did not pass
                sys.stdout.write(f"  {rel_norm}: {name}: {'SURVIVED' if survived else 'killed'}\n")
                sys.stdout.flush()
                if survived:
                    failures.append(f"{rel_norm}: mutant survived: {name} (tests passed with its body hollowed)")
    if failures:
        sys.stderr.write("MUTATION GATE FAILED:\n")
        for item in failures:
            sys.stderr.write(f"  {item}\n")
        return 1
    sys.stdout.write("MUTATION GATE PASSED.\n")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--targets", nargs="+", required=True)
    args = parser.parse_args(argv)
    return run_gate(args.targets)


if __name__ == "__main__":
    raise SystemExit(main())
