"""Integration adapter registry — EPIC-24, STORY-075.

Maps provider kind strings to their Adapter instances.

Usage pattern
-------------
To register a new integration add exactly ONE line to ADAPTERS:

    from app.modules.integration.adapters.slack import SlackAdapter
    ADAPTERS["slack"] = SlackAdapter()

T5 (Slack adapter) and T6 (Stripe, Google adapters) will add their entries.
This module is safe to import before any concrete adapters exist; the dict
starts empty.
"""

from __future__ import annotations

from app.core.exceptions import AppError
from app.modules.integration.adapters.base import Adapter

# ---------------------------------------------------------------------------
# Adapter registry — populated by T5 / T6
# ---------------------------------------------------------------------------

#: Maps integration kind (str) → Adapter singleton instance.
#: Start with an empty dict; concrete adapters self-register by appending here.
ADAPTERS: dict[str, Adapter] = {}

# T5 — Slack (OAuth-based, connectable)
from app.modules.integration.adapters.slack import SlackAdapter  # noqa: E402

ADAPTERS["slack"] = SlackAdapter()

# T6 — Stripe and Google stubs (non-connectable / coming-soon)
from app.modules.integration.adapters.google import GoogleAdapter  # noqa: E402
from app.modules.integration.adapters.stripe import StripeAdapter  # noqa: E402

# Registration order controls marketplace card ordering (slack, stripe, google).
ADAPTERS["stripe"] = StripeAdapter()
ADAPTERS["google"] = GoogleAdapter()


def get_adapter(kind: str) -> Adapter:
    """Return the registered Adapter for *kind*.

    Raises ``AppError`` with status 404 when *kind* is unknown, allowing
    endpoint handlers to surface a clean HTTP 404 without catching KeyError.

    Parameters
    ----------
    kind : str
        Provider kind string, e.g. 'slack', 'stripe', 'google'.
    """
    adapter = ADAPTERS.get(kind)
    if adapter is None:
        raise AppError(
            code="E_INTEGRATION_NOT_FOUND",
            message=f"No adapter registered for integration kind {kind!r}.",
            status_code=404,
        )
    return adapter
