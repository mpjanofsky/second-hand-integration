"""The Bluetooth search says what it saw when no clock turns up (issue #7)."""

from __future__ import annotations

import logging
from typing import Any

import pytest
from dbus_fast import Variant

from custom_components.second_hand.bluez import BlueZ

ADAPTER = "/org/bluez/hci0"


class SearchBlueZ(BlueZ):
    def __init__(self, devices: dict[str, dict[str, Variant]]) -> None:
        super().__init__()
        self.devices = devices
        self.calls: list[str] = []

    async def _call(self, path: str, interface: str, member: str, signature: str = "", body: list[Any] | None = None) -> list[Any]:
        self.calls.append(member)
        return []

    async def _objects(self) -> dict[str, dict[str, dict[str, Variant]]]:
        return {
            f"{ADAPTER}/dev_{addr.replace(':', '_')}": {"org.bluez.Device1": {"Address": Variant("s", addr), **props}}
            for addr, props in self.devices.items()
        }


async def test_no_clock_logs_what_was_seen(caplog: pytest.LogCaptureFixture) -> None:
    bluez = SearchBlueZ(
        {
            "11:22:33:44:55:66": {"Name": Variant("s", "Phone"), "Class": Variant("u", 0x5A020C), "RSSI": Variant("n", -60)},
            "AA:BB:CC:DD:EE:FF": {"RSSI": Variant("n", -70)},
            "00:00:00:00:00:01": {"Name": Variant("s", "Gone")},  # cached, not seen now
        }
    )
    with caplog.at_level(logging.WARNING):
        assert await bluez.find_clocks(ADAPTER, 0.01) == {}
    assert bluez.calls[-1] == "StopDiscovery"
    text = caplog.text
    assert "saw 2 device(s)" in text
    assert "11:22:33:44:55:66: 'Phone', class 0x5a020c, RSSI -60" in text
    assert "AA:BB:CC:DD:EE:FF: 'no name yet', no class (Low Energy?), RSSI -70" in text
    assert "Gone" not in text


async def test_nothing_seen_says_so(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        assert await SearchBlueZ({}).find_clocks(ADAPTER, 0.01) == {}
    assert "saw 0 device(s) (none: it may not search Bluetooth Classic)" in caplog.text


async def test_clock_found_no_warning(caplog: pytest.LogCaptureFixture) -> None:
    bluez = SearchBlueZ({"AA:BB:CC:00:11:22": {"Name": Variant("s", "EchoWallClk"), "RSSI": Variant("n", -50)}})
    with caplog.at_level(logging.WARNING):
        assert await bluez.find_clocks(ADAPTER, 5) == {"AA:BB:CC:00:11:22": "EchoWallClk"}
    assert "No clock" not in caplog.text
