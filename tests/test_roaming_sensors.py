"""STA sensors and kick button devices of devices that roamed to another router."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.openwrt_ubus.buttons.device_kick_button import DeviceKickButton
from custom_components.openwrt_ubus.const import DOMAIN
from custom_components.openwrt_ubus.sensors.sta_sensor import _registered_sensors

MAC = "AA:BB:CC:DD:EE:01"


def _coordinator(entry, stats, tracking="uniqueid"):
    c = MagicMock()
    c.data = {"device_statistics": stats}
    c.last_update_success = True
    c.tracking_method = tracking
    c.known_devices = set()
    c.data_manager = SimpleNamespace(entry=entry)
    return c


async def test_registered_sensor_of_a_roamed_device_is_recreated(hass) -> None:
    """A sensor in the registry is recreated at setup and reads the device from the router it roamed to."""
    router = MockConfigEntry(domain=DOMAIN, data={"host": "router.home"}, entry_id="router")
    ap = MockConfigEntry(domain=DOMAIN, data={"host": "ap.home"}, entry_id="ap")
    router.add_to_hass(hass)
    ap.add_to_hass(hass)
    reg = er.async_get(hass)
    reg.async_get_or_create("sensor", DOMAIN, f"sensor_{MAC}_online", config_entry=router)
    reg.async_get_or_create("sensor", DOMAIN, "sensor_AA:BB:CC:DD:EE:02_online", config_entry=ap)   # belongs to the other entry
    reg.async_get_or_create("sensor", DOMAIN, "something_else", config_entry=router)

    own = _coordinator(router, {})                                    # not on the router
    other = _coordinator(ap, {MAC: {"hostname": "rollade", "connected": True}})
    hass.data.setdefault(DOMAIN, {})["sta_sensor_coordinators"] = {"router": own, "ap": other}

    entities = _registered_sensors(hass, router, own, set())
    assert [(e._mac_address, e.entity_description.key) for e in entities] == [(MAC, "online")]
    assert MAC in own.known_devices

    sensor = entities[0]
    sensor.hass = hass
    assert sensor.available is True
    assert sensor.native_value is True

    other.data = {"device_statistics": {}}                            # gone everywhere
    assert sensor.available is False


async def test_registered_sensors_skip_ones_already_created(hass) -> None:
    router = MockConfigEntry(domain=DOMAIN, data={"host": "router.home"}, entry_id="router")
    router.add_to_hass(hass)
    er.async_get(hass).async_get_or_create("sensor", DOMAIN, f"sensor_{MAC}_online", config_entry=router)
    own = _coordinator(router, {})
    assert _registered_sensors(hass, router, own, {f"sensor_{MAC}_online"}) == []


def _kick(hass, hostname_here):
    entry = SimpleNamespace(data={"host": "ap.home"}, entry_id="ap")
    c = MagicMock()
    c.data = {"device_statistics": {MAC: {"connected": True, "hostname": hostname_here, "ap_device": "phy0-ap0"}}}
    c.data_manager = SimpleNamespace(entry=entry)
    b = DeviceKickButton(coordinator=c, device_mac=MAC, device_name=hostname_here, unique_id=MAC.replace(":", "_"), host="ap.home", tracking_method="uniqueid")
    b.hass = hass
    return b


async def test_kick_device_gets_the_hostname_from_the_dhcp_router(hass) -> None:
    """An access point only knows the MAC; the name comes from the router that serves DHCP."""
    hass.data.setdefault(DOMAIN, {})["data_manager_router"] = SimpleNamespace(_mac2name_cache={MAC: {"hostname": "rollade.home", "ip": "192.0.2.5"}})
    info = _kick(hass, MAC.replace(":", "")).device_info
    assert info["name"] == "rollade"


async def test_kick_device_without_any_name_is_named_by_its_mac(hass) -> None:
    """Without a DHCP name the device is named by its MAC, never "OpenWrt ubus <AP>"."""
    hass.data.setdefault(DOMAIN, {})
    info = _kick(hass, MAC.replace(":", "")).device_info
    assert info["name"] == MAC.upper()
