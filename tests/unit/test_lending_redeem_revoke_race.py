"""One grant lifecycle, two holders (common/lending_grants.py).

The agent's grants and the hive's grants are created, redeemed and revoked by
the same code, so a rule holds for both or for neither:
  - a revoke that lands between the read of a grant and the write of
    "redeemed" wins: no token is issued and the code is not spent;
  - a code redeems once;
  - a second revoke keeps the time of the first and still advances the epoch.
"""
from __future__ import annotations

import pytest

from common import lending_grants

KEY = "o" * 40


class Holder:
    """A store that holds grants, and how its owner creates, redeems and revokes one."""

    def __init__(self, name, tmp_path):
        self.name = name
        if name == "agent":
            from agent import lending
            from agent.memory import LocalStore

            self.conn, self.lending, self.table = LocalStore(str(tmp_path / "agent.db")).conn, lending, "grants"
        else:
            from common.storage.db import open_db
            from hive import admin_cli, lending

            db = str(tmp_path / "hive.db")
            admin_cli.enroll_agent("agent-1", db_path=db)
            self.conn, self.lending, self.table = open_db(db), lending, "hive_grants"

    def create(self, domains, quota):
        fields = dict(borrower="b", scopes=["mission:submit"], domains=domains, ttl_seconds=600, max_missions=quota)
        if self.name == "agent":
            return self.lending.create_grant(self.conn, known_domains=set(domains), **fields)
        return self.lending.create_grant(self.conn, agent_id="agent-1", **fields)

    def redeem(self, code):
        if self.name == "agent":
            return self.lending.redeem(self.conn, code, KEY)
        return self.lending.redeem(self.conn, code)

    def row(self, grant_id):
        return lending_grants.find(self.conn, self.table, "grant_id", grant_id)


@pytest.fixture(params=["agent", "hive"])
def holder(request, tmp_path):
    return Holder(request.param, tmp_path)


@pytest.mark.parametrize("domains, quota", [(["probe"], 1), (["probe", "other"], 7)])
def test_a_revoke_between_the_read_and_the_write_refuses_the_redeem(holder, monkeypatch, domains, quota):
    grant = holder.create(domains, quota)
    read = lending_grants.is_live

    def read_then_revoke(row, at):
        live = read(row, at)
        assert holder.lending.revoke(holder.conn, grant["grant_id"])
        return live

    monkeypatch.setattr(lending_grants, "is_live", read_then_revoke)
    with pytest.raises(holder.lending.GrantRefused):
        holder.redeem(grant["redeem_code"])
    row = holder.row(grant["grant_id"])
    assert row["redeemed"] == 0 and row["revoked_at"] is not None


def test_a_code_redeems_once(holder):
    grant = holder.create(["probe"], 1)
    assert holder.redeem(grant["redeem_code"])["token"]
    with pytest.raises(holder.lending.GrantRefused):
        holder.redeem(grant["redeem_code"])


def test_a_second_revoke_keeps_the_first_time_and_advances_the_epoch(holder):
    grant = holder.create(["probe"], 2)
    assert holder.lending.revoke(holder.conn, grant["grant_id"])
    first = holder.row(grant["grant_id"])
    assert holder.lending.revoke(holder.conn, grant["grant_id"])
    second = holder.row(grant["grant_id"])
    assert second["revoked_at"] == first["revoked_at"] and second["epoch"] == first["epoch"] + 1
    assert not holder.lending.revoke(holder.conn, "no-such-grant")


def test_both_holders_refuse_with_the_same_exception_and_no_private_copy_of_the_lifecycle():
    from agent import lending as agent_lending
    from hive import lending as hive_lending

    assert agent_lending.GrantRefused is hive_lending.GrantRefused is lending_grants.GrantRefused
    for module in (agent_lending, hive_lending):
        source = open(module.__file__, encoding="utf-8").read()
        assert "hashlib" not in source and "SET redeemed" not in source and "SET revoked_at" not in source


def test_a_table_that_holds_no_grants_is_refused(holder):
    with pytest.raises(ValueError):
        lending_grants.find(holder.conn, "agents", "grant_id", "x")
    with pytest.raises(ValueError):
        lending_grants.find(holder.conn, holder.table, "borrower", "x")
