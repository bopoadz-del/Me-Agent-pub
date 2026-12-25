"""A revoke that lands between the agent's read of a grant and its write of
"redeemed" wins: no token is issued and the code is not consumed as a success.
The hive's redeem already re-checked this in its write; the agent's did not.
"""
from __future__ import annotations

import pytest

from agent import lending
from agent.memory import LocalStore

KEY = "o" * 40


@pytest.mark.parametrize("domains, quota", [(["probe"], 1), (["probe", "other"], 7)])
def test_a_revoke_between_the_read_and_the_write_refuses_the_redeem(tmp_path, monkeypatch, domains, quota):
    conn = LocalStore(str(tmp_path / "agent.db")).conn
    grant = lending.create_grant(conn, borrower="b", scopes=["mission:submit"], domains=domains,
                                 ttl_seconds=600, max_missions=quota, known_domains=set(domains))
    read = lending._live

    def read_then_revoke(row, now):
        live = read(row, now)
        assert lending.revoke(conn, grant["grant_id"])
        return live

    monkeypatch.setattr(lending, "_live", read_then_revoke)
    with pytest.raises(lending.GrantRefused):
        lending.redeem(conn, grant["redeem_code"], KEY)
    monkeypatch.setattr(lending, "_live", read)
    row = conn.execute("SELECT redeemed, revoked_at FROM grants WHERE grant_id = ?", (grant["grant_id"],)).fetchone()
    assert row["redeemed"] == 0 and row["revoked_at"] is not None


def test_a_code_still_redeems_once_when_nothing_intervenes(tmp_path):
    conn = LocalStore(str(tmp_path / "agent.db")).conn
    grant = lending.create_grant(conn, borrower="b", scopes=["mission:submit"], domains=["probe"],
                                 ttl_seconds=600, max_missions=1, known_domains={"probe"})
    token = lending.redeem(conn, grant["redeem_code"], KEY)["token"]
    assert lending.verify(conn, token, KEY).grant_id == grant["grant_id"]
    with pytest.raises(lending.GrantRefused):
        lending.redeem(conn, grant["redeem_code"], KEY)
