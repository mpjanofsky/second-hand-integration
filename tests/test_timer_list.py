"""Timer list entities (HA 2026.12+) as a timer source.

`timer_list` doesn't exist before 2026.12, and the source only uses its public shape (entity.timers,
async_subscribe_updates, a state write on every change), so these tests run on any HA with a stand-in that
follows the same contract as the real `TimerListEntity` / `InMemoryTimerListEntity`.
"""

from __future__ import annotations

import asyncio
import dataclasses
from datetime import datetime, timedelta
from enum import StrEnum
import logging
from typing import Any

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_component import EntityComponent
from homeassistant.util import dt as dt_util

from custom_components.second_hand import protocol
from custom_components.second_hand.config_flow import _picked_something, _timer_schema
from custom_components.second_hand.const import CONF_ASSIST_DEVICES, CONF_TIMER_LISTS
from custom_components.second_hand.controller import ClockController

from .test_integration import FakeLink, _settle


class Status(StrEnum):
    ACTIVE = "active"
    PAUSED = "paused"
    FINISHED = "finished"
    CANCELLED = "cancelled"


@dataclasses.dataclass
class Item:
    timer_id: str
    name: str | None
    status: Status
    finishes_at: datetime | None = None
    paused_remaining: timedelta | None = None


@dataclasses.dataclass(frozen=True)
class Event:
    event_type: str
    item: Item


class FakeTimerList(Entity):
    """What an ESPHome satellite's timer list looks like to a reader."""

    _attr_should_poll = False

    def __init__(self, entity_id: str) -> None:
        self.entity_id = entity_id
        self._timers: dict[str, Item] = {}
        self._listeners: list[Any] = []
        self._next = 0

    @property
    def state(self) -> int:
        return sum(t.status == Status.ACTIVE for t in self._timers.values())

    @property
    def timers(self) -> list[Item]:
        return list(self._timers.values())

    def async_subscribe_updates(self, listener: Any) -> Any:
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    def _notify(self, event_type: str, item: Item) -> None:
        self.async_write_ha_state()
        for listener in list(self._listeners):
            listener(Event(event_type, dataclasses.replace(item)))

    def create(self, minutes: int, name: str | None = None) -> str:
        self._next += 1
        item = Item(f"t{self._next}", name, Status.ACTIVE, dt_util.utcnow() + timedelta(minutes=minutes))
        self._timers[item.timer_id] = item
        self._notify("created", item)
        return item.timer_id

    def pause(self, timer_id: str) -> None:
        item = self._timers[timer_id]
        item.paused_remaining = item.finishes_at - dt_util.utcnow()
        item.finishes_at, item.status = None, Status.PAUSED
        self._notify("paused", item)

    def unpause(self, timer_id: str) -> None:
        item = self._timers[timer_id]
        item.finishes_at = dt_util.utcnow() + item.paused_remaining
        item.paused_remaining, item.status = None, Status.ACTIVE
        self._notify("unpaused", item)

    def end(self, timer_id: str, status: Status) -> None:
        item = self._timers[timer_id]
        item.finishes_at = item.paused_remaining = None
        item.status = status  # archived: stays in the list
        self._notify(status.value, item)


@pytest.fixture
async def component(hass: HomeAssistant) -> EntityComponent:
    comp = hass.data["timer_list"] = EntityComponent(logging.getLogger(__name__), "timer_list", hass)
    hass.config.components.add("timer_list")
    return comp


async def _add(hass: HomeAssistant, comp: EntityComponent, entity_id: str) -> FakeTimerList:
    entity = FakeTimerList(entity_id)
    await comp.async_add_entities([entity])
    await _settle(hass)
    return entity


async def test_timer_list_lifecycle(hass: HomeAssistant, component: EntityComponent) -> None:
    kitchen = await _add(hass, component, "timer_list.kitchen")
    office = await _add(hass, component, "timer_list.office")
    link = FakeLink()
    controller = ClockController(hass, [], [], link, timer_lists=["timer_list.kitchen"])
    await controller.async_start()
    link.up()
    assert link.labels() == ["timeinfo", "ClearIndicator"]

    # A timer on the picked list shows; one on another list doesn't.
    before = dt_util.utcnow()
    tid = kitchen.create(10, "pasta")
    office.create(5)
    await _settle(hass)
    assert link.labels()[2:] == ["SetAlert"]
    key = f"timerlist:timer_list.kitchen:{tid}"
    (clock_timer,) = controller.timers.values()
    assert clock_timer.key == key and clock_timer.name == "pasta"
    assert abs((clock_timer.ends_at - before) - timedelta(minutes=10)) < timedelta(seconds=2)

    # Pause deletes it; resume shows it again with the same token.
    kitchen.pause(tid)
    await _settle(hass)
    assert link.labels()[3:] == ["DeleteAlert"]
    assert controller.timers[key].paused
    kitchen.unpause(tid)
    await _settle(hass)
    assert link.labels()[4:] == ["SetAlert"]
    token = protocol.alert_token(key).encode()
    assert token in link.sent[2] and token in link.sent[3] and token in link.sent[4]

    # Cancel deletes it (the cancelled timer stays in the entity's list as an archived item).
    kitchen.end(tid, Status.CANCELLED)
    await _settle(hass)
    assert link.labels()[5:] == ["DeleteAlert"]
    assert controller.timers == {}
    await controller.async_stop()


async def test_finished_timer_pulses_once(hass: HomeAssistant, component: EntityComponent) -> None:
    sat = await _add(hass, component, "timer_list.kitchen")
    link = FakeLink()
    controller = ClockController(hass, [], [], link, timer_lists=["timer_list.kitchen"])
    await controller.async_start()
    link.up()
    tid = sat.create(5)
    await _settle(hass)
    sat.end(tid, Status.FINISHED)
    await _settle(hass)
    await asyncio.sleep(1.3)  # the pulse is due 1 s after the end
    await _settle(hass)
    assert link.labels() == ["timeinfo", "ClearIndicator", "SetAlert", "timers=active"]
    assert controller.timers == {}  # archived timers are not shown again
    await controller.async_stop()


async def test_reload_clears_timers_and_follows_the_new_entity(hass: HomeAssistant, component: EntityComponent) -> None:
    old = await _add(hass, component, "timer_list.kitchen")
    link = FakeLink()
    controller = ClockController(hass, [], [], link, timer_lists=["timer_list.kitchen"])
    await controller.async_start()
    link.up()
    old.create(10)
    await _settle(hass)
    assert link.labels()[2:] == ["SetAlert"]

    # The satellite's integration reloads: the entity goes away with its in-memory timers.
    await old.async_remove()
    await _settle(hass)
    assert controller.timers == {}
    assert link.labels()[3:] == ["DeleteAlert"]
    assert old._listeners == []

    # A new entity object under the same id is picked up, and its timers finish normally.
    new = await _add(hass, component, "timer_list.kitchen")
    tid = new.create(5)
    await _settle(hass)
    assert len(controller.timers) == 1
    new.end(tid, Status.FINISHED)
    await _settle(hass)
    await asyncio.sleep(1.3)
    await _settle(hass)
    assert link.labels()[-1] == "timers=active"
    await controller.async_stop()
    assert new._listeners == []


async def test_stop_unsubscribes_and_update_sources_swaps_lists(hass: HomeAssistant, component: EntityComponent) -> None:
    a = await _add(hass, component, "timer_list.a")
    b = await _add(hass, component, "timer_list.b")
    controller = ClockController(hass, [], [], FakeLink(), timer_lists=["timer_list.a"])
    await controller.async_start()
    a.create(5)
    b.create(5)
    await _settle(hass)
    assert [t.key.split(":")[1] for t in controller.timers.values()] == ["timer_list.a"]
    controller.update_sources([], [], None, ["timer_list.b"])
    assert [t.key.split(":")[1] for t in controller.timers.values()] == ["timer_list.b"]
    assert a._listeners == [] and len(b._listeners) == 1
    await controller.async_stop()
    assert b._listeners == []


async def test_missing_or_odd_lists_are_harmless(hass: HomeAssistant) -> None:
    # No timer_list integration at all (older HA): the source is just empty.
    controller = ClockController(hass, [], [], FakeLink(), timer_lists=["timer_list.kitchen"])
    await controller.async_start()
    assert controller.timers == {}
    await controller.async_stop()


async def test_picker_offers_timer_lists_only_when_the_domain_exists(hass: HomeAssistant) -> None:
    assert CONF_TIMER_LISTS not in [str(k) for k in _timer_schema(hass, {}).schema]
    hass.config.components.add("timer_list")
    assert CONF_TIMER_LISTS in [str(k) for k in _timer_schema(hass, {}).schema]
    # A list already picked stays visible even if the domain is gone, so it can be unpicked.
    hass.config.components.remove("timer_list")
    assert CONF_TIMER_LISTS in [str(k) for k in _timer_schema(hass, {CONF_TIMER_LISTS: ["timer_list.x"]}).schema]


async def test_picker_hides_the_satellite_field_when_there_are_none(hass: HomeAssistant) -> None:
    assert CONF_ASSIST_DEVICES not in [str(k) for k in _timer_schema(hass, {}).schema]


def test_a_timer_list_alone_is_enough() -> None:
    assert _picked_something({CONF_TIMER_LISTS: ["timer_list.kitchen"]})
    assert not _picked_something({CONF_TIMER_LISTS: []})


def _device_with_timer_list(hass: HomeAssistant, name: str) -> tuple[str, str]:
    """A device in the registry that owns a timer_list entity, like an ESPHome satellite on HA 2026.12."""
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from homeassistant.helpers import device_registry as dr, entity_registry as er

    host = MockConfigEntry(domain="test")
    host.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(config_entry_id=host.entry_id, identifiers={("test", name)}, name=name)
    entity = er.async_get(hass).async_get_or_create("timer_list", "test", name, device_id=device.id, config_entry=host)
    return device.id, entity.entity_id


async def test_picker_leaves_out_satellites_that_have_a_timer_list(hass: HomeAssistant) -> None:
    on_list, _ = _device_with_timer_list(hass, "echo_muse")
    schema = _timer_schema(hass, {CONF_ASSIST_DEVICES: [on_list]})
    # The only satellite is on a timer list, so the satellite field is hidden entirely.
    assert CONF_ASSIST_DEVICES not in [str(k) for k in schema.schema]


async def test_old_satellite_picks_move_to_their_timer_lists(hass: HomeAssistant) -> None:
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.second_hand import _move_satellites_to_timer_lists
    from custom_components.second_hand.const import DOMAIN

    on_list, list_id = _device_with_timer_list(hass, "echo_muse")
    entry = MockConfigEntry(domain=DOMAIN, options={CONF_ASSIST_DEVICES: [on_list, "phone"], CONF_TIMER_LISTS: ["timer_list.other"]})
    entry.add_to_hass(hass)
    _move_satellites_to_timer_lists(hass, entry)
    assert entry.options[CONF_ASSIST_DEVICES] == ["phone"]
    assert entry.options[CONF_TIMER_LISTS] == ["timer_list.other", list_id]
    _move_satellites_to_timer_lists(hass, entry)  # second run changes nothing
    assert entry.options[CONF_TIMER_LISTS] == ["timer_list.other", list_id]
