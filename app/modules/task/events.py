"""Task domain event names (used as audit-log action labels — EPIC-07).

Emission to an event bus is a deferred integration seam (EPIC-11/EPIC-16);
for now these label audit-log entries, mirroring the deal module.
"""

TASK_CREATED = "task.created"
TASK_UPDATED = "task.updated"
TASK_STAGE_CHANGED = "task.stage_changed"
TASK_ASSIGNED = "task.assigned"
TASK_COMPLETED = "task.completed"
TASK_DELETED = "task.deleted"
TASK_TIMER_STARTED = "task.timer_started"
TASK_TIMER_STOPPED = "task.timer_stopped"
