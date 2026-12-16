"""LED lights and wireless network switches."""

from __future__ import annotations

from unittest.mock import AsyncMock

from custom_components.openwrt_ubus.extended_ubus import ExtendedUbus
from custom_components.openwrt_ubus.light import led_name
from custom_components.openwrt_ubus.wifi_switch import wifi_name


def test_led_names() -> None:
    assert led_name("pca963x:shelby:white:wlan_5g") == "LED wlan 5g white"
    assert led_name("pca963x:shelby:amber:wan") == "LED wan amber"
    assert led_name("green:wan-online") == "LED wan online green"
    assert led_name("mt76-phy0") == "LED mt76 phy0"


async def test_get_leds_reads_active_trigger() -> None:
    ubus = ExtendedUbus.__new__(ExtendedUbus)
    ubus.api_call = AsyncMock(return_value={"entries": [{"name": "green:lan"}]})
    files = {
        "/sys/class/leds/green:lan/brightness": "0\n",
        "/sys/class/leds/green:lan/max_brightness": "1\n",
        "/sys/class/leds/green:lan/trigger": "none default-on [netdev] timer\n",
    }
    ubus.file_read = AsyncMock(side_effect=lambda path: {"data": files[path]})
    assert await ubus.get_leds() == {"green:lan": {"brightness": 0, "max_brightness": 1, "trigger": "netdev"}}


async def test_set_led_off_and_back_on() -> None:
    ubus = ExtendedUbus.__new__(ExtendedUbus)
    ubus.file_write = AsyncMock()
    await ubus.set_led("green:lan", False)
    await ubus.set_led("green:lan", True, "netdev", 1)
    await ubus.set_led("green:status", True, None, 1)
    assert [c.args for c in ubus.file_write.await_args_list] == [
        ("/sys/class/leds/green:lan/trigger", "none"),
        ("/sys/class/leds/green:lan/brightness", "0"),
        ("/sys/class/leds/green:lan/trigger", "netdev"),
        ("/sys/class/leds/green:status/trigger", "default-on"),
        ("/sys/class/leds/green:status/brightness", "1"),
    ]


async def test_wifi_networks_and_toggle() -> None:
    ubus = ExtendedUbus.__new__(ExtendedUbus)

    async def _uci(config, section_type):
        if section_type == "wifi-iface":
            return {"values": {
                "default_radio1": {"device": "radio1", "ssid": "Home", "mode": "ap"},
                "wifinet2": {"device": "radio0", "ssid": "Uplink", "mode": "sta", "disabled": "1"},
            }}
        return {"values": {"radio0": {"band": "2g"}, "radio1": {"band": "5g"}}}

    ubus.get_uci_config = _uci
    networks = await ubus.get_wifi_networks()
    assert networks["default_radio1"] == {"ssid": "Home", "mode": "ap", "disabled": False, "radio": "radio1", "band": "5g"}
    assert networks["wifinet2"]["disabled"] is True
    assert wifi_name(networks["default_radio1"]) == "WLAN Home 5 GHz"

    ubus.uci_set_option = AsyncMock()
    ubus.uci_commit_config = AsyncMock()
    ubus.file_exec = AsyncMock()
    await ubus.set_wifi_network_enabled("default_radio1", False)
    ubus.uci_set_option.assert_awaited_once_with("wireless", "default_radio1", "disabled", "1")
    ubus.uci_commit_config.assert_awaited_once_with("wireless")
    ubus.file_exec.assert_awaited_once_with("/sbin/wifi", ["reload"])
