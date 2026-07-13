"""Unit tests for the pre-import row validator (Validate Data wizard step).

Pure-function tests — no DB, no app.  Only MAPPED columns are validated.
"""

from __future__ import annotations

import uuid

from app.modules.csvio.validation import PipelineInfo, StageInfo, validate_rows

_MAPPINGS = [
    {"column": "first", "target": "first_name"},
    {"column": "last", "target": "last_name"},
    {"column": "email", "target": "email"},
    {"column": "potential", "target": "deal_potential_cents"},
    {"column": "status", "target": "status"},
    {"column": "ignored", "target": ""},  # unmapped — never validated
]


def _rows(*dicts):
    return [(i, d) for i, d in enumerate(dicts, start=1)]


def test_clean_rows_have_no_issues() -> None:
    result = validate_rows(
        "lead",
        _rows(
            {"first": "Ada", "last": "Lovelace", "email": "ada@x.io", "potential": "$1,200", "status": "Hot"},
            {"first": "Bob", "last": "Ross", "email": "bob@x.io", "potential": "", "status": ""},
        ),
        _MAPPINGS,
        {},
    )
    assert result["total_rows"] == 2
    assert result["valid_rows"] == 2
    assert result["issue_rows"] == 0
    assert result["issues"] == []
    assert result["missing_required"] == []


def test_missing_required_value_is_error() -> None:
    result = validate_rows(
        "lead",
        _rows({"first": "  ", "last": "Lovelace", "email": "a@b.co", "potential": "", "status": ""}),
        _MAPPINGS,
        {},
    )
    assert result["issue_rows"] == 1
    issue = result["issues"][0]
    assert issue["row"] == 1
    kinds = {(e["field"], e["severity"]) for e in issue["errors"]}
    assert ("first_name", "error") in kinds


def test_bad_email_amount_and_enum_are_warnings() -> None:
    result = validate_rows(
        "lead",
        _rows({"first": "Ada", "last": "Lovelace", "email": "not-an-email", "potential": "abc", "status": "Sizzling"}),
        _MAPPINGS,
        {},
    )
    issue = result["issues"][0]
    by_field = {e["field"]: e["severity"] for e in issue["errors"]}
    assert by_field == {
        "email": "warning",
        "deal_potential_cents": "warning",
        "status": "warning",
    }
    # Values echo the mapped columns only (the unmapped column is absent).
    assert set(issue["values"].keys()) == {"first", "last", "email", "potential", "status"}


def test_unmapped_columns_are_not_validated() -> None:
    result = validate_rows(
        "lead",
        _rows({"first": "Ada", "last": "Lovelace", "email": "ada@x.io", "potential": "", "status": "", "ignored": "garbage!!"}),
        _MAPPINGS,
        {},
    )
    assert result["issue_rows"] == 0


def test_required_field_not_mapped_reported_globally() -> None:
    result = validate_rows(
        "lead",
        _rows({"email": "a@b.co"}),
        [{"column": "email", "target": "email"}],
        {},
    )
    assert result["missing_required"] == ["first_name", "last_name"]
    # No per-row noise for the unmapped required field.
    assert result["issue_rows"] == 0
    # email IS mapped here, so the contact rule is satisfied globally.


# ---------------------------------------------------------------------------
# Leads: both name parts are required — full_name is derived, never imported.
# ---------------------------------------------------------------------------

_NAME_PARTS_MAPPINGS = [
    {"column": "first", "target": "first_name"},
    {"column": "last", "target": "last_name"},
    {"column": "email", "target": "email"},
]


def test_first_last_name_columns_satisfy_required() -> None:
    result = validate_rows(
        "lead",
        _rows({"first": "Ada", "last": "Lovelace", "email": "ada@x.io"}),
        _NAME_PARTS_MAPPINGS,
        {},
    )
    assert result["missing_required"] == []
    assert result["issue_rows"] == 0


def test_first_last_name_columns_blank_last_name_is_error() -> None:
    result = validate_rows(
        "lead",
        _rows({"first": "Ada", "last": "  ", "email": "ada@x.io"}),
        _NAME_PARTS_MAPPINGS,
        {},
    )
    assert result["issue_rows"] == 1
    kinds = {(e["field"], e["severity"]) for e in result["issues"][0]["errors"]}
    assert ("last_name", "error") in kinds
    # full_name is not an importable target at all.
    assert not any(e["field"] == "full_name" for e in result["issues"][0]["errors"])


def test_first_name_only_reports_last_name_missing() -> None:
    """Only first_name mapped — last_name and a contact channel are both reported."""
    result = validate_rows(
        "lead",
        _rows({"first": "Ada"}),
        [{"column": "first", "target": "first_name"}],
        {},
    )
    assert result["missing_required"] == ["last_name", "email or phone"]


def test_custom_field_types_checked() -> None:
    cf_num = str(uuid.uuid7())
    cf_date = str(uuid.uuid7())
    mappings = [
        {"column": "name", "target": "name"},
        {"column": "n", "target": f"cf:{cf_num}"},
        {"column": "d", "target": f"cf:{cf_date}"},
    ]
    result = validate_rows(
        "account",
        _rows({"name": "Acme", "n": "not-num", "d": "13/13/2026"}),
        mappings,
        {cf_num: "number", cf_date: "date"},
    )
    issue = result["issues"][0]
    fields = {e["field"] for e in issue["errors"]}
    assert fields == {f"cf:{cf_num}", f"cf:{cf_date}"}
    assert all(e["severity"] == "warning" for e in issue["errors"])


def test_deal_close_date_formats_accepted() -> None:
    mappings = [
        {"column": "name", "target": "name"},
        {"column": "close", "target": "close_date"},
    ]
    result = validate_rows(
        "deal",
        _rows(
            {"name": "D1", "close": "2026-12-31"},
            {"name": "D2", "close": "31/12/2026"},
            {"name": "D3", "close": "next tuesday"},
        ),
        mappings,
        {},
    )
    assert result["issue_rows"] == 1
    assert result["issues"][0]["row"] == 3


def test_issue_list_truncates_but_counts_all() -> None:
    rows = _rows(*[{"first": "", "last": ""} for _ in range(7)])
    result = validate_rows(
        "lead",
        rows,
        [{"column": "first", "target": "first_name"}, {"column": "last", "target": "last_name"}],
        {},
        max_issue_rows=5,
    )
    assert result["issue_rows"] == 7
    assert len(result["issues"]) == 5
    assert result["truncated"] is True


# ---------------------------------------------------------------------------
# Deal pipeline/stage resolution — the Options-step defaults applied
# ---------------------------------------------------------------------------

_DEAL_MAPPINGS = [
    {"column": "name", "target": "name"},
    {"column": "pipeline", "target": "pipeline"},
    {"column": "stage", "target": "stage"},
]

_SALES = PipelineInfo(
    id=str(uuid.uuid7()),
    name="Sales Pipeline",
    is_default=True,
    stages=[
        StageInfo(id=str(uuid.uuid7()), name="Prospect", is_default=True, position=0),
        StageInfo(id=str(uuid.uuid7()), name="Proposal", position=1),
    ],
)
_ONBOARDING = PipelineInfo(
    id=str(uuid.uuid7()),
    name="Onboarding",
    stages=[StageInfo(id=str(uuid.uuid7()), name="Kickoff", position=0)],
)


def test_deal_blank_pipeline_resolves_via_options_default() -> None:
    """A row with no pipeline/stage values is fine when the Options step
    supplies defaults — validation applies them like the import will."""
    result = validate_rows(
        "deal",
        _rows({"name": "Big deal", "pipeline": "", "stage": ""}),
        _DEAL_MAPPINGS,
        {},
        defaults={"pipeline_id": _ONBOARDING.id, "stage_id": _ONBOARDING.stages[0].id},
        pipelines=[_SALES, _ONBOARDING],
    )
    assert result["issue_rows"] == 0


def test_deal_stage_checked_against_options_default_pipeline() -> None:
    """Stage names resolve inside the pipeline the Options default picked:
    'Kickoff' only exists in Onboarding, so it passes with that default and
    warns without it."""
    row = {"name": "Deal", "pipeline": "", "stage": "Kickoff"}

    with_default = validate_rows(
        "deal",
        _rows(dict(row)),
        _DEAL_MAPPINGS,
        {},
        defaults={"pipeline_id": _ONBOARDING.id},
        pipelines=[_SALES, _ONBOARDING],
    )
    assert with_default["issue_rows"] == 0

    without_default = validate_rows(
        "deal",
        _rows(dict(row)),
        _DEAL_MAPPINGS,
        {},
        defaults={},
        pipelines=[_SALES, _ONBOARDING],  # workspace default = Sales
    )
    assert without_default["issue_rows"] == 1
    err = without_default["issues"][0]["errors"][0]
    assert err["field"] == "stage"
    assert err["severity"] == "warning"
    assert "Kickoff" in err["message"]


def test_deal_unknown_pipeline_name_warns_and_falls_back() -> None:
    result = validate_rows(
        "deal",
        _rows({"name": "Deal", "pipeline": "Bogus", "stage": ""}),
        _DEAL_MAPPINGS,
        {},
        defaults={},
        pipelines=[_SALES],
    )
    err = result["issues"][0]["errors"][0]
    assert err["field"] == "pipeline"
    assert err["severity"] == "warning"
    assert "Bogus" in err["message"]


def test_deal_no_pipeline_anywhere_is_error() -> None:
    result = validate_rows(
        "deal",
        _rows({"name": "Deal", "pipeline": "", "stage": ""}),
        _DEAL_MAPPINGS,
        {},
        defaults={},
        pipelines=[],
    )
    err = result["issues"][0]["errors"][0]
    assert err["field"] == "pipeline"
    assert err["severity"] == "error"


def test_deal_pipeline_without_stages_is_error() -> None:
    empty = PipelineInfo(id=str(uuid.uuid7()), name="Empty", is_default=True, stages=[])
    result = validate_rows(
        "deal",
        _rows({"name": "Deal", "pipeline": "", "stage": ""}),
        _DEAL_MAPPINGS,
        {},
        defaults={},
        pipelines=[empty],
    )
    err = result["issues"][0]["errors"][0]
    assert err["field"] == "stage"
    assert err["severity"] == "error"


def test_deal_resolution_skipped_without_pipeline_snapshot() -> None:
    """pipelines=None (non-deal callers / legacy) skips resolution entirely."""
    result = validate_rows(
        "deal",
        _rows({"name": "Deal", "pipeline": "Bogus", "stage": "Nope"}),
        _DEAL_MAPPINGS,
        {},
    )
    assert result["issue_rows"] == 0


# ---------------------------------------------------------------------------
# Deal pipeline/stage resolution (Options defaults + workspace snapshot)
# ---------------------------------------------------------------------------

from app.modules.csvio.validation import PipelineInfo, StageInfo  # noqa: E402

_DEAL_MAPPINGS = [
    {"column": "name", "target": "name"},
    {"column": "pipeline", "target": "pipeline"},
    {"column": "stage", "target": "stage"},
]


def _snapshot():
    return [
        PipelineInfo(
            id="p1", name="Sales", is_default=True,
            stages=[
                StageInfo(id="s1", name="New", is_default=True, position=0),
                StageInfo(id="s2", name="Won", is_default=False, position=1),
            ],
        ),
        PipelineInfo(id="p2", name="Empty", is_default=False, stages=[]),
    ]


def test_deal_rows_resolve_cleanly_via_defaults() -> None:
    result = validate_rows(
        "deal",
        _rows({"name": "D", "pipeline": "", "stage": ""}),
        _DEAL_MAPPINGS,
        {},
        defaults={},
        pipelines=_snapshot(),
    )
    assert result["issue_rows"] == 0  # workspace default pipeline + default stage


def test_deal_unknown_pipeline_and_stage_names_warn() -> None:
    result = validate_rows(
        "deal",
        _rows({"name": "D", "pipeline": "Bogus", "stage": "Nowhere"}),
        _DEAL_MAPPINGS,
        {},
        defaults={},
        pipelines=_snapshot(),
    )
    issue = result["issues"][0]
    by_field = {e["field"]: e["severity"] for e in issue["errors"]}
    assert by_field == {"pipeline": "warning", "stage": "warning"}


def test_deal_no_pipelines_is_error() -> None:
    result = validate_rows(
        "deal",
        _rows({"name": "D", "pipeline": "", "stage": ""}),
        _DEAL_MAPPINGS,
        {},
        defaults={},
        pipelines=[],
    )
    errors = result["issues"][0]["errors"]
    assert errors[0]["field"] == "pipeline"
    assert errors[0]["severity"] == "error"


def test_deal_stageless_pipeline_is_error() -> None:
    result = validate_rows(
        "deal",
        _rows({"name": "D", "pipeline": "Empty", "stage": ""}),
        _DEAL_MAPPINGS,
        {},
        defaults={},
        pipelines=_snapshot(),
    )
    errors = result["issues"][0]["errors"]
    assert {(e["field"], e["severity"]) for e in errors} == {("stage", "error")}


def test_deal_defaults_pipeline_and_stage_ids_used() -> None:
    result = validate_rows(
        "deal",
        _rows({"name": "D", "pipeline": "", "stage": ""}),
        _DEAL_MAPPINGS,
        {},
        defaults={"pipeline_id": "P1", "stage_id": "S2"},  # case-insensitive match
        pipelines=_snapshot(),
    )
    assert result["issue_rows"] == 0


# ---------------------------------------------------------------------------
# Duplicate pre-check (mirrors the import dedupe)
# ---------------------------------------------------------------------------

from app.modules.csvio.validation import count_duplicate_rows, import_dedupe_keys  # noqa: E402

_LEAD_DEDUPE_MAPPINGS = [
    {"column": "full_name", "target": "full_name"},
    {"column": "email", "target": "email"},
]


def test_import_dedupe_keys_split_email_vs_nameless() -> None:
    emails, names = import_dedupe_keys(
        "lead",
        _rows(
            {"full_name": "Ada", "email": "ADA@x.io"},   # email row → email key only
            {"full_name": "NoMail", "email": ""},          # email-less → name key
        ),
        _LEAD_DEDUPE_MAPPINGS,
    )
    assert emails == ["ada@x.io"]
    assert names == ["nomail"]


def test_count_duplicates_by_email_and_infile_repeat() -> None:
    rows = _rows(
        {"full_name": "Ada", "email": "ada@x.io"},     # exists in DB → dup
        {"full_name": "Bob", "email": "bob@x.io"},     # new
        {"full_name": "Bob2", "email": "BOB@x.io"},    # in-file repeat → dup
        {"full_name": "Ada", "email": "new@x.io"},     # same name BUT has email → NOT dup
    )
    n = count_duplicate_rows(
        "lead",
        rows,
        _LEAD_DEDUPE_MAPPINGS,
        existing_emails={"ada@x.io"},
        existing_names={"ada"},
    )
    assert n == 2


def test_count_duplicates_nameless_fallback_and_deals_never() -> None:
    rows = _rows(
        {"full_name": "NoMail", "email": ""},   # exists by name → dup
        {"full_name": "Fresh", "email": ""},    # new
        {"full_name": "fresh", "email": ""},    # in-file repeat (CI) → dup
    )
    n = count_duplicate_rows(
        "lead",
        rows,
        _LEAD_DEDUPE_MAPPINGS,
        existing_emails=set(),
        existing_names={"nomail"},
    )
    assert n == 2
    assert (
        count_duplicate_rows(
            "deal",
            rows,
            [{"column": "full_name", "target": "name"}],
            existing_emails=set(),
            existing_names={"nomail"},
        )
        == 0
    )
