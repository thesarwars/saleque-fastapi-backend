"""Activity domain event names (used as audit-log action labels — EPIC-08).

Emission to an event bus is a deferred integration seam (EPIC-11/EPIC-16);
for now these label audit-log entries, mirroring the task module.

ADR-0001 (modular monolith): cross-module coupling is managed via service
surfaces, not shared models. R-12 cautions against premature abstraction;
actual event-bus wiring is deliberately deferred until the integration
contracts are stabilised in EPIC-11/16.
"""

ACTIVITY_CREATED = "activity.created"
