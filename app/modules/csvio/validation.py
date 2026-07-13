"""Pre-import row validation — EPIC-18 follow-up (Validate Data wizard step).

Validates ONLY mapped columns, mirroring the coercion rules the import path
applies (lead/account/deal ``import_row`` + the shared ``csv_coerce``
helpers).  Two severities:

``error``
    The row will fail on import (the required name field is empty).
``warning``
    The value will be silently coerced or dropped on import (unparseable
    amount/date, unknown status, malformed email, bad custom-field value) —
    worth fixing, but the row would still import.

The Options-step settings participate in validation: ``defaults``
(``pipeline_id`` / ``stage_id`` for deals) feed the same layered
pipeline/stage resolution the import applies (mapped column value → wizard
default → workspace default), so a deal row only flags as unresolvable when
the import would actually reject it under the chosen options.

This module is pure (no DB access): the endpoint materialises the rows,
fetches custom-field types and (for deals) a pipeline snapshot, then calls
:func:`validate_rows`.
"""

from __future__ import annotations

import datetime
import re
from collections.abc import Iterable
from dataclasses import dataclass, field

from app.core.csv_coerce import parse_amount_to_cents, parse_int
from app.core.csv_enums import (
    ACCOUNT_STATUS_SYNONYMS,
    DEAL_PRIORITY_SYNONYMS,
    LEAD_STATUS_SYNONYMS,
    coerce_enum,
)
from app.core.name_utils import compose_full_name
from app.modules.account.schemas import VALID_STATUSES as ACCOUNT_STATUSES
from app.modules.csvio import mapping as csv_mapping
from app.modules.deal.schemas import VALID_PRIORITIES
from app.modules.lead.schemas import VALID_STATUSES as LEAD_STATUSES

# Cap on the number of issue rows returned; the response sets truncated=True
# when more rows have problems than this.
MAX_ISSUE_ROWS = 500

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

_REQUIRED_FIELD = {"account": "name", "deal": "name"}
# Leads store the two name parts; full_name is derived, never imported.
# See app.modules.lead.service.import_row.
_LEAD_NAME_PARTS = ("first_name", "last_name")
# A lead needs at least one way to be contacted. Unlike _LEAD_NAME_PARTS this is
# an any-of rule, so it cannot go through _required_target_fields.
_LEAD_CONTACT_FIELDS = ("email", "phone")
_LEAD_CONTACT_LABEL = "email or phone"
_EMAIL_FIELDS = {
    "lead": {"email"},
    "account": {"email"},
    "deal": {"contact_email"},
}
_AMOUNT_FIELDS = {
    "lead": {"deal_potential_cents"},
    "account": {"revenue_cents"},
    "deal": {"amount_cents"},
}
_INT_FIELDS = {"account": {"size_employees"}}
_DATE_FIELDS = {"deal": {"close_date"}}
# field -> (valid values, default the import falls back to, synonym table).
# The same tables the write path uses, so the preview cannot promise a coercion
# the import will not perform.
_ENUM_FIELDS: dict[str, dict[str, tuple[set[str], str, dict[str, str]]]] = {
    "lead": {"status": (LEAD_STATUSES, "Natural", LEAD_STATUS_SYNONYMS)},
    "account": {"status": (ACCOUNT_STATUSES, "Seed", ACCOUNT_STATUS_SYNONYMS)},
    "deal": {"priority": (VALID_PRIORITIES, "Medium", DEAL_PRIORITY_SYNONYMS)},
}

_DATE_FORMATS = ("%d/%m/%Y", "%m/%d/%Y", "%Y/%m/%d", "%d-%m-%Y")

_BOOL_VALUES = {"true", "false", "yes", "no", "y", "n", "1", "0"}


def _parses_as_date(raw: str) -> bool:
    try:
        datetime.date.fromisoformat(raw)
        return True
    except ValueError:
        pass
    for fmt in _DATE_FORMATS:
        try:
            datetime.datetime.strptime(raw, fmt)  # noqa: DTZ007 — date-only formats
            return True
        except ValueError:
            continue
    return False


def _issue(column: str, field: str, message: str, severity: str) -> dict:
    return {
        "column": column,
        "field": field,
        "message": message,
        "severity": severity,
    }


# ---------------------------------------------------------------------------
# Deal pipeline/stage resolution (Options-step defaults applied)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StageInfo:
    """A live (non-deleted) stage of a pipeline, for offline resolution."""

    id: str
    name: str
    is_default: bool = False
    position: int = 0


@dataclass(frozen=True)
class PipelineInfo:
    """Workspace pipeline snapshot the endpoint builds for deal validation."""

    id: str
    name: str
    is_default: bool = False
    stages: list[StageInfo] = field(default_factory=list)


def _resolve_deal_pipeline_stage(
    values: dict[str, str],
    columns: dict[str, str],
    defaults: dict[str, str],
    pipelines: list[PipelineInfo],
) -> list[dict]:
    """Mirror deal.import_row's layered pipeline/stage resolution, dry.

    Layering (same order as the import): mapped ``pipeline``/``stage`` column
    value → Options-step default (``defaults['pipeline_id']`` /
    ``defaults['stage_id']``) → workspace default pipeline / the pipeline's
    default (or first) stage.  Errors mirror the exact import failures; a
    mapped name that silently falls through to a default is a warning.
    """
    problems: list[dict] = []
    by_name = {p.name.strip().lower(): p for p in pipelines}
    workspace_default = next((p for p in pipelines if p.is_default), None) or (
        pipelines[0] if pipelines else None
    )

    pipeline: PipelineInfo | None = None
    raw_pname = (values.get("pipeline") or "").strip()
    if raw_pname:
        pipeline = by_name.get(raw_pname.lower())
        if pipeline is None:
            problems.append(
                _issue(
                    columns.get("pipeline", ""),
                    "pipeline",
                    f"pipeline '{raw_pname}' doesn't exist — the default pipeline will be used",
                    "warning",
                )
            )
    if pipeline is None and defaults.get("pipeline_id"):
        want = defaults["pipeline_id"].strip().lower()
        pipeline = next((p for p in pipelines if p.id.lower() == want), None)
    if pipeline is None:
        pipeline = workspace_default
    if pipeline is None:
        problems.append(
            _issue(
                columns.get("pipeline", ""),
                "pipeline",
                "no pipeline available to assign the deal — the row will fail",
                "error",
            )
        )
        return problems

    stage: StageInfo | None = None
    raw_sname = (values.get("stage") or "").strip()
    if raw_sname:
        sname = raw_sname.lower()
        stage = next(
            (s for s in pipeline.stages if s.name.strip().lower() == sname), None
        )
        if stage is None:
            problems.append(
                _issue(
                    columns.get("stage", ""),
                    "stage",
                    f"stage '{raw_sname}' isn't in pipeline '{pipeline.name}' — "
                    "the default stage will be used",
                    "warning",
                )
            )
    if stage is None and defaults.get("stage_id"):
        want = defaults["stage_id"].strip().lower()
        stage = next((s for s in pipeline.stages if s.id.lower() == want), None)
    if stage is None:
        stage = next((s for s in pipeline.stages if s.is_default), None) or (
            min(pipeline.stages, key=lambda s: s.position)
            if pipeline.stages
            else None
        )
    if stage is None:
        problems.append(
            _issue(
                columns.get("stage", ""),
                "stage",
                f"pipeline '{pipeline.name}' has no stages — the row will fail",
                "error",
            )
        )
    return problems


def _required_target_fields(record_type: str, builtin_map: dict[str, str]) -> list[str]:
    """Target field(s) that must be non-empty for a row of *record_type* to import.

    Leads require both name parts — ``lead.service.import_row`` composes
    ``full_name`` from them.
    """
    if record_type == "lead":
        return list(_LEAD_NAME_PARTS)
    return [_REQUIRED_FIELD[record_type]]


def _check_builtin(
    record_type: str, field: str, column: str, raw: str, required_fields: list[str]
) -> dict | None:
    """Return an issue dict for one mapped builtin cell, or None if fine."""
    value = (raw or "").strip()

    if field in required_fields:
        if not value:
            return _issue(column, field, f"{field} is required — the row will fail", "error")
        return None
    if not value:
        return None  # optional fields may be blank

    if field in _EMAIL_FIELDS.get(record_type, set()):
        if not _EMAIL_RE.match(value):
            return _issue(column, field, "doesn't look like a valid email address", "warning")
        return None

    if field in _AMOUNT_FIELDS.get(record_type, set()):
        if parse_amount_to_cents(value) is None:
            return _issue(column, field, "not a number — the value will be ignored", "warning")
        return None

    if field in _INT_FIELDS.get(record_type, set()):
        if parse_int(value) is None:
            return _issue(column, field, "not a whole number — the value will be ignored", "warning")
        return None

    if field in _DATE_FIELDS.get(record_type, set()):
        if not _parses_as_date(value):
            return _issue(column, field, "not a recognised date (use YYYY-MM-DD)", "warning")
        return None

    enum = _ENUM_FIELDS.get(record_type, {}).get(field)
    if enum is not None:
        valid, default, synonyms = enum
        _coerced, recognised = coerce_enum(
            value, valid=valid, default=default, synonyms=synonyms
        )
        if not recognised:
            return _issue(
                column,
                field,
                f"unknown value — '{default}' will be used instead "
                f"(valid: {', '.join(sorted(valid))})",
                "warning",
            )
    return None


def _check_custom(cf_id: str, cf_type: str | None, column: str, raw: str) -> dict | None:
    """Return an issue dict for one mapped custom-field cell, or None."""
    value = (raw or "").strip()
    if not value:
        return None
    field = f"cf:{cf_id}"
    if cf_type == "number":
        if parse_amount_to_cents(value) is None:
            return _issue(column, field, "not a number — the custom field will be flagged on import", "warning")
    elif cf_type == "date":
        if not _parses_as_date(value):
            return _issue(column, field, "not a recognised date (use YYYY-MM-DD)", "warning")
    elif cf_type == "boolean":
        if value.lower() not in _BOOL_VALUES:
            return _issue(column, field, "expected yes/no or true/false", "warning")
    return None


def _lead_dedupe_name(row: dict[str, str], cols: dict[str, str]) -> str:
    """Compose the dedupe name for a lead row, mirroring import_row's priority:

    a mapped ``full_name`` column wins; else compose from mapped
    ``first_name``/``last_name`` columns (empty if neither first_name nor
    last_name is mapped).
    """
    full_name_col = cols.get("full_name")
    if full_name_col:
        return (row.get(full_name_col, "") or "").strip()
    first_col = cols.get("first_name")
    last_col = cols.get("last_name")
    if not first_col and not last_col:
        return ""
    return compose_full_name(
        row.get(first_col, "") if first_col else "",
        row.get(last_col, "") if last_col else "",
    )


def import_dedupe_keys(
    record_type: str,
    rows: Iterable[tuple[int, dict[str, str]]],
    mappings: list[dict[str, str]],
) -> tuple[list[str], list[str]]:
    """Collect the dedupe keys the rows would be matched on, for the bulk
    existing-record lookup.

    Returns (emails, names), both lowercased and de-duplicated.  Mirrors the
    import: a lead row with an email dedupes by email ONLY; the name key is
    collected just for email-less rows.  Accounts always key by name.  Deals
    never dedupe — both lists come back empty.
    """
    if record_type == "deal":
        return [], []
    builtin_map, _custom, _tags = csv_mapping.split_targets(mappings)
    cols = {f: c for c, f in builtin_map.items()}
    email_col = cols.get("email") if record_type == "lead" else None
    name_col = cols.get("name") if record_type == "account" else None

    emails: set[str] = set()
    names: set[str] = set()
    for _line_no, row in rows:
        email = (row.get(email_col, "") if email_col else "").strip().lower()
        if email:
            emails.add(email)
            continue
        if record_type == "lead":
            name = _lead_dedupe_name(row, cols).strip().lower()
        else:
            name = (row.get(name_col, "") if name_col else "").strip().lower()
        if name:
            names.add(name)
    return sorted(emails), sorted(names)


def count_duplicate_rows(
    record_type: str,
    rows: Iterable[tuple[int, dict[str, str]]],
    mappings: list[dict[str, str]],
    *,
    existing_emails: set[str],
    existing_names: set[str],
) -> int:
    """Count the rows the import's dedupe would match to an existing record.

    Mirrors import_row exactly: leads with an email match by email CI (no
    name fallback when the email misses); email-less leads match by
    account-less full name; accounts match by name; deals never dedupe.
    In-file repeats count from the second occurrence on — the first insert
    creates the record the next occurrence would match.
    """
    if record_type == "deal":
        return 0
    builtin_map, _custom, _tags = csv_mapping.split_targets(mappings)
    cols = {f: c for c, f in builtin_map.items()}
    email_col = cols.get("email") if record_type == "lead" else None
    name_col = cols.get("name") if record_type == "account" else None

    seen_emails: set[str] = set()
    seen_names: set[str] = set()
    duplicates = 0
    for _line_no, row in rows:
        email = (row.get(email_col, "") if email_col else "").strip().lower()
        if email:
            if email in existing_emails or email in seen_emails:
                duplicates += 1
            seen_emails.add(email)
            continue
        if record_type == "lead":
            name = _lead_dedupe_name(row, cols).strip().lower()
        else:
            name = (row.get(name_col, "") if name_col else "").strip().lower()
        if name:
            if name in existing_names or name in seen_names:
                duplicates += 1
            seen_names.add(name)
    return duplicates


def validate_rows(
    record_type: str,
    rows: Iterable[tuple[int, dict[str, str]]],
    mappings: list[dict[str, str]],
    cf_types: dict[str, str],
    *,
    defaults: dict[str, str] | None = None,
    pipelines: list[PipelineInfo] | None = None,
    max_issue_rows: int = MAX_ISSUE_ROWS,
) -> dict:
    """Validate every row's MAPPED columns.

    ``rows``
        (line_number, row_dict) pairs — the same numbering the import worker
        and its outcome CSV use, with any user edits/deletions already
        applied by the caller.
    ``cf_types``
        {cf_id: field_type} for the workspace's custom fields, used to type-
        check ``cf:<id>`` targets.
    ``defaults``
        The Options-step per-import defaults (``pipeline_id`` / ``stage_id``
        for deals) — applied in the deal pipeline/stage resolution exactly
        like the import applies them.
    ``pipelines``
        Workspace pipeline snapshot (deals only); when None the
        pipeline/stage resolution is skipped.

    Returns the ImportValidateOut payload as a plain dict.
    """
    builtin_map, custom_map, _tag_cols = csv_mapping.split_targets(mappings)
    defaults = defaults or {}

    required_fields = _required_target_fields(record_type, builtin_map)
    mapped_targets = set(builtin_map.values())
    missing_required = [f for f in required_fields if f not in mapped_targets]

    # Leads need a contact channel. If neither column is mapped every row fails,
    # so report it globally rather than once per row.
    contact_columns = [c for c, f in builtin_map.items() if f in _LEAD_CONTACT_FIELDS]
    lead_needs_contact = record_type == "lead"
    if lead_needs_contact and not contact_columns:
        missing_required.append(_LEAD_CONTACT_LABEL)

    mapped_columns = list(builtin_map.keys()) + list(custom_map.keys())
    # field -> source column, for attributing row-level (pipeline/stage) issues.
    field_columns = {f: c for c, f in builtin_map.items()}

    total = 0
    issue_rows = 0
    issues: list[dict] = []
    truncated = False

    for line_no, row in rows:
        total += 1
        row_issues: list[dict] = []

        for column, field_name in builtin_map.items():
            found = _check_builtin(
                record_type, field_name, column, row.get(column, ""), required_fields
            )
            if found:
                row_issues.append(found)

        for column, cf_id in custom_map.items():
            found = _check_custom(cf_id, cf_types.get(cf_id), column, row.get(column, ""))
            if found:
                row_issues.append(found)

        has_contact = any(row.get(c, "").strip() for c in contact_columns)
        if lead_needs_contact and contact_columns and not has_contact:
            row_issues.append(
                _issue(
                    contact_columns[0],
                    _LEAD_CONTACT_LABEL,
                    "a lead needs an email or a phone — the row will fail",
                    "error",
                )
            )

        if record_type == "deal" and pipelines is not None:
            values = {f: row.get(c, "") for c, f in builtin_map.items()}
            row_issues.extend(
                _resolve_deal_pipeline_stage(values, field_columns, defaults, pipelines)
            )

        if row_issues:
            issue_rows += 1
            if len(issues) < max_issue_rows:
                issues.append(
                    {
                        "row": line_no,
                        "values": {c: row.get(c, "") for c in mapped_columns},
                        "errors": row_issues,
                    }
                )
            else:
                truncated = True

    return {
        "total_rows": total,
        "valid_rows": total - issue_rows,
        "issue_rows": issue_rows,
        "missing_required": missing_required,
        "issues": issues,
        "truncated": truncated,
    }
