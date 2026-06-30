"""DSL-to-spec compiler for the Report module — EPIC-21, STORY-074 T5.

Translates a ``ReportDefinition`` (the JSON DSL stored in the reports table
as JSONB) into an ``AggregationSpec`` that owning-module repos consume.

Binding constraint
------------------
This module is pure computation: no I/O, no DB access, no imports of any
foreign module's ``.models`` or ``.repository``.  It imports only from:

    app.core.schemas        — AggregationSpec, enums (always upstream)
    app.modules.report.schemas  — ReportDefinition (same module, no cycle)
"""

from __future__ import annotations

from app.core.schemas import AggregationSpec
from app.modules.report.schemas import ReportDefinition


def compile_definition(definition: ReportDefinition) -> AggregationSpec:
    """Translate a validated ``ReportDefinition`` DSL into an ``AggregationSpec``.

    The ``AggregationSpec`` model_validator enforces the allowlist matrix
    (valid kind/dimension/measure combinations) and the ``date_period`` /
    ``period_bucket`` co-requirement.  Any violation raises a
    ``pydantic.ValidationError`` with field-specific messages that the API
    layer can surface directly to the caller.

    Parameters
    ----------
    definition:
        A fully-parsed ``ReportDefinition`` from the request body or from the
        ``reports.definition`` JSONB column.  Pydantic has already validated
        all enum values at this point; the compiler's job is to forward the
        fields and let ``AggregationSpec``'s model_validator run the
        cross-field allowlist checks.

    Returns
    -------
    AggregationSpec
        A fully-validated spec ready for dispatch to the correct owning
        module's service.  ``workspace_id`` is intentionally **not** set
        here — the caller (``ReportService.run_aggregation``) stamps the
        RLS-scoped workspace UUID before passing the spec on.

    Raises
    ------
    pydantic.ValidationError
        When the (kind, dimensions, measures) combination violates the
        allowlist matrix, or when ``date_period`` is in dimensions but
        ``period_bucket`` is omitted.
    """
    return AggregationSpec(
        kind=definition.kind,
        dimensions=definition.dimensions,
        measures=definition.measures,
        filters=definition.filters,
        date_from=definition.date_from,
        date_to=definition.date_to,
        period_bucket=definition.period_bucket,
        # workspace_id is left None here; the service stamps it at call time.
    )
