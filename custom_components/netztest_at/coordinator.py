"""Run the official RTR-Netztest C client (rmbt-client) and keep the last result."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import json
import logging
import os
import random
import re
import statistics
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .const import (
    AUSTRIA_SERVER_PATTERN,
    BIN_PATH,
    CLIENT_UUID_FILE,
    CONTROL_SERVER,
    DOMAIN,
    ISSUE_FOREIGN_SERVER,
    ISSUE_FOREIGN_SERVER_BLOCKED,
    ISSUE_NO_AUSTRIAN_SERVER,
    OTHER_SPEEDTEST_PROCESSES,
    OTHER_SPEEDTEST_WAIT_MAX,
    OPENTEST_API,
    RESULT_URL,
    RTR_CLIENT_REVISION,
    SETTINGS_API,
    STORAGE_VERSION,
    TEST_TIMEOUT,
)

_LOGGER = logging.getLogger(__name__)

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


def server_in_austria(*names: str | None) -> bool:
    """True if any of the server name / host matches RTR's Austrian naming."""
    return any(n and re.search(AUSTRIA_SERVER_PATTERN, n, re.IGNORECASE) for n in names)


class RtrCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Holds the last measurement; tests run only on schedule or on demand."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, _LOGGER, config_entry=entry, name=DOMAIN, update_interval=None)
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}")
        self._lock = asyncio.Lock()
        self.running = False
        self.last_error: str | None = None
        # Server abroad that RTR assigned for the last attempt (test cancelled); None after a test in Austria.
        self.blocked_server: str | None = None
        self.home_dir = hass.config.path(".storage", DOMAIN)

    async def async_load(self) -> None:
        """Restore the last result after a restart."""
        stored = await self._store.async_load()
        if stored:
            self.last_error = stored.pop("_last_error", None)
            self.async_set_updated_data(stored)

    async def _other_speedtest_running(self) -> bool:
        """True while a known speed-test program runs on this system (needs pgrep; missing pgrep = no check)."""
        for name in OTHER_SPEEDTEST_PROCESSES:
            try:
                proc = await asyncio.create_subprocess_exec(
                    "pgrep", "-x", name,
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                )
            except OSError:
                return False
            if await proc.wait() == 0:
                return True
        return False

    async def _fetch_opentest(self, open_uuid: str) -> dict[str, Any]:
        """Provider and server name come from RTR's open data API (may lag a few seconds)."""
        session = async_get_clientsession(self.hass)
        for attempt in range(4):
            await asyncio.sleep(5 + attempt * 5)
            try:
                async with session.get(OPENTEST_API.format(uuid=open_uuid), timeout=20) as resp:
                    if resp.status == 200:
                        data = await resp.json(content_type=None)
                        if data.get("server_name") or data.get("provider_name"):
                            return data
            except Exception as err:  # noqa: BLE001 - open data is optional
                _LOGGER.debug("Open data fetch failed (attempt %d): %s", attempt + 1, err)
        return {}

    def _client_uuid(self) -> str | None:
        """The RTR client UUID the client stored on an earlier run (None before the first test)."""
        try:
            with open(os.path.join(self.home_dir, CLIENT_UUID_FILE), encoding="ascii") as fh:
                return fh.read().strip() or None
        except OSError:
            return None

    def _save_client_uuid(self, uuid: str) -> None:
        path = os.path.join(self.home_dir, CLIENT_UUID_FILE)
        with open(path, "w", encoding="ascii") as fh:
            fh.write(uuid + "\n")

    async def _pick_austrian_server(self) -> tuple[str, str]:
        """Ask RTR's control server for its measurement servers and pick one in Austria (uuid, name).

        This is the same settings request the client sends before every test.
        """
        uuid = await self.hass.async_add_executor_job(self._client_uuid)
        body: dict[str, Any] = {
            "name": "RMBT",
            "type": "DESKTOP",
            "language": "en",
            "timezone": "UTC",
            "softwareRevision": RTR_CLIENT_REVISION,
            "softwareVersionName": RTR_CLIENT_REVISION,
            "terms_and_conditions_accepted": True,
        }
        if uuid:
            body["uuid"] = uuid
        session = async_get_clientsession(self.hass)
        try:
            async with session.post(SETTINGS_API, json=body, timeout=30) as resp:
                answer = await resp.json(content_type=None)
        except Exception as err:  # noqa: BLE001 - network errors of any kind
            raise RtrTestError(f"RTR server list not available: {err}") from err
        if not isinstance(answer, dict) or answer.get("error") or not answer.get("settings"):
            raise RtrTestError(f"RTR server list not available: {answer.get('error') if isinstance(answer, dict) else answer}")

        settings = answer["settings"][0]
        if not uuid and settings.get("uuid"):
            # First test: keep the UUID RTR just assigned, so the client does not register a second one.
            await self.hass.async_add_executor_job(self._save_client_uuid, settings["uuid"])
        servers = [*(settings.get("servers") or []), *(settings.get("servers_ws") or [])]
        austrian = [
            (s["uuid"], s.get("name", "")) for s in servers if s.get("uuid") and server_in_austria(s.get("name"))
        ]
        if not austrian:
            raise NoAustrianServerError(
                "test skipped: RTR lists no Austrian test server ("
                + ", ".join(str(s.get("name")) for s in servers) + ")"
            )
        # Prefer RTR's regular "... AT #n" servers (what RTR itself assigns, so results stay comparable);
        # other Austrian servers (e.g. "RTR Cov vie01") only if none of them is listed.
        regular = [s for s in austrian if re.search(r"\bAT\b", s[1])]
        return random.choice(regular or austrian)

    def _set_issue(self, active: str | None, server: str | None = None) -> None:
        """Show at most one of the server issues; active=None removes all of them."""
        for key in (ISSUE_FOREIGN_SERVER, ISSUE_FOREIGN_SERVER_BLOCKED, ISSUE_NO_AUSTRIAN_SERVER):
            if key != active:
                ir.async_delete_issue(self.hass, DOMAIN, key)
        if active:
            ir.async_create_issue(
                self.hass, DOMAIN, active,
                is_fixable=False, severity=ir.IssueSeverity.WARNING,
                translation_key=active,
                translation_placeholders={"server": server or "?"},
            )

    def _update_foreign_issue(self, result: dict[str, Any]) -> None:
        """Show a repair issue while the last test ran against a server outside Austria."""
        if result.get("server_in_austria"):
            self._set_issue(None)
            return
        _LOGGER.warning("RTR assigned a test server outside Austria (or unknown): %s", result.get("server"))
        self._set_issue(ISSUE_FOREIGN_SERVER, str(result.get("server") or result.get("server_host") or "?"))

    async def async_run_test(self) -> None:
        """Run one measurement; keeps the previous result if it fails."""
        if self._lock.locked():
            _LOGGER.info("RTR test already running, request ignored")
            return
        async with self._lock:
            self.running = True
            self.async_update_listeners()
            try:
                waited = 0
                while waited < OTHER_SPEEDTEST_WAIT_MAX and await self._other_speedtest_running():
                    await asyncio.sleep(5)
                    waited += 5
                if waited:
                    _LOGGER.debug("Waited %d s for another running speed test", waited)

                await self.hass.async_add_executor_job(os.makedirs, self.home_dir, 0o700, True)
                # Only Austrian servers: request one explicitly and stop the client before it measures
                # if RTR assigns a different server anyway.
                server_uuid, server_name = await self._pick_austrian_server()
                _LOGGER.debug("Requesting RTR test server %s", server_name)
                stdout, plain_err, returncode = await run_client(
                    [BIN_PATH, "-h", CONTROL_SERVER, "-v", "--debug", "--server_uuid", server_uuid],
                    {"HOME": self.home_dir, "PATH": "/usr/bin:/bin"},
                    server_in_austria,
                    TEST_TIMEOUT,
                )
                try:
                    result = parse_client_output(stdout)
                except RtrTestError as exc:
                    tail = " ".join(plain_err)[-300:]
                    raise RtrTestError(f"{exc} (exit {returncode}) {tail}".strip()) from exc

                self.blocked_server = None
                result["last_test"] = dt_util.utcnow().isoformat()
                open_uuid = result.get("open_test_uuid")
                if open_uuid:
                    result["result_url"] = RESULT_URL.format(uuid=open_uuid)
                    opendata = await self._fetch_opentest(open_uuid)
                    result["server"] = opendata.get("server_name") or result.get("server_host")
                    result["provider"] = opendata.get("provider_name")
                    result["implausible"] = opendata.get("implausible")
                else:
                    result["server"] = result.get("server_host")
                result["server_in_austria"] = server_in_austria(result.get("server"), result.get("server_host"))
                self._update_foreign_issue(result)

                self.last_error = None
                await self._store.async_save(result)
                self.async_set_updated_data(result)
                _LOGGER.info(
                    "RTR test done: %.1f/%.1f Mbit/s, ping %.1f ms, server %s",
                    result["download"], result["upload"], result["ping"], result.get("server"),
                )
            except (RtrTestError, OSError) as exc:
                self.last_error = str(exc)
                if isinstance(exc, ForeignServerBlockedError):
                    self.blocked_server = exc.server
                    self._set_issue(ISSUE_FOREIGN_SERVER_BLOCKED, exc.server)
                    _LOGGER.warning("RTR test cancelled before measuring: server %s is not in Austria", exc.server)
                elif isinstance(exc, NoAustrianServerError):
                    self._set_issue(ISSUE_NO_AUSTRIAN_SERVER)
                    _LOGGER.warning("RTR-Netztest %s", exc)
                else:
                    _LOGGER.error("RTR test failed: %s", exc)
                if self.data:
                    await self._store.async_save({**self.data, "_last_error": self.last_error})
            finally:
                self.running = False
                self.async_update_listeners()
