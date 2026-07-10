"""Column → field mapping helpers for the csvio module — EPIC-18.

A mapping target is one of:
  * a builtin field name (e.g. ``full_name``)
  * ``cf:<custom_field_id>``  — a custom field value
  * ``tags``                  — a comma/semicolon-separated tag column

``suggest_mappings`` produces default mappings by:
  1. Case-insensitive alias matching of the column header.
  2. Pandas-based data-content inference for unmatched columns (detects
     email addresses, phone numbers, full names, URLs, amounts, etc. from
     the actual cell values regardless of the header label).
"""

from __future__ import annotations

import re

CF_PREFIX = "cf:"
TAGS_TARGET = "tags"

# Per-record builtin importable fields + accepted header aliases (lowercased).
BUILTIN_FIELDS: dict[str, dict[str, list[str]]] = {
    "lead": {
        "full_name": ["full_name", "name", "fullname", "full name", "lead name", "contact name", "contact"],
        "first_name": ["first_name", "first name", "given name", "first"],
        "last_name": ["last_name", "last name", "surname", "family name", "last"],
        "company_name": ["company_name", "company", "organization", "org", "account", "account name"],
        "title": ["title", "position", "job title", "role"],
        "email": ["email", "e-mail", "email address"],
        "phone": ["phone", "telephone", "mobile", "cell", "phone number", "tel"],
        "linkedin_url": ["linkedin_url", "linkedin", "linkedin profile", "linkedin url"],
        "status": ["status", "lead status"],
        "source": ["source", "lead source"],
        "deal_potential_cents": ["deal_potential", "deal_potential_cents", "potential", "value", "deal value"],
        "currency": ["currency"],
        "next_action": ["next_action", "next action", "follow up", "follow-up"],
        "notes": ["notes", "note", "comment", "comments", "description", "remarks"],
    },
    "account": {
        "name": ["name", "account", "account_name", "company", "organization"],
        "region": ["region", "territory"],
        "industry": ["industry", "sector", "vertical"],
        "segment": ["segment"],
        "status": ["status", "account status"],
        "size_employees": ["size_employees", "employees", "size", "headcount", "employee count"],
        "revenue_cents": ["revenue", "revenue_cents", "annual_revenue", "arr", "mrr"],
        "email": ["email", "e-mail", "email address"],
        "phone": ["phone", "telephone", "phone number"],
        "website": ["website", "url", "site", "web", "homepage"],
        "address": ["address", "street", "location"],
    },
    "deal": {
        "name": ["name", "deal", "deal_name", "title", "opportunity", "deal name"],
        "amount_cents": ["amount", "amount_cents", "value", "deal value", "deal amount"],
        "currency": ["currency"],
        "priority": ["priority"],
        "source": ["source", "lead source", "deal source"],
        "contact_name": ["contact_name", "contact", "contact person"],
        "contact_email": ["contact_email", "contact e-mail"],
        "pipeline": ["pipeline", "pipeline_name", "pipeline name"],
        "stage": ["stage", "stage_name", "deal stage", "status"],
        "close_date": ["close_date", "closing_date", "close date", "expected close", "close"],
    },
}

# ----- pattern constants -----
_EMAIL_RE = re.compile(r'^[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}$')
# Phone: 7-15 actual digits, optional formatting chars. Excludes ZIP+4 (12345-6789).
_PHONE_RAW_RE = re.compile(r'^[\+\d][\d\s\-\(\)\.]{5,17}[\d]$')
_ZIP4_RE = re.compile(r'^\d{5}-\d{4}$')
_LINKEDIN_RE = re.compile(r'linkedin\.com', re.IGNORECASE)
_HTTP_RE = re.compile(r'^https?://', re.IGNORECASE)
_AMOUNT_RE = re.compile(r'^[\$€£¥₹]?[\d,]+(\.\d{1,2})?$')
_DATE_RE = re.compile(r'^\d{1,4}[-/]\d{1,2}[-/]\d{1,4}$')


def _is_phone(v: str) -> bool:
    if _ZIP4_RE.match(v):
        return False
    if not _PHONE_RAW_RE.match(v):
        return False
    # Must have at least 7 actual digit characters (separates from ZIP and IDs).
    return sum(c.isdigit() for c in v) >= 7

# Known status / source vocabularies (lowercased)
_STATUS_VOCAB = {'hot', 'warm', 'cold', 'natural', 'new', 'qualified', 'unqualified',
                 'contacted', 'lost', 'won', 'open', 'closed', 'active', 'inactive'}
_SOURCE_VOCAB = {'website', 'linkedin', 'referral', 'event', 'cold call', 'email',
                 'social media', 'conference', 'trade show', 'organic', 'paid',
                 'google', 'facebook', 'twitter', 'instagram', 'youtube', 'other'}


_NAME_TOKEN_RE = re.compile(r"^[A-Za-z][A-Za-z\-'\.]*$")

# Single-word places that pass the name-token test. Leads have no city/state
# field, so an address block's columns stay unmapped and would otherwise look
# exactly like a first/last pair. Multi-word places ("New York") already fail
# the single-token test, so only one-word names need listing.
_GEO_VOCAB = {
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado",
    "connecticut", "delaware", "florida", "georgia", "hawaii", "idaho",
    "illinois", "indiana", "iowa", "kansas", "kentucky", "louisiana", "maine",
    "maryland", "massachusetts", "michigan", "minnesota", "mississippi",
    "missouri", "montana", "nebraska", "nevada", "ohio", "oklahoma", "oregon",
    "pennsylvania", "tennessee", "texas", "utah", "vermont", "virginia",
    "washington", "wisconsin", "wyoming",
    "usa", "us", "uk", "england", "scotland", "wales", "ireland", "canada",
    "mexico", "brazil", "france", "germany", "spain", "italy", "portugal",
    "netherlands", "belgium", "sweden", "norway", "denmark", "finland",
    "poland", "china", "japan", "korea", "india", "pakistan", "bangladesh",
    "australia", "singapore", "malaysia", "indonesia", "philippines",
}


def _is_name_token(v: str) -> bool:
    """A single alphabetic word — no digits, no spaces."""
    return bool(_NAME_TOKEN_RE.match(v))


def _looks_like_name_column(col_values: list[str]) -> bool:
    """Column of single alphabetic words that are long enough to not be codes.

    The length floor keeps US state / country codes (``IN``, ``WA``, ``US``) out,
    since those also pass the single-word alphabetic test; ``_GEO_VOCAB`` keeps
    out the spelled-out ones.
    """
    vals = [v.strip() for v in col_values if v and v.strip()]
    if not vals:
        return False
    if _match_rate(vals, _is_name_token) <= 0.8:
        return False
    if _match_rate(vals, lambda v: v.lower() in _GEO_VOCAB) > 0.4:
        return False
    return sum(len(v) for v in vals) / len(vals) >= 3


def _infer_name_pair(
    suggestions: list[dict[str, str]], sample_rows: list[dict[str, str]], claimed: set[str]
) -> None:
    """Map the first adjacent pair of name-like columns to first_name + last_name.

    Header aliases cannot help a sheet with no header row, and in isolation a
    first-name column is indistinguishable from a last-name one — only their
    adjacency and order tell them apart. Skipped once any name field is claimed.
    """
    if claimed & {"first_name", "last_name", "full_name"}:
        return
    for left, right in zip(suggestions, suggestions[1:]):
        if left["target"] or right["target"]:
            continue
        left_vals = [row.get(left["column"], "") for row in sample_rows]
        right_vals = [row.get(right["column"], "") for row in sample_rows]
        if _looks_like_name_column(left_vals) and _looks_like_name_column(right_vals):
            left["target"] = "first_name"
            right["target"] = "last_name"
            claimed.update({"first_name", "last_name"})
            return


def _match_rate(series, predicate) -> float:
    """Fraction of non-empty values that satisfy predicate."""
    vals = [v for v in series if v and v.strip()]
    if not vals:
        return 0.0
    return sum(1 for v in vals if predicate(v.strip())) / len(vals)


def _infer_field(record_type: str, col_values: list[str]) -> str:
    """Infer the most likely CRM field for this column from its data values."""
    vals = [v.strip() for v in col_values if v and v.strip()]
    if not vals:
        return ""

    total = len(vals)

    # Email
    if _match_rate(vals, lambda v: bool(_EMAIL_RE.match(v))) > 0.45:
        return "email"

    # LinkedIn URL
    if _match_rate(vals, lambda v: bool(_LINKEDIN_RE.search(v))) > 0.3:
        return "linkedin_url" if record_type == "lead" else ""

    # Generic URL → website (accounts/deals) or linkedin fallback
    if _match_rate(vals, lambda v: bool(_HTTP_RE.match(v))) > 0.4:
        if record_type == "account":
            return "website"
        return ""

    # Phone — must pass zip/short-ID exclusion
    phone_rate = _match_rate(vals, _is_phone)
    avg_len = sum(len(v) for v in vals) / total
    if phone_rate > 0.5 and avg_len > 6:
        return "phone" if "phone" in BUILTIN_FIELDS.get(record_type, {}) else ""

    # Amount / currency — exclude long pure-digit strings that look like phone numbers
    def _is_amount(v: str) -> bool:
        clean = v.replace(",", "")
        if not _AMOUNT_RE.match(clean):
            return False
        digits = sum(c.isdigit() for c in clean)
        return digits <= 12  # phone numbers have 7-15 digits; amounts rarely exceed 12 digits
    if _match_rate(vals, _is_amount) > 0.5:
        if record_type == "lead":
            return "deal_potential_cents"
        if record_type == "deal":
            return "amount_cents"
        if record_type == "account":
            return "revenue_cents"

    # Date
    if _match_rate(vals, lambda v: bool(_DATE_RE.match(v))) > 0.5:
        if record_type == "deal":
            return "close_date"
        return ""

    # Status (small enum from known vocab)
    unique_lower = {v.lower() for v in vals}
    if len(unique_lower) <= 8 and len(unique_lower & _STATUS_VOCAB) / max(len(unique_lower), 1) > 0.4:
        return "status"

    # Source
    if len(unique_lower) <= 12 and len(unique_lower & _SOURCE_VOCAB) / max(len(unique_lower), 1) > 0.4:
        return "source"

    # Full name — most values have exactly one space and no digits
    has_space = sum(1 for v in vals if " " in v and not any(c.isdigit() for c in v))
    if has_space / total > 0.5:
        if record_type in ("lead",):
            return "full_name"
        if record_type in ("account", "deal"):
            return "name"

    # Long text → notes
    if avg_len > 40 and record_type == "lead":
        return "notes"

    return ""


def suggest_mappings(
    record_type: str,
    columns: list[str],
    custom_field_labels: dict[str, str],
    sample_rows: list[dict[str, str]] | None = None,
) -> list[dict[str, str]]:
    """Suggest {column, target} mappings.

    Pass 1 — case-insensitive alias match on the column header.
    Pass 2 — pandas-style data-content inference for still-unmatched columns.
    Pass 3 — custom-field label match.

    ``sample_rows`` is the list of sample dicts returned by the parser; it drives
    the data-content inference in pass 2.
    """
    alias_to_field: dict[str, str] = {}
    for field, aliases in BUILTIN_FIELDS.get(record_type, {}).items():
        for alias in aliases:
            alias_to_field[alias.lower()] = field

    label_to_cf = {label.strip().lower(): cf_id for cf_id, label in custom_field_labels.items()}

    # Track already-claimed targets so we don't map two columns to the same field.
    claimed: set[str] = set()

    suggestions: list[dict[str, str]] = []
    for col in columns:
        key = col.strip().lower()

        # Pass 1 — header alias match
        if key in alias_to_field:
            target = alias_to_field[key]
        elif key in {"tag", "tags"}:
            target = TAGS_TARGET
        elif key in label_to_cf:
            target = f"{CF_PREFIX}{label_to_cf[key]}"
        else:
            target = ""

        suggestions.append({"column": col, "target": target, "_pass": 1 if target else 0})
        if target and not target.startswith(CF_PREFIX) and target != TAGS_TARGET:
            claimed.add(target)

    # Pass 2 — data-content inference for still-unmatched columns
    if sample_rows:
        for entry in suggestions:
            if entry["target"]:
                continue
            col = entry["column"]
            col_values = [row.get(col, "") for row in sample_rows]
            inferred = _infer_field(record_type, col_values)
            if inferred and inferred not in claimed:
                entry["target"] = inferred
                claimed.add(inferred)

    # Pass 2b — adjacent first_name + last_name columns. Runs after pass 2 so it
    # only considers columns nothing else claimed.
    if sample_rows and record_type == "lead":
        _infer_name_pair(suggestions, sample_rows, claimed)

    # Strip internal helper key
    return [{"column": e["column"], "target": e["target"]} for e in suggestions]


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
