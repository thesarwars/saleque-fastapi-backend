"""Celery tasks for attachment lifecycle management."""

from __future__ import annotations

import asyncio

from app.workers.celery_app import celery_app


@celery_app.task(name="attachments.purge_orphans")
def purge_orphan_attachments() -> dict:
    """Delete temporary attachment rows (and their stored objects) older than TTL.

    Runs synchronously inside Celery by driving the async service via
    ``asyncio.run``.  Returns a dict with ``deleted`` count for logging.
    """
    return asyncio.run(_purge())


async def _purge() -> dict:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.db.rls import set_rls_bypass
    from app.db.session import worker_session_factory as async_session_factory
    from app.modules.attachment.service import AttachmentService

    token = set_rls_bypass(True)
    try:
        async with async_session_factory() as session:
            async with session.begin():
                svc = AttachmentService(session)
                deleted = await svc.purge_orphans()
                return {"deleted": deleted}
    finally:
        from app.db.rls import reset_rls_context
        reset_rls_context(token)
