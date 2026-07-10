"""Field normalisation for CSV import — phone, URL and tag cells.

Sits in ``core`` alongside ``csv_coerce`` and ``csv_enums`` because the
per-record services apply it on the write path and must not depend on the csvio
module.

Every function here is lossy-averse: when a value cannot be confidently
normalised it is returned unchanged rather than mangled. An import that quietly
rewrites a phone number is worse than one that leaves it alone.
"""

from __future__ import annotations

import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import phonenumbers

__all__ = ["normalize_linkedin_url", "normalize_phone", "region_from_locale", "split_tags"]

_TAG_SEPARATORS = re.compile(r"[,;|]")

# A spreadsheet holds every number as a float, so a phone column exports as
# 2603565735.0. The fraction is an artifact, not a decimal place.
_FLOAT_ARTIFACT_RE = re.compile(r"^([\+\(\d][\d\s\-\(\)]*)\.0+$")

# Query parameters LinkedIn and marketing tools bolt on. Everything else is kept:
# stripping an unknown parameter could break a legitimate deep link.
_TRACKING_KEYS = {
    "trk", "trkinfo", "originalsubdomain", "original_referer", "refid",
    "li_fat_id", "lipi", "licu", "midtoken", "midsig", "eid", "otpToken",
}
_TRACKING_PREFIXES = ("utm_",)


def region_from_locale(locale: str | None) -> str | None:
    """``en-US`` -> ``US``. The region a bare, local-format number belongs to."""
    if not locale or "-" not in locale:
        return None
    region = locale.rsplit("-", 1)[-1].strip().upper()
    return region if len(region) == 2 and region.isalpha() else None


def normalize_phone(raw: str | None, *, region: str | None = None) -> str:
    """Format a phone number as E.164, or return it untouched.

    ``region`` is the workspace's country, used only for numbers written in
    local form (``01712345678``). A number that does not parse, or parses but
    is not a valid number for that region, is left exactly as the user typed
    it — guessing would silently corrupt it. So a Bangladeshi number in a
    US-locale workspace stays raw rather than becoming a bogus +1.
    """
    if raw is None:
        return ""
    text = raw.strip()
    if not text:
        return ""

    # Drop a spreadsheet's trailing .0 before parsing, but fall back to the
    # original if the result is not a real number — never invent a phone.
    artifact = _FLOAT_ARTIFACT_RE.match(text)
    candidate = artifact.group(1) if artifact else text

    # A leading + already carries the country code; a region hint would be ignored.
    hint = None if candidate.startswith("+") else region
    try:
        parsed = phonenumbers.parse(candidate, hint)
    except phonenumbers.NumberParseException:
        return text
    if not phonenumbers.is_valid_number(parsed):
        return text
    return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)


def _is_tracking(key: str) -> bool:
    return key in _TRACKING_KEYS or key.startswith(_TRACKING_PREFIXES)


def normalize_linkedin_url(raw: str | None) -> str:
    """Give a LinkedIn profile a scheme and drop its tracking parameters.

    ``linkedin.com/in/ada?trk=copy`` -> ``https://linkedin.com/in/ada``.
    A value that is not a URL at all is returned unchanged.
    """
    if raw is None:
        return ""
    text = raw.strip()
    if not text:
        return ""
    # A bare handle or free text is not a URL; leave it be.
    if " " in text or "." not in text:
        return text

    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://", text):
        text = f"https://{text}"

    parts = urlsplit(text)
    if not parts.netloc:
        return raw.strip()

    query = parse_qsl(parts.query, keep_blank_values=True)
    kept = [(k, v) for k, v in query if not _is_tracking(k)]
    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path.rstrip("/"), urlencode(kept), "")
    )


def split_tags(raw: str | None) -> list[str]:
    """Split a tag cell on , ; or | — trimmed, de-duplicated, order preserved.

    De-duplication is case-insensitive but the first spelling wins, so
    ``VIP;vip;Priority`` yields ``["VIP", "Priority"]``.
    """
    if not raw:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for chunk in _TAG_SEPARATORS.split(raw):
        name = chunk.strip()
        if not name:
            continue
        key = name.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(name)
    return out
