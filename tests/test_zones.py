"""Home Assistant zones sent to OpenTodo as saved locations."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
import copy
from datetime import timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.opentodo.api import OpenTodoConnectionError
from custom_components.opentodo.const import CONF_PUSH, CONF_ZONES, DATA_ZONES_SENT, DOMAIN
from custom_components.opentodo.diagnostics import async_get_config_entry_diagnostics

from .conftest import FROZEN, tick
from .fake_opentodo import READ_TOKEN, FakeOpenTodo

ZONES_PATH = "/api/v1/places/home-assistant"
DEBOUNCE_MINUTES = 3 / 60


@pytest.fixture
async def zones(hass: HomeAssistant) -> None:
    """The zone integration with Home (from the core config) and two zones of its own."""
    hass.config.latitude, hass.config.longitude = 45.4642, 9.19
    assert await async_setup_component(
        hass,
        "zone",
        {
            "zone": [
                {"name": "Office", "latitude": 45.4781, "longitude": 9.2272, "radius": 150},
                {"name": "Gym", "latitude": 45.4567891234, "longitude": 9.1801, "passive": True},
            ]
        },
    )
    await hass.async_block_till_done()


@pytest.fixture
async def setup_zones(
    hass: HomeAssistant, zones: None, config_entry: MockConfigEntry, freezer: Any, seeded: FakeOpenTodo
) -> AsyncGenerator[MockConfigEntry]:
    """Set up the entry after the zone integration, and let the first list go out."""
    freezer.move_to(FROZEN)
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    yield config_entry


def puts(fake: FakeOpenTodo) -> list[list[dict[str, Any]]]:
    """The zone lists sent so far."""
    return [data["zones"] for method, path, data in fake.requests if method == "PUT" and path == ZONES_PATH]


def names(fake: FakeOpenTodo) -> dict[str, str]:
    """Live zone places as {zone id: name}."""
    return {zone_id: place["name"] for zone_id, place in fake.zone_places().items()}


def issues(hass: HomeAssistant, entry: MockConfigEntry) -> set[str]:
    """This entry's open repair issues, without the entry id."""
    registry = ir.async_get(hass)
    suffix = f"_{entry.entry_id}"
    return {i.removesuffix(suffix) for (d, i) in registry.issues if d == DOMAIN and i.endswith(suffix)}


async def test_zones_sent_at_start(hass: HomeAssistant, setup_zones: MockConfigEntry, seeded: FakeOpenTodo) -> None:
    """The whole list goes out once, home first, and becomes saved locations; others are untouched."""
    assert puts(seeded) == [
        [
            {"id": "zone.home", "name": "test home", "lat": 45.4642, "lon": 9.19},
            {"id": "zone.gym", "name": "Gym", "lat": 45.456789, "lon": 9.1801},
            {"id": "zone.office", "name": "Office", "lat": 45.4781, "lon": 9.2272},
        ]
    ]
    assert names(seeded) == {"zone.home": "test home", "zone.gym": "Gym", "zone.office": "Office"}
    assert setup_zones.data[DATA_ZONES_SENT] is True
    diagnostics = await async_get_config_entry_diagnostics(hass, setup_zones)
    assert diagnostics["zones"]["zones_sent"] == 3
    assert diagnostics["zones"]["last_result"] == {"created": 3, "updated": 0, "removed": 0}
    assert "Office" not in str(diagnostics)


async def test_user_places_untouched(
    hass: HomeAssistant, zones: None, config_entry: MockConfigEntry, freezer: Any, seeded: FakeOpenTodo
) -> None:
    """A location made in OpenTodo stays as it is."""
    mine = seeded.add_place("Grandma's")
    freezer.move_to(FROZEN)
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(names(seeded)) == 3
    assert seeded.places[mine["id"]] == mine and not mine["deleted_at"]


async def test_zone_added_renamed_moved_removed(
    hass: HomeAssistant, setup_zones: MockConfigEntry, seeded: FakeOpenTodo, freezer: Any
) -> None:
    """Each change of a zone sends the list again."""
    attrs = {"latitude": 46.0, "longitude": 10.0, "radius": 100, "friendly_name": "Cabin"}
    hass.states.async_set("zone.cabin", "0", attrs)
    await tick(hass, freezer, DEBOUNCE_MINUTES)
    assert names(seeded)["zone.cabin"] == "Cabin"

    hass.states.async_set("zone.cabin", "0", {**attrs, "friendly_name": "Mountain cabin"})
    await tick(hass, freezer, DEBOUNCE_MINUTES)
    assert names(seeded)["zone.cabin"] == "Mountain cabin"

    hass.states.async_set("zone.cabin", "0", {**attrs, "friendly_name": "Mountain cabin", "latitude": 46.5})
    await tick(hass, freezer, DEBOUNCE_MINUTES)
    assert seeded.zone_places()["zone.cabin"]["geo"] == {"lat": 46.5, "lon": 10.0}

    hass.states.async_remove("zone.cabin")
    await tick(hass, freezer, DEBOUNCE_MINUTES)
    assert "zone.cabin" not in names(seeded)
    assert len(puts(seeded)) == 5


async def test_people_moving_send_nothing(
    hass: HomeAssistant, setup_zones: MockConfigEntry, seeded: FakeOpenTodo, freezer: Any
) -> None:
    """A zone's state is how many people are in it: that alone is not sent."""
    state = hass.states.get("zone.office")
    hass.states.async_set("zone.office", "2", state.attributes)
    await tick(hass, freezer, DEBOUNCE_MINUTES)
    assert len(puts(seeded)) == 1


async def test_burst_sent_once(
    hass: HomeAssistant, setup_zones: MockConfigEntry, seeded: FakeOpenTodo, freezer: Any
) -> None:
    """Several changes within the debounce delay make one request with the final list."""
    for i in range(5):
        hass.states.async_set(
            f"zone.spot_{i}", "0", {"latitude": 40 + i, "longitude": 10, "friendly_name": f"Spot {i}"}
        )
    await tick(hass, freezer, DEBOUNCE_MINUTES)
    assert len(puts(seeded)) == 2
    assert len(puts(seeded)[-1]) == 8


async def test_list_cleaned_and_capped(
    hass: HomeAssistant, setup_zones: MockConfigEntry, seeded: FakeOpenTodo, freezer: Any, caplog: Any
) -> None:
    """Zones without coordinates are left out, long names cut, and at most 100 zones go out."""
    hass.states.async_set("zone.nowhere", "0", {"friendly_name": "Nowhere"})
    hass.states.async_set("zone.bad", "0", {"latitude": 91, "longitude": 0})
    hass.states.async_set("zone.flag", "0", {"latitude": True, "longitude": 0})
    hass.states.async_set("zone.long", "0", {"latitude": 1, "longitude": 2, "friendly_name": "  " + "x" * 250})
    for i in range(100):
        hass.states.async_set(f"zone.z{i:03}", "0", {"latitude": 1, "longitude": 1})
    await tick(hass, freezer, DEBOUNCE_MINUTES)
    sent = puts(seeded)[-1]
    assert len(sent) == 100
    assert sent[0]["id"] == "zone.home"
    ids = {z["id"] for z in sent}
    assert not ids & {"zone.nowhere", "zone.bad", "zone.flag"}
    assert next(z for z in sent if z["id"] == "zone.long")["name"] == "x" * 200
    assert "at most 100 zones" in caplog.text
    assert not issues(hass, setup_zones)
    caplog.clear()
    hass.states.async_set("zone.office", "1", hass.states.get("zone.office").attributes)
    await tick(hass, freezer, DEBOUNCE_MINUTES)
    assert "at most 100 zones" not in caplog.text


async def test_hourly_resync_restores(
    hass: HomeAssistant, setup_zones: MockConfigEntry, seeded: FakeOpenTodo, freezer: Any
) -> None:
    """Every hour the list goes out again, so a place changed in OpenTodo gets Home Assistant's values back."""
    seeded.zone_places()["zone.office"]["name"] = "Renamed in an old app"
    await tick(hass, freezer, 60)
    assert len(puts(seeded)) == 2
    assert names(seeded)["zone.office"] == "Office"
    await tick(hass, freezer, 60)
    assert len(puts(seeded)) == 3
    assert setup_zones.runtime_data.zone_sync.last_result == {"created": 0, "updated": 0, "removed": 0}


async def test_tasks_never_touched(
    hass: HomeAssistant, zones: None, config_entry: MockConfigEntry, freezer: Any, seeded: FakeOpenTodo
) -> None:
    """Through a zone's whole life, and with the option off, no task is changed.

    A task linked to a zone's place keeps its link and its own copy: OpenTodo
    shows the place's current values through the link, and the copy after the
    place is removed.
    """
    seeded.add_task(
        "Chop wood", id="t-cabin", location={"name": "Cabin", "lat": 46.0, "lon": 10.0, "place_id": "ha:zone.cabin"}
    )
    before = copy.deepcopy(seeded.tasks)
    freezer.move_to(FROZEN)
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    attrs = {"latitude": 46.0, "longitude": 10.0, "friendly_name": "Cabin"}
    hass.states.async_set("zone.cabin", "0", attrs)
    await tick(hass, freezer, DEBOUNCE_MINUTES)
    hass.states.async_set("zone.cabin", "0", {**attrs, "friendly_name": "Mountain cabin", "latitude": 46.5})
    await tick(hass, freezer, DEBOUNCE_MINUTES)
    place = seeded.places["ha:zone.cabin"]
    assert (place["name"], place["geo"]) == ("Mountain cabin", {"lat": 46.5, "lon": 10.0})
    hass.states.async_remove("zone.cabin")
    await tick(hass, freezer, DEBOUNCE_MINUTES)
    hass.states.async_set("zone.cabin", "0", attrs)
    await tick(hass, freezer, DEBOUNCE_MINUTES)
    assert seeded.places["ha:zone.cabin"]["deleted_at"] is None
    hass.config_entries.async_update_entry(config_entry, options={**config_entry.options, CONF_ZONES: False})
    await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert seeded.tasks == before
    assert not [r for r in seeded.requests if r[1].startswith("/api/v1/tasks") and r[0] != "GET"]


async def test_restored_placeholder_waits(
    hass: HomeAssistant, setup_zones: MockConfigEntry, seeded: FakeOpenTodo, freezer: Any
) -> None:
    """While a zone is a placeholder restored at start, nothing is sent, so no place is removed by mistake."""
    hass.states.async_set("zone.cabin", "unavailable", {"restored": True, "friendly_name": "Cabin"})
    hass.states.async_set("zone.office", "unavailable", {"restored": True, "friendly_name": "Office"})
    await tick(hass, freezer, 60)
    assert len(puts(seeded)) == 1
    assert "zone.office" in names(seeded)
    hass.states.async_set("zone.office", "0", {"latitude": 45.4781, "longitude": 9.2272, "friendly_name": "Office"})
    hass.states.async_set("zone.cabin", "0", {"latitude": 46.0, "longitude": 10.0, "friendly_name": "Cabin"})
    await tick(hass, freezer, DEBOUNCE_MINUTES)
    assert len(puts(seeded)) == 2
    assert set(names(seeded)) == {"zone.home", "zone.gym", "zone.office", "zone.cabin"}


async def test_home_zone_missing_waits(
    hass: HomeAssistant, setup_zones: MockConfigEntry, seeded: FakeOpenTodo, freezer: Any
) -> None:
    """Without zone.home the zones are not all set up: nothing is sent."""
    hass.states.async_remove("zone.home")
    await tick(hass, freezer, 60)
    assert len(puts(seeded)) == 1
    assert "zone.home" in names(seeded)


async def test_unreachable_retried(
    hass: HomeAssistant, setup_zones: MockConfigEntry, seeded: FakeOpenTodo, freezer: Any
) -> None:
    """While OpenTodo cannot be reached the list is tried again after five minutes."""
    seeded.offline = True
    hass.states.async_set("zone.cabin", "0", {"latitude": 46.0, "longitude": 10.0, "friendly_name": "Cabin"})
    await tick(hass, freezer, DEBOUNCE_MINUTES)
    zone_sync = setup_zones.runtime_data.zone_sync
    assert zone_sync.last_error == "cannot_connect"
    assert zone_sync.diagnostics()["retry_scheduled"] is True
    assert not issues(hass, setup_zones)
    seeded.offline = False
    await tick(hass, freezer, 5)
    assert names(seeded)["zone.cabin"] == "Cabin"
    assert zone_sync.last_error is None


async def test_change_supersedes_retry(
    hass: HomeAssistant, setup_zones: MockConfigEntry, seeded: FakeOpenTodo, freezer: Any
) -> None:
    """A later successful send cancels the pending retry instead of sending twice."""
    seeded.offline = True
    hass.states.async_set("zone.cabin", "0", {"latitude": 46.0, "longitude": 10.0})
    await tick(hass, freezer, DEBOUNCE_MINUTES)
    seeded.offline = False
    hass.states.async_set("zone.cabin", "0", {"latitude": 46.1, "longitude": 10.0})
    await tick(hass, freezer, DEBOUNCE_MINUTES)
    zone_sync = setup_zones.runtime_data.zone_sync
    assert zone_sync.diagnostics()["retry_scheduled"] is False
    sent = len(puts(seeded))
    await tick(hass, freezer, 5)
    assert len(puts(seeded)) == sent


async def test_change_undone_sends_nothing(
    hass: HomeAssistant, setup_zones: MockConfigEntry, seeded: FakeOpenTodo, freezer: Any
) -> None:
    """A zone moved and moved back within the delay sends nothing."""
    state = hass.states.get("zone.office")
    hass.states.async_set("zone.office", state.state, {**state.attributes, "latitude": 1.0})
    hass.states.async_set("zone.office", state.state, state.attributes)
    await tick(hass, freezer, DEBOUNCE_MINUTES)
    assert len(puts(seeded)) == 1


async def test_server_error_retried(
    hass: HomeAssistant, setup_zones: MockConfigEntry, seeded: FakeOpenTodo, freezer: Any
) -> None:
    """A 5xx answer is retried like an unreachable server, without an issue."""
    seeded.fail_next_write = (503, "unavailable", "try later")
    hass.states.async_set("zone.cabin", "0", {"latitude": 46.0, "longitude": 10.0})
    await tick(hass, freezer, DEBOUNCE_MINUTES)
    assert "zone.cabin" not in names(seeded)
    assert not issues(hass, setup_zones)
    await tick(hass, freezer, 5)
    assert "zone.cabin" in names(seeded)


async def test_old_server(
    hass: HomeAssistant, zones: None, config_entry: MockConfigEntry, freezer: Any, seeded: FakeOpenTodo
) -> None:
    """An OpenTodo without the route raises a repair issue; once updated, the hourly send clears it."""
    seeded.zones_supported = False
    freezer.move_to(FROZEN)
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert issues(hass, config_entry) == {"zones_unsupported"}
    assert DATA_ZONES_SENT not in config_entry.data
    assert config_entry.runtime_data.zone_sync.diagnostics()["retry_scheduled"] is False
    seeded.zones_supported = True
    await tick(hass, freezer, 60)
    assert not issues(hass, config_entry)
    assert len(names(seeded)) == 3


async def test_refused_list(
    hass: HomeAssistant, zones: None, config_entry: MockConfigEntry, freezer: Any, seeded: FakeOpenTodo
) -> None:
    """A refusal raises a repair issue with OpenTodo's message, and nothing is retried early."""
    seeded.fail_next_write = (403, "insufficient_scope", "this token may not change anything")
    freezer.move_to(FROZEN)
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert issues(hass, config_entry) == {"zones_failed"}
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"zones_failed_{config_entry.entry_id}")
    assert issue.translation_placeholders["message"] == "this token may not change anything"
    await tick(hass, freezer, 5)
    assert len(puts(seeded)) == 1


async def test_revoked_token(
    hass: HomeAssistant, setup_zones: MockConfigEntry, seeded: FakeOpenTodo, freezer: Any
) -> None:
    """A revoked token is left to the coordinator's reauthentication: no zones issue, no early retry."""
    seeded.tokens.clear()
    hass.states.async_set("zone.cabin", "0", {"latitude": 46.0, "longitude": 10.0})
    await tick(hass, freezer, DEBOUNCE_MINUTES)
    zone_sync = setup_zones.runtime_data.zone_sync
    assert zone_sync.last_error == "auth_failed"
    assert zone_sync.diagnostics()["retry_scheduled"] is False
    assert not issues(hass, setup_zones)


async def test_route_answers_html(
    hass: HomeAssistant, setup_zones: MockConfigEntry, seeded: FakeOpenTodo, freezer: Any
) -> None:
    """A server whose unknown routes answer a web page is treated as too old for zones."""
    seeded.not_opentodo = True
    hass.states.async_set("zone.cabin", "0", {"latitude": 46.0, "longitude": 10.0})
    await tick(hass, freezer, DEBOUNCE_MINUTES)
    assert "zones_unsupported" in issues(hass, setup_zones)


async def test_unload_during_send_leaves_no_retry(
    hass: HomeAssistant, setup_zones: MockConfigEntry, freezer: Any
) -> None:
    """A send still in flight when the entry unloads is cancelled and plans no retry."""
    zone_sync = setup_zones.runtime_data.zone_sync
    started, release = asyncio.Event(), asyncio.Event()

    async def slow(_zones: list[dict[str, Any]]) -> dict[str, Any]:
        started.set()
        await release.wait()
        raise OpenTodoConnectionError("down")

    zone_sync.coordinator.client.sync_zones = slow
    hass.states.async_set("zone.cabin", "0", {"latitude": 46.0, "longitude": 10.0})
    freezer.tick(timedelta(seconds=3))
    async_fire_time_changed(hass, dt_util.utcnow())
    await asyncio.wait_for(started.wait(), 5)
    assert await hass.config_entries.async_unload(setup_zones.entry_id)
    release.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert zone_sync.diagnostics()["retry_scheduled"] is False


async def test_encrypted_refusal_without_issue(
    hass: HomeAssistant, setup_zones: MockConfigEntry, seeded: FakeOpenTodo, freezer: Any
) -> None:
    """Encryption turned on later: the coordinator's own issue explains it, not a zones issue."""
    seeded.encrypted = True
    hass.states.async_set("zone.cabin", "0", {"latitude": 46.0, "longitude": 10.0})
    await tick(hass, freezer, DEBOUNCE_MINUTES)
    assert setup_zones.runtime_data.zone_sync.last_error == "encryption_enabled"
    assert "zones_failed" not in issues(hass, setup_zones)


async def test_read_token_sends_nothing(hass: HomeAssistant, zones: None, freezer: Any, seeded: FakeOpenTodo) -> None:
    """A read token cannot change saved locations, so nothing is sent."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"url": "http://opentodo.test:8080", "token": READ_TOKEN, "verify_ssl": True},
        options={CONF_PUSH: False},
    )
    freezer.move_to(FROZEN)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    hass.states.async_set("zone.cabin", "0", {"latitude": 46.0, "longitude": 10.0})
    await tick(hass, freezer, 60)
    assert puts(seeded) == []
    assert not issues(hass, entry)


async def test_zone_integration_missing(
    hass: HomeAssistant, setup_integration: MockConfigEntry, seeded: FakeOpenTodo, freezer: Any
) -> None:
    """Without the zone integration nothing is sent, so no place is removed by an empty list."""
    await tick(hass, freezer, 60)
    assert puts(seeded) == []


async def test_option_off_removes_places(
    hass: HomeAssistant, setup_zones: MockConfigEntry, seeded: FakeOpenTodo, freezer: Any
) -> None:
    """Turning zones off removes the places once, then follows no change."""
    hass.config_entries.async_update_entry(setup_zones, options={**setup_zones.options, CONF_ZONES: False})
    await hass.config_entries.async_reload(setup_zones.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert puts(seeded)[-1] == []
    assert names(seeded) == {}
    assert DATA_ZONES_SENT not in setup_zones.data
    hass.states.async_set("zone.cabin", "0", {"latitude": 46.0, "longitude": 10.0})
    await tick(hass, freezer, 60)
    assert len(puts(seeded)) == 2

    await hass.config_entries.async_reload(setup_zones.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(puts(seeded)) == 2


async def test_option_off_retried_at_next_start(
    hass: HomeAssistant, setup_zones: MockConfigEntry, seeded: FakeOpenTodo
) -> None:
    """When the empty list cannot be sent, the next start sends it."""
    seeded.fail_next_write = (503, "unavailable", "try later")
    hass.config_entries.async_update_entry(setup_zones, options={**setup_zones.options, CONF_ZONES: False})
    await hass.config_entries.async_reload(setup_zones.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(names(seeded)) == 3
    assert setup_zones.data[DATA_ZONES_SENT] is True
    await hass.config_entries.async_reload(setup_zones.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert names(seeded) == {}


async def test_remove_entry_removes_places(
    hass: HomeAssistant, setup_zones: MockConfigEntry, seeded: FakeOpenTodo
) -> None:
    """Removing the integration removes the places its zones made; tasks are another matter."""
    await hass.config_entries.async_remove(setup_zones.entry_id)
    await hass.async_block_till_done()
    assert puts(seeded)[-1] == []
    assert names(seeded) == {}


async def test_remove_entry_offline(hass: HomeAssistant, setup_zones: MockConfigEntry, seeded: FakeOpenTodo) -> None:
    """Removing the integration while OpenTodo cannot be reached still removes it in Home Assistant."""
    seeded.offline = True
    await hass.config_entries.async_remove(setup_zones.entry_id)
    await hass.async_block_till_done()
    assert hass.config_entries.async_get_entry(setup_zones.entry_id) is None
    assert len(names(seeded)) == 3


async def test_remove_entry_never_sent(
    hass: HomeAssistant, setup_integration: MockConfigEntry, seeded: FakeOpenTodo
) -> None:
    """An entry that never sent zones sends nothing when it is removed."""
    await hass.config_entries.async_remove(setup_integration.entry_id)
    await hass.async_block_till_done()
    assert puts(seeded) == []
