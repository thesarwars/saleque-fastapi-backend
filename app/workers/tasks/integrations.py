"""Celery tasks for integration event dispatch — EPIC-24, STORY-075 (T8).

Task
----
integrations.dispatch_event
    Receives a domain event (workspace_id, organization_id, event_kind, payload)
    and routes it to connected integrations.  Today only the 'slack' integration
    is routed; additional kinds can be added without changing the task signature.

Worker session rule
-------------------
Worker tasks execute inside their own ``asyncio.run(...)`` event loop.  A
pooled connection bound to a previous (now-closed) loop would raise
"got Future attached to a different loop".  All DB access MUST use the
``worker_session_factory`` (NullPool engine) — never the web-process
``async_session_factory``.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any

from app.db.rls import reset_rls_context, set_rls_bypass
from app.db.session import worker_session_factory
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)


@celery_app.task(  # type: ignore[untyped-decorator]
    name="integrations.dispatch_event",
    bind=True,
    max_retries=3,
    retry_backoff=True,
    retry_jitter=True,
)
def dispatch_event(
    self: Any,
    workspace_id: str,
    organization_id: str,
    event_kind: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Dispatch a domain event to connected integrations.

    Currently routes to 'slack' only; unknown or disconnected integrations
    are silently skipped (IntegrationService.notify is fire-and-forget).

    Parameters
    ----------
    workspace_id    : UUID string of the workspace that owns the event.
    organization_id : UUID string of the parent organization.
    event_kind      : Event kind constant (e.g. 'deal.stage_changed').
    payload         : Arbitrary event payload dict (deal name, stage, etc.).
    """
    return asyncio.run(
        _dispatch_event_async(
            workspace_id=workspace_id,
            organization_id=organization_id,
            event_kind=event_kind,
            payload=payload,
            task=self,
        )
    )


async def _dispatch_event_async(
    *,
    workspace_id: str,
    organization_id: str,
    event_kind: str,
    payload: dict[str, Any],
    task: Any,
) -> dict[str, Any]:
    token = set_rls_bypass(True)
    try:
        async with worker_session_factory() as session, session.begin():
            from app.modules.integration.service import IntegrationService

            svc = IntegrationService(session)
            # Only slack routes events today; new channels can be added here.
            await svc.notify(
                workspace_id=uuid.UUID(workspace_id),
                organization_id=uuid.UUID(organization_id),
                kind="slack",
                event_kind=event_kind,
                payload=payload,
            )
        return {
            "dispatched": True,
            "workspace_id": workspace_id,
            "event_kind": event_kind,
        }
    except Exception as exc:
        logger.warning(
            "integrations.dispatch_event: failed workspace=%s event_kind=%s",
            workspace_id,
            event_kind,
            exc_info=True,
        )
        raise task.retry(exc=exc) from exc
    finally:
        reset_rls_context(token)
