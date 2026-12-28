"""Counts and the calendar."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant
import pytest

from .conftest import DONE_AT, tick
from .fake_opentodo import FakeOpenTodo

PREFIX = "sensor.olivia_opentodo_test"
FOCUS = f"{PREFIX}_today_s_focus"
CALENDAR = "calendar.olivia_opentodo_test_tasks"


@pytest.mark.usefixtures("setup_integration")
async def test_counts(hass: HomeAssistant, seeded: FakeOpenTodo) -> None:
    """Today, Earlier, the Inbox and each project count like the app."""
    today = hass.states.get(f"{PREFIX}_today")
    assert today.state == "3"
    assert today.attributes["unit_of_measurement"] == "tasks"
    assert [t["title"] for t in today.attributes["tasks"]] == ["Call plumber", "Pay rent", "Water plants"]
    assert today.attributes["tasks"][1]["project"] == "Home"
    assert hass.states.get(f"{PREFIX}_earlier").state == "1"
    assert hass.states.get(f"{PREFIX}_inbox").state == "1"
    # Someday tasks are not counted, like the sidebar.
    home = hass.states.get(f"{PREFIX}_home")
    assert home.state == "3"
    assert home.name == "Olivia (opentodo.test) Home"
    assert hass.states.get(f"{PREFIX}_work").state == "1"


@pytest.mark.usefixtures("setup_integration")
async def test_focus(hass: HomeAssistant, seeded: FakeOpenTodo, freezer: Any) -> None:
    """Today's focus lists the picked tasks still to do, in the picked order, until the day ends."""
    assert hass.states.get(FOCUS).state == "0"
    seeded.closed_list.update(focus_date="2026-10-25", focus="t-work,t-inbox,t-today")
    await tick(hass, freezer, 3)
    state = hass.states.get(FOCUS)
    assert state.state == "3"
    assert [t["title"] for t in state.attributes["tasks"]] == ["Report", "Inbox thing", "Water plants"]

    seeded.tasks["t-inbox"]["completed_at"] = DONE_AT
    seeded.tasks["t-today"]["deleted_at"] = DONE_AT
    await tick(hass, freezer, 3)
    assert [t["title"] for t in hass.states.get(FOCUS).attributes["tasks"]] == ["Report"]

    # The stored focus stays, but it was picked for the day before.
    await tick(hass, freezer, 24 * 60)
    assert hass.states.get(FOCUS).state == "0"


@pytest.mark.usefixtures("setup_integration")
async def test_focus_repeating_task(hass: HomeAssistant, seeded: FakeOpenTodo, freezer: Any) -> None:
    """A repeating task leaves the focus when today's occurrence is done, not because of an earlier one."""
    seeded.add_task("Stretch", id="series", due={"date": "2026-10-26"}, recurrence={"rrule": "FREQ=DAILY"})
    # 23:30 in Rome on the day before, which is still the 24th there.
    seeded.add_task("Stretch", id="before", series_id="series", completed_at=DONE_AT - 34_200_000)
    seeded.closed_list.update(focus_date="2026-10-25", focus="series")
    await tick(hass, freezer, 3)
    assert hass.states.get(FOCUS).state == "1"
    # 00:30 in Rome today, still the day before in UTC.
    seeded.add_task("Stretch", id="now", series_id="series", completed_at=DONE_AT - 30_600_000)
    await tick(hass, freezer, 3)
    assert hass.states.get(FOCUS).state == "0"


@pytest.mark.usefixtures("setup_integration")
async def test_focus_needs_a_server_that_reports_it(hass: HomeAssistant, seeded: FakeOpenTodo, freezer: Any) -> None:
    """Before OpenTodo 0.17 the sensor is unavailable; it comes back once the server is updated."""
    stored = seeded.closed_list
    seeded.closed_list = None
    await tick(hass, freezer, 3)
    assert hass.states.get(FOCUS).state == "unavailable"
    assert hass.states.get(f"{PREFIX}_today").state == "3"
    seeded.closed_list = stored
    await tick(hass, freezer, 3)
    assert hass.states.get(FOCUS).state == "0"


@pytest.mark.usefixtures("setup_integration")
async def test_earlier_rules(hass: HomeAssistant, seeded: FakeOpenTodo, freezer: Any) -> None:
    """A passed deadline is Earlier unless the task is planned for today; a blocked task is not Earlier."""
    seeded.add_task("Deadline passed", project_id="work", deadline="2026-10-24")
    seeded.add_task("Planned today", project_id="work", deadline="2026-10-24", due={"date": "2026-10-25"})
    seeded.add_task("Blocked late", project_id="work", due={"date": "2026-10-01"}, blocked_by=["t-work"])
    seeded.add_task("Started", project_id="work", start="2026-10-20")
    await tick(hass, freezer, 3)
    assert hass.states.get(f"{PREFIX}_earlier").state == "2"
    assert hass.states.get(f"{PREFIX}_today").state == "7"


@pytest.mark.usefixtures("setup_integration")
async def test_inbox_subtask_follows_parent(hass: HomeAssistant, seeded: FakeOpenTodo, freezer: Any) -> None:
    """A subtask of a scheduled task is not in the Inbox."""
    seeded.add_task("Scheduled parent", id="p", due={"date": "2026-11-01"})
    seeded.add_task("Its subtask", parent_id="p")
    await tick(hass, freezer, 3)
    assert hass.states.get(f"{PREFIX}_inbox").state == "1"


@pytest.mark.usefixtures("setup_integration")
async def test_calendar(hass: HomeAssistant, seeded: FakeOpenTodo) -> None:
    """Tasks with a do-on date are events: all day, or a block of their estimate."""
    state = hass.states.get(CALENDAR)
    assert state.attributes["message"] == "Water plants"
    result = await hass.services.async_call(
        "calendar",
        "get_events",
        {"entity_id": CALENDAR, "start_date_time": "2026-10-19 00:00:00", "end_date_time": "2026-10-31 00:00:00"},
        blocking=True,
        return_response=True,
    )
    events = result[CALENDAR]["events"]
    assert [e["summary"] for e in events] == ["Call plumber", "Water plants", "Pay rent", "Report"]
    rent = events[2]
    assert rent["start"] == "2026-10-25T18:30:00+01:00"
    assert rent["end"] == "2026-10-25T18:45:00+01:00"
    assert rent["description"] == "Home"
    assert events[1]["start"] == "2026-10-25" and events[1]["end"] == "2026-10-26"


@pytest.mark.usefixtures("setup_integration")
async def test_calendar_current_event_and_location(hass: HomeAssistant, seeded: FakeOpenTodo, freezer: Any) -> None:
    """The state is on during an open task's event; a location is the event's location."""
    seeded.add_task(
        "Dentist", id="d", due={"date": "2026-10-25", "time": "10:00"}, estimate_minutes=60, location={"name": "Studio"}
    )
    seeded.tasks["t-today"]["completed_at"] = 1
    await tick(hass, freezer, 3)
    state = hass.states.get(CALENDAR)
    assert state.state == "on"
    assert state.attributes["message"] == "Dentist"
    assert state.attributes["location"] == "Studio"
