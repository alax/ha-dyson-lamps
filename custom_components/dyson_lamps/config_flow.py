"""Config flow for the Dyson Lamps integration.

Three-step flow:
    1. `user`   — email + password + country.
    2. `otp`    — OTP code from the email Dyson sent after begin_login.
    3. finalize — fetch the user's devices + per-lamp LTK, then create a
                   single config entry scoped to the account.

We ship exactly one config entry per Dyson account; all lamps on the
account become devices under that entry. This mirrors libdyson/ha-dyson
and keeps config simple.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.core import HomeAssistant

if TYPE_CHECKING:
    from homeassistant.components.bluetooth import BluetoothServiceInfoBleak
    from libdyson_rest import DysonClient

from .const import (
    API_AUTH_CODE,
    CONF_ACCOUNT_UUID,
    CONF_COUNTRY,
    CONF_EMAIL,
    CONF_LAMPS,
    DOMAIN,
)
from .dyson_ble import derive_aes_key

_LOGGER = logging.getLogger(__name__)


USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_EMAIL): str,
        vol.Required("password"): str,
        vol.Required(CONF_COUNTRY, default="US"): vol.All(
            str, vol.Upper, vol.Length(min=2, max=2)
        ),
    }
)

OTP_SCHEMA = vol.Schema({vol.Required("otp"): str})


async def _fetch_lamps(
    hass: HomeAssistant, client: DysonClient, country: str
) -> list[dict[str, str]]:
    """Return list of BLE-only type-552 lamps with their LTK + derived AES key."""
    base = "https://appapi.cp.dyson.cn" if country == "CN" else "https://appapi.cp.dyson.com"
    devices = await hass.async_add_executor_job(client.get_devices)

    lamps: list[dict[str, str]] = []
    for dev in devices:
        cat = dev.connection_category.value if dev.connection_category else ""
        if cat != "lecOnly" or dev.type != "552":
            continue
        serial = dev.serial_number
        url = f"{base}/v1/lec/{serial}/ltk"

        def _get(url=url):
            response = client.session.get(
                url, headers={"X-Dyson-ApiAuthCode": API_AUTH_CODE}, timeout=30
            )
            response.raise_for_status()
            return response.json()

        data = await hass.async_add_executor_job(_get)
        ltk_hex = (data.get("ltk") or data.get("LTK") or "").lower()
        if not ltk_hex:
            _LOGGER.warning("No LTK in response for %s", serial)
            continue
        ltk = bytes.fromhex(ltk_hex)
        aes = derive_aes_key(ltk)
        lamps.append(
            {
                "serial": serial,
                "name": dev.name or serial,
                "model": dev.model or "",
                "ltk_hex": ltk_hex,
                "aes_key_hex": aes.hex(),
            }
        )
    return lamps


class DysonLightcycleConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle the account-level config flow."""

    VERSION = 1

    def __init__(self) -> None:
        self._email: str | None = None
        self._password: str | None = None
        self._country: str | None = None
        self._client: DysonClient | None = None
        self._challenge_id: str | None = None

    async def _cloud_login(self, email: str, password: str, country: str) -> None:
        """Create a DysonClient, provision, and begin the OTP challenge."""
        from libdyson_rest import DysonClient

        self._email = email
        self._password = password
        self._country = country
        self._client = DysonClient(email=email, password=password, country=country)
        await self.hass.async_add_executor_job(self._client.provision)
        await self.hass.async_add_executor_job(self._client.get_user_status)
        challenge = await self.hass.async_add_executor_job(self._client.begin_login)
        self._challenge_id = str(challenge.challenge_id)

    def _entry_data(self, login_info: Any, lamps: list[dict[str, str]]) -> dict[str, Any]:
        return {
            CONF_EMAIL: self._email,
            CONF_COUNTRY: self._country,
            CONF_ACCOUNT_UUID: str(login_info.account),
            CONF_LAMPS: lamps,
        }

    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfoBleak
    ) -> ConfigFlowResult:
        """Handle bluetooth discovery — proceed to account credentials.

        We use a fixed unique_id (the domain) so that concurrent discoveries
        from multiple Dyson devices all collapse to a single flow. We also
        abort immediately if the account is already configured.
        """
        await self.async_set_unique_id(DOMAIN)
        if self._async_current_entries():
            return self.async_abort(reason="already_configured")
        return await self.async_step_user()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            email = user_input[CONF_EMAIL].strip().lower()
            await self.async_set_unique_id(email)
            self._abort_if_unique_id_configured()

            try:
                await self._cloud_login(
                    email, user_input["password"], user_input[CONF_COUNTRY]
                )
            except Exception as exc:  # noqa: BLE001
                _LOGGER.exception("Dyson cloud login failed: %s", exc)
                errors["base"] = "cannot_connect"

            if not errors:
                return await self.async_step_otp()

        return self.async_show_form(
            step_id="user", data_schema=USER_SCHEMA, errors=errors
        )

    async def async_step_otp(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if self._client is None or self._challenge_id is None:
            return self.async_abort(reason="cannot_connect")

        if user_input is not None:
            otp = user_input["otp"].strip()
            try:
                login_info = await self.hass.async_add_executor_job(
                    self._client.complete_login, self._challenge_id, otp
                )
            except Exception as exc:  # noqa: BLE001
                _LOGGER.exception("OTP verification failed: %s", exc)
                errors["base"] = "invalid_otp"
            else:
                try:
                    lamps = await _fetch_lamps(
                        self.hass, self._client, self._country or "US"
                    )
                except Exception as exc:  # noqa: BLE001
                    _LOGGER.exception("Fetching lamps failed: %s", exc)
                    errors["base"] = "cannot_connect"
                    return self.async_show_form(
                        step_id="otp", data_schema=OTP_SCHEMA, errors=errors
                    )
                if not lamps:
                    return self.async_abort(reason="no_lamps")
                return self.async_create_entry(
                    title=self._email or "Dyson account",
                    data=self._entry_data(login_info, lamps),
                )

        return self.async_show_form(
            step_id="otp", data_schema=OTP_SCHEMA, errors=errors
        )

    # ------------------------------------------------------------------
    # Reconfigure flow — re-auth + refresh lamps
    # ------------------------------------------------------------------

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}

        if user_input is not None:
            try:
                await self._cloud_login(
                    user_input[CONF_EMAIL].strip().lower(),
                    user_input["password"],
                    user_input[CONF_COUNTRY],
                )
            except Exception as exc:  # noqa: BLE001
                _LOGGER.exception("Dyson cloud login failed: %s", exc)
                errors["base"] = "cannot_connect"

            if not errors:
                await self.async_set_unique_id(self._email)
                self._abort_if_unique_id_configured()
                return await self.async_step_reconfigure_otp()

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_EMAIL, default=entry.data.get(CONF_EMAIL, "")
                ): str,
                vol.Required("password"): str,
                vol.Required(
                    CONF_COUNTRY, default=entry.data.get(CONF_COUNTRY, "US")
                ): vol.All(str, vol.Upper, vol.Length(min=2, max=2)),
            }
        )
        return self.async_show_form(
            step_id="reconfigure", data_schema=schema, errors=errors
        )

    async def async_step_reconfigure_otp(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if self._client is None or self._challenge_id is None:
            return self.async_abort(reason="cannot_connect")

        if user_input is not None:
            otp = user_input["otp"].strip()
            try:
                login_info = await self.hass.async_add_executor_job(
                    self._client.complete_login, self._challenge_id, otp
                )
            except Exception as exc:  # noqa: BLE001
                _LOGGER.exception("OTP verification failed: %s", exc)
                errors["base"] = "invalid_otp"
            else:
                try:
                    new_lamps = await _fetch_lamps(
                        self.hass, self._client, self._country or "US"
                    )
                except Exception as exc:  # noqa: BLE001
                    _LOGGER.exception("Fetching lamps failed: %s", exc)
                    errors["base"] = "cannot_connect"
                    return self.async_show_form(
                        step_id="reconfigure_otp",
                        data_schema=OTP_SCHEMA,
                        errors=errors,
                    )
                if not new_lamps:
                    return self.async_abort(reason="no_lamps")

                entry = self._get_reconfigure_entry()
                old_lamps = entry.data.get(CONF_LAMPS, [])
                merged = {l["serial"]: l for l in old_lamps}
                for lamp in new_lamps:
                    merged[lamp["serial"]] = lamp

                return self.async_update_reload_and_abort(
                    entry,
                    unique_id=self._email,
                    data=self._entry_data(login_info, list(merged.values())),
                )

        return self.async_show_form(
            step_id="reconfigure_otp", data_schema=OTP_SCHEMA, errors=errors
        )
