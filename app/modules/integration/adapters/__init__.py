"""Integration adapter package — EPIC-24, STORY-075.

Concrete adapters live in sibling modules (slack.py, stripe.py, google.py)
and are registered in registry.py.  This package exposes the Adapter ABC
and AdapterContext from base.py as the public surface for adapter authors.
"""

from app.modules.integration.adapters.base import Adapter, AdapterContext

__all__ = ["Adapter", "AdapterContext"]
