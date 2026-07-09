"""Seed demo data (EPIC-04/05) into every workspace of a given user.

Usage:
    python -m scripts.seed_epic05_demo monsieur.sarwar+2@gmail.com
"""

from __future__ import annotations

import asyncio
import datetime
import sys

from sqlalchemy import select

from app.db.rls import set_rls_bypass
from app.db.session import async_session_factory
from app.modules.account.models import Account
from app.modules.activity.models import Activity
from app.modules.auth.models import User
from app.modules.custom_field.models import CustomField, CustomFieldValue
from app.core.name_utils import split_full_name
from app.modules.lead.models import Lead
from app.modules.organization.models import Membership, Organization, Workspace
from app.modules.tag.models import RecordTag, Tag

UTC = datetime.timezone.utc


def days_ago(n: int, hour: int = 10) -> datetime.datetime:
    return datetime.datetime.now(UTC).replace(hour=hour, minute=30, second=0, microsecond=0) - datetime.timedelta(days=n)


TAGS = [
    ("Enterprise", "#576BFF"),
    ("Priority", "#FF5E15"),
    ("Partner", "#10B981"),
    ("Marketing", "#F42AA4"),
    ("Qualified", "#F59E0B"),
]

ACCOUNTS = [
    dict(name="TechNova Solutions", region="North America", industry="Software", segment="Enterprise",
         status="Champion", size_employees=1200, revenue_cents=12_000_000_000, email="hello@technova.com",
         phone="+1 (415) 555-0134", website="https://technova.com", address="100 Market St, San Francisco, CA",
         last_activity_at=days_ago(1), tags=["Enterprise", "Priority"]),
    dict(name="Global Manufacturing Co.", region="North America", industry="Manufacturing", segment="Enterprise",
         status="Strategic", size_employees=3400, revenue_cents=45_000_000_000, email="info@globalmfg.com",
         phone="+1 (313) 555-0188", website="https://globalmfg.com", address="456 Industrial Ave, Detroit, MI",
         last_activity_at=days_ago(2), tags=["Enterprise", "Partner"]),
    dict(name="Brightline Consulting", region="Europe", industry="Consulting", segment="Mid-Market",
         status="Growth", size_employees=180, revenue_cents=2_400_000_000, email="contact@brightline.eu",
         phone="+44 20 7946 0958", website="https://brightline.eu", address="14 King's Rd, London",
         last_activity_at=days_ago(4), tags=["Marketing"]),
    dict(name="Innovate AI", region="North America", industry="Artificial Intelligence", segment="Startup",
         status="Seed", size_employees=18, revenue_cents=90_000_000, email="team@innovate.ai",
         phone="+1 (650) 555-0117", website="https://innovate.ai", address="2 Palo Alto Sq, Palo Alto, CA",
         last_activity_at=days_ago(6), tags=["Priority"]),
    dict(name="Meridian Health Group", region="Asia Pacific", industry="Healthcare", segment="Mid-Market",
         status="Growth", size_employees=560, revenue_cents=8_700_000_000, email="info@meridianhealth.sg",
         phone="+65 6555 0142", website="https://meridianhealth.sg", address="8 Marina View, Singapore",
         last_activity_at=days_ago(8), tags=["Partner", "Qualified"]),
    dict(name="Northwind Finance", region="Europe", industry="Finance", segment="Enterprise",
         status="Strategic", size_employees=2100, revenue_cents=31_000_000_000, email="hello@northwind.fi",
         phone="+358 9 5555 0123", website="https://northwind.fi", address="Aleksanterinkatu 1, Helsinki",
         last_activity_at=days_ago(11), tags=["Enterprise"]),
]

# account index -> leads
LEADS = [
    dict(full_name="Jane Cooper", company_name="TechNova Solutions", title="COO", email="jane.cooper@technova.com",
         phone="+1 (415) 555-0199", status="Hot", source="Referral", deal_potential_cents=8_500_000,
         linkedin_url="https://linkedin.com/in/janecooper", account=0, tags=["Priority", "Qualified"]),
    dict(full_name="Robert Fox", company_name="TechNova Solutions", title="VP Engineering", email="robert.fox@technova.com",
         phone="+1 (415) 555-0142", status="Qualified", source="Webinar", deal_potential_cents=4_200_000,
         linkedin_url="https://linkedin.com/in/robertfox", account=0, tags=["Qualified"]),
    dict(full_name="Wanda Maximoff", company_name="Global Manufacturing Co.", title="Head of Procurement",
         email="wanda.m@globalmfg.com", phone="+1 (313) 555-0177", status="Warm", source="LinkedIn",
         deal_potential_cents=12_000_000, account=1, tags=["Enterprise"]),
    dict(full_name="Devon Lane", company_name="Brightline Consulting", title="Managing Partner",
         email="devon.lane@brightline.eu", phone="+44 20 7946 0901", status="Qualified", source="Website",
         deal_potential_cents=3_600_000, account=2, tags=["Marketing"]),
    dict(full_name="Aisha Rahman", company_name="Innovate AI", title="CEO", email="aisha@innovate.ai",
         phone="+1 (650) 555-0163", status="Hot", source="Referral", deal_potential_cents=1_500_000,
         account=3, tags=["Priority"]),
    dict(full_name="Liam Chen", company_name="Meridian Health Group", title="CTO", email="liam.chen@meridianhealth.sg",
         phone="+65 6555 0186", status="Warm", source="Event", deal_potential_cents=6_800_000,
         account=4, tags=["Partner"]),
    dict(full_name="Sofia Petrova", company_name="Northwind Finance", title="Director of Operations",
         email="sofia.p@northwind.fi", phone="+358 9 5555 0167", status="Cold", source="Cold Call",
         deal_potential_cents=9_400_000, account=5, tags=[]),
    dict(full_name="Marcus Webb", company_name="Webb Logistics", title="Founder", email="marcus@webblogistics.com",
         phone="+1 (212) 555-0150", status="Natural", source="Website", deal_potential_cents=2_100_000,
         account=None, tags=["Marketing"]),
]

# (parent index in ACCOUNTS, kind, direction, subject, body, days_ago)
ACCOUNT_ACTIVITIES = [
    (0, "meeting", None, "Quarterly business review", "Walked through Q2 roadmap and expansion plans with the COO.", 1),
    (0, "email", "outbound", "Follow-up: enterprise plan proposal", "Sent updated pricing for 1,200 seats.", 2),
    (0, "call", "inbound", "Procurement questions", "Their procurement team asked about SSO and data residency.", 3),
    (1, "meeting", None, "Plant tour + discovery", "Toured the Detroit facility; discussed automation pain points.", 2),
    (1, "note", None, "Decision committee mapped", "Five stakeholders identified; CFO is the economic buyer.", 5),
    (2, "email", "outbound", "Case study: consulting rollout", "Shared the Brightline-relevant implementation case study.", 4),
    (3, "call", "outbound", "Intro call with CEO", "30-min intro; strong interest in AI-assist features.", 6),
    (4, "meeting", None, "Compliance workshop", "Reviewed HIPAA-equivalent requirements for SG market.", 8),
    (5, "note", None, "Renewal risk flagged", "Budget freeze rumored for H2; monitor closely.", 10),
]

LEAD_ACTIVITIES = [
    (0, "email", "inbound", "Re: proposal", "Jane confirmed budget approval for phase one.", 1),
    (0, "call", "outbound", "Negotiation call", "Discussed multi-year discount structure.", 2),
    (2, "email", "outbound", "Pricing deck", "Sent procurement-ready pricing deck.", 3),
    (4, "meeting", None, "Demo with founding team", "Full product demo; asked for API docs.", 4),
    (7, "note", None, "Inbound signup", "Signed up via website; runs a 40-truck logistics fleet.", 5),
]

ACCOUNT_CUSTOM_FIELDS = [
    dict(name="Account Tier", field_type="select", applies_to=["account"],
         options={"choices": ["Gold", "Silver", "Bronze"]}),
    dict(name="Renewal Date", field_type="date", applies_to=["account"], options=None),
]

LEAD_CUSTOM_FIELDS = [
    dict(name="Industry", field_type="text", applies_to=["lead"], options=None),
    dict(name="Project Start Date", field_type="date", applies_to=["lead"], options=None),
]


async def seed_workspace(session, ws: Workspace, org_id, owner_id) -> str:
    # Skip if already seeded
    existing = await session.execute(
        select(Account.id).where(Account.workspace_id == ws.id, Account.name == ACCOUNTS[0]["name"])
    )
    if existing.first():
        return "skipped (already seeded)"

    # --- Tags (reuse existing names to respect the unique index) ---
    tag_by_name: dict[str, Tag] = {}
    for name, color in TAGS:
        row = await session.execute(
            select(Tag).where(Tag.workspace_id == ws.id, Tag.name == name, Tag.deleted_at.is_(None))
        )
        tag = row.scalar_one_or_none()
        if tag is None:
            tag = Tag(workspace_id=ws.id, name=name, color=color)
            session.add(tag)
            await session.flush()
        tag_by_name[name] = tag

    def tag_record(kind: str, record_id, names: list[str]) -> None:
        for n in names:
            session.add(RecordTag(
                workspace_id=ws.id, tag_id=tag_by_name[n].id,
                record_kind=kind, record_id=record_id,
                created_at=datetime.datetime.now(UTC),
            ))

    # --- Accounts ---
    accounts: list[Account] = []
    for spec in ACCOUNTS:
        spec = dict(spec)
        tag_names = spec.pop("tags")
        account = Account(organization_id=org_id, workspace_id=ws.id, owner_user_id=owner_id, **spec)
        session.add(account)
        await session.flush()
        tag_record("account", account.id, tag_names)
        accounts.append(account)

    # --- Leads ---
    leads: list[Lead] = []
    for spec in LEADS:
        spec = dict(spec)
        tag_names = spec.pop("tags")
        account_idx = spec.pop("account")
        first_name, middle_name, last_name = split_full_name(spec.get("full_name"))
        lead = Lead(
            organization_id=org_id, workspace_id=ws.id, owner_user_id=owner_id,
            account_id=accounts[account_idx].id if account_idx is not None else None,
            last_activity_at=days_ago(1 + len(leads)),
            first_name=first_name, middle_name=middle_name, last_name=last_name,
            **spec,
        )
        session.add(lead)
        await session.flush()
        tag_record("lead", lead.id, tag_names)
        leads.append(lead)

    # --- Activities ---
    for idx, kind, direction, subject, body, ago in ACCOUNT_ACTIVITIES:
        session.add(Activity(
            organization_id=org_id, workspace_id=ws.id, actor_user_id=owner_id,
            parent_kind="account", parent_id=accounts[idx].id,
            kind=kind, direction=direction, subject=subject, body=body,
            occurred_at=days_ago(ago),
        ))
    for idx, kind, direction, subject, body, ago in LEAD_ACTIVITIES:
        session.add(Activity(
            organization_id=org_id, workspace_id=ws.id, actor_user_id=owner_id,
            parent_kind="lead", parent_id=leads[idx].id,
            kind=kind, direction=direction, subject=subject, body=body,
            occurred_at=days_ago(ago),
        ))

    # --- Custom fields (reuse by name if present) ---
    async def ensure_field(spec: dict) -> CustomField:
        row = await session.execute(
            select(CustomField).where(
                CustomField.workspace_id == ws.id,
                CustomField.name == spec["name"],
                CustomField.deleted_at.is_(None),
            )
        )
        field = row.scalars().first()
        if field is None:
            field = CustomField(workspace_id=ws.id, **spec)
            session.add(field)
            await session.flush()
        return field

    tier = await ensure_field(ACCOUNT_CUSTOM_FIELDS[0])
    renewal = await ensure_field(ACCOUNT_CUSTOM_FIELDS[1])
    industry = await ensure_field(LEAD_CUSTOM_FIELDS[0])
    start_date = await ensure_field(LEAD_CUSTOM_FIELDS[1])

    cf_values = [
        (tier, "account", accounts[0].id, "Gold"),
        (tier, "account", accounts[1].id, "Gold"),
        (tier, "account", accounts[2].id, "Silver"),
        (tier, "account", accounts[3].id, "Bronze"),
        (renewal, "account", accounts[0].id, "2026-12-01"),
        (renewal, "account", accounts[1].id, "2027-03-15"),
        (industry, "lead", leads[0].id, "Software"),
        (industry, "lead", leads[4].id, "Artificial Intelligence"),
        (start_date, "lead", leads[0].id, "2026-08-01"),
        (start_date, "lead", leads[3].id, "2026-09-15"),
    ]
    for field, kind, record_id, value in cf_values:
        existing_val = await session.execute(
            select(CustomFieldValue.id).where(
                CustomFieldValue.custom_field_id == field.id,
                CustomFieldValue.record_kind == kind,
                CustomFieldValue.record_id == record_id,
            )
        )
        if existing_val.first() is None:
            session.add(CustomFieldValue(
                workspace_id=ws.id, custom_field_id=field.id,
                record_kind=kind, record_id=record_id, value=value,
            ))

    return f"seeded {len(accounts)} accounts, {len(leads)} leads, {len(ACCOUNT_ACTIVITIES) + len(LEAD_ACTIVITIES)} activities"


async def main(email: str) -> None:
    set_rls_bypass(True)
    async with async_session_factory() as session:
        from app.db.rls import apply_session_rls

        await apply_session_rls(session)

        user_row = await session.execute(select(User).where(User.email == email))
        user = user_row.scalar_one_or_none()
        if user is None:
            print(f"User not found: {email}")
            sys.exit(1)

        org_rows = await session.execute(
            select(Organization)
            .join(Membership, Membership.organization_id == Organization.id)
            .where(Membership.user_id == user.id, Membership.status == "active")
        )
        orgs = list(org_rows.scalars().all())
        if not orgs:
            print("User has no organizations")
            sys.exit(1)

        for org in orgs:
            ws_rows = await session.execute(
                select(Workspace).where(
                    Workspace.organization_id == org.id, Workspace.deleted_at.is_(None)
                )
            )
            for ws in ws_rows.scalars().all():
                result = await seed_workspace(session, ws, org.id, user.id)
                print(f"[{org.name} / {ws.name}] {result}")

        await session.commit()
        print("Done.")


if __name__ == "__main__":
    target_email = sys.argv[1] if len(sys.argv) > 1 else "monsieur.sarwar+2@gmail.com"
    asyncio.run(main(target_email))
