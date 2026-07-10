"""Celery tasks for notification fan-out.

Architecture decision (option a) — Per-channel sub-task isolation:
    The `fanout` task fans out into per-(notification_id, channel) sub-tasks
    (`deliver_channel`). Each sub-task has its own retry policy (max_retries=3,
    retry_backoff, retry_jitter). This means a failing channel (e.g. SMS is
    down) retries independently without re-sending channels that already
    succeeded (e.g. in_app or email are already delivered). This is preferable
    to a monolithic retry which would re-attempt all channels.

Quiet-hours gate:
    Only sms and push channels are gated by quiet hours. in_app and email
    always deliver regardless of quiet hours.

SMS gate:
    SMS is only sent if ALL of: pref.sms is True, users.sms_opt_in is True,
    and the current time is outside the recipient's quiet-hours window.

Bounce-rate hook:
    _record_delivery_failure() is a stub hook for bounce-rate tracking.
    It currently logs to structured logs which can feed a log-based counter
    or alert (e.g. via CloudWatch Logs Insights / Datadog log parsing).
    A full metrics implementation (e.g. Prometheus counter) is deferred.
"""

from __future__ import annotations

import asyncio
import logging
import uuid

from app.db.rls import reset_rls_context, set_rls_bypass
from app.db.session import worker_session_factory as async_session_factory
from app.modules.auth.service import AuthService
from app.modules.notification.repository import (
    NotificationPreferenceRepository,
    NotificationRepository,
)
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Bounce-rate hook (stub)
# ---------------------------------------------------------------------------


def _record_delivery_failure(
    *,
    notification_id: str,
    channel: str,
    user_id: str,
    error: str,
) -> None:
    """Log-based bounce-rate hook.

    In production, this log line can be parsed by a log aggregator to drive
    a bounce-rate metric or alert. A Prometheus counter or dedicated metrics
    integration is a follow-up task.
    """
    logger.error(
        "notification_delivery_failure channel=%s notification_id=%s user_id=%s error=%r",
        channel,
        notification_id,
        user_id,
        error,
    )


# ---------------------------------------------------------------------------
# Realtime push (EPIC-26 / STORY-069)
# ---------------------------------------------------------------------------


async def _publish_realtime_notification(notification) -> None:  # noqa: ANN001
    """Publish a freshly-delivered in-app notification to the user's WS channel.

    Best-effort: any failure (Redis down, serialisation issue) is swallowed —
    the persisted ``notifications`` row remains the source of truth, and the
    client will still pick the notification up on its next REST poll/reconnect.

    Runs inside the worker event loop, so it MUST use a fresh
    :func:`~app.core.redis.worker_redis` client, never the web-process singleton.
    """
    from app.core.redis import worker_redis
    from app.modules.realtime import pubsub

    try:
        created_at = getattr(notification, "created_at", None)
        envelope = {
            "type": "notification",
            "id": str(notification.id),
            "event_kind": notification.event_kind,
            "deep_link": notification.deep_link,
            "payload": notification.payload,
            "created_at": created_at.isoformat() if created_at else None,
        }
        client = worker_redis()
        try:
            await pubsub.publish(
                pubsub.user_channel(notification.user_id), envelope, client=client
            )
        finally:
            await client.aclose()
    except Exception:
        logger.debug(
            "realtime: failed to publish notification %s",
            getattr(notification, "id", None),
            exc_info=True,
        )


def _push_payload(notification) -> dict:  # noqa: ANN001
    """Build the browser-facing payload the Service Worker renders as a notification."""
    data = notification.payload or {}
    return {
        "id": str(notification.id),
        "title": data.get("title") or "Saleque",
        "body": data.get("body") or data.get("message") or "",
        "deep_link": notification.deep_link,
        "event_kind": notification.event_kind,
    }


async def _deliver_push(
    session, notification, user_id, notification_id: str
) -> dict:  # noqa: ANN001
    """Send a Web Push for *notification* to the user's subscribed browsers.

    Gated by:
    * VAPID configured (``settings.push_enabled``) — otherwise skipped.
    * The user being **offline** — an online tab already received the event live
      over the WebSocket, so a duplicate background push would be noise.

    A ``404``/``410`` from the push service prunes the dead subscription row.
    Per-subscription send errors are swallowed (best-effort fan-out); the
    persisted notification row remains the source of truth.
    """
    from app.core.config import get_settings
    from app.core.redis import worker_redis
    from app.modules.notification.channels import push as push_channel
    from app.modules.realtime import presence
    from app.modules.realtime.repository import WebPushSubscriptionRepository

    settings = get_settings()
    if not settings.push_enabled:
        logger.debug("push: VAPID not configured; skipping notif=%s", notification_id)
        return {"skipped": True, "reason": "vapid_unconfigured", "channel": "push"}

    # Only background-push when the user is offline; a live WS tab already got it.
    redis = worker_redis()
    try:
        online = await presence.is_online(redis, user_id)
    finally:
        await redis.aclose()
    if online:
        logger.debug("push: user=%s online; skipping web push notif=%s", user_id, notification_id)
        return {"skipped": True, "reason": "user_online", "channel": "push"}

    repo = WebPushSubscriptionRepository(session)
    subs = await repo.list_for_user(user_id)
    payload = _push_payload(notification)

    sent = 0
    pruned = 0
    for sub in subs:
        info = push_channel.build_subscription_info(sub)
        try:
            await asyncio.to_thread(push_channel.send_one, info, payload)
            await repo.touch_last_used(sub_id=sub.id)
            sent += 1
        except push_channel.PushGone:
            await repo.delete_by_endpoint(sub.endpoint)
            pruned += 1
            logger.info("push: pruned gone subscription endpoint for user=%s", user_id)
        except Exception:
            logger.warning(
                "push: send failed for sub=%s notif=%s", sub.id, notification_id,
                exc_info=True,
            )

    return {
        "delivered": sent > 0,
        "channel": "push",
        "notification_id": notification_id,
        "sent": sent,
        "pruned": pruned,
    }


# ---------------------------------------------------------------------------
# Quiet-hours helper
# ---------------------------------------------------------------------------


def _is_in_quiet_hours(pref) -> bool:  # noqa: ANN001
    """Return True if the current wall-clock time (in pref.timezone) is within quiet hours.

    Returns False if quiet_hours_start or quiet_hours_end is not set.
    """
    if pref.quiet_hours_start is None or pref.quiet_hours_end is None:
        return False

    try:
        import zoneinfo
        from datetime import UTC, datetime

        tz = zoneinfo.ZoneInfo(pref.timezone or "UTC")
        now_local = datetime.now(UTC).astimezone(tz).time()
        start = pref.quiet_hours_start
        end = pref.quiet_hours_end

        # Handle overnight ranges (e.g. 22:00 – 07:00)
        if start <= end:
            return start <= now_local < end
        else:
            return now_local >= start or now_local < end
    except Exception:
        return False


# ---------------------------------------------------------------------------
# deliver_channel — per-(notification_id, channel) sub-task
# ---------------------------------------------------------------------------


@celery_app.task(
    name="notifications.deliver_channel",
    bind=True,
    max_retries=3,
    retry_backoff=True,
    retry_jitter=True,
)
def deliver_channel(self, notification_id: str, channel: str) -> dict:
    """Deliver one notification via one channel.

    Each (notification_id, channel) pair runs independently so that a failure
    on one channel retries without re-sending already-succeeded channels.
    """
    return asyncio.run(_deliver_channel_async(notification_id, channel, task=self))


async def _deliver_channel_async(
    notification_id: str,
    channel: str,
    *,
    task,
) -> dict:
    token = set_rls_bypass(True)
    try:
        async with async_session_factory() as session, session.begin():
            notif_repo = NotificationRepository(session)
            pref_repo = NotificationPreferenceRepository(session)
            auth_svc = AuthService(session)

            rows = await notif_repo.get_by_ids([uuid.UUID(notification_id)])
            if not rows:
                logger.warning(
                    "deliver_channel: notification %s not found", notification_id
                )
                return {"skipped": True, "reason": "not_found"}

            notification = rows[0]
            user_id = notification.user_id
            event_kind = notification.event_kind

            # Load prefs or apply lazy defaults
            pref = await pref_repo.get(user_id, event_kind)

            class _LazyPref:
                in_app = True
                email = True
                sms = False
                push = False
                quiet_hours_start = None
                quiet_hours_end = None
                timezone = "UTC"

            effective_pref = pref if pref is not None else _LazyPref()

            # Check if channel is enabled in prefs
            channel_enabled = {
                "in_app": effective_pref.in_app,
                "email": effective_pref.email,
                "sms": effective_pref.sms,
                "push": effective_pref.push,
            }
            if not channel_enabled.get(channel, False):
                logger.info(
                    "deliver_channel: channel=%s disabled by pref for user=%s notif=%s",
                    channel,
                    user_id,
                    notification_id,
                )
                return {"skipped": True, "reason": "pref_disabled"}

            # SMS gate: check sms_opt_in + quiet hours
            if channel in ("sms", "push"):
                if channel == "sms":
                    sms_opt_in = await auth_svc.get_sms_opt_in(user_id)
                    if not sms_opt_in:
                        logger.info(
                            "deliver_channel: SMS suppressed (sms_opt_in=False) "
                            "for user=%s notif=%s",
                            user_id,
                            notification_id,
                        )
                        return {"skipped": True, "reason": "sms_opt_in_false"}

                if _is_in_quiet_hours(effective_pref):
                    logger.info(
                        "deliver_channel: channel=%s suppressed by quiet hours "
                        "for user=%s notif=%s",
                        channel,
                        user_id,
                        notification_id,
                    )
                    return {"skipped": True, "reason": "quiet_hours"}

            # Build recipient_ctx
            recipient_ctx: dict = {}
            if channel == "email":
                recipient_ctx["email"] = await auth_svc.get_user_email(user_id)
            elif channel == "sms":
                recipient_ctx["phone"] = await auth_svc.get_user_phone(user_id)

            try:
                if channel == "in_app":
                    from app.modules.notification.channels import in_app

                    in_app.deliver(notification, recipient_ctx)
                    # Push the new notification to any live WS connections so the
                    # bell updates in real time (EPIC-26 / STORY-069). Best-effort:
                    # the DB row is the source of truth, so a realtime failure must
                    # never fail in-app delivery.
                    await _publish_realtime_notification(notification)
                elif channel == "email":
                    from app.modules.notification.channels import email as email_ch

                    email_ch.deliver(notification, recipient_ctx)
                elif channel == "sms":
                    from app.modules.notification.channels import sms as sms_ch

                    sms_ch.deliver(notification, recipient_ctx)
                elif channel == "push":
                    return await _deliver_push(
                        session, notification, user_id, notification_id
                    )
                else:
                    logger.info(
                        "deliver_channel: unknown channel=%s notif=%s",
                        channel,
                        notification_id,
                    )
                    return {"skipped": True, "reason": "unknown_channel"}

                return {
                    "delivered": True,
                    "channel": channel,
                    "notification_id": notification_id,
                }

            except Exception as exc:
                _record_delivery_failure(
                    notification_id=notification_id,
                    channel=channel,
                    user_id=str(user_id),
                    error=str(exc),
                )
                raise task.retry(exc=exc) from exc
    finally:
        reset_rls_context(token)


# ---------------------------------------------------------------------------
# fanout — the orchestrator task
# ---------------------------------------------------------------------------


@celery_app.task(
    name="notifications.fanout",
    bind=True,
    max_retries=3,
    retry_backoff=True,
    retry_jitter=True,
)
def fanout(self, notification_ids: list[str]) -> dict:
    """Fan-out: dispatch one deliver_channel sub-task per (notification, channel).

    Per-channel sub-task isolation (option a): each channel gets its own
    independent retry budget. A failing email does not block in_app delivery
    and vice versa.
    """
    return asyncio.run(_fanout_async(notification_ids))


async def _fanout_async(notification_ids: list[str]) -> dict:
    if not notification_ids:
        return {"dispatched": 0}

    token = set_rls_bypass(True)
    dispatched = 0
    try:
        async with async_session_factory() as session, session.begin():
            repo = NotificationRepository(session)
            ids = [uuid.UUID(nid) for nid in notification_ids]
            notifications = await repo.get_by_ids(ids)

        for notification in notifications:
            for channel in notification.channels:
                deliver_channel.delay(str(notification.id), channel)
                dispatched += 1

        return {"dispatched": dispatched}
    finally:
        reset_rls_context(token)
