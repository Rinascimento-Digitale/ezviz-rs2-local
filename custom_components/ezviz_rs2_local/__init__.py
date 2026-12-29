"""EZVIZ RS2 Local Home Assistant integration (zero cloud)."""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError, ServiceValidationError

from .const import (
    DOMAIN,
    PLATFORMS,
    SERVICE_CLEAN_ROOMS,
    SERVICE_CLEAN_SPOT,
    SERVICE_CLEAN_ZONES,
    SERVICE_SET_DND_WINDOW,
    SERVICE_SET_ROOM_CONFIG,
)
from .coordinator import EzvizRs2Coordinator
from .protocol.server import MissingDeviceStateError


def _resolve_coordinator(hass: HomeAssistant, serial: str | None) -> EzvizRs2Coordinator:
    coordinators: dict[str, EzvizRs2Coordinator] = hass.data.get(DOMAIN, {})
    if not coordinators:
        raise HomeAssistantError("No EZVIZ RS2 Local devices configured")
    if serial:
        want = serial.strip().upper()
        for coord in coordinators.values():
            if coord.serial.upper() == want:
                return coord
        raise HomeAssistantError(f"Unknown EZVIZ RS2 serial: {serial}")
    return next(iter(coordinators.values()))


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up EZVIZ RS2 Local from a config entry."""
    coordinator = EzvizRs2Coordinator(hass, entry)
    try:
        await coordinator.async_start()
    except OSError as err:
        raise ConfigEntryNotReady(f"Failed to start local EZVIZ RS2 server: {err}") from err

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    if not hass.services.has_service(DOMAIN, SERVICE_CLEAN_ROOMS):
        async def _handle_clean_rooms(call: ServiceCall) -> None:
            coord = _resolve_coordinator(hass, call.data.get("serial"))
            room_ids = [int(r) for r in call.data["room_ids"]]
            await coord.server.clean_rooms(room_ids)
            await coord.async_request_refresh()

        async def _handle_clean_zones(call: ServiceCall) -> None:
            coord = _resolve_coordinator(hass, call.data.get("serial"))
            zones = [tuple(z) for z in call.data["zones"]]
            await coord.server.clean_zones(
                zones,
                fan_mode=call.data.get("fan_mode", "normal"),
                water_quantity=call.data.get("water_quantity", "middle"),
                clean_times=int(call.data.get("clean_times", 1)),
            )
            await coord.async_request_refresh()

        async def _handle_clean_spot(call: ServiceCall) -> None:
            coord = _resolve_coordinator(hass, call.data.get("serial"))
            await coord.server.clean_spot(
                int(call.data["point_x"]),
                int(call.data["point_y"]),
                radius=int(call.data.get("radius", 15)),
                fan_mode=call.data.get("fan_mode", "normal"),
                water_quantity=call.data.get("water_quantity", "middle"),
                clean_times=int(call.data.get("clean_times", 1)),
            )
            await coord.async_request_refresh()

        async def _handle_set_dnd_window(call: ServiceCall) -> None:
            coord = _resolve_coordinator(hass, call.data.get("serial"))
            try:
                await coord.server.set_dnd_window(
                    enabled=call.data.get("enabled"),
                    start_time=call.data.get("start_time"),
                    end_time=call.data.get("end_time"),
                    clean_continue=call.data.get("clean_continue"),
                )
            except (MissingDeviceStateError, ValueError) as err:
                raise ServiceValidationError(str(err)) from err
            coord.async_set_updated_data(coord._snapshot())

        async def _handle_set_room_config(call: ServiceCall) -> None:
            coord = _resolve_coordinator(hass, call.data.get("serial"))
            await coord.server.set_room_config(
                int(call.data["room_id"]),
                fan_mode=call.data.get("fan_mode"),
                water_quantity=call.data.get("water_quantity"),
                clean_times=call.data.get("clean_times"),
            )
            coord.async_set_updated_data(coord._snapshot())

        hass.services.async_register(
            DOMAIN,
            SERVICE_CLEAN_ROOMS,
            _handle_clean_rooms,
            schema=vol.Schema(
                {
                    vol.Optional("serial"): str,
                    vol.Required("room_ids"): [vol.Coerce(int)],
                }
            ),
        )
        hass.services.async_register(
            DOMAIN,
            SERVICE_CLEAN_ZONES,
            _handle_clean_zones,
            schema=vol.Schema(
                {
                    vol.Optional("serial"): str,
                    vol.Required("zones"): list,
                    vol.Optional("fan_mode", default="normal"): str,
                    vol.Optional("water_quantity", default="middle"): str,
                    vol.Optional("clean_times", default=1): vol.Coerce(int),
                }
            ),
        )
        hass.services.async_register(
            DOMAIN,
            SERVICE_CLEAN_SPOT,
            _handle_clean_spot,
            schema=vol.Schema(
                {
                    vol.Optional("serial"): str,
                    vol.Required("point_x"): vol.Coerce(int),
                    vol.Required("point_y"): vol.Coerce(int),
                    vol.Optional("radius", default=15): vol.Coerce(int),
                    vol.Optional("fan_mode", default="normal"): str,
                    vol.Optional("water_quantity", default="middle"): str,
                    vol.Optional("clean_times", default=1): vol.Coerce(int),
                }
            ),
        )

        hass.services.async_register(
            DOMAIN,
            SERVICE_SET_DND_WINDOW,
            _handle_set_dnd_window,
            schema=vol.Schema(
                {
                    vol.Optional("serial"): str,
                    vol.Optional("enabled"): bool,
                    vol.Optional("start_time"): str,
                    vol.Optional("end_time"): str,
                    vol.Optional("clean_continue"): bool,
                }
            ),
        )
        hass.services.async_register(
            DOMAIN,
            SERVICE_SET_ROOM_CONFIG,
            _handle_set_room_config,
            schema=vol.Schema(
                {
                    vol.Optional("serial"): str,
                    vol.Required("room_id"): vol.Coerce(int),
                    vol.Optional("fan_mode"): str,
                    vol.Optional("water_quantity"): str,
                    vol.Optional("clean_times"): vol.Coerce(int),
                }
            ),
        )

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    coordinator: EzvizRs2Coordinator | None = hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    if coordinator is not None:
        await coordinator.async_stop()
    if not hass.data.get(DOMAIN):
        hass.services.async_remove(DOMAIN, SERVICE_CLEAN_ROOMS)
        hass.services.async_remove(DOMAIN, SERVICE_CLEAN_ZONES)
        hass.services.async_remove(DOMAIN, SERVICE_CLEAN_SPOT)
        hass.services.async_remove(DOMAIN, SERVICE_SET_DND_WINDOW)
        hass.services.async_remove(DOMAIN, SERVICE_SET_ROOM_CONFIG)
    return unload_ok
