"""One Home Assistant device per real device."""

from __future__ import annotations

from types import SimpleNamespace

from homeassistant.helpers import device_registry as dr, entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.openwrt_ubus.const import DOMAIN
from custom_components.openwrt_ubus.device_cleanup import (
    async_move_client_entities,
    async_remove_empty_devices,
    is_client_unique_id,
)
from custom_components.openwrt_ubus.naming import client_name, client_owner_entry_id, is_meaningful_name
from custom_components.openwrt_ubus.sensors.ap_sensor import radio_name

MAC = "AA:BB:CC:DD:EE:01"


def test_meaningful_names() -> None:
    assert is_meaningful_name("boiler", MAC)
    for name in ("", "*", MAC, MAC.lower(), "aabbccddee01", "192.168.1.5", "fe80::1", "2a02:8108::5", "Device x"):
        assert not is_meaningful_name(name, MAC), name


async def test_client_name_prefers_dhcp_then_hostname_then_mac(hass) -> None:
    hass.data.setdefault(DOMAIN, {})
    assert client_name(hass, MAC, ["fe80::1"]) == MAC
    assert client_name(hass, MAC, ["camera.home"]) == "camera"
    hass.data[DOMAIN]["data_manager_x"] = SimpleNamespace(_mac2name_cache={MAC: {"hostname": "boiler.lan"}})
    assert client_name(hass, MAC, ["camera"]) == "boiler"


def test_radio_name() -> None:
    assert radio_name("WLAN-AP-SZ.home", "phy1-ap0", {"frequency": "5180", "ssid": "Home"}) == "WLAN-AP-SZ 5 GHz Home"
    assert radio_name("ap.home", "phy0-ap0", {"frequency": 2.412, "ssid": "Home"}) == "ap 2,4 GHz Home"
    assert radio_name("ap.home", "phy0-sta0", {"frequency": "2437"}) == "ap 2,4 GHz Client"
    assert radio_name("ap.home", "phy0-ap0", {}) == "ap phy0-ap0"


def test_client_unique_ids() -> None:
    assert is_client_unique_id(f"{DOMAIN}_AA_BB_CC_DD_EE_01_kick")
    assert is_client_unique_id(f"sensor_{MAC}_online")
    assert is_client_unique_id(MAC)
    assert not is_client_unique_id("ap.home_sensor_AA:BB:CC:DD:EE:01_online")  # combined tracking
    assert not is_client_unique_id("ap.home_system_reboot")


def _entries(hass):
    router = MockConfigEntry(domain=DOMAIN, data={"host": "router.home", "select_all_sta": True}, entry_id="router")
    ap = MockConfigEntry(domain=DOMAIN, data={"host": "ap.home", "select_all_sta": False}, entry_id="ap")
    ap.add_to_hass(hass)
    router.add_to_hass(hass)
    return router, ap


async def test_owner_is_the_entry_that_tracks_all_clients(hass) -> None:
    router, _ap = _entries(hass)
    assert client_owner_entry_id(hass) == router.entry_id


async def test_client_entities_move_to_the_owner_and_empty_devices_go(hass) -> None:
    router, ap = _entries(hass)
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)

    router_device = dev_reg.async_get_or_create(config_entry_id=router.entry_id, identifiers={(DOMAIN, "router.home")})
    ap_router = dev_reg.async_get_or_create(config_entry_id=ap.entry_id, identifiers={(DOMAIN, "ap.home")})
    owner_client = dev_reg.async_get_or_create(config_entry_id=router.entry_id, identifiers={(DOMAIN, MAC)})
    ap_client = dev_reg.async_get_or_create(config_entry_id=ap.entry_id, identifiers={(DOMAIN, MAC)})
    old_eth = dev_reg.async_get_or_create(config_entry_id=router.entry_id, identifiers={(DOMAIN, "router.home_eth")})
    old_port = dev_reg.async_get_or_create(
        config_entry_id=router.entry_id, identifiers={(DOMAIN, "router.home_lan1")}, via_device_id=old_eth.id
    )

    online = ent_reg.async_get_or_create(
        "sensor", DOMAIN, f"sensor_{MAC}_online", config_entry=router, device_id=owner_client.id
    )
    kick = ent_reg.async_get_or_create(
        "button", DOMAIN, f"{DOMAIN}_AA_BB_CC_DD_EE_01_kick", config_entry=ap, device_id=ap_client.id, suggested_object_id="kick_boiler"
    )
    reboot = ent_reg.async_get_or_create("button", DOMAIN, "ap.home_system_reboot", config_entry=ap, device_id=ap_router.id)

    assert async_move_client_entities(hass, router.entry_id) == 1

    moved = ent_reg.async_get(kick.entity_id)
    assert moved.entity_id == "button.kick_boiler"  # automations keep working
    assert moved.config_entry_id == router.entry_id
    assert moved.device_id == owner_client.id
    assert ent_reg.async_get(reboot.entity_id).config_entry_id == ap.entry_id
    assert ent_reg.async_get(online.entity_id).device_id == owner_client.id

    # The access point's client copy, the old port and then its parent, the interfaces hub
    assert async_remove_empty_devices(hass) == 3
    assert dev_reg.async_get(old_port.id) is None
    assert dev_reg.async_get(ap_client.id) is None
    assert dev_reg.async_get(old_eth.id) is None
    assert dev_reg.async_get(owner_client.id) is not None
    assert dev_reg.async_get(router_device.id) is not None  # a router device stays, even empty
    assert dev_reg.async_get(ap_router.id) is not None
