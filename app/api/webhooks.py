"""Aggregator for UNAUTHENTICATED, top-level webhook routers.

Mirrors ``app/api/internal.py`` — ``app/core/routers.py`` includes THIS
router (mounted with no prefix, since each module's webhook route already
declares its full top-level path, e.g. ``POST /webhooks/stripe``) rather than
importing any module's webhook router directly, keeping ``app.core`` free of
per-module imports.
"""

from fastapi import APIRouter

from app.modules.subscription.api.webhooks import router as stripe_webhook_router

router = APIRouter()

router.include_router(stripe_webhook_router)
