"""Coordinator for the Rowenta X-Plorer integration."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import timedelta
from functools import partial
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    ACTIVE_STATES,
    CONF_MQTT_ENDPOINT,
    CONF_PRODUCT_ID,
    CONF_REFRESH_TOKEN,
    CONF_ROBOT_ID,
    CONF_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    IDLE_SCAN_INTERVAL,
    OFFLINE_BACKOFF_BASE,
    OFFLINE_BACKOFF_MAX,
    PRODUCT_MODELS,
)
from .rowxplorer_lib import (
    AuthenticationError,
    RobotStatus,
    RowxplorerClient,
    SebAuth,
    SebAuthConfig,
    SebMqttConfig,
)

_LOGGER = logging.getLogger(__name__)

# Commands are fire-and-forget, so verify the robot really changed state.
VERIFY_POLL_INTERVAL = 2.0
VERIFY_TIMEOUT = 15.0
COMMAND_ATTEMPTS = 2
# The firmware shadow changes rarely (only on OTA updates), so refresh it
# every few hours instead of on every status poll.
FIRMWARE_REFRESH_INTERVAL = timedelta(hours=6)


class RowxplorerCoordinator(DataUpdateCoordinator[RobotStatus]):
    """Poll the SEB cloud for the robot status and send commands."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize the coordinator."""
        self.entry = entry
        self.robot_id: str = entry.data[CONF_ROBOT_ID]
        self.product_id: str = entry.data[CONF_PRODUCT_ID]
        self._command_lock = asyncio.Lock()
        self._active_scan_interval: int = int(
            entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        )
        self._consecutive_failures: int = 0

        self.auth = SebAuth(
            SebAuthConfig(refresh_token=entry.data[CONF_REFRESH_TOKEN])
        )
        # Leave client_id unset so each fresh MQTT session gets a unique
        # neutral ``#<uuid>`` identifier (avoids DUPLICATE_CLIENTID kicks).
        self.client = RowxplorerClient.seb(
            auth=self.auth,
            mqtt_config=SebMqttConfig(
                mqtt_endpoint=entry.data[CONF_MQTT_ENDPOINT],
                product_id=self.product_id,
                robot_id=self.robot_id,
                timeout=20.0,
            ),
        )
        # The robot publishes its status on the MQTT ``status`` topic. Use
        # those messages for near-real-time updates; the periodic poll stays
        # as a slow fallback when idle and fast only while actively cleaning.
        self.client.transport.status_callback = self._on_status_push

        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(
                seconds=max(self._active_scan_interval, IDLE_SCAN_INTERVAL)
            ),
        )

        # Firmware info comes from the AWS IoT shadow (a separate MQTT
        # request), refreshed on a slow cadence instead of every status poll.
        self.firmware: dict[str, Any] | None = None
        self._firmware_remove: Callable[[], None] | None = None
        self._firmware_remove = async_track_time_interval(
            self.hass, self.async_update_firmware, FIRMWARE_REFRESH_INTERVAL
        )

    @property
    def model(self) -> str:
        """Return a human readable model name."""
        return PRODUCT_MODELS.get(self.product_id, self.product_id)

    def _update_poll_interval(self, status: RobotStatus) -> None:
        """Adjust the polling cadence based on whether the robot is active."""
        state = (status.execution_state or "").upper()
        if state in ACTIVE_STATES:
            target = self._active_scan_interval
        else:
            target = max(self._active_scan_interval, IDLE_SCAN_INTERVAL)
        new_interval = timedelta(seconds=target)
        if self.update_interval != new_interval:
            _LOGGER.debug(
                "Adjusting poll interval for %s (%s) to %ds",
                self.robot_id,
                state or "unknown",
                target,
            )
            self.update_interval = new_interval

    def _on_status_push(self, payload: dict[str, Any]) -> None:
        """Handle a status message pushed by the robot (MQTT thread)."""
        self.hass.loop.call_soon_threadsafe(self._async_handle_status_push, payload)

    @callback
    def _async_handle_status_push(self, payload: dict[str, Any]) -> None:
        """Apply a pushed status payload to the coordinator data."""
        try:
            status = RobotStatus.from_dict(payload)
        except Exception:  # noqa: BLE001 - payload comes from the cloud
            _LOGGER.debug("Ignoring unparsable pushed status: %s", payload)
            return
        _LOGGER.debug(
            "Pushed status for %s: %s (battery %s)",
            self.robot_id,
            status.execution_state,
            status.battery_level,
        )
        self._consecutive_failures = 0
        self._update_poll_interval(status)
        self.async_set_updated_data(status)

    async def _async_fetch_status(self) -> RobotStatus:
        """Fetch the robot status (caller holds the command lock)."""
        try:
            return await self.hass.async_add_executor_job(self.client.status)
        except AuthenticationError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except Exception as err:  # noqa: BLE001 - transport boundary
            # Force a clean reconnect on the next poll: a half-open
            # WebSocket would otherwise keep failing forever.
            await self.hass.async_add_executor_job(self.client.transport.disconnect)
            raise UpdateFailed(f"Error communicating with the robot: {err}") from err

    async def _async_update_data(self) -> RobotStatus:
        """Fetch the current robot status."""
        async with self._command_lock:
            try:
                status = await self._async_fetch_status()
            except UpdateFailed:
                self._consecutive_failures += 1
                delay = min(
                    OFFLINE_BACKOFF_MAX,
                    OFFLINE_BACKOFF_BASE * (2 ** (self._consecutive_failures - 1)),
                )
                self.update_interval = timedelta(seconds=delay)
                raise
        self._consecutive_failures = 0
        self._update_poll_interval(status)
        return status

    async def async_update_firmware(self) -> None:
        """Read the firmware info from the robot's AWS IoT shadow.

        Failures are logged and ignored: the firmware sensor simply stays
        unavailable until the next successful read.
        """
        try:
            firmware = await self.hass.async_add_executor_job(self.client.firmware)
        except Exception as err:  # noqa: BLE001 - transport boundary
            _LOGGER.debug("Could not read the firmware shadow: %s", err)
            return
        if firmware:
            self.firmware = firmware
            self.async_set_updated_data(self.data)

    async def async_run_command(
        self, func: Callable[..., Any], *args: Any, **kwargs: Any
    ) -> Any:
        """Run a blocking robot command in the executor."""
        async with self._command_lock:
            try:
                result = await self.hass.async_add_executor_job(
                    partial(func, *args, **kwargs)
                )
            except AuthenticationError as err:
                raise ConfigEntryAuthFailed(str(err)) from err
            except Exception as err:  # noqa: BLE001 - transport boundary
                await self.hass.async_add_executor_job(
                    self.client.transport.disconnect
                )
                raise HomeAssistantError(
                    f"Error sending command to the robot: {err}"
                ) from err
        await self.async_request_refresh()
        return result

    async def async_run_verified_command(
        self,
        func: Callable[..., Any],
        *,
        description: str,
        expected: Callable[[RobotStatus], bool],
        timeout: float = VERIFY_TIMEOUT,
        attempts: int = COMMAND_ATTEMPTS,
    ) -> RobotStatus:
        """Send a command and confirm the robot actually applied it.

        MQTT publishes always succeed, even if the robot ignores the message
        (half-open session, robot wedged, ...). After publishing, poll the
        status until ``expected`` matches. If it never does, drop the MQTT
        session (so the retry uses a fresh one) and try once more; then raise
        so Home Assistant reports the failure instead of a silent no-op.
        """
        status: RobotStatus | None = None
        loop = asyncio.get_running_loop()
        for attempt in range(1, attempts + 1):
            if attempt > 1:
                _LOGGER.warning(
                    "Robot %s did not react to %s, reconnecting and retrying",
                    self.robot_id,
                    description,
                )
                await self.hass.async_add_executor_job(
                    self.client.transport.disconnect
                )
            await self.async_run_command(func)

            deadline = loop.time() + timeout
            while True:
                await asyncio.sleep(VERIFY_POLL_INTERVAL)
                async with self._command_lock:
                    status = await self._async_fetch_status()
                if expected(status):
                    self._consecutive_failures = 0
                    self._update_poll_interval(status)
                    self.async_set_updated_data(status)
                    return status
                if loop.time() >= deadline:
                    break

        state = status.execution_state if status else "desconocido"
        raise HomeAssistantError(
            f"El robot no ha aplicado el comando «{description}» (sigue en "
            f"{state}). Comprueba que está encendido y conectado a la nube."
        )

    async def async_shutdown(self) -> None:
        """Close the MQTT connection when the entry is unloaded."""
        if self._firmware_remove is not None:
            self._firmware_remove()
            self._firmware_remove = None
        self.client.transport.status_callback = None
        await super().async_shutdown()
        await self.hass.async_add_executor_job(self.client.transport.disconnect)
