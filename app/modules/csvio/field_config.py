"""Import mapping configuration — synonyms and vocabularies, no engine logic.

Everything here is data. The matching algorithm lives in ``mapping.py`` and must
stay free of literal field names so this file can be extended without touching it.

Aliases are written in a readable form (``e-mail``, ``follow-up``, ``phone no.``)
and normalised on load by ``mapping.normalize_header``, so ``first_name``,
``First-Name*`` and ``first.name`` all collapse to the same key. There is no need
to list punctuation variants.
"""

from __future__ import annotations

CF_PREFIX = "cf:"
TAGS_TARGET = "tags"

# A tag column may be mapped from several source columns, unlike builtin fields.
TAG_ALIASES = [
    "tags", "tag", "labels", "label", "categories", "category", "segments",
    "keywords", "groups",
]

# Per-record builtin importable fields -> accepted header aliases.
#
# Ordering matters only for readability; the engine scores candidates rather
# than taking the first hit. Aliases are matched exactly, as a whole-word
# substring, and fuzzily — so keep them specific enough that a substring hit is
# not misleading (``value`` is fine, ``v`` would not be).
BUILTIN_FIELDS: dict[str, dict[str, list[str]]] = {
    "lead": {
        # full_name is a derived column and deliberately not importable.
        "first_name": [
            "first_name", "firstname", "first name", "fname", "first",
            "given name", "forename", "contact first name",
        ],
        "last_name": [
            "last_name", "lastname", "last name", "lname", "last", "surname",
            "family name", "second name",
        ],
        "company_name": [
            "company_name", "company", "company name", "organization",
            "organisation", "org", "business", "business name", "employer",
            "account", "account name", "firm",
        ],
        "title": [
            "job title", "title", "position", "role", "designation",
            "job role", "occupation", "job position",
        ],
        "email": [
            "email", "e-mail", "email address", "mail", "work email",
            "personal email", "contact email", "email id",
        ],
        "phone": [
            "phone", "phone number", "mobile", "mobile number", "cell",
            "cell phone", "telephone", "tel", "contact number", "whatsapp",
            "phone no.", "mob",
        ],
        "linkedin_url": [
            "linkedin", "linkedin url", "linkedin profile", "linkedin link",
            "li url", "li profile", "linkedin id",
        ],
        # "state" is deliberately NOT a status synonym: address exports carry a
        # State column, and it would claim status with `exact` confidence.
        "status": ["status", "lead status", "lead stage", "stage"],
        "source": [
            "source", "lead source", "channel", "origin", "referral source",
            "how found", "acquisition source", "utm source",
        ],
        "deal_potential_cents": [
            "deal potential", "deal_potential", "deal value", "deal size",
            "value", "amount", "budget", "potential", "opportunity value",
            "revenue", "expected revenue", "deal amount", "est value",
        ],
        "currency": ["currency", "currency code", "ccy", "deal currency"],
        "next_action": [
            "next action", "next step", "next steps", "follow-up", "followup",
            "action", "todo", "task", "next task", "reminder",
        ],
        "notes": [
            "notes", "note", "comments", "comment", "description", "remarks",
            "details", "additional info", "memo", "about",
        ],
    },
    "account": {
        "name": ["name", "account", "account_name", "company", "organization"],
        "region": ["region", "territory"],
        "industry": ["industry", "sector", "vertical"],
        "segment": ["segment"],
        "status": ["status", "account status"],
        "size_employees": [
            "size_employees", "employees", "size", "headcount", "employee count",
        ],
        "revenue_cents": ["revenue", "revenue_cents", "annual_revenue", "arr", "mrr"],
        "email": ["email", "e-mail", "email address"],
        "phone": ["phone", "telephone", "mobile", "phone number"],
        "website": ["website", "site", "url", "web"],
        "address": ["address", "street", "location"],
    },
    "deal": {
        "name": ["name", "deal", "deal_name", "title", "opportunity"],
        "amount_cents": ["amount", "value", "deal value", "amount_cents"],
        "currency": ["currency"],
        "priority": ["priority", "importance"],
        "source": ["source", "lead source", "channel"],
        "contact_name": ["contact_name", "contact", "contact name"],
        "contact_email": ["contact_email", "contact e-mail"],
        "pipeline": ["pipeline", "pipeline_name", "pipeline name"],
        "stage": ["stage", "stage_name", "deal stage", "status"],
        "close_date": [
            "close_date", "closing_date", "close date", "expected close", "close",
        ],
    },
}

# Headers that must never be fuzzy-matched. These are real words, not typos of a
# field name, and a string metric cannot tell the difference: "state" is one
# substitution away from "stage", "city" from "ccy". Exact and whole-word
# matching still apply, so a record type that genuinely owns one of these (an
# account's "address") is unaffected.
FUZZY_STOPWORDS = {
    "state", "city", "zip", "zipcode", "zip code", "postal code", "postcode",
    "country", "county", "province", "address", "street", "date", "id", "code",
}

# ---------------------------------------------------------------------------
# Content-inference vocabularies
# ---------------------------------------------------------------------------

# Low-cardinality status/source columns are recognised by their values.
STATUS_VOCAB = {
    "hot", "warm", "cold", "natural", "new", "qualified", "unqualified",
    "contacted", "lost", "won", "open", "closed", "active", "inactive",
}

# ISO 4217 codes we actually see. Checked as a set rather than "any three
# capitals", which would swallow country columns (USA, GBR) and ticker symbols.
CURRENCY_CODES = {
    "USD", "EUR", "GBP", "BDT", "INR", "JPY", "CNY", "AUD", "CAD", "CHF",
    "SEK", "NOK", "DKK", "SGD", "MYR", "PKR", "AED", "SAR", "ZAR", "BRL",
    "MXN", "NZD", "HKD", "KRW", "THB", "IDR", "PHP", "VND", "TRY", "RUB",
    "PLN", "CZK", "HUF", "NGN", "KES", "EGP", "LKR", "NPR", "ILS", "CLP",
}

SOURCE_VOCAB = {
    "website", "linkedin", "referral", "event", "cold call", "email",
    "social media", "conference", "trade show", "organic", "paid", "google",
    "facebook", "twitter", "instagram", "youtube", "other",
}

# Single-word places that pass the name-token test. Leads have no city/state
# field, so an address block's columns stay unmapped and would otherwise look
# exactly like a first/last name pair. Multi-word places ("New York") already
# fail the single-token test, so only one-word names need listing.
GEO_VOCAB = {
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
