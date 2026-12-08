# Changelog

## Unreleased

- **Zones as saved locations.** Home Assistant's zones are sent to OpenTodo (`PUT /api/v1/places/home-assistant`, OpenTodo 1.17 or later) when Home Assistant starts, a few seconds after a zone is added, renamed, moved or removed, and every hour. OpenTodo offers them as saved locations and keeps the locations you made untouched. The option **Send zones to OpenTodo** (on by default) turns it off, which removes the zone locations, as does removing the integration. A repair issue explains a refused list or an OpenTodo too old for zones; an unreachable server is retried after five minutes. Tasks are never changed: a task linked to a zone's location shows its new name and point. Nothing is sent while the zones are not all set up. Needs a Full access token. Replaces the `rest_command` automation from OpenTodo's guide (#8).

## 0.1.0 (2026-10-25)

First release.

- **To-do lists** for the Inbox, Today and each project: add (with OpenTodo's quick-add syntax), rename, complete, reopen, reschedule, reorder and delete tasks.
- **Counts** for Today, Earlier, the Inbox and each project's open tasks.
- **Calendar** of tasks with a do-on date.
- **Events** `opentodo_task_created`, `_updated`, `_completed`, `_reopened`, `_deleted`, `_assigned` and `_due`.
- **Action** `opentodo.add_task`, which returns the created task.
- **Instant updates** through a signed OpenTodo webhook, with polling and a repair issue when OpenTodo may not call Home Assistant on a private network.
- **Assist** through Home Assistant's list intents.
- Setup with a Full access or Read only token; reauthentication, reconfiguration, options and diagnostics. Translations in English, Italian, German, French, Spanish and Portuguese.
