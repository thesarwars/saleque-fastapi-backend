"""Celery beat schedules."""

from celery.schedules import crontab

from app.workers.celery_app import celery_app

celery_app.conf.beat_schedule = {
    # Purge stale temporary attachments every hour.
    "attachments-purge-orphans-hourly": {
        "task": "attachments.purge_orphans",
        "schedule": crontab(minute=0),  # top of every hour
    },
}
