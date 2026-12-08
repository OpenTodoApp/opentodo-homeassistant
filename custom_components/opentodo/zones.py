"""Home Assistant zones as OpenTodo saved locations.

OpenTodo keeps one saved location for each zone in the list sent to
`PUT /api/v1/places/home-assistant` (docs/api.md in OpenTodo) and treats Home
Assistant as their source: a new zone is added, a renamed or moved one changed,
a missing one removed, while the locations made in OpenTodo are never touched.

The integration sends the whole list once Home Assistant has started, again a
few seconds after a zone is added, renamed, moved or removed, and every hour as
a safety net (the server writes nothing for an unchanged list, and a place an
old app changed gets Home Assistant's values back). A zone's id is its entity
id, like the automation in OpenTodo's guide, so switching from that automation
keeps the same places. Turning the option off or removing the integration sends
an empty list: the places go, and tasks keep their own copy of the location.

Data safety. OpenTodo applies a list as one all-or-nothing batch and only ever
writes the places it keeps for Home Assistant: never a task, never a location
made in OpenTodo. A task linked to a zone's place keeps its `place_id` and its
own copy of the location; OpenTodo shows the place's current name and point
while it exists, its copy after the place is removed, and the place again when
the zone comes back (a zone's place id depends only on the account and the zone
id). So a list must never miss a zone by accident, and the integration sends
nothing while its view of the zones may be incomplete: before the zone
integration is loaded, without `zone.home` (it always exists once zones are
set up), or while a zone is a placeholder the entity registry restored at
start. Sending the same list again is harmless, so a request that timed out is
simply sent again.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
import logging
import math
from typing import Any

from homeassistant.const import ATTR_LATITUDE, ATTR_LONGITUDE, STATE_UNAVAILABLE
from homeassistant.core import CALLBACK_TYPE, Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.event import (
    TrackStates,
    async_call_later,
    async_track_state_change_filtered,
    async_track_time_interval,
)
from homeassistant.helpers.start import async_at_started
from homeassistant.util import dt as dt_util

from .api import OpenTodoApiError, OpenTodoAuthError, OpenTodoClient, OpenTodoError, OpenTodoNotOpenTodoError
from .const import (
    CONF_ZONES,
    DATA_ZONES_SENT,
    DOCS_URL,
    DOMAIN,
    ISSUE_ZONES_FAILED,
    ISSUE_ZONES_UNSUPPORTED,
    MAX_ZONE_ID_LENGTH,
    MAX_ZONE_NAME_LENGTH,
    MAX_ZONES,
    ZONES_DEBOUNCE_SECONDS,
    ZONES_RESYNC_INTERVAL,
    ZONES_RETRY_DELAY,
)
from .coordinator import OpenTodoConfigEntry, OpenTodoCoordinator

_LOGGER = logging.getLogger(__name__)

ZONE_DOMAIN = "zone"
HOME_ZONE = "zone.home"

# Refusals that say the server has no such route: an OpenTodo older than 1.17.
UNSUPPORTED_STATUSES = {404, 405}

# The attribute of a placeholder state the entity registry writes for an entity
# whose integration has not set it up (yet).
ATTR_RESTORED = "restored"


def _coordinate(value: Any, limit: float) -> float | None:
    """A finite number within ±limit, rounded like OpenTodo stores it; None otherwise."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    number = float(value)
    if not math.isfinite(number) or not -limit <= number <= limit:
        return None
    return round(number, 6)


def zones_complete(hass: HomeAssistant) -> bool:
    """Whether the zone states can be trusted as the whole list (see "Data safety" above)."""
    if ZONE_DOMAIN not in hass.config.components or hass.states.get(HOME_ZONE) is None:
        return False
    return not any(
        state.state == STATE_UNAVAILABLE or state.attributes.get(ATTR_RESTORED)
        for state in hass.states.async_all(ZONE_DOMAIN)
    )


def zone_list(hass: HomeAssistant) -> list[dict[str, Any]]:
    """Home Assistant's zones in the shape OpenTodo takes, home first, then by entity id.

    A zone without valid coordinates is left out (OpenTodo would refuse the whole
    list). The list is not capped here: `async_send` keeps OpenTodo's first 100
    and logs the others, so the order decides which (home always first).
    """
    zones: list[dict[str, Any]] = []
    for state in hass.states.async_all(ZONE_DOMAIN):
        lat = _coordinate(state.attributes.get(ATTR_LATITUDE), 90)
        lon = _coordinate(state.attributes.get(ATTR_LONGITUDE), 180)
        if lat is None or lon is None or len(state.entity_id) > MAX_ZONE_ID_LENGTH:
            _LOGGER.debug("Zone %s is not sent to OpenTodo: no valid coordinates", state.entity_id)
            continue
        name = str(state.name).strip()[:MAX_ZONE_NAME_LENGTH].strip() or state.object_id
        zones.append({"id": state.entity_id, "name": name, "lat": lat, "lon": lon})
    zones.sort(key=lambda zone: (zone["id"] != HOME_ZONE, zone["id"]))
    return zones


class ZoneSync:
    """Keep one OpenTodo account's Home Assistant places in step with the zones."""

    def __init__(self, hass: HomeAssistant, entry: OpenTodoConfigEntry, coordinator: OpenTodoCoordinator) -> None:
        """Remember the entry; nothing is sent before `async_setup`."""
        self.hass = hass
        self.entry = entry
        self.coordinator = coordinator
        # The last list OpenTodo accepted; None until one was, or after a failure.
        self.sent: list[dict[str, Any]] | None = None
        self.last_result: dict[str, Any] | None = None
        self.last_error: str | None = None
        self.last_sync: datetime | None = None
        self._lock = asyncio.Lock()
        self._unloaded = False
        self._cancel_retry: CALLBACK_TYPE | None = None
        self._debouncer: Debouncer[Any] = Debouncer(
            hass,
            _LOGGER,
            cooldown=ZONES_DEBOUNCE_SECONDS,
            immediate=False,
            function=self._send_changed,
        )

    @property
    def enabled(self) -> bool:
        """The option is on (the default)."""
        return bool(self.entry.options.get(CONF_ZONES, True))

    @property
    def can_write(self) -> bool:
        """The token may change saved locations (a read token may not)."""
        return not self.coordinator.read_only

    async def async_setup(self) -> None:
        """Send the zones once Home Assistant has started and follow their changes.

        With the option off, places sent before are removed once.
        """
        self.coordinator.zone_sync = self
        if not self.can_write:
            self._clear_issues()
            return
        if not self.enabled:
            self._clear_issues()
            if self.entry.data.get(DATA_ZONES_SENT):
                self.entry.async_create_background_task(self.hass, self.async_clear(), "opentodo zones clear")
            return
        tracker = async_track_state_change_filtered(
            self.hass, TrackStates(False, set(), {ZONE_DOMAIN}), self._zones_changed
        )
        self.entry.async_on_unload(tracker.async_remove)
        self.entry.async_on_unload(async_track_time_interval(self.hass, self._resync, ZONES_RESYNC_INTERVAL))
        self.entry.async_on_unload(self._debouncer.async_shutdown)
        self.entry.async_on_unload(self._unload)
        self.entry.async_on_unload(async_at_started(self.hass, self._started))

    # ---- triggers ------------------------------------------------------------------

    @callback
    def _started(self, _hass: HomeAssistant) -> None:
        self._schedule_send("opentodo zones at start")

    @callback
    def _resync(self, _now: datetime) -> None:
        self._schedule_send("opentodo zones resync")

    @callback
    def _retry(self, _now: datetime) -> None:
        self._cancel_retry = None
        self._schedule_send("opentodo zones retry")

    @callback
    def _schedule_send(self, name: str, *, force: bool = True) -> None:
        # An entry task, so unloading the entry cancels a send still in flight.
        if not self._unloaded:
            self.entry.async_create_background_task(self.hass, self.async_send(force=force), name)

    @callback
    def _zones_changed(self, _event: Event[EventStateChangedData]) -> None:
        """A zone changed: send the list unless only its state (who is in it) did."""
        if zone_list(self.hass)[:MAX_ZONES] != self.sent:
            self._debouncer.async_schedule_call()

    @callback
    def _send_changed(self) -> None:
        self._schedule_send("opentodo zones change", force=False)

    @callback
    def _unload(self) -> None:
        self._unloaded = True
        self._stop_retry()

    @callback
    def _stop_retry(self) -> None:
        if self._cancel_retry is not None:
            self._cancel_retry()
            self._cancel_retry = None

    @callback
    def _retry_later(self) -> None:
        self._stop_retry()
        if self._unloaded:
            return
        self._cancel_retry = async_call_later(self.hass, ZONES_RETRY_DELAY, self._retry)

    # ---- sending -------------------------------------------------------------------

    async def async_send(self, *, force: bool = False) -> bool:
        """Send the zone list; unless forced, only when it differs from the last one accepted.

        Returns whether OpenTodo has the current list.
        """
        async with self._lock:
            if not zones_complete(self.hass):
                # A partial list would remove places; the next zone change sends it.
                _LOGGER.debug("The zones are not all set up yet; they are not sent to OpenTodo")
                return False
            zones = zone_list(self.hass)
            if not force and zones[:MAX_ZONES] == self.sent:
                return True
            if len(zones) > MAX_ZONES:
                _LOGGER.warning(
                    "OpenTodo keeps at most %d zones; %d are not sent: %s",
                    MAX_ZONES,
                    len(zones) - MAX_ZONES,
                    ", ".join(zone["id"] for zone in zones[MAX_ZONES:]),
                )
                del zones[MAX_ZONES:]
            if not await self._put(zones):
                return False
            self.sent = zones
            if not self.entry.data.get(DATA_ZONES_SENT):
                self.hass.config_entries.async_update_entry(self.entry, data={**self.entry.data, DATA_ZONES_SENT: True})
            return True

    async def async_clear(self) -> bool:
        """Remove the places this entry's zones made in OpenTodo (an empty list)."""
        async with self._lock:
            if not await self._put([], retry=False):
                return False
            self.sent = None
            data = {k: v for k, v in self.entry.data.items() if k != DATA_ZONES_SENT}
            self.hass.config_entries.async_update_entry(self.entry, data=data)
            return True

    async def _put(self, zones: list[dict[str, Any]], *, retry: bool = True) -> bool:
        """One PUT; on failure record why, raise an issue or plan a retry (unless `retry` is off)."""
        self._stop_retry()
        try:
            result = await self.coordinator.client.sync_zones(zones)
        except OpenTodoAuthError as err:
            # The coordinator's next refresh asks for a new token.
            self._failed("auth_failed", str(err))
            return False
        except OpenTodoNotOpenTodoError as err:
            # The address answers, but this route not with JSON: an OpenTodo without it.
            self._failed("unsupported", str(err), issue=ISSUE_ZONES_UNSUPPORTED)
            return False
        except OpenTodoApiError as err:
            if err.status in UNSUPPORTED_STATUSES:
                self._failed(err.code, err.message, issue=ISSUE_ZONES_UNSUPPORTED)
            elif err.status >= 500 or err.status == 429:
                self._failed(err.code, err.message, retry=retry)
            elif err.code == "encryption_enabled":
                # The coordinator's own repair issue already explains encryption.
                self._failed(err.code, err.message)
            else:
                self._failed(err.code, err.message, issue=ISSUE_ZONES_FAILED)
            return False
        except OpenTodoError as err:
            self._failed("cannot_connect", str(err), retry=retry)
            return False
        self.last_result = {k: result.get(k, 0) for k in ("created", "updated", "removed")}
        self.last_error = None
        self.last_sync = dt_util.utcnow()
        self._clear_issues()
        _LOGGER.debug("%d zones sent to OpenTodo: %s", len(zones), self.last_result)
        return True

    def _failed(self, code: str, message: str, *, issue: str | None = None, retry: bool = False) -> None:
        self.sent = None
        self.last_error = code
        if retry:
            _LOGGER.info("Zones could not be sent to OpenTodo, trying again shortly: %s (%s)", message, code)
            self._retry_later()
        if issue is None:
            if not retry:
                _LOGGER.info("Zones could not be sent to OpenTodo: %s (%s)", message, code)
            return
        _LOGGER.warning("OpenTodo refused the zones: %s (%s)", message, code)
        other = ISSUE_ZONES_FAILED if issue == ISSUE_ZONES_UNSUPPORTED else ISSUE_ZONES_UNSUPPORTED
        ir.async_delete_issue(self.hass, DOMAIN, f"{other}_{self.entry.entry_id}")
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            f"{issue}_{self.entry.entry_id}",
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=issue,
            translation_placeholders={
                "title": self.entry.title,
                "message": message,
                "server": self.coordinator.client.url,
            },
            learn_more_url=DOCS_URL,
        )

    def _clear_issues(self) -> None:
        for issue in (ISSUE_ZONES_UNSUPPORTED, ISSUE_ZONES_FAILED):
            ir.async_delete_issue(self.hass, DOMAIN, f"{issue}_{self.entry.entry_id}")

    def diagnostics(self) -> dict[str, Any]:
        """The state of the zone sync, without zone names or places."""
        return {
            "enabled": self.enabled,
            "can_write": self.can_write,
            "zones_sent": len(self.sent) if self.sent is not None else None,
            "last_result": self.last_result,
            "last_error": self.last_error,
            "last_sync": self.last_sync.isoformat() if self.last_sync else None,
            "retry_scheduled": self._cancel_retry is not None,
        }


async def async_remove_zones(hass: HomeAssistant, entry: OpenTodoConfigEntry, client: OpenTodoClient) -> None:
    """Remove the places this entry's zones made when the entry is removed (best effort)."""
    if not entry.data.get(DATA_ZONES_SENT):
        return
    try:
        await client.sync_zones([])
    except OpenTodoError as err:
        _LOGGER.debug("The zones could not be removed from OpenTodo: %s", err)
