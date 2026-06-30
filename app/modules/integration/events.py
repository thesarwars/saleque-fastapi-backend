"""Integration event-kind catalog — EPIC-24, STORY-075.

Defines the set of deal domain events that the integration layer can route
to third-party channels (e.g. a Slack channel-map).

The three canonical event-kind string constants are imported from
``app.modules.deal.events`` — the authoritative home for deal event names.
This module does NOT redefine them; it re-exports them alongside the
SLACK_DISPATCHABLE_EVENTS list so that T5 (Slack adapter) and T8 (event
dispatch) can import from a single location without coupling directly to the
deal module.
"""

from __future__ import annotations

from app.modules.deal.events import (
    DEAL_LOST,
    DEAL_STAGE_CHANGED,
    DEAL_WON,
)

__all__ = [
    "DEAL_STAGE_CHANGED",
    "DEAL_WON",
    "DEAL_LOST",
    "SLACK_DISPATCHABLE_EVENTS",
]

# ---------------------------------------------------------------------------
# Slack dispatchable events
# ---------------------------------------------------------------------------

#: Ordered list of event-kind strings that may be mapped to Slack channels via
#: the integration config's ``channel_map`` key.  T5 uses this list to validate
#: incoming channel_map keys and to iterate over mappable events in the UI
#: configuration endpoint.
SLACK_DISPATCHABLE_EVENTS: list[str] = [
    DEAL_STAGE_CHANGED,  # "deal.stage_changed"
    DEAL_WON,            # "deal.won"
    DEAL_LOST,           # "deal.lost"
]
