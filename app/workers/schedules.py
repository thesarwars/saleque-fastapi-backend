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
}
