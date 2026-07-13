"""Column → field mapping engine for the csvio module.

A mapping target is one of:
  * a builtin field name (e.g. ``email``)
  * ``cf:<custom_field_id>``  — a custom field value
  * ``tags``                  — a comma/semicolon-separated tag column
  * ``""``                    — ignored

``suggest_mappings`` is a pure function: headers + sample rows in, proposals out.
Every proposal carries a confidence, because a wrong silent mapping is worse than
an unmapped column — the wizard asks the user to confirm anything below ``high``.

Phase 1 — header matching, on the normalised header:
  ``exact``   the header equals an alias
  ``high``    the header contains an alias as a whole word ("work email")
  ``medium``  the header is a near-miss for an alias ("emial", "phnoe")

Phase 2 — content matching, for columns Phase 1 left alone (and for every column
in a headerless file). Always ``low``: the header said nothing, so the values are
the only evidence and the user should confirm.

Synonyms and vocabularies live in ``field_config`` — this module holds no literal
field names.
"""

from __future__ import annotations

import re

from app.modules.csvio.field_config import (
    BUILTIN_FIELDS,
    CF_PREFIX,
    CURRENCY_CODES,
    FUZZY_STOPWORDS,
    GEO_VOCAB,
    SOURCE_VOCAB,
    STATUS_VOCAB,
    TAG_ALIASES,
    TAGS_TARGET,
)

__all__ = [
    "BUILTIN_FIELDS",
    "CF_PREFIX",
    "TAGS_TARGET",
    "Confidence",
    "normalize_header",
    "split_targets",
    "suggest_mappings",
]


class Confidence:
    """Ordered confidence tiers. ``high`` and above may be applied silently."""

    EXACT = "exact"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    UNMAPPED = "unmapped"


_RANK = {
    Confidence.EXACT: 4,
    Confidence.HIGH: 3,
    Confidence.MEDIUM: 2,
    Confidence.LOW: 1,
    Confidence.UNMAPPED: 0,
}

# A near-miss must be this similar to count as a typo rather than a new word.
_FUZZY_THRESHOLD = 0.85
# Below this length a typo is indistinguishable from a different short word.
_FUZZY_MIN_LEN = 4


# ---------------------------------------------------------------------------
# Header normalisation
# ---------------------------------------------------------------------------

# Zero-width joiners/marks and the BOM. Built from code points so no invisible
# characters live in this source file.
_ZERO_WIDTH_CHARS = "".join(chr(c) for c in (0x200B, 0x200C, 0x200D, 0x200E, 0x200F, 0xFEFF))
_ZERO_WIDTH_RE = re.compile(f"[{_ZERO_WIDTH_CHARS}]")
_PARENTHETICAL_RE = re.compile(r"\([^)]*\)")
_SEPARATOR_RE = re.compile(r"[_\-./\\]+")
_EDGE_NOISE_RE = re.compile(r"^[\s'\"*:#]+|[\s'\"*:#]+$")
_WHITESPACE_RE = re.compile(r"\s+")


def normalize_header(raw: str) -> str:
    """Collapse a spreadsheet header to a comparable key.

    ``"First_Name*"``, ``"FIRST-NAME"``, ``"first.name"`` and
    ``"First Name (required)"`` all become ``"first name"``.
    """
    s = _ZERO_WIDTH_RE.sub("", raw or "")
    s = s.lower()
    s = _PARENTHETICAL_RE.sub(" ", s)
    s = _SEPARATOR_RE.sub(" ", s)
    s = _WHITESPACE_RE.sub(" ", s).strip()
    return _EDGE_NOISE_RE.sub("", s)


# ---------------------------------------------------------------------------
# Fuzzy matching — Jaro-Winkler
# ---------------------------------------------------------------------------


def _jaro(s1: str, s2: str) -> float:
    if s1 == s2:
        return 1.0
    len1, len2 = len(s1), len(s2)
    if not len1 or not len2:
        return 0.0

    reach = max(len1, len2) // 2 - 1
    if reach < 0:
        reach = 0

    s1_matched = [False] * len1
    s2_matched = [False] * len2
    matches = 0

    for i, ch in enumerate(s1):
        for j in range(max(0, i - reach), min(len2, i + reach + 1)):
            if not s2_matched[j] and s2[j] == ch:
                s1_matched[i] = s2_matched[j] = True
                matches += 1
                break

    if not matches:
        return 0.0

    # Half the number of matched characters that are out of order.
    transpositions = 0
    k = 0
    for i in range(len1):
        if not s1_matched[i]:
            continue
        while not s2_matched[k]:
            k += 1
        if s1[i] != s2[k]:
            transpositions += 1
        k += 1
    transpositions //= 2

    return (matches / len1 + matches / len2 + (matches - transpositions) / matches) / 3


def _jaro_winkler(s1: str, s2: str, prefix_weight: float = 0.1) -> float:
    """Jaro similarity, boosted for a shared prefix.

    Chosen over plain Levenshtein because it scores transpositions kindly:
    ``emial`` vs ``email`` is one swap, which Levenshtein charges as two edits.
    """
    score = _jaro(s1, s2)
    if score <= 0.7:
        return score
    prefix = 0
    for a, b in zip(s1, s2, strict=False):
        if a != b or prefix == 4:
            break
        prefix += 1
    return score + prefix * prefix_weight * (1 - score)


# ---------------------------------------------------------------------------
# Phase 1 — header matching
# ---------------------------------------------------------------------------


def _alias_index(record_type: str) -> list[tuple[str, str]]:
    """(field, normalised alias) pairs, longest alias first."""
    pairs = [
        (field, normalize_header(alias))
        for field, aliases in BUILTIN_FIELDS.get(record_type, {}).items()
        for alias in aliases
    ]
    pairs.sort(key=lambda p: len(p[1]), reverse=True)
    return pairs


def _contains_rank(header: str, alias: str) -> int | None:
    """Score a trailing whole-word alias, or None.

    A header reads ``<qualifier> <field>``: ``work email``, ``company phone``,
    ``primary phone number``. So the alias must sit at the END, as a whole word.

    Anchoring there is what stops ``last counted`` from becoming a last name via
    the bare alias ``last``, and what makes ``company phone`` a phone rather than
    letting the longer ``company`` claim it for the company name. The score is
    the alias length, so the most specific trailing match wins.
    """
    if not header.endswith(alias):
        return None
    if len(header) > len(alias) and header[-len(alias) - 1] != " ":
        return None  # a suffix, not a whole word: "workemail"
    return len(alias)


def _match_header(
    header: str, aliases: list[tuple[str, str]]
) -> tuple[str, str] | None:
    """Return (field, confidence) for a header, or None."""
    if not header:
        return None

    for field, alias in aliases:
        if header == alias:
            return (field, Confidence.EXACT)

    best_contains: tuple[int, str] | None = None
    for field, alias in aliases:
        rank = _contains_rank(header, alias)
        if rank and (best_contains is None or rank > best_contains[0]):
            best_contains = (rank, field)
    if best_contains:
        return (best_contains[1], Confidence.HIGH)

    if len(header) >= _FUZZY_MIN_LEN and header not in FUZZY_STOPWORDS:
        best_fuzzy: tuple[float, str] | None = None
        for field, alias in aliases:
            if len(alias) < _FUZZY_MIN_LEN:
                continue
            score = _fuzzy_score(header, alias)
            if score >= _FUZZY_THRESHOLD and (best_fuzzy is None or score > best_fuzzy[0]):
                best_fuzzy = (score, field)
        if best_fuzzy:
            return (best_fuzzy[1], Confidence.MEDIUM)

    return None


def _fuzzy_score(header: str, alias: str) -> float:
    """Similarity of a header to an alias, word by word.

    Comparing the strings whole is too generous: Jaro-Winkler rewards a shared
    prefix, so ``last counted`` scores 0.87 against ``last name`` on the strength
    of ``last`` alone, and ``first seen`` scores 0.90 against ``first name``.
    Neither is a typo — one word was replaced by a different word.

    A typo perturbs characters inside a word, so require the same number of
    words and every word to be a near-miss for its counterpart.
    """
    header_words = header.split()
    alias_words = alias.split()
    if len(header_words) != len(alias_words):
        return 0.0

    scores = [_jaro_winkler(h, a) for h, a in zip(header_words, alias_words, strict=True)]
    if min(scores) < _FUZZY_THRESHOLD:
        return 0.0
    return sum(scores) / len(scores)


# ---------------------------------------------------------------------------
# Phase 2 — content matching
# ---------------------------------------------------------------------------

_EMAIL_RE = re.compile(r"^[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}$")
# Phone: 7-15 actual digits, optional formatting chars. Excludes ZIP+4 (12345-6789).
# A leading "(" is allowed: (555) 123-4567 was rejected outright before.
_PHONE_RAW_RE = re.compile(r"^[\+\(\d][\d\s\-\(\)\.]{5,17}\d$")
_ZIP4_RE = re.compile(r"^\d{5}-\d{4}$")
_LINKEDIN_RE = re.compile(r"linkedin\.com", re.IGNORECASE)
_HTTP_RE = re.compile(r"^https?://", re.IGNORECASE)
# Amount: 1,200.50 / 1.500,00 / 2000.50 / $1200 — but not a dotted date like
# 12.05.2024, which the looser "digits, dots and commas" form would swallow.
_AMOUNT_RE = re.compile(
    r"^[\$€£¥₹৳]?(?:\d{1,3}(?:[.,]\d{3})*(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?)$"
)
_DATE_RE = re.compile(r"^\d{1,4}[-/]\d{1,2}[-/]\d{1,4}$")
_NAME_TOKEN_RE = re.compile(r"^[A-Za-z][A-Za-z\-'\.]*$")


# A spreadsheet stores every number as a float, so a phone column exports as
# 2603565735.0. The fraction is an artifact, not a decimal place.
_FLOAT_ARTIFACT_RE = re.compile(r"^(.*?)\.0+$")
# A fraction with a non-zero digit is a real decimal — money, not a phone.
_REAL_DECIMAL_RE = re.compile(r"\.\d*[1-9]")

# A bare run of digits is ambiguous: 2500000 could be an amount. Formatting
# characters (+, spaces, dashes, parens) mark it as a phone, so fewer digits are
# needed to be sure.
_BARE_PHONE_MIN_DIGITS = 9
_FORMATTED_PHONE_MIN_DIGITS = 7


def _strip_float_artifact(v: str) -> str:
    """``2603565735.0`` -> ``2603565735``; ``1500.50`` unchanged."""
    match = _FLOAT_ARTIFACT_RE.match(v)
    return match.group(1) if match else v


def _is_phone(v: str) -> bool:
    if _ZIP4_RE.match(v):
        return False
    # 2026-01-14 is digits and dashes, and has eight of them. It is a date.
    if _DATE_RE.match(v):
        return False

    core = _strip_float_artifact(v)
    # 1500.50 is money. 21222.00 is money too — its seven "digits" only reach
    # seven by counting the decimal zeros, which is how it once read as a phone.
    #
    # Any surviving dot is treated as a decimal point, so 555.123.4567 is not
    # auto-detected. It is indistinguishable from the EU thousands form
    # 12.345.678, and reading an amount as a phone is the worse mistake.
    if _REAL_DECIMAL_RE.search(core) or "." in core:
        return False
    if not _PHONE_RAW_RE.match(core):
        return False

    digits = sum(c.isdigit() for c in core)
    minimum = _BARE_PHONE_MIN_DIGITS if core.isdigit() else _FORMATTED_PHONE_MIN_DIGITS
    return digits >= minimum


def _match_rate(series, predicate) -> float:
    """Fraction of non-empty values that satisfy predicate."""
    vals = [v for v in series if v and v.strip()]
    if not vals:
        return 0.0
    return sum(1 for v in vals if predicate(v.strip())) / len(vals)


def _is_name_token(v: str) -> bool:
    """A single alphabetic word — no digits, no spaces."""
    return bool(_NAME_TOKEN_RE.match(v))


def _looks_like_name_column(col_values: list[str]) -> bool:
    """Column of single alphabetic words long enough to not be codes."""
    vals = [v.strip() for v in col_values if v and v.strip()]
    if not vals:
        return False
    if _match_rate(vals, _is_name_token) <= 0.8:
        return False
    if _match_rate(vals, lambda v: v.lower() in GEO_VOCAB) > 0.4:
        return False
    return sum(len(v) for v in vals) / len(vals) >= 3


def _infer_field(record_type: str, col_values: list[str], *, allow_weak: bool) -> str:
    """Infer the most likely CRM field for this column from its data values.

    ``allow_weak`` opens up the patterns that are merely suggestive rather than
    self-identifying — an amount, a date, a low-cardinality vocabulary, a long
    text. Those are only worth guessing at when there is no header to go on:
    otherwise a warehouse export's ``qty_on_hand`` becomes Deal Potential
    because it happens to hold numbers.
    """
    vals = [v.strip() for v in col_values if v and v.strip()]
    if not vals:
        return ""

    total = len(vals)
    fields = BUILTIN_FIELDS.get(record_type, {})

    if _match_rate(vals, lambda v: bool(_EMAIL_RE.match(v))) > 0.45:
        return "email" if "email" in fields else ""

    if _match_rate(vals, lambda v: bool(_LINKEDIN_RE.search(v))) > 0.3:
        return "linkedin_url" if "linkedin_url" in fields else ""

    # A generic URL is never a LinkedIn profile; only accounts have a home for it.
    if _match_rate(vals, lambda v: bool(_HTTP_RE.match(v))) > 0.4:
        return "website" if "website" in fields else ""

    phone_rate = _match_rate(vals, _is_phone)
    avg_len = sum(len(v) for v in vals) / total
    if phone_rate > 0.5 and avg_len > 6:
        return "phone" if "phone" in fields else ""

    # ISO 4217 currency codes. Matching "any three capitals" would claim a
    # country column (USA, GBR) as a currency.
    if _match_rate(vals, lambda v: v.upper() in CURRENCY_CODES) > 0.7:
        return "currency" if "currency" in fields else ""

    # Everything below is suggestive rather than self-identifying.
    if not allow_weak:
        return ""

    def _is_amount(v: str) -> bool:
        clean = v.replace(",", "")
        if not _AMOUNT_RE.match(clean):
            return False
        digits = sum(c.isdigit() for c in clean)
        return 0 < digits <= 12  # phone numbers have 7-15 digits

    if _match_rate(vals, _is_amount) > 0.5:
        for candidate in ("deal_potential_cents", "amount_cents", "revenue_cents"):
            if candidate in fields:
                return candidate
        return ""

    if _match_rate(vals, lambda v: bool(_DATE_RE.match(v))) > 0.5:
        return "close_date" if "close_date" in fields else ""

    # Low cardinality alone means nothing — the values must also be recognised,
    # or any small set of repeated labels would read as a status.
    unique_lower = {v.lower() for v in vals}
    distinct = max(len(unique_lower), 1)

    if len(unique_lower) <= 8 and len(unique_lower & STATUS_VOCAB) / distinct > 0.4:
        return "status" if "status" in fields else ""

    if len(unique_lower) <= 12 and len(unique_lower & SOURCE_VOCAB) / distinct > 0.4:
        return "source" if "source" in fields else ""

    # A single combined name column. Leads split names, so only accounts and
    # deals have somewhere to put it.
    has_space = sum(1 for v in vals if " " in v and not any(c.isdigit() for c in v))
    if has_space / total > 0.5 and "name" in fields:
        return "name"

    if avg_len > 40 and "notes" in fields:
        return "notes"

    return ""


def _infer_name_pair(
    proposals: list[dict],
    sample_rows: list[dict[str, str]],
    claimed: set[str],
    demoted: set[int] | None = None,
) -> None:
    """Map the first adjacent pair of name-like columns to first_name + last_name.

    Header aliases cannot help a sheet with no header row, and in isolation a
    first-name column is indistinguishable from a last-name one — only their
    adjacency and order tell them apart. Skipped once a name field is claimed.
    """
    if claimed & {"first_name", "last_name"}:
        return
    skip = demoted or set()
    for index, (left, right) in enumerate(zip(proposals, proposals[1:], strict=False)):
        if left["target"] or right["target"]:
            continue
        if index in skip or index + 1 in skip:
            continue
        left_vals = [row.get(left["column"], "") for row in sample_rows]
        right_vals = [row.get(right["column"], "") for row in sample_rows]
        if _looks_like_name_column(left_vals) and _looks_like_name_column(right_vals):
            left["target"], left["confidence"] = "first_name", Confidence.LOW
            right["target"], right["confidence"] = "last_name", Confidence.LOW
            claimed.update({"first_name", "last_name"})
            return


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def suggest_mappings(
    record_type: str,
    columns: list[str],
    custom_field_labels: dict[str, str],
    sample_rows: list[dict[str, str]] | None = None,
    *,
    no_header: bool = False,
) -> list[dict[str, str]]:
    """Propose a target and a confidence for each source column.

    Returns ``[{"column", "target", "confidence"}]`` in the order the columns
    were given. An unmapped column has ``target == ""`` and confidence
    ``unmapped`` — it is never silently dropped.

    ``no_header`` says the column labels are synthetic (A, B, C …), so the cell
    values are the only evidence there is and the weaker content patterns are
    worth guessing at.
    """
    aliases = _alias_index(record_type)
    tag_aliases = {normalize_header(a) for a in TAG_ALIASES}
    label_to_cf = {
        normalize_header(label): cf_id for cf_id, label in custom_field_labels.items()
    }

    proposals: list[dict] = [
        {"column": col, "target": "", "confidence": Confidence.UNMAPPED}
        for col in columns
    ]

    # Phase 1 — header. Collect every candidate first; resolve clashes after,
    # so a weaker column cannot claim a field a stronger one wants.
    for proposal in proposals:
        header = normalize_header(proposal["column"])
        if not header:
            continue

        if header in tag_aliases:
            proposal["target"] = TAGS_TARGET
            proposal["confidence"] = Confidence.EXACT
            continue

        if header in label_to_cf:
            proposal["target"] = f"{CF_PREFIX}{label_to_cf[header]}"
            proposal["confidence"] = Confidence.EXACT
            continue

        hit = _match_header(header, aliases)
        if hit:
            proposal["target"], proposal["confidence"] = hit

    demoted = _resolve_conflicts(proposals)

    claimed = {
        p["target"]
        for p in proposals
        if p["target"] and p["target"] != TAGS_TARGET
    }

    # Phase 2 — content, for whatever Phase 1 left alone.
    if sample_rows:
        for index, proposal in enumerate(proposals):
            if proposal["target"]:
                continue
            # A column that lost a conflict already told us what it is. A second
            # "Phone" column holds phone numbers, and 555 looks like money —
            # inferring from its values would suggest something plainly wrong.
            if index in demoted:
                continue
            col_values = [row.get(proposal["column"], "") for row in sample_rows]
            inferred = _infer_field(record_type, col_values, allow_weak=no_header)
            if inferred and inferred not in claimed:
                proposal["target"] = inferred
                proposal["confidence"] = Confidence.LOW
                claimed.add(inferred)

        if record_type == "lead":
            _infer_name_pair(proposals, sample_rows, claimed, demoted)

    return proposals


def _resolve_conflicts(proposals: list[dict]) -> set[int]:
    """Keep the best claim on each target; demote the rest to unmapped.

    Duplicate headers and loose containment hits both let two columns claim one
    field. The stronger confidence wins; on a tie the leftmost column does, since
    exports put the canonical column first. Losers are surfaced as unmapped
    rather than dropped, so the user sees the clash in the review UI.

    ``tags`` is exempt: several columns may feed it.

    Returns the indices of the demoted columns, which the content pass must
    leave alone — their header already said what they hold.
    """
    best: dict[str, int] = {}
    demoted: set[int] = set()

    def _demote(index: int) -> None:
        proposals[index]["target"] = ""
        proposals[index]["confidence"] = Confidence.UNMAPPED
        demoted.add(index)

    for index, proposal in enumerate(proposals):
        target = proposal["target"]
        if not target or target == TAGS_TARGET:
            continue
        incumbent = best.get(target)
        if incumbent is None:
            best[target] = index
            continue
        if _RANK[proposal["confidence"]] > _RANK[proposals[incumbent]["confidence"]]:
            _demote(incumbent)
            best[target] = index
        else:
            _demote(index)
    return demoted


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
