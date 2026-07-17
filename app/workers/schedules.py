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
    # EPIC-19 / STORY-072 (T10) — polling-fallback inbound Google Calendar
    # sync: sweep every connected user, reconcile deletions/updates
    # (most-recent-wins + conflict logging), and auto-disconnect on
    # persistent 401. Every 10 minutes — distinct cadence from the 15-minute
    # recurrence sweep above; push watch-channel webhooks (env-gated off,
    # T10) would supersede this for connections that opt in later.
    "calendar-poll-inbound-every-10-minutes": {
        "task": "calendar.poll_calendar_inbound",
        "schedule": crontab(minute="*/10"),
    },
    # EPIC-15 / STORY-056 (T8) — nightly Stripe reconciliation: backfill any
    # organization missing a Stripe customer and correct any local
    # subscription mirror that has drifted from Stripe's authoritative state
    # (a missed webhook). 02:30 — distinct from the existing :00, :30, 03:00,
    # 04:15, */15, */10 entries above.
    "billing-reconcile-daily": {
        "task": "billing.reconcile",
        "schedule": crontab(hour=2, minute=30),
    },
    # EPIC-28 / STORY-081 (T11) — inbound mail sync: sweep every enabled
    # inoutbound_email_setup row with an IMAP or POP3 section configured and
    # dispatch one per-account sync sub-task each (jittered — see
    # app/workers/tasks/mail_sync.py). Every 3 minutes — distinct cadence from
    # the existing entries above (:00, :30, 03:00, 04:15, */15, */10, 02:30).
    # Settings.mail_sync_interval_minutes documents this cadence; the crontab
    # itself is fixed and a beat restart is required to change it.
    "mail-sync-inbound-every-3-minutes": {
        "task": "mail.sync_sweep",
        "schedule": crontab(minute="*/3"),
    },
    # EPIC-28 / STORY-082 (T12) — scheduled-send sweep: fire every due
    # folder='scheduled' message (row-locked via FOR UPDATE SKIP LOCKED so
    # two overlapping sweeps never double-send — see
    # app/workers/tasks/mail_scheduled_send.py). Every minute — a due-send
    # time is user-facing and expected to fire promptly; the query hits the
    # partial ix_mail_messages_scheduled_sweep index and no-ops cheaply when
    # nothing is due (architect-approved cadence).
    "mail-scheduled-send-every-minute": {
        "task": "mail.scheduled_send_sweep",
        "schedule": crontab(minute="*"),
    },
    # EPIC-28 / STORY-082 (T12) — mail Bin purge: set purged_at on Bin rows
    # (deleted_at) older than 30 days, mirroring trash_purge.py's retention
    # rule but as a separate sweep (mail_messages is user-private RLS, not
    # workspace-shaped like trash.purge's five entity tables — see
    # app/workers/tasks/mail_bin_purge.py). Daily at 04:45 — distinct minute
    # from every existing entry above (:00, :30, 03:00, 04:15, */15, */10,
    # 02:30, */3, and this story's own every-minute scheduled-send entry).
    "mail-bin-purge-daily": {
        "task": "mail.bin_purge",
        "schedule": crontab(hour=4, minute=45),
    },
}
