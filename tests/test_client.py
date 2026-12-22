"""Tests for the client part: server recognition, server choice, output parsing and the abort before measuring."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import sys
import time

import pytest

from netztest_at.client import (
    ForeignServerBlockedError,
    NoAustrianServerError,
    RtrTestError,
    parse_client_output,
    pick_austrian_server,
    run_client,
    server_in_austria,
)

FAKE_CLIENT = str(Path(__file__).with_name("fake_client.py"))

# Server names and hosts as RTR's control server returned them (December 2026).
AUSTRIAN = [
    "RTR https 100G AT #1",
    "RTR https 100G AT #3 (Vienna)",
    "RTR Cov vie01",
    "RTR Cov vie01 (Vienna)",
    "vie2-httpv4.netztest.at",
]
FOREIGN = [
    "RTR https SIN",
    "RTR https DE",
    "AKOS https 100G #1",
    "RTR https 100G LJ",
    "CTU https #2",
    "RTR https US west",
    "RTR QoS DE",
    "",
    None,
]


@pytest.mark.parametrize("name", AUSTRIAN)
def test_austrian_servers_recognised(name):
    assert server_in_austria(name)


@pytest.mark.parametrize("name", FOREIGN)
def test_foreign_servers_not_recognised(name):
    assert not server_in_austria(name)


def test_name_or_host_is_enough():
    assert server_in_austria("unknown name", "vie1-httpv4.netztest.at")
    assert not server_in_austria("CTU https #1", "ctu.example.cz")


def _settings(*names, key="servers_ws"):
    return {key: [{"name": n, "uuid": f"uuid-{i}"} for i, n in enumerate(names)]}


def test_pick_prefers_regular_at_servers():
    settings = _settings("RTR https DE", "RTR Cov vie01", "RTR https 100G AT #1", "RTR https 100G AT #2")
    for _ in range(50):
        assert pick_austrian_server(settings)[1] in ("RTR https 100G AT #1", "RTR https 100G AT #2")


def test_pick_falls_back_to_other_austrian_server():
    assert pick_austrian_server(_settings("RTR https DE", "RTR Cov vie01")) == ("uuid-1", "RTR Cov vie01")


def test_pick_reads_plain_server_list_too():
    assert pick_austrian_server(_settings("RTR https 100G AT #2", key="servers")) == ("uuid-0", "RTR https 100G AT #2")


def test_pick_without_austrian_server_pauses():
    with pytest.raises(NoAustrianServerError, match="RTR https DE, CTU https #1"):
        pick_austrian_server(_settings("RTR https DE", "CTU https #1"))
    with pytest.raises(NoAustrianServerError):
        pick_austrian_server({})


def test_parse_result():
    out = "\n".join([
        "Server:   vie1-httpv4.netztest.at:443 (TLS)",
        '{"type":"PING_RESULT","pingServer":10.0}',
        '{"type":"PING_RESULT","pingServer":12.0}',
        '{"type":"PING_RESULT","pingServer":11.0}',
        '{"type":"FINAL_RESULT","down":245.123,"up":48.5,"pingMedian":11.0,"pingCount":3,'
        '"downThreads":4,"upThreads":4,"testUuid":"t","openTestUuid":"Ot"}',
        '{"type":"SUBMIT_RESULT","success":true}',
    ])
    result = parse_client_output(out)
    assert result["download"] == 245.12
    assert result["upload"] == 48.5
    assert (result["ping"], result["ping_min"], result["ping_max"]) == (11.0, 10.0, 12.0)
    assert result["jitter"] == 1.5
    assert result["server_host"] == "vie1-httpv4.netztest.at:443"
    assert server_in_austria(result["server_host"])
    assert result["submitted"] is True


def test_parse_reports_client_error():
    out = '{"type":"STATE_CHANGE","state":"ERROR","phase":"INIT_DOWN","error":"connect failed"}'
    with pytest.raises(RtrTestError, match="INIT_DOWN: connect failed"):
        parse_client_output(out)


def _run(name, host, delay, allowed=server_in_austria, timeout=20):
    args = [sys.executable, FAKE_CLIENT, name, host, str(delay)]
    return asyncio.run(run_client(args, dict(os.environ), allowed, timeout))


def test_austrian_server_runs_to_the_end():
    stdout, plain, code = _run("RTR https 100G AT #1 (Vienna)", "vie1-httpv4.netztest.at", 0)
    assert code == 0
    assert parse_client_output(stdout)["download"] == 245.12
    # Debug output (tokens, UUIDs) never reaches the plain stderr lines that end up in error messages.
    assert plain == ["plain warning from the client"]


def test_foreign_server_is_stopped_before_measuring():
    start = time.monotonic()
    with pytest.raises(ForeignServerBlockedError) as err:
        _run("CTU https #2", "ctu.example.cz", 30)
    assert err.value.server == "CTU https #2"
    # Stopped right after the assignment, not after the 30 s the fake client waits before "measuring".
    assert time.monotonic() - start < 10


def test_hanging_client_times_out():
    with pytest.raises(RtrTestError, match="did not finish"):
        _run("RTR https 100G AT #1", "vie1-httpv4.netztest.at", 30, timeout=2)
