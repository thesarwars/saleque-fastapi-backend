"""Calendar domain event names — EPIC-19, STORY-072.

Audit-label constants only (mirrors ``app.modules.task.events``); there is no
event bus in this codebase. These strings label audit-log entries and are
also the vocabulary T12 registers a notification ``event_kind`` against
(``CALENDAR_DISCONNECTED`` -> notification kind ``calendar.disconnected``).
"""

CALENDAR_CONNECTED = "calendar.connected"
CALENDAR_DISCONNECTED = "calendar.disconnected"
CALENDAR_CONNECT_FAILED = "calendar.connect_failed"
CALENDAR_SYNC_OUTBOUND_CREATED = "calendar.sync_outbound_created"
CALENDAR_SYNC_OUTBOUND_UPDATED = "calendar.sync_outbound_updated"
CALENDAR_SYNC_OUTBOUND_REMOVED = "calendar.sync_outbound_removed"
CALENDAR_SYNC_INBOUND_TASK_COMPLETED = "calendar.sync_inbound_task_completed"
CALENDAR_SYNC_CONFLICT = "calendar.sync_conflict"
CALENDAR_AUTO_DISCONNECTED = "calendar.auto_disconnected"
