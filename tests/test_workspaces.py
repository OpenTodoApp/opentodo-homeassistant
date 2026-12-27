"""The workspaces option: lists, counts, calendar, new tasks and events."""

from __future__ import annotations

from typing import Any

from homeassistant.const import CONF_TOKEN
from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_capture_events

from custom_components.opentodo.const import CONF_PUSH, CONF_WORKSPACES, DEFAULT_WORKSPACE

from .conftest import FROZEN, tick
from .fake_opentodo import READ_TOKEN, FakeOpenTodo

FAMILY = {CONF_PUSH: False, CONF_WORKSPACES: ["ws-family"]}
DEFAULT = {CONF_PUSH: False, CONF_WORKSPACES: [DEFAULT_WORKSPACE]}


@pytest.fixture
def seeded(seeded: FakeOpenTodo) -> FakeOpenTodo:
    """Add a Family workspace with a project, an Inbox task and a subtask."""
    seeded.workspaces.append({"id": "ws-family", "name": "Family", "default": False})
    seeded.projects["work"]["workspace_id"] = "ws-default"
    seeded.add_project("Garden", id="garden", workspace_id="ws-family")
    seeded.add_task("Mow", id="t-mow", project_id="garden", due={"date": "2026-10-25"})
    seeded.add_task("Family inbox", id="t-fam", workspace_id="ws-family")
    seeded.add_task("Family subtask", id="t-sub", parent_id="t-fam")
    return seeded


async def titles(hass: HomeAssistant, entity_id: str) -> set[str]:
    """The open items of a list."""
    result = await hass.services.async_call(
        "todo",
        "get_items",
        {"entity_id": entity_id, "status": "needs_action"},
        blocking=True,
        return_response=True,
    )
    return {i["summary"] for i in result[entity_id]["items"]}


@pytest.mark.usefixtures("setup_integration")
async def test_no_choice_shows_all(hass: HomeAssistant) -> None:
    """Without a choice every workspace shows."""
    assert hass.states.get("todo.garden") and hass.states.get("todo.home")
    assert await titles(hass, "todo.inbox") == {"Inbox thing", "Family inbox", "Family subtask"}


@pytest.mark.parametrize("options", [FAMILY])
async def test_only_chosen_workspace(hass: HomeAssistant, setup_integration: MockConfigEntry) -> None:
    """Lists, counts and the calendar hold the chosen workspace only."""
    assert hass.states.get("todo.garden") is not None
    assert hass.states.get("todo.home") is None
    assert hass.states.get("todo.work") is None
    assert await titles(hass, "todo.inbox") == {"Family inbox", "Family subtask"}
    assert await titles(hass, "todo.today") == {"Mow"}
    sensors = {s.entity_id: s.state for s in hass.states.async_all("sensor")}
    assert sorted(sensors.values()) == ["0", "1", "1", "2"]  # Earlier, Today, Garden, Inbox
    calendar = hass.states.async_all("calendar")[0]
    assert calendar.attributes["message"] == "Mow"


@pytest.mark.parametrize("options", [DEFAULT])
@pytest.mark.usefixtures("setup_integration")
async def test_default_workspace(hass: HomeAssistant) -> None:
    """The default workspace holds items without a workspace id and those with its id."""
    assert hass.states.get("todo.home") and hass.states.get("todo.work")
    assert hass.states.get("todo.garden") is None
    assert await titles(hass, "todo.inbox") == {"Inbox thing"}


@pytest.mark.parametrize("options", [FAMILY])
@pytest.mark.usefixtures("setup_integration")
async def test_new_tasks_stay_visible(hass: HomeAssistant, seeded: FakeOpenTodo) -> None:
    """A task without a project goes to the chosen workspace; one with a project follows it."""
    for entity_id, item in (("todo.inbox", "Milk"), ("todo.garden", "Rake")):
        await hass.services.async_call("todo", "add_item", {"entity_id": entity_id, "item": item}, blocking=True)
    created = {t["title"]: t for t in seeded.tasks.values()}
    assert created["Milk"]["workspace_id"] == "ws-family"
    assert "workspace_id" not in created["Rake"]
    assert "Milk" in await titles(hass, "todo.inbox")


@pytest.mark.parametrize("options", [FAMILY])
@pytest.mark.usefixtures("setup_integration")
async def test_moves_and_events(hass: HomeAssistant, seeded: FakeOpenTodo, freezer: Any) -> None:
    """A project that leaves the workspace becomes unavailable; events name the workspace."""
    events = async_capture_events(hass, "opentodo_task_created")
    seeded.add_task("New", project_id="garden")
    seeded.add_task("Elsewhere")
    seeded.projects["home"]["workspace_id"] = "ws-family"
    await tick(hass, freezer, 3)
    seeded.projects["garden"]["workspace_id"] = None
    await tick(hass, freezer, 3)
    assert hass.states.get("todo.garden").state == "unavailable"
    assert hass.states.get("todo.home").state != "unavailable"
    found = {e.data["title"]: (e.data["workspace_id"], e.data["workspace_name"]) for e in events}
    assert found == {"New": ("ws-family", "Family"), "Elsewhere": ("ws-default", "Personal")}


async def test_options_form(hass: HomeAssistant, setup_integration: MockConfigEntry) -> None:
    """The form lists the workspaces, and saving the choice applies it."""
    result = await hass.config_entries.options.async_init(setup_integration.entry_id)
    field = next(v for k, v in result["data_schema"].schema.items() if k == CONF_WORKSPACES)
    assert [o["label"] for o in field.config["options"]] == ["Personal", "Family"]
    await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_PUSH: False, CONF_WORKSPACES: ["ws-family"]}
    )
    await hass.async_block_till_done()
    assert hass.states.get("todo.garden") is not None
    assert hass.states.get("todo.home") is None


@pytest.mark.parametrize("options", [FAMILY])
async def test_read_token_keeps_choice(
    hass: HomeAssistant, config_entry: MockConfigEntry, seeded: FakeOpenTodo, freezer: Any
) -> None:
    """A read token cannot list workspaces: the filter still works and the form keeps it."""
    freezer.move_to(FROZEN)
    config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(config_entry, data={**config_entry.data, CONF_TOKEN: READ_TOKEN})
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("todo.garden") is not None
    assert hass.states.get("todo.home") is None
    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    assert CONF_WORKSPACES not in result["data_schema"].schema
    await hass.config_entries.options.async_configure(result["flow_id"], {CONF_PUSH: False})
    await hass.async_block_till_done()
    assert config_entry.options[CONF_WORKSPACES] == ["ws-family"]
