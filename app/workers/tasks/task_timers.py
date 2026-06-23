"""Celery task: auto-stop task timers that have been running too long (EPIC-07).

The watchdog closes any TaskTimeEntry with ended_at IS NULL whose started_at
is older than `timer_watchdog_max_hours` (default 12 h). It reuses the
existing repository close_entry + bump_spent logic rather than duplicating it.

TODO (EPIC-11): post a notification to the timer owner when their timer is
auto-stopped by the watchdog.  Notifications are not yet implemented;
leave this seam for when the notification module ships.
"""

from __future__ import annotations

import asyncio

from app.workers.celery_app import celery_app


@celery_app.task(name="tasks.timer_watchdog")
def timer_watchdog() -> dict:
    """Close all running task timers older than the configured threshold.

    Returns a dict with ``closed`` count for logging / monitoring.
    """
    return asyncio.run(_run_watchdog())


async def _run_watchdog() -> dict:
    import datetime

    from sqlalchemy import select

    from app.core.config import get_settings
    from app.db.rls import reset_rls_context, set_rls_bypass
    from app.db.session import worker_session_factory as async_session_factory
    from app.modules.task.models import TaskTimeEntry
    from app.modules.task.repository import TaskTimeEntryRepository

    settings = get_settings()
    threshold = datetime.timedelta(hours=settings.timer_watchdog_max_hours)
    cutoff = datetime.datetime.now(datetime.timezone.utc) - threshold

    token = set_rls_bypass(True)
    closed = 0
    try:
        async with async_session_factory() as session:
            async with session.begin():
                # Find all running entries older than the threshold.
                # Row-lock them so concurrent timer stops don't race.
                result = await session.execute(
                    select(TaskTimeEntry)
                    .where(
                        TaskTimeEntry.ended_at.is_(None),
                        TaskTimeEntry.started_at < cutoff,
                    )
                    .with_for_update(skip_locked=True)
                )
                stale_entries = list(result.scalars().all())

                te_repo = TaskTimeEntryRepository(session)
                now = datetime.datetime.now(datetime.timezone.utc)

                for entry in stale_entries:
                    seconds = int((now - entry.started_at).total_seconds())
                    await te_repo.close_entry(entry, ended_at=now, seconds=seconds)
                    await te_repo.bump_spent(entry.task_id, entry.workspace_id, seconds)
                    closed += 1

                    # TODO (EPIC-11): post a "timer auto-stopped by watchdog"
                    # notification to entry.user_id once the notification module
                    # is available.

    finally:
        reset_rls_context(token)

    return {"closed": closed}
