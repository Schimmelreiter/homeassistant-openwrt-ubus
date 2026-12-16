"""A switch per configured wireless network (SSID per radio), on the router device.

Switching sets ``disabled`` in /etc/config/wireless, commits and runs ``wifi reload``,
so it survives a reboot. Idea taken from pschmitt's fork (f1f5a11), written for this fork.
"""

from __future__ import annotations

from datetime import timedelta
import logging
from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .shared_data_manager import SharedDataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)

SCAN_INTERVAL = timedelta(minutes=2)
_BANDS = {"2g": "2,4 GHz", "5g": "5 GHz", "6g": "6 GHz", "60g": "60 GHz"}


def wifi_name(network: dict[str, Any]) -> str:
    """Readable name: "WLAN Home 5 GHz"."""
    band = _BANDS.get(str(network.get("band", "")).lower(), network.get("radio", ""))
    label = network.get("ssid", "")
    return " ".join(part for part in ("WLAN", label, band) if part)


async def async_setup_wifi_switches(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the wireless network switches of a router."""
    if not entry.options.get("enable_wifi_switches", entry.data.get("enable_wifi_switches", True)):
        return
    coordinator = SharedDataUpdateCoordinator(
        hass,
        hass.data[DOMAIN][f"data_manager_{entry.entry_id}"],
        ["wifi_networks"],
        f"{DOMAIN}_wifi_networks_{entry.data[CONF_HOST]}",
        SCAN_INTERVAL,
    )
    try:
        await coordinator.async_config_entry_first_refresh()
    except Exception as exc:  # noqa: BLE001 - a router without wireless
        _LOGGER.debug("Wireless configuration of %s not readable: %s", entry.data[CONF_HOST], exc)
        return

    known: set[str] = set()

    @callback
    def _add_new() -> None:
        # Access point networks only: switching off a client or mesh link would cut
        # the access point's own uplink.
        networks = {
            section: network
            for section, network in ((coordinator.data or {}).get("wifi_networks") or {}).items()
            if network.get("mode", "ap") == "ap"
        }
        new = [OpenwrtWifiSwitch(coordinator, section) for section in sorted(set(networks) - known)]
        known.update(networks)
        if new:
            async_add_entities(new)

    _add_new()
    entry.async_on_unload(coordinator.async_add_listener(_add_new))


class OpenwrtWifiSwitch(CoordinatorEntity[SharedDataUpdateCoordinator], SwitchEntity):
    """Enable or disable one wireless network."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:wifi"

    def __init__(self, coordinator: SharedDataUpdateCoordinator, section: str) -> None:
        super().__init__(coordinator)
        self._host = coordinator.data_manager.entry.data[CONF_HOST]
        self._section = section
        self._attr_unique_id = f"{self._host}_wifi_{section}"

    @property
    def _network(self) -> dict[str, Any] | None:
        return ((self.coordinator.data or {}).get("wifi_networks") or {}).get(self._section)

    @property
    def name(self) -> str:
        return wifi_name(self._network or {"ssid": self._section})

    @property
    def device_info(self) -> DeviceInfo:
        """The router device."""
        return DeviceInfo(identifiers={(DOMAIN, self._host)})

    @property
    def available(self) -> bool:
        return super().available and self._network is not None

    @property
    def is_on(self) -> bool | None:
        network = self._network
        return None if network is None else not network["disabled"]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        network = self._network or {}
        return {"section": self._section, "radio": network.get("radio"), "mode": network.get("mode")}

    async def _set(self, enabled: bool) -> None:
        ubus = await self.coordinator.data_manager.get_ubus_connection_async()
        await ubus.set_wifi_network_enabled(self._section, enabled)
        self.coordinator.data_manager.invalidate_cache("wifi_networks")
        await self.coordinator.async_request_refresh()

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set(False)
