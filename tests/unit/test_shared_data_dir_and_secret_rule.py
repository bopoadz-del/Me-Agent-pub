"""One data directory lookup and one secret-length rule for every process.

Before this, DATA_DIR was read in seven places and "32 characters" was written
in three; a change to either had to be made in each. Now the agent, the hive
and the enrolment script ask common.logging, and the length is data
(OPERATIONAL_CONSTRAINTS["min_secret_length"]).
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from common import logging as shared

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("where", ["one", "nested/two"])
def test_every_process_resolves_its_files_under_the_same_data_dir(tmp_path, monkeypatch, where):
    from agent import bootstrapper, cli
    from agent.swarm import tools
    from hive import admin_cli, main

    base = tmp_path / where
    monkeypatch.setenv("DATA_DIR", str(base))
    monkeypatch.delenv("HIVE_DB_PATH", raising=False)
    monkeypatch.delenv("PRELOAD_DIR", raising=False)
    assert shared.data_dir() == base
    assert cli._db_path() == str(base / "agent.db") == bootstrapper._data_paths()[1]
    assert bootstrapper._data_paths()[2] == base / "preload"
    assert tools._allowed_evidence_roots() == [(base / "evidence").resolve()]
    assert admin_cli._db_path_from_env() == str(base / "hive.db") == main._resolve_db_path(None, None)


def test_an_unset_or_blank_data_dir_is_the_container_default(monkeypatch):
    monkeypatch.delenv("DATA_DIR", raising=False)
    assert shared.data_dir() == Path("/data")
    monkeypatch.setenv("DATA_DIR", "  ")
    assert shared.data_dir() == Path("/data")


@pytest.mark.parametrize("floor", [8, 32, 50])
def test_the_hive_and_the_agent_follow_the_one_secret_length(monkeypatch, floor):
    from agent import bootstrapper
    from hive import auth

    monkeypatch.setitem(shared.OPERATIONAL_CONSTRAINTS, "min_secret_length", floor)
    short, enough = "k" * (floor - 1), "k" * floor
    with pytest.raises(RuntimeError, match=f"at least {floor}"):
        auth.require_jwt_key(short)
    assert auth.require_jwt_key(enough) == enough
    monkeypatch.setenv("SOME_SECRET", short)
    with pytest.raises(SystemExit):
        bootstrapper._require_secret("SOME_SECRET")
    monkeypatch.setenv("SOME_SECRET", enough)
    assert bootstrapper._require_secret("SOME_SECRET") == enough


@pytest.mark.parametrize("value", [None, "", "   "])
def test_a_missing_secret_is_refused_by_name(value):
    with pytest.raises(RuntimeError, match="THE_NAME"):
        shared.require_secret("THE_NAME", value)


def test_no_module_keeps_its_own_copy_of_either_rule():
    lookup = re.compile(r"""environ(\.get\(|\[)\s*["']DATA_DIR["']\s*(,|\))""")
    length = re.compile(r"len\([^)]*\)\s*<\s*32\b|MIN_SECRET_LENGTH")
    offenders = []
    for folder in ("agent", "hive", "common", "scripts"):
        for path in sorted((ROOT / folder).rglob("*.py")):
            text = path.read_text(encoding="utf-8")
            rel = path.relative_to(ROOT).as_posix()
            if lookup.search(text) and rel != "common/logging.py":
                offenders.append(f"{rel}: reads DATA_DIR itself")
            if length.search(text):
                offenders.append(f"{rel}: its own secret length")
    assert offenders == []
