"""The router's LEDs as lights: one light for all of them, and one per LED (disabled by default).

Switching changes the running state through /sys/class/leds (ubus file.write); after a
reboot the router applies its LED configuration from /etc/config/system again.
Idea taken from pschmitt's fork (f093346, 2a0b628), written for this fork.
"""

from __future__ import annotations

from datetime import timedelta
import logging
from typing import Any

from homeassistant.components.light import ColorMode, LightEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .shared_data_manager import SharedDataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)

SCAN_INTERVAL = timedelta(minutes=5)
_COLORS = {"white", "green", "amber", "orange", "red", "blue", "yellow", "rgb"}


def led_name(name: str) -> str:
    """Readable LED name: "pca963x:shelby:white:wlan_5g" -> "LED wlan 5g white"."""
    parts = [part for part in name.split(":") if part]
    function = parts[-1] if parts else name
    color = parts[-2] if len(parts) >= 2 and parts[-2].lower() in _COLORS else ""
    if not color and len(parts) >= 2 and parts[0].lower() in _COLORS:
        color = parts[0]
    label = function.replace("_", " ").replace("-", " ")
    return f"LED {label} {color}".strip()


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the LED lights of a router."""
    if not entry.options.get("enable_led_lights", entry.data.get("enable_led_lights", True)):
        return
    coordinator = SharedDataUpdateCoordinator(
        hass,
        hass.data[DOMAIN][f"data_manager_{entry.entry_id}"],
        ["leds"],
        f"{DOMAIN}_leds_{entry.data[CONF_HOST]}",
        SCAN_INTERVAL,
    )
    try:
        await coordinator.async_config_entry_first_refresh()
    except Exception as exc:  # noqa: BLE001 - a router without readable LEDs
        _LOGGER.debug("LEDs of %s not readable, no LED lights: %s", entry.data[CONF_HOST], exc)
        return

    known: set[str] = set()
    group_added = False

    @callback
    def _add_new() -> None:
        nonlocal group_added
        leds = (coordinator.data or {}).get("leds") or {}
        new: list[LightEntity] = []
        if leds and not group_added:
            new.append(OpenwrtLedGroup(coordinator))
            group_added = True
        for name in sorted(set(leds) - known):
            known.add(name)
            new.append(OpenwrtLed(coordinator, name))
        if new:
            async_add_entities(new)

    _add_new()
    entry.async_on_unload(coordinator.async_add_listener(_add_new))


class _LedBase(CoordinatorEntity[SharedDataUpdateCoordinator], LightEntity):
    _attr_has_entity_name = True
    _attr_color_mode = ColorMode.ONOFF
    _attr_supported_color_modes = {ColorMode.ONOFF}
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: SharedDataUpdateCoordinator) -> None:
        super().__init__(coordinator)
        self._host = coordinator.data_manager.entry.data[CONF_HOST]

    @property
    def device_info(self) -> DeviceInfo:
        """The router device."""
        return DeviceInfo(identifiers={(DOMAIN, self._host)})

    @property
    def _leds(self) -> dict[str, dict[str, Any]]:
        return (self.coordinator.data or {}).get("leds") or {}

    async def _set(self, name: str, on: bool, trigger: str | None) -> None:
        ubus = await self.coordinator.data_manager.get_ubus_connection_async()
        max_brightness = (self._leds.get(name) or {}).get("max_brightness", 255)
        await ubus.set_led(name, on, trigger, max_brightness)

    async def _refresh(self) -> None:
        self.coordinator.data_manager.invalidate_cache("leds")
        await self.coordinator.async_request_refresh()


class OpenwrtLed(_LedBase):
    """One LED; disabled by default, the LEDs light covers the usual case."""

    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: SharedDataUpdateCoordinator, name: str) -> None:
        super().__init__(coordinator)
        self._led = name
        self._attr_unique_id = f"{self._host}_led_{name}"
        self._attr_name = led_name(name)
        self._last_trigger: str | None = None

    @property
    def available(self) -> bool:
        return super().available and self._led in self._leds

    @property
    def is_on(self) -> bool | None:
        led = self._leds.get(self._led)
        if led is None:
            return None
        if led["trigger"] != "none":
            self._last_trigger = led["trigger"]
        return led["trigger"] != "none" or led["brightness"] > 0

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        led = self._leds.get(self._led) or {}
        return {"led": self._led, "trigger": led.get("trigger")}

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set(self._led, True, self._last_trigger)
        await self._refresh()

    async def async_turn_off(self, **kwargs: Any) -> None:
        if (led := self._leds.get(self._led)) and led["trigger"] != "none":
            self._last_trigger = led["trigger"]
        await self._set(self._led, False, None)
        await self._refresh()


class OpenwrtLedGroup(_LedBase, RestoreEntity):
    """All LEDs of the router: off switches every LED off, on restores what each did."""

    _attr_name = "LEDs"
    _attr_icon = "mdi:led-on"

    def __init__(self, coordinator: SharedDataUpdateCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{self._host}_leds"
        self._saved: dict[str, str] = {}

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None:
            self._saved = dict(last.attributes.get("saved_triggers") or {})

    @property
    def is_on(self) -> bool | None:
        leds = self._leds
        if not leds:
            return None
        return any(led["trigger"] != "none" or led["brightness"] > 0 for led in leds.values())

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        # Kept across restarts, so "on" still knows what each LED did before "off".
        return {"saved_triggers": dict(self._saved)}

    async def async_turn_off(self, **kwargs: Any) -> None:
        for name, led in self._leds.items():
            if led["trigger"] != "none" or led["brightness"] > 0:
                self._saved[name] = led["trigger"] if led["trigger"] != "none" else "default-on"
            await self._set(name, False, None)
        await self._refresh()

    async def async_turn_on(self, **kwargs: Any) -> None:
        targets = self._saved or {name: "default-on" for name in self._leds}
        for name, trigger in targets.items():
            if name in self._leds:
                await self._set(name, True, trigger)
        self._saved = {}
        await self._refresh()
