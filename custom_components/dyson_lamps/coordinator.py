"""Per-lamp coordinator: manages BLE sessions with keep-alive + periodic polling.

Design:
    - Keep-alive session: when a command arrives, we connect, authenticate, and
      hold the session open for 30s of inactivity. Subsequent commands within
      that window reuse the existing session — no re-connect or re-auth needed.
    - Polling: if a session is already active (from a recent command), polls
      piggyback on it without resetting the keep-alive timer. If disconnected,
      polls do a one-shot connect → read → disconnect every 120s.
      `async_set_updated_data` after commands pushes the poll timer out so a
      poorly-timed poll never races a freshly-written state.
    - Concurrency: all connections serialised per-lamp via `_lock`. This
      prevents two HA service calls from racing for the single BLE slot.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, replace
from datetime import timedelta

from bleak.backends.device import BLEDevice
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection
from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    CHAR_BRIGHTNESS_LUMENS,
    CHAR_BRIGHTNESS_OUTPUT,
    CHAR_COLOUR_TEMP,
    CHAR_PRODUCT_ON,
    DOMAIN,
    STATE_POLL_INTERVAL_SECONDS,
)
from .dyson_ble import DysonSession

_LOGGER = logging.getLogger(__name__)

KEEP_ALIVE_SECONDS = 30


@dataclass
class LampState:
    power: bool = False
    brightness_pct: int = 0  # 0-100
    colour_temp_k: int = 2700  # Kelvin
    brightness_lumens: int = 0  # diagnostic


@dataclass
class LampConfig:
    serial: str
    name: str
    model: str
    ltk: bytes
    aes_key: bytes
    account_uuid_bytes: bytes


class DysonLampCoordinator(DataUpdateCoordinator[LampState]):
    """One coordinator per lamp. Owns the BLE lifecycle."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, config: LampConfig) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN} {config.serial}",
            update_interval=timedelta(seconds=STATE_POLL_INTERVAL_SECONDS),
        )
        self.entry = entry
        self.config = config
        self._lock = asyncio.Lock()
        self._client: BleakClientWithServiceCache | None = None
        self._session: DysonSession | None = None
        self._disconnect_handle: asyncio.TimerHandle | None = None

    @property
    def _is_connected(self) -> bool:
        return (
            self._client is not None
            and self._client.is_connected
            and self._session is not None
        )

    # -- session lifecycle ---------------------------------------------------

    def _schedule_disconnect(self) -> None:
        """(Re)start the 30s inactivity disconnect timer."""
        if self._disconnect_handle is not None:
            self._disconnect_handle.cancel()
        self._disconnect_handle = self.hass.loop.call_later(
            KEEP_ALIVE_SECONDS,
            lambda: self.hass.async_create_task(self._idle_disconnect()),
        )

    async def _idle_disconnect(self) -> None:
        """Timer callback: disconnect after inactivity."""
        async with self._lock:
            _LOGGER.debug("Keep-alive expired for %s, disconnecting", self.config.serial)
            await self._close_session()

    async def _close_session(self) -> None:
        """Tear down the cached session. Caller must hold _lock."""
        if self._disconnect_handle is not None:
            self._disconnect_handle.cancel()
            self._disconnect_handle = None
        if self._session is not None:
            try:
                await self._session.close()
            except Exception:  # noqa: BLE001
                pass
            self._session = None
        if self._client is not None:
            try:
                await self._client.disconnect()
            except Exception:  # noqa: BLE001
                pass
            self._client = None

    async def async_close(self) -> None:
        """Clean up on integration unload."""
        async with self._lock:
            await self._close_session()

    async def _ensure_connected(self, keep_alive: bool = True) -> DysonSession:
        """Return a live, authenticated session — reusing cache when possible.

        Caller must hold _lock. When *keep_alive* is False (poll path), the
        30s disconnect timer is NOT started/reset — only user commands extend it.
        """
        if self._is_connected:
            if keep_alive:
                self._schedule_disconnect()
            return self._session  # type: ignore[return-value]

        await self._close_session()

        ble_device = self._ble_device()
        if ble_device is None:
            raise UpdateFailed(
                f"Lamp {self.config.serial} not advertising "
                f"(is it powered and in range of a Bluetooth proxy or HA's adapter?)"
            )
        client = await establish_connection(
            BleakClientWithServiceCache,
            ble_device,
            self.config.serial,
            max_attempts=3,
        )
        try:
            session = await DysonSession.authenticate(
                client, self.config.aes_key, self.config.account_uuid_bytes
            )
        except Exception:
            await client.disconnect()
            raise

        self._client = client
        self._session = session
        if keep_alive:
            self._schedule_disconnect()
        return session

    # -- BLE device lookup ---------------------------------------------------

    def _ble_device(self) -> BLEDevice | None:
        """Find the BLE device whose advertised name matches our serial number.

        Dyson lamps advertise their serial number (format 'XXX-XX-XXXXXXXXX') as
        the BLE device name, so we scan HA's in-memory cache of known devices
        rather than looking up by MAC address (which we don't store).
        """
        serial = self.config.serial
        for service_info in bluetooth.async_discovered_service_info(
            self.hass, connectable=True
        ):
            if (service_info.name or "") == serial:
                return bluetooth.async_ble_device_from_address(
                    self.hass, service_info.address, connectable=True
                )
        return None

    # -- update + command paths ----------------------------------------------

    async def _async_update_data(self) -> LampState:
        """Periodic poll — two modes depending on connection state.

        Connected (command keep-alive active): piggyback on existing session,
        don't reset the 30s timer.  Disconnected: one-shot connect → read →
        disconnect.
        """
        async with self._lock:
            try:
                if self._is_connected:
                    return await self._read_state(self._session)  # type: ignore[arg-type]

                session = await self._ensure_connected(keep_alive=False)
                try:
                    return await self._read_state(session)
                finally:
                    await self._close_session()
            except Exception as exc:
                await self._close_session()
                raise UpdateFailed(str(exc)) from exc

    async def _read_state(self, session: DysonSession) -> LampState:
        async def _u8(uuid: str) -> int:
            return (await session.read_char(uuid))[0]

        async def _u16le(uuid: str) -> int:
            b = await session.read_char(uuid)
            return int.from_bytes(b, "little")

        return LampState(
            power=bool(await _u8(CHAR_PRODUCT_ON)),
            brightness_pct=await _u8(CHAR_BRIGHTNESS_OUTPUT),
            colour_temp_k=await _u16le(CHAR_COLOUR_TEMP),
            brightness_lumens=await _u16le(CHAR_BRIGHTNESS_LUMENS),
        )

    async def async_execute(self, commands: list[tuple[str, object]]) -> None:
        """Run a batch of commands against the lamp in a single connection.

        Each command is a (kind, payload) pair — kinds are `power`,
        `brightness_pct`, `colour_temp_k`. Reuses the cached session if one
        is alive; resets the 30s inactivity timer on each call.
        """
        async with self._lock:
            try:
                session = await self._ensure_connected()
                for kind, payload in commands:
                    await self._apply(session, kind, payload)
                # Power writes trigger a ~2s brightness/colour-temp restore
                # ramp. Let it settle before reading state.
                if any(k == "power" for k, v in commands):
                    await asyncio.sleep(2.0)
                try:
                    state = await self._read_state(session)
                except Exception as exc:
                    _LOGGER.debug("State read-back failed after execute, using optimistic update: %s", exc)
                    state = self._optimistic_state(commands)
                else:
                    # Patch power to match what we commanded — the lamp's
                    # fade ramp makes immediate read-back unreliable.
                    written_power = next((v for k, v in commands if k == "power"), None)
                    if written_power is not None:
                        state = replace(state, power=bool(written_power))
            except Exception:
                await self._close_session()
                raise
        self.async_set_updated_data(state)

    def _optimistic_state(self, commands: list[tuple[str, object]]) -> LampState:
        """Build a best-guess LampState from the commands we just sent."""
        base = self.data if self.data is not None else LampState()
        updates: dict[str, object] = {}
        for kind, payload in commands:
            if kind == "power":
                updates["power"] = bool(payload)
            elif kind == "brightness_pct":
                updates["brightness_pct"] = int(payload)  # type: ignore[arg-type]
            elif kind == "colour_temp_k":
                updates["colour_temp_k"] = int(payload)  # type: ignore[arg-type]
        return replace(base, **updates)

    async def _apply(self, session: DysonSession, kind: str, payload: object) -> None:
        if kind == "power":
            await session.write_char(CHAR_PRODUCT_ON, bytes([1 if payload else 0]))
        elif kind == "brightness_pct":
            pct = max(0, min(100, int(payload)))  # type: ignore[arg-type]
            await session.write_char(CHAR_BRIGHTNESS_OUTPUT, bytes([pct]))
        elif kind == "colour_temp_k":
            k = max(2700, min(6500, int(payload)))  # type: ignore[arg-type]
            await session.write_char(CHAR_COLOUR_TEMP, k.to_bytes(2, "little"))
        else:
            raise ValueError(f"unknown command kind: {kind}")
