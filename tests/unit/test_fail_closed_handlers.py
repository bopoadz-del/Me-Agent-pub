"""Two handlers that used to turn any exception into the safe-looking answer.

- The air-gap verifier counted every exception from its network probes as
  "blocked", and recorded a checksum of a constant when the config file was
  missing. Only the network's own refusal proves a block; a check that did
  not run fails.
- The hive closed /sync with 4401 ("log in again") on any exception and
  logged nothing, so a fault inside the hive sent the agent round a login
  loop with no trace of the cause.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import socket

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from agent.security.airgap import AirGapVerifier
from hive import admin_cli
from hive import main as hive_main
from hive.main import WS_CLOSE_BAD_FRAME, WS_CLOSE_SERVER_ERROR, create_app

KEY = "k" * 40


# --- air-gap verifier ---------------------------------------------------------

def _probes(monkeypatch, tcp, dns):
    def connect(*_args, **_kwargs):
        raise tcp

    def resolve(*_args, **_kwargs):
        raise dns

    monkeypatch.setattr(socket, "create_connection", connect)
    monkeypatch.setattr(socket, "gethostbyname", resolve)


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "agent.yaml"
    path.write_text("airgap: true\n", encoding="utf-8")
    return path


def test_the_networks_own_refusal_is_a_block(monkeypatch, config):
    _probes(monkeypatch, ConnectionRefusedError("refused"), socket.gaierror("no dns"))
    report = AirGapVerifier(config_path=str(config)).verify()
    assert "external tcp blocked" in report.tests_passed
    assert "dns blocked" in report.tests_passed


@pytest.mark.parametrize("fault", [RuntimeError("probe broke"), ValueError("bad argument"), KeyError("x")])
def test_a_probe_that_did_not_run_fails_the_report(monkeypatch, config, fault):
    _probes(monkeypatch, fault, fault)
    report = AirGapVerifier(config_path=str(config)).verify()
    assert report.verified is False
    assert "external tcp blocked" not in report.tests_passed
    assert "dns blocked" not in report.tests_passed
    assert sum("did not run" in entry for entry in report.tests_failed) == 2


@pytest.mark.parametrize("content", [b"airgap: true\n", b"other: 1\nmore: 2\n"])
def test_the_checksum_is_the_config_files_own(monkeypatch, tmp_path, content):
    _probes(monkeypatch, OSError(), OSError())
    path = tmp_path / "agent.yaml"
    path.write_bytes(content)
    report = AirGapVerifier(config_path=str(path)).verify()
    assert report.config_checksum == hashlib.sha256(content).hexdigest()
    assert "config checksum recorded" in report.tests_passed


def test_a_missing_config_file_fails_the_report_and_records_no_checksum(monkeypatch, tmp_path):
    _probes(monkeypatch, OSError(), OSError())
    report = AirGapVerifier(config_path=str(tmp_path / "absent.yaml")).verify()
    assert report.verified is False
    assert report.config_checksum == ""
    assert "config checksum recorded" not in report.tests_passed
    assert any("config file missing" in entry for entry in report.tests_failed)


# --- hive /sync ---------------------------------------------------------------

@pytest.fixture
def hive(tmp_path, monkeypatch):
    db = str(tmp_path / "hive.db")
    secret = admin_cli.enroll_agent("a", db_path=db)
    logged: list[tuple[str, str]] = []
    monkeypatch.setattr(hive_main, "log_event", lambda _logger, level, message, **_kw: logged.append((level, message)))
    with TestClient(create_app(db_path=db, jwt_key=KEY)) as client:
        nonce = client.get("/auth/challenge", params={"agent_id": "a"}).json()["nonce"]
        proof = hmac.new(secret.encode(), nonce.encode(), hashlib.sha256).hexdigest()
        token = client.post("/auth/prove", json={"agent_id": "a", "nonce": nonce, "proof": proof}).json()[
            "session_token"]
        yield client, token, logged


def _close_code(client, token: str, frame: str) -> int:
    with client.websocket_connect("/sync") as ws:
        ws.send_text(json.dumps({"auth": token}))
        ws.send_text(frame)
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_text()
    return closed.value.code


@pytest.mark.parametrize("frame", ["not json at all", json.dumps({"msg_type": "no-such-type", "session_id": "a"}),
                                   json.dumps({"session_id": "a"})])
def test_a_frame_the_hive_cannot_read_is_not_an_auth_failure(hive, frame):
    client, token, logged = hive
    assert _close_code(client, token, frame) == WS_CLOSE_BAD_FRAME
    assert [level for level, _ in logged] == ["WARNING"]


@pytest.mark.parametrize("fault", [RuntimeError("store broke"), KeyError("missing"), ZeroDivisionError()])
def test_a_fault_inside_the_hive_is_logged_and_is_not_an_auth_failure(hive, monkeypatch, fault):
    client, token, logged = hive

    def broken(*_args, **_kwargs):
        raise fault

    monkeypatch.setattr(hive_main.hive_sync, "heartbeat_response", broken)
    code = _close_code(client, token, json.dumps({"msg_type": "heartbeat", "session_id": "a"}))
    assert code == WS_CLOSE_SERVER_ERROR
    assert len(logged) == 1 and logged[0][0] == "ERROR"
    assert type(fault).__name__ in logged[0][1]


def test_an_auth_failure_still_closes_with_4401(hive):
    client, _token, _logged = hive
    with client.websocket_connect("/sync") as ws:
        ws.send_text(json.dumps({"auth": "not-a-token"}))
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_text()
    assert closed.value.code == 4401


@pytest.mark.parametrize("code", [WS_CLOSE_BAD_FRAME, WS_CLOSE_SERVER_ERROR])
def test_the_agent_does_not_log_in_again_on_a_close_that_is_not_an_auth_failure(tmp_path, code):
    import time

    import jwt

    from agent.memory import LocalStore, SyncEngine

    calls: list[int] = []
    live = jwt.encode({"exp": time.time() + 3600}, KEY, algorithm="HS256")
    engine = SyncEngine(LocalStore(str(tmp_path / "agent.db")), "a", "http://hive.invalid", live,
                        reauth=lambda: calls.append(1) or "new")

    class _Closed(Exception):
        def __init__(self, close_code: int) -> None:
            self.rcvd = type("Frame", (), {"code": close_code})()

    engine._renew_login(_Closed(code))
    assert calls == [] and engine.session_token == live
    engine._renew_login(_Closed(4401))
    assert calls == [1] and engine.session_token == "new"
