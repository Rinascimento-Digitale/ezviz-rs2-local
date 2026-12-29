"""Config flow for EZVIZ RS2 Local."""

from __future__ import annotations

import re
import socket
from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .const import (
    CONF_CAMERA_SUB_STREAM,
    CONF_DAS_HOST,
    CONF_DAS_PORT,
    CONF_LBS_PORT,
    CONF_POLL_INTERVAL,
    CONF_ROBOT_IP,
    CONF_SERIAL,
    CONF_VCODE,
    DEFAULT_DAS_PORT,
    DEFAULT_LBS_PORT,
    DEFAULT_POLL_INTERVAL,
    DOMAIN,
)


def _guess_lan_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.168.1.1", 80))
            return s.getsockname()[0]
    except OSError:
        return "192.168.1.20"


class EzvizRs2LocalConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for EZVIZ RS2 Local."""

    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None):
        errors: dict[str, str] = {}
        if user_input is not None:
            serial = str(user_input[CONF_SERIAL]).strip().upper()
            vcode = str(user_input[CONF_VCODE]).strip().upper()
            if not re.fullmatch(r"[A-Z0-9]{6,32}", serial):
                errors[CONF_SERIAL] = "invalid_serial"
            elif not vcode:
                errors[CONF_VCODE] = "invalid_vcode"
            else:
                await self.async_set_unique_id(serial)
                self._abort_if_unique_id_configured()
                data = {
                    CONF_SERIAL: serial,
                    CONF_VCODE: vcode,
                    CONF_DAS_HOST: str(user_input[CONF_DAS_HOST]).strip(),
                    CONF_LBS_PORT: int(user_input[CONF_LBS_PORT]),
                    CONF_DAS_PORT: int(user_input[CONF_DAS_PORT]),
                    CONF_POLL_INTERVAL: int(user_input[CONF_POLL_INTERVAL]),
                }
                return self.async_create_entry(title=f"EZVIZ RS2 ({serial})", data=data)

        schema = vol.Schema(
            {
                vol.Required(CONF_SERIAL): str,
                vol.Required(CONF_VCODE): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.PASSWORD)
                ),
                vol.Required(CONF_DAS_HOST, default=_guess_lan_ip()): str,
                vol.Optional(CONF_LBS_PORT, default=DEFAULT_LBS_PORT): vol.All(
                    vol.Coerce(int), vol.Range(min=1, max=65535)
                ),
                vol.Optional(CONF_DAS_PORT, default=DEFAULT_DAS_PORT): vol.All(
                    vol.Coerce(int), vol.Range(min=1, max=65535)
                ),
                vol.Optional(CONF_POLL_INTERVAL, default=DEFAULT_POLL_INTERVAL): vol.All(
                    vol.Coerce(int), vol.Range(min=5, max=300)
                ),
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: config_entries.ConfigEntry):
        return EzvizRs2LocalOptionsFlow(config_entry)


class EzvizRs2LocalOptionsFlow(config_entries.OptionsFlow):
    """Handle options for EZVIZ RS2 Local."""

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        self._entry = config_entry

    async def async_step_init(self, user_input: dict[str, Any] | None = None):
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)
        current = self._entry.options.get(
            CONF_POLL_INTERVAL,
            self._entry.data.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL),
        )
        current_ip = self._entry.options.get(
            CONF_ROBOT_IP,
            self._entry.data.get(CONF_ROBOT_IP, ""),
        )
        current_sub = bool(
            self._entry.options.get(
                CONF_CAMERA_SUB_STREAM,
                self._entry.data.get(CONF_CAMERA_SUB_STREAM, False),
            )
        )
        schema = vol.Schema(
            {
                vol.Optional(CONF_POLL_INTERVAL, default=current): vol.All(
                    vol.Coerce(int), vol.Range(min=5, max=300)
                ),
                vol.Optional(CONF_ROBOT_IP, default=current_ip): str,
                vol.Optional(CONF_CAMERA_SUB_STREAM, default=current_sub): bool,
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)
