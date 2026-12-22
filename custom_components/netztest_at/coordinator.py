"""Run the official RTR-Netztest C client (rmbt-client) and keep the last result."""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .client import (
    ForeignServerBlockedError,
    NoAustrianServerError,
    RtrTestError,
    parse_client_output,
    pick_austrian_server,
    run_client,
    server_in_austria,
)
from .const import (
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
    STATUS_CANCELLED,
    STATUS_ERROR,
    STATUS_OK,
    STATUS_PAUSED,
    STORAGE_VERSION,
    TEST_TIMEOUT,
)

_LOGGER = logging.getLogger(__name__)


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
        # Outcome of the last attempt: ok / cancelled / paused / error (None before the first test).
        self.status: str | None = None
        self.home_dir = hass.config.path(".storage", DOMAIN)

    async def async_load(self) -> None:
        """Restore the last result after a restart."""
        stored = await self._store.async_load()
        if stored:
            self.last_error = stored.pop("_last_error", None)
            self.status = stored.pop("_status", None) or (STATUS_ERROR if self.last_error else STATUS_OK)
            self.blocked_server = stored.pop("_blocked_server", None)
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
        return pick_austrian_server(settings)

    def _set_issue(self, active: str | None, server: str | None = None) -> None:
        """Show at most one of the server issues; active=None removes all of them."""
        for key in (ISSUE_FOREIGN_SERVER, ISSUE_FOREIGN_SERVER_BLOCKED, ISSUE_NO_AUSTRIAN_SERVER):
            if key != active:
                ir.async_delete_issue(self.hass, DOMAIN, key)
        if active:
            ir.async_create_issue(
                self.hass, DOMAIN, active,
                is_fixable=False, is_persistent=True, severity=ir.IssueSeverity.WARNING,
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
                self.status = STATUS_OK
                await self._store.async_save(result)
                self.async_set_updated_data(result)
                _LOGGER.info(
                    "RTR test done: %.1f/%.1f Mbit/s, ping %.1f ms, server %s",
                    result["download"], result["upload"], result["ping"], result.get("server"),
                )
            except (RtrTestError, OSError) as exc:
                self.last_error = str(exc)
                if isinstance(exc, ForeignServerBlockedError):
                    self.status = STATUS_CANCELLED
                    self.blocked_server = exc.server
                    self._set_issue(ISSUE_FOREIGN_SERVER_BLOCKED, exc.server)
                    _LOGGER.warning("RTR test cancelled before measuring: server %s is not in Austria", exc.server)
                elif isinstance(exc, NoAustrianServerError):
                    self.status = STATUS_PAUSED
                    self._set_issue(ISSUE_NO_AUSTRIAN_SERVER)
                    _LOGGER.warning("RTR-Netztest %s", exc)
                else:
                    self.status = STATUS_ERROR
                    _LOGGER.error("RTR test failed: %s", exc)
                if self.data:
                    await self._store.async_save({
                        **self.data,
                        "_last_error": self.last_error,
                        "_status": self.status,
                        "_blocked_server": self.blocked_server,
                    })
            finally:
                self.running = False
                self.async_update_listeners()
