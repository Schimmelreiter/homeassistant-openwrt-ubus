"""vnstat traffic per interface."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from custom_components.openwrt_ubus.extended_ubus import ExtendedUbus
from custom_components.openwrt_ubus.sensors.vnstat_sensor import VnstatTrafficSensor


def _vnstat(period: str, date: dict, rx: int, tx: int) -> dict:
    return {"stdout": json.dumps({"vnstatversion": "2.13", "interfaces": [
        {"name": "br-lan", "alias": "", "traffic": {"total": {"rx": 1, "tx": 1}, period: [{"id": 1, "date": date, "rx": rx, "tx": tx}]}},
        {"name": "tun0", "alias": "", "traffic": {"total": {"rx": 0, "tx": 0}, period: []}},
    ]})}


async def test_traffic_today_and_this_month() -> None:
    ubus = ExtendedUbus.__new__(ExtendedUbus)
    ubus.file_exec = AsyncMock(side_effect=[
        _vnstat("day", {"year": 2026, "month": 12, "day": 16}, 100, 50),
        _vnstat("month", {"year": 2026, "month": 12}, 1000, 500),
    ])
    traffic = await ubus.get_vnstat_traffic()
    assert traffic == {"br-lan": {
        "day": {"rx": 100, "tx": 50, "date": "2026-12-16"},
        "month": {"rx": 1000, "tx": 500, "date": "2026-12"},
    }}
    assert [c.args for c in ubus.file_exec.await_args_list] == [
        ("/usr/bin/vnstat", ["--json", "d", "1"]),
        ("/usr/bin/vnstat", ["--json", "m", "1"]),
    ]


def test_sensor_value_and_name() -> None:
    coordinator = SimpleNamespace(
        data={"vnstat": {"br-lan": {"day": {"rx": 100, "tx": 50, "date": "2026-12-16"}}}},
        data_manager=SimpleNamespace(entry=SimpleNamespace(data={"host": "router.home"})),
        last_update_success=True,
        async_add_listener=lambda *_: None,
    )
    sensor = VnstatTrafficSensor(coordinator, "br-lan", "day")
    assert sensor.unique_id == "router.home_vnstat_br-lan_day"
    assert sensor.name == "br-lan traffic today"
    assert sensor.native_value == 150
    assert sensor.extra_state_attributes == {"received": 100, "sent": 50, "period": "2026-12-16"}
    assert VnstatTrafficSensor(coordinator, "br-lan", "month").native_value is None
