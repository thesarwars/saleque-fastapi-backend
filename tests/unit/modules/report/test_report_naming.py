"""Unit tests for build_report_name() — optional report name auto-generation.

Pure function tests — no DB, no network.  Covers every branch of the
date-range formatter, kind title-casing/pluralization, visibility-based
owner suffix, and the 256-char truncation rule.
"""

from __future__ import annotations

import datetime

from app.core.schemas import ReportKind
from app.modules.report.naming import build_report_name

# ---------------------------------------------------------------------------
# Shared unicode separators used by the spec (asserted explicitly at least
# once so a future accidental ASCII-hyphen/dash regression is caught).
# ---------------------------------------------------------------------------

_EN_DASH = "–"  # –
_EM_DASH = "—"  # —
_MIDDLE_DOT = "·"  # ·


class TestKindLabelAndSeparators:
    def test_workspace_visibility_deals_same_month(self) -> None:
        name = build_report_name(
            workspace_name="Acme Sales",
            kind=ReportKind.deal,
            date_from=datetime.date(2026, 6, 1),
            date_to=datetime.date(2026, 6, 30),
            visibility="workspace",
            owner_name="Sarwar Alam",
        )
        assert name == "Acme Sales — Deals (Jun 1–30, 2026)"
        assert _EM_DASH in name
        assert _EN_DASH in name
        assert _MIDDLE_DOT not in name

    def test_private_visibility_appends_owner_name(self) -> None:
        name = build_report_name(
            workspace_name="Acme Sales",
            kind=ReportKind.deal,
            date_from=datetime.date(2026, 6, 1),
            date_to=datetime.date(2026, 6, 30),
            visibility="private",
            owner_name="Sarwar Alam",
        )
        assert name == "Acme Sales — Deals (Jun 1–30, 2026) · Sarwar Alam"

    def test_no_dates_workspace_tasks(self) -> None:
        name = build_report_name(
            workspace_name="Acme Sales",
            kind=ReportKind.task,
            date_from=None,
            date_to=None,
            visibility="workspace",
            owner_name="Sarwar Alam",
        )
        assert name == "Acme Sales — Tasks (All time)"

    def test_leads_kind_label(self) -> None:
        name = build_report_name(
            workspace_name="Acme Sales",
            kind=ReportKind.lead,
            date_from=None,
            date_to=None,
            visibility="workspace",
            owner_name="Sarwar Alam",
        )
        assert "Leads" in name

    def test_activity_kind_label(self) -> None:
        name = build_report_name(
            workspace_name="Acme Sales",
            kind=ReportKind.activity,
            date_from=None,
            date_to=None,
            visibility="workspace",
            owner_name="Sarwar Alam",
        )
        assert "Activities" in name

    def test_kind_accepts_raw_string_not_just_enum(self) -> None:
        """build_report_name must accept a raw str kind value robustly."""
        name = build_report_name(
            workspace_name="Acme Sales",
            kind="deal",
            date_from=None,
            date_to=None,
            visibility="workspace",
            owner_name="Sarwar Alam",
        )
        assert "Deals" in name

    def test_unknown_kind_falls_back_to_title_case_plus_s(self) -> None:
        """Unknown/future kind values fall back to Title Case + trailing 's'."""
        name = build_report_name(
            workspace_name="Acme Sales",
            kind="email_thread",
            date_from=None,
            date_to=None,
            visibility="workspace",
            owner_name="Sarwar Alam",
        )
        assert "Email Threads" in name

    def test_unknown_single_word_kind_gets_trailing_s(self) -> None:
        name = build_report_name(
            workspace_name="Acme Sales",
            kind="invoice",
            date_from=None,
            date_to=None,
            visibility="workspace",
            owner_name="Sarwar Alam",
        )
        assert "Invoices" in name


class TestDateRangeFormatting:
    def test_both_none_all_time(self) -> None:
        name = build_report_name(
            workspace_name="WS",
            kind=ReportKind.deal,
            date_from=None,
            date_to=None,
            visibility="workspace",
            owner_name="Owner",
        )
        assert "(All time)" in name

    def test_from_only(self) -> None:
        name = build_report_name(
            workspace_name="WS",
            kind=ReportKind.deal,
            date_from=datetime.date(2026, 6, 1),
            date_to=None,
            visibility="workspace",
            owner_name="Owner",
        )
        assert "(From Jun 1, 2026)" in name

    def test_to_only(self) -> None:
        name = build_report_name(
            workspace_name="WS",
            kind=ReportKind.deal,
            date_from=None,
            date_to=datetime.date(2026, 6, 30),
            visibility="workspace",
            owner_name="Owner",
        )
        assert "(Through Jun 30, 2026)" in name

    def test_same_year_same_month(self) -> None:
        name = build_report_name(
            workspace_name="WS",
            kind=ReportKind.deal,
            date_from=datetime.date(2026, 6, 1),
            date_to=datetime.date(2026, 6, 30),
            visibility="workspace",
            owner_name="Owner",
        )
        assert "(Jun 1–30, 2026)" in name

    def test_same_year_cross_month(self) -> None:
        name = build_report_name(
            workspace_name="WS",
            kind=ReportKind.deal,
            date_from=datetime.date(2026, 6, 1),
            date_to=datetime.date(2026, 7, 15),
            visibility="workspace",
            owner_name="Owner",
        )
        assert "(Jun 1 – Jul 15, 2026)" in name

    def test_cross_year(self) -> None:
        name = build_report_name(
            workspace_name="WS",
            kind=ReportKind.deal,
            date_from=datetime.date(2025, 12, 1),
            date_to=datetime.date(2026, 1, 15),
            visibility="workspace",
            owner_name="Owner",
        )
        assert "(Dec 1, 2025 – Jan 15, 2026)" in name

    def test_single_digit_day_has_no_leading_zero(self) -> None:
        """D(d) must render '1' not '01' — built from d.day, not %d."""
        name = build_report_name(
            workspace_name="WS",
            kind=ReportKind.deal,
            date_from=datetime.date(2026, 6, 1),
            date_to=None,
            visibility="workspace",
            owner_name="Owner",
        )
        assert "Jun 1," in name
        assert "Jun 01," not in name


class TestTruncation:
    def test_name_truncated_to_256_chars(self) -> None:
        long_workspace_name = "X" * 400
        name = build_report_name(
            workspace_name=long_workspace_name,
            kind=ReportKind.deal,
            date_from=None,
            date_to=None,
            visibility="workspace",
            owner_name="Owner",
        )
        assert len(name) == 256

    def test_short_name_not_truncated(self) -> None:
        name = build_report_name(
            workspace_name="Acme",
            kind=ReportKind.deal,
            date_from=None,
            date_to=None,
            visibility="workspace",
            owner_name="Owner",
        )
        assert len(name) < 256

    def test_truncation_applies_after_owner_suffix(self) -> None:
        long_workspace_name = "Y" * 400
        name = build_report_name(
            workspace_name=long_workspace_name,
            kind=ReportKind.deal,
            date_from=None,
            date_to=None,
            visibility="private",
            owner_name="A Very Long Owner Name Indeed",
        )
        assert len(name) == 256
