"""Celery task modules — imported so @celery_app.task decorators register with the worker."""

from app.workers.tasks import email as email  # noqa: F401
