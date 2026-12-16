"""Traffic per interface from vnstat: today and this month, on the router device.

Needs vnstat (package vnstat2) on the router, with the interfaces to count configured
in /etc/config/vnstat; it is read through ubus file.exec /usr/bin/vnstat.
"""

from __future__ import annotations

from datetime import timedelta
import logging
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, UnitOfInformation
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from ..const import DOMAIN
from ..shared_data_manager import SharedDataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)

SCAN_INTERVAL = timedelta(minutes=5)
PERIODS = {"day": "today", "month": "this month"}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> SharedDataUpdateCoordinator | None:
    """Set up vnstat traffic sensors for a router that runs vnstat."""
    availability = hass.data.get(DOMAIN, {}).get("availability", {}).get(entry.entry_id, {})
    if not availability.get("vnstat"):
        _LOGGER.debug("vnstat sensors not created - vnstat is not installed or not permitted")
        return None

    coordinator = SharedDataUpdateCoordinator(
        hass,
        hass.data[DOMAIN][f"data_manager_{entry.entry_id}"],
        ["vnstat"],
        f"{DOMAIN}_vnstat_{entry.data[CONF_HOST]}",
        SCAN_INTERVAL,
    )
    known: set[tuple[str, str]] = set()

    @callback
    def _add_new() -> None:
        new = []
        for interface, periods in ((coordinator.data or {}).get("vnstat") or {}).items():
            for period in periods:
                if period in PERIODS and (interface, period) not in known:
                    known.add((interface, period))
                    new.append(VnstatTrafficSensor(coordinator, interface, period))
        if new:
            async_add_entities(new)

    await coordinator.async_config_entry_first_refresh()
    _add_new()
    entry.async_on_unload(coordinator.async_add_listener(_add_new))
    return coordinator


class VnstatTrafficSensor(CoordinatorEntity[SharedDataUpdateCoordinator], SensorEntity):
    """Traffic of one interface in the current day or month (received + sent)."""

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.DATA_SIZE
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = UnitOfInformation.BYTES
    _attr_suggested_unit_of_measurement = UnitOfInformation.GIBIBYTES
    _attr_suggested_display_precision = 2
    _attr_icon = "mdi:chart-bar"

    def __init__(self, coordinator: SharedDataUpdateCoordinator, interface: str, period: str) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator)
        self._host = coordinator.data_manager.entry.data[CONF_HOST]
        self._interface = interface
        self._period = period
        self._attr_unique_id = f"{self._host}_vnstat_{interface}_{period}"
        self._attr_name = f"{interface} traffic {PERIODS[period]}"

    @property
    def device_info(self) -> DeviceInfo:
        """The router device."""
        return DeviceInfo(identifiers={(DOMAIN, self._host)})

    def _data(self) -> dict[str, Any] | None:
        return (((self.coordinator.data or {}).get("vnstat") or {}).get(self._interface) or {}).get(self._period)

    @property
    def available(self) -> bool:
        """Available while vnstat reports this interface."""
        return super().available and self._data() is not None

    @property
    def native_value(self) -> int | None:
        """Bytes received and sent."""
        if (data := self._data()) is None:
            return None
        return data["rx"] + data["tx"]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Received and sent separately, and the period."""
        data = self._data() or {}
        return {"received": data.get("rx"), "sent": data.get("tx"), "period": data.get("date")}
