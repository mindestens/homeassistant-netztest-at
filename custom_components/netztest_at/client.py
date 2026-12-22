"""Run the official RTR-Netztest C client (rmbt-client) and read its output.

No Home Assistant imports here, so the tests in tests/ run without Home Assistant.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import json
import random
import re
import statistics
from typing import Any

from .const import AUSTRIA_SERVER_PATTERN

# Line limit for the client's stderr: with --debug it prints whole control-server responses on one line.
STDERR_LINE_LIMIT = 1 << 20


class RtrTestError(Exception):
    """Raised when a measurement fails."""


class NoAustrianServerError(RtrTestError):
    """RTR's server list contains no Austrian measurement server."""


class ForeignServerBlockedError(RtrTestError):
    """RTR assigned a server abroad; the client was stopped before the measurement."""

    def __init__(self, server: str) -> None:
        super().__init__(f"test cancelled: RTR assigned the test server {server}, not recognised as Austrian")
        self.server = server


def server_in_austria(*names: str | None) -> bool:
    """True if any of the server name / host matches RTR's Austrian naming."""
    return any(n and re.search(AUSTRIA_SERVER_PATTERN, n, re.IGNORECASE) for n in names)


def pick_austrian_server(settings: dict[str, Any]) -> tuple[str, str]:
    """Pick an Austrian measurement server (uuid, name) from the settings answer of RTR's control server.

    Prefers RTR's regular "... AT #n" servers (what RTR itself assigns, so results stay comparable);
    other Austrian servers (e.g. "RTR Cov vie01") only if none of them is listed.
    """
    servers = [*(settings.get("servers") or []), *(settings.get("servers_ws") or [])]
    austrian = [
        (s["uuid"], s.get("name", "")) for s in servers if s.get("uuid") and server_in_austria(s.get("name"))
    ]
    if not austrian:
        raise NoAustrianServerError(
            "test skipped: RTR lists no Austrian test server (" + ", ".join(str(s.get("name")) for s in servers) + ")"
        )
    regular = [s for s in austrian if re.search(r"\bAT\b", s[1])]
    return random.choice(regular or austrian)


async def run_client(
    args: list[str], env: dict[str, str], allowed: Callable[[str | None, str | None], bool], timeout: float
) -> tuple[str, list[str], int | None]:
    """Run rmbt-client (with --debug) and stop it at once if RTR assigns a server that is not allowed.

    With --debug the client writes the control server's test request answer to stderr (unbuffered) right after
    receiving it, before it connects to the measurement server. Returns stdout, the plain stderr lines (without
    debug output, which holds tokens and UUIDs) and the exit code. Raises ForeignServerBlockedError.
    """
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=env, limit=STDERR_LINE_LIMIT
    )
    blocked: list[str] = []

    async def watch_stderr() -> list[str]:
        assert proc.stderr is not None
        plain: list[str] = []
        checked = False
        async for raw in proc.stderr:
            line = raw.decode(errors="replace").strip()
            if not checked and line.startswith("{") and '"test_server_address"' in line:
                checked = True
                try:
                    answer = json.loads(line)
                except ValueError:
                    answer = {}
                name, host = answer.get("test_server_name"), answer.get("test_server_address")
                if not allowed(name, host):
                    blocked.append(str(name or host or "?"))
                    proc.kill()
                continue
            if line and not line.startswith(("[debug]", "{")):
                plain.append(line)
        return plain

    async def read_stdout() -> bytes:
        assert proc.stdout is not None
        return await proc.stdout.read()

    try:
        out, plain, _ = await asyncio.wait_for(asyncio.gather(read_stdout(), watch_stderr(), proc.wait()), timeout)
    except TimeoutError as exc:
        proc.kill()
        await proc.wait()
        raise RtrTestError(f"client did not finish within {timeout:.0f} s") from exc
    if blocked:
        raise ForeignServerBlockedError(blocked[0])
    return out.decode(errors="replace"), plain, proc.returncode


def parse_client_output(stdout: str) -> dict[str, Any]:
    """Parse the -v JSON lines of rmbt-client into a result dict."""
    pings: list[float] = []
    final: dict[str, Any] | None = None
    submit: dict[str, Any] | None = None
    error: str | None = None
    server_host: str | None = None

    for line in stdout.splitlines():
        line = line.strip()
        if line.startswith("Server:"):
            server_host = line.split(":", 1)[1].strip().split(" ")[0]
            continue
        if not line.startswith("{"):
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "PING_RESULT" and isinstance(msg.get("pingServer"), (int, float)):
            pings.append(float(msg["pingServer"]))
        elif kind == "FINAL_RESULT":
            final = msg
        elif kind == "SUBMIT_RESULT":
            submit = msg
        elif kind == "STATE_CHANGE" and msg.get("state") == "ERROR":
            error = f"{msg.get('phase')}: {msg.get('error')}"

    if final is None:
        raise RtrTestError(error or "no FINAL_RESULT in client output")

    jitter = None
    if len(pings) >= 2:
        jitter = round(statistics.fmean(abs(b - a) for a, b in zip(pings, pings[1:])), 3)

    return {
        "download": round(float(final["down"]), 2),
        "upload": round(float(final["up"]), 2),
        "ping": round(float(final["pingMedian"]), 2),
        "ping_min": round(min(pings), 2) if pings else None,
        "ping_max": round(max(pings), 2) if pings else None,
        "jitter": jitter,
        "ping_count": final.get("pingCount"),
        "download_threads": final.get("downThreads"),
        "upload_threads": final.get("upThreads"),
        "test_uuid": final.get("testUuid"),
        "open_test_uuid": final.get("openTestUuid"),
        "submitted": bool(submit and submit.get("success")),
        "server_host": server_host,
    }
