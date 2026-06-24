"""Column → field mapping helpers for the csvio module — EPIC-18.

Pure utilities. A mapping target is one of:
  * a builtin field name (e.g. ``full_name``)
  * ``cf:<custom_field_id>``  — a custom field value
  * ``tags``                  — a comma/semicolon-separated tag column

``suggest_mappings`` produces default mappings by case-insensitive match of a
CSV column header against the builtin field names (and their common aliases)
plus the custom-field labels. The frontend seeds the wizard with these and the
user confirms/edits before running.
"""

from __future__ import annotations

CF_PREFIX = "cf:"
TAGS_TARGET = "tags"

# Per-record builtin importable fields + accepted header aliases (lowercased).
BUILTIN_FIELDS: dict[str, dict[str, list[str]]] = {
    "lead": {
        "full_name": ["full_name", "name", "fullname"],
        "company_name": ["company_name", "company"],
        "title": ["title", "position"],
        "email": ["email", "e-mail"],
        "phone": ["phone", "telephone", "mobile"],
        "linkedin_url": ["linkedin_url", "linkedin"],
        "status": ["status"],
        "source": ["source"],
        "deal_potential_cents": ["deal_potential", "deal_potential_cents", "potential"],
        "currency": ["currency"],
        "next_action": ["next_action"],
        "notes": ["notes", "note"],
    },
    "account": {
        "name": ["name", "account", "account_name", "company"],
        "region": ["region"],
        "industry": ["industry"],
        "segment": ["segment"],
        "status": ["status"],
        "size_employees": ["size_employees", "employees", "size"],
        "revenue_cents": ["revenue", "revenue_cents", "annual_revenue"],
        "email": ["email", "e-mail"],
        "phone": ["phone", "telephone"],
        "website": ["website", "url", "site"],
        "address": ["address"],
    },
    "deal": {
        "name": ["name", "deal", "deal_name", "title"],
        "amount_cents": ["amount", "amount_cents", "value"],
        "currency": ["currency"],
        "priority": ["priority"],
        "source": ["source"],
        "contact_name": ["contact_name", "contact"],
        "contact_email": ["contact_email"],
        "pipeline": ["pipeline", "pipeline_name"],
        "stage": ["stage", "stage_name"],
        "close_date": ["close_date", "closing_date"],
    },
}


def builtin_field_names(record_type: str) -> set[str]:
    """Return the set of valid builtin target field names for a record type."""
    return set(BUILTIN_FIELDS.get(record_type, {}).keys())


def suggest_mappings(
    record_type: str,
    columns: list[str],
    custom_field_labels: dict[str, str],
) -> list[dict[str, str]]:
    """Suggest {column, target} mappings by case-insensitive header matching.

    ``custom_field_labels`` maps custom_field_id -> label for the record type.
    Unmatched columns get an empty target (the user maps them manually).
    """
    alias_to_field: dict[str, str] = {}
    for field, aliases in BUILTIN_FIELDS.get(record_type, {}).items():
        for alias in aliases:
            alias_to_field[alias] = field

    label_to_cf = {label.strip().lower(): cf_id for cf_id, label in custom_field_labels.items()}

    suggestions: list[dict[str, str]] = []
    for col in columns:
        key = col.strip().lower()
        if key in alias_to_field:
            target = alias_to_field[key]
        elif key in label_to_cf:
            target = f"{CF_PREFIX}{label_to_cf[key]}"
        elif key in {"tag", "tags"}:
            target = TAGS_TARGET
        else:
            target = ""
        suggestions.append({"column": col, "target": target})
    return suggestions


def split_targets(
    mappings: list[dict[str, str]],
) -> tuple[dict[str, str], dict[str, str], list[str]]:
    """Partition mappings into (builtin {column->field}, custom {column->cf_id}, tag columns).

    Unmapped (empty target) columns are ignored.
    """
    builtin: dict[str, str] = {}
    custom: dict[str, str] = {}
    tag_cols: list[str] = []
    for m in mappings:
        col = m.get("column", "")
        target = (m.get("target") or "").strip()
        if not target:
            continue
        if target == TAGS_TARGET:
            tag_cols.append(col)
        elif target.startswith(CF_PREFIX):
            custom[col] = target[len(CF_PREFIX):]
        else:
            builtin[col] = target
    return builtin, custom, tag_cols
