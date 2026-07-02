"""Celery beat schedules."""

from celery.schedules import crontab

from app.workers.celery_app import celery_app

celery_app.conf.beat_schedule = {
    # Purge stale temporary attachments every hour.
    "attachments-purge-orphans-hourly": {
        "task": "attachments.purge_orphans",
        "schedule": crontab(minute=0),  # top of every hour
    },
    # Auto-stop task timers that have been running longer than the configured
    # threshold (default 12 h).  Runs hourly at :30 so it doesn't compete with
    # the attachment purge at the top of the hour.
    "task-timer-watchdog-hourly": {
        "task": "tasks.timer_watchdog",
        "schedule": crontab(minute=30),  # :30 of every hour
    },
    # Re-project drifted search_index rows and prune orphans daily at 03:00.
    # Low-traffic window; runs under RLS bypass across all workspaces.
    "search-reconcile-daily": {
        "task": "search.reconcile",
        "schedule": crontab(hour=3, minute=0),  # 03:00 every day
    },
    # Hard-delete records soft-deleted more than 30 days ago, daily at 04:15.
    # Distinct minute from existing entries (:00, :30, 03:00).
    # Runs under RLS bypass (enumeration) then per-(org, ws) RLS context (delete).
    "trash-purge-daily": {
        "task": "trash.purge",
        "schedule": crontab(hour=4, minute=15),  # 04:15 every day
    },
    # EPIC-19 / STORY-073 (T4) — sweep recurring tasks whose
    # recurrence_spawn_on='due_at' and whose due_at has passed, spawning the
    # next occurrence for any that don't have one yet. Runs every 15 minutes
    # (near-real-time due-date detection, unlike the hourly/daily entries
    # above) under RLS bypass for enumeration; each dispatched
    # spawn_next_occurrence sub-task opens its own tenant-scoped session.
    "tasks-recurrence-due-sweep": {
        "task": "tasks.recurrence_due_sweep",
        "schedule": crontab(minute="*/15"),
    },
}
