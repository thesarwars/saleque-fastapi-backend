"""Seed a full demo dataset for a given user.

Creates 5 workspaces (if not already present) and inserts 10 records per
module (accounts, leads, deals, tasks, activities) in each workspace.

Usage (from backend/ directory):
    python -m scripts.seed_full_demo monsieur.sarwar+2@gmail.com
"""

from __future__ import annotations

import asyncio
import datetime
import re
import sys

from sqlalchemy import select

from app.core.name_utils import split_full_name
from app.db.rls import apply_session_rls, set_rls_bypass
from app.db.session import async_session_factory
from app.modules.activity.models import Activity
from app.modules.auth.models import User
from app.modules.deal.models import Deal
from app.modules.lead.models import Lead
from app.modules.account.models import Account
from app.modules.organization.models import Membership, Organization, Workspace
from app.modules.pipeline.models import Pipeline, PipelineStage
from app.modules.pipeline.service import PipelineService
from app.modules.role.models import Role
from app.modules.tag.models import RecordTag, Tag
from app.modules.task.models import Task

UTC = datetime.timezone.utc


def days_ago(n: int, hour: int = 10) -> datetime.datetime:
    return (
        datetime.datetime.now(UTC).replace(hour=hour, minute=0, second=0, microsecond=0)
        - datetime.timedelta(days=n)
    )


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug or "workspace"


# ---------------------------------------------------------------------------
# Workspace definitions (5 workspaces with distinct themes)
# ---------------------------------------------------------------------------

WORKSPACES = [
    dict(
        name="Sales North America",
        timezone="America/New_York",
        currency="USD",
        locale="en-US",
    ),
    dict(
        name="Sales Europe",
        timezone="Europe/London",
        currency="EUR",
        locale="en-GB",
    ),
    dict(
        name="Asia Pacific",
        timezone="Asia/Singapore",
        currency="SGD",
        locale="en-SG",
    ),
    dict(
        name="Enterprise Accounts",
        timezone="America/Chicago",
        currency="USD",
        locale="en-US",
    ),
    dict(
        name="SMB Pipeline",
        timezone="America/Los_Angeles",
        currency="USD",
        locale="en-US",
    ),
]

# ---------------------------------------------------------------------------
# Per-workspace data definitions (10 items each)
# ---------------------------------------------------------------------------

WS_DATA = [
    # ── Workspace 0: Sales North America ────────────────────────────────────
    dict(
        tags=[
            ("Enterprise", "#576BFF"),
            ("Priority", "#FF5E15"),
            ("Qualified", "#F59E0B"),
            ("New Lead", "#10B981"),
            ("At Risk", "#EF4444"),
        ],
        accounts=[
            dict(name="Apex Systems", industry="Software", segment="Enterprise", status="Champion",
                 size_employees=1800, revenue_cents=22_000_000_000, email="hello@apexsystems.com",
                 phone="+1 (415) 555-0101", region="North America", tags=["Enterprise", "Priority"]),
            dict(name="CloudVault Inc.", industry="Cloud Computing", segment="Enterprise", status="Strategic",
                 size_employees=3200, revenue_cents=41_000_000_000, email="info@cloudvault.com",
                 phone="+1 (650) 555-0102", region="North America", tags=["Enterprise"]),
            dict(name="DataBridge Corp", industry="Data Analytics", segment="Mid-Market", status="Growth",
                 size_employees=420, revenue_cents=5_800_000_000, email="contact@databridge.com",
                 phone="+1 (212) 555-0103", region="North America", tags=["Qualified"]),
            dict(name="NexGen Robotics", industry="Robotics", segment="Startup", status="Seed",
                 size_employees=35, revenue_cents=500_000_000, email="team@nexgenrobotics.io",
                 phone="+1 (408) 555-0104", region="North America", tags=["New Lead"]),
            dict(name="Ironclad Security", industry="Cybersecurity", segment="Mid-Market", status="Growth",
                 size_employees=280, revenue_cents=3_400_000_000, email="sales@ironcladsc.com",
                 phone="+1 (703) 555-0105", region="North America", tags=["Priority", "Qualified"]),
            dict(name="Quantex Financial", industry="Finance", segment="Enterprise", status="Strategic",
                 size_employees=2600, revenue_cents=60_000_000_000, email="bd@quantexfinancial.com",
                 phone="+1 (212) 555-0106", region="North America", tags=["Enterprise", "At Risk"]),
            dict(name="HealthSync USA", industry="Healthcare", segment="Mid-Market", status="Growth",
                 size_employees=900, revenue_cents=11_000_000_000, email="info@healthsyncusa.com",
                 phone="+1 (617) 555-0107", region="North America", tags=["Qualified"]),
            dict(name="RetailEdge Partners", industry="Retail", segment="SMB", status="Growth",
                 size_employees=120, revenue_cents=800_000_000, email="hello@retailedge.com",
                 phone="+1 (312) 555-0108", region="North America", tags=["New Lead"]),
            dict(name="LogiTrack Inc.", industry="Logistics", segment="Mid-Market", status="Champion",
                 size_employees=670, revenue_cents=7_200_000_000, email="ops@logitrack.com",
                 phone="+1 (713) 555-0109", region="North America", tags=["Priority"]),
            dict(name="EduTech Academy", industry="Education", segment="SMB", status="Growth",
                 size_employees=80, revenue_cents=400_000_000, email="bd@edutechacademy.com",
                 phone="+1 (617) 555-0110", region="North America", tags=["New Lead"]),
        ],
        leads=[
            dict(full_name="Alice Monroe", company_name="Apex Systems", title="CTO", email="alice.monroe@apexsystems.com",
                 phone="+1 (415) 555-1001", status="Hot", source="Referral", deal_potential_cents=9_000_000, account=0, tags=["Priority"]),
            dict(full_name="Brian Torres", company_name="CloudVault Inc.", title="VP Sales", email="brian.torres@cloudvault.com",
                 phone="+1 (650) 555-1002", status="Qualified", source="Webinar", deal_potential_cents=14_000_000, account=1, tags=["Enterprise"]),
            dict(full_name="Cynthia Park", company_name="DataBridge Corp", title="Head of Analytics", email="cynthia.park@databridge.com",
                 phone="+1 (212) 555-1003", status="Warm", source="LinkedIn", deal_potential_cents=3_200_000, account=2, tags=["Qualified"]),
            dict(full_name="Derek Walsh", company_name="NexGen Robotics", title="CEO", email="derek@nexgenrobotics.io",
                 phone="+1 (408) 555-1004", status="Hot", source="Conference", deal_potential_cents=1_800_000, account=3, tags=[]),
            dict(full_name="Elena Gutierrez", company_name="Ironclad Security", title="CISO", email="elena.g@ironcladsc.com",
                 phone="+1 (703) 555-1005", status="Qualified", source="Website", deal_potential_cents=4_500_000, account=4, tags=["Priority"]),
            dict(full_name="Frank Liu", company_name="Quantex Financial", title="COO", email="frank.liu@quantexfinancial.com",
                 phone="+1 (212) 555-1006", status="Cold", source="Cold Call", deal_potential_cents=25_000_000, account=5, tags=["At Risk"]),
            dict(full_name="Grace Okonkwo", company_name="HealthSync USA", title="Director of IT", email="grace.o@healthsyncusa.com",
                 phone="+1 (617) 555-1007", status="Warm", source="Referral", deal_potential_cents=6_000_000, account=6, tags=["Qualified"]),
            dict(full_name="Henry Park", company_name="RetailEdge Partners", title="Owner", email="henry@retailedge.com",
                 phone="+1 (312) 555-1008", status="Natural", source="Website", deal_potential_cents=800_000, account=7, tags=[]),
            dict(full_name="Isabella Cruz", company_name="LogiTrack Inc.", title="VP Operations", email="isabella.c@logitrack.com",
                 phone="+1 (713) 555-1009", status="Hot", source="Event", deal_potential_cents=7_000_000, account=8, tags=["Priority"]),
            dict(full_name="James Kim", company_name="EduTech Academy", title="Founder", email="james@edutechacademy.com",
                 phone="+1 (617) 555-1010", status="Warm", source="LinkedIn", deal_potential_cents=500_000, account=9, tags=["New Lead"]),
        ],
        deal_specs=[
            dict(name="Apex Enterprise License", amount_cents=9_000_000, priority="High", source="Referral",
                 contact_name="Alice Monroe", contact_email="alice.monroe@apexsystems.com", account=0, stage_idx=2),
            dict(name="CloudVault Platform Deal", amount_cents=14_000_000, priority="High", source="Webinar",
                 contact_name="Brian Torres", contact_email="brian.torres@cloudvault.com", account=1, stage_idx=3),
            dict(name="DataBridge Analytics Suite", amount_cents=3_200_000, priority="Medium", source="LinkedIn",
                 contact_name="Cynthia Park", contact_email="cynthia.park@databridge.com", account=2, stage_idx=1),
            dict(name="NexGen Pilot Contract", amount_cents=1_800_000, priority="High", source="Conference",
                 contact_name="Derek Walsh", contact_email="derek@nexgenrobotics.io", account=3, stage_idx=0),
            dict(name="Ironclad Security Suite", amount_cents=4_500_000, priority="Medium", source="Website",
                 contact_name="Elena Gutierrez", contact_email="elena.g@ironcladsc.com", account=4, stage_idx=2),
            dict(name="Quantex Data Platform", amount_cents=25_000_000, priority="High", source="Cold Call",
                 contact_name="Frank Liu", contact_email="frank.liu@quantexfinancial.com", account=5, stage_idx=1),
            dict(name="HealthSync EHR Integration", amount_cents=6_000_000, priority="Medium", source="Referral",
                 contact_name="Grace Okonkwo", contact_email="grace.o@healthsyncusa.com", account=6, stage_idx=0),
            dict(name="RetailEdge POS Upgrade", amount_cents=800_000, priority="Low", source="Website",
                 contact_name="Henry Park", contact_email="henry@retailedge.com", account=7, stage_idx=0),
            dict(name="LogiTrack Fleet System", amount_cents=7_000_000, priority="High", source="Event",
                 contact_name="Isabella Cruz", contact_email="isabella.c@logitrack.com", account=8, stage_idx=3),
            dict(name="EduTech LMS License", amount_cents=500_000, priority="Low", source="LinkedIn",
                 contact_name="James Kim", contact_email="james@edutechacademy.com", account=9, stage_idx=1),
        ],
        task_specs=[
            dict(name="Prepare Q3 QBR deck for Apex", priority="High", stage_idx=1, parent_kind="account", parent_idx=0),
            dict(name="Send CloudVault proposal", priority="High", stage_idx=0, parent_kind="deal", parent_idx=1),
            dict(name="Schedule DataBridge product demo", priority="Medium", stage_idx=0, parent_kind="lead", parent_idx=2),
            dict(name="Follow up NexGen pilot terms", priority="High", stage_idx=1, parent_kind="deal", parent_idx=3),
            dict(name="Ironclad security questionnaire review", priority="Medium", stage_idx=0, parent_kind="account", parent_idx=4),
            dict(name="Quantex legal review", priority="High", stage_idx=2, parent_kind="deal", parent_idx=5),
            dict(name="HealthSync HIPAA docs collection", priority="Medium", stage_idx=1, parent_kind="account", parent_idx=6),
            dict(name="RetailEdge needs analysis", priority="Low", stage_idx=0, parent_kind="lead", parent_idx=7),
            dict(name="LogiTrack POC kickoff meeting", priority="High", stage_idx=3, parent_kind="deal", parent_idx=8),
            dict(name="EduTech pricing clarification", priority="Low", stage_idx=0, parent_kind="lead", parent_idx=9),
        ],
        activities=[
            dict(parent_kind="account", parent_idx=0, kind="meeting", direction=None, subject="Q3 roadmap review", body="Reviewed expansion plans and renewal timeline."),
            dict(parent_kind="account", parent_idx=1, kind="email", direction="outbound", subject="Enterprise proposal sent", body="Sent 3-year enterprise proposal with volume discount."),
            dict(parent_kind="lead", parent_idx=2, kind="call", direction="inbound", subject="Product inquiry", body="Cynthia asked detailed questions about API integrations."),
            dict(parent_kind="deal", parent_idx=3, kind="email", direction="outbound", subject="Pilot agreement draft", body="Sent pilot agreement with 60-day trial terms."),
            dict(parent_kind="account", parent_idx=4, kind="note", direction=None, subject="Compliance checklist", body="Completed initial security compliance checklist."),
            dict(parent_kind="deal", parent_idx=5, kind="meeting", direction=None, subject="Executive alignment call", body="CFO and COO both present — deal moving forward."),
            dict(parent_kind="lead", parent_idx=6, kind="call", direction="outbound", subject="Discovery call", body="Discussed current EHR pain points and integration needs."),
            dict(parent_kind="account", parent_idx=7, kind="note", direction=None, subject="Site visit notes", body="Visited retail location; noted legacy POS constraints."),
            dict(parent_kind="deal", parent_idx=8, kind="email", direction="inbound", subject="POC approved", body="Isabella confirmed internal budget approval for POC phase."),
            dict(parent_kind="lead", parent_idx=9, kind="email", direction="outbound", subject="LMS feature overview", body="Sent feature comparison sheet aligned to curriculum needs."),
        ],
    ),
    # ── Workspace 1: Sales Europe ────────────────────────────────────────────
    dict(
        tags=[
            ("GDPR Compliant", "#576BFF"),
            ("Strategic", "#8B5CF6"),
            ("Renewal", "#F59E0B"),
            ("Upsell", "#10B981"),
            ("Churned", "#EF4444"),
        ],
        accounts=[
            dict(name="BritSoft Ltd", industry="Software", segment="Enterprise", status="Champion",
                 size_employees=2100, revenue_cents=28_000_000_000, email="bd@britsoft.co.uk",
                 phone="+44 20 7946 0201", region="Europe", tags=["GDPR Compliant", "Strategic"]),
            dict(name="Parisian Digital", industry="Marketing", segment="Mid-Market", status="Growth",
                 size_employees=340, revenue_cents=4_500_000_000, email="bonjour@parisiandigital.fr",
                 phone="+33 1 4200 0202", region="Europe", tags=["Upsell"]),
            dict(name="BerlinByte GmbH", industry="Fintech", segment="Mid-Market", status="Strategic",
                 size_employees=580, revenue_cents=7_800_000_000, email="hallo@berlinbyte.de",
                 phone="+49 30 1234 0203", region="Europe", tags=["GDPR Compliant", "Strategic"]),
            dict(name="AmsterdamAI B.V.", industry="Artificial Intelligence", segment="Startup", status="Seed",
                 size_employees=22, revenue_cents=300_000_000, email="info@amsterdam.ai",
                 phone="+31 20 1234 0204", region="Europe", tags=["Upsell"]),
            dict(name="Nordic HealthCare AS", industry="Healthcare", segment="Enterprise", status="Champion",
                 size_employees=1600, revenue_cents=20_000_000_000, email="kontakt@nordichealthcare.no",
                 phone="+47 22 12 0205", region="Europe", tags=["Renewal"]),
            dict(name="MadridTech S.L.", industry="Telecom", segment="Enterprise", status="Growth",
                 size_employees=4200, revenue_cents=85_000_000_000, email="ventas@madridtech.es",
                 phone="+34 91 123 0206", region="Europe", tags=["GDPR Compliant"]),
            dict(name="Prague Analytics s.r.o.", industry="Data Analytics", segment="SMB", status="Growth",
                 size_employees=75, revenue_cents=600_000_000, email="info@pragueanalytics.cz",
                 phone="+420 2 1234 0207", region="Europe", tags=["Upsell"]),
            dict(name="Zurich Capital AG", industry="Finance", segment="Enterprise", status="Strategic",
                 size_employees=3100, revenue_cents=120_000_000_000, email="info@zurichcapital.ch",
                 phone="+41 44 123 0208", region="Europe", tags=["Strategic", "Renewal"]),
            dict(name="LisbonLogic Lda", industry="Logistics", segment="Mid-Market", status="Growth",
                 size_employees=310, revenue_cents=3_200_000_000, email="geral@lisbonlogic.pt",
                 phone="+351 21 123 0209", region="Europe", tags=["Upsell"]),
            dict(name="WarsawWave Sp. z o.o.", industry="E-commerce", segment="Mid-Market", status="Churned",
                 size_employees=200, revenue_cents=1_800_000_000, email="biuro@warsawwave.pl",
                 phone="+48 22 123 0210", region="Europe", tags=["Churned"]),
        ],
        leads=[
            dict(full_name="Oliver Wright", company_name="BritSoft Ltd", title="CISO", email="o.wright@britsoft.co.uk",
                 phone="+44 20 7946 1001", status="Hot", source="Referral", deal_potential_cents=12_000_000, account=0, tags=["Strategic"]),
            dict(full_name="Camille Dupont", company_name="Parisian Digital", title="CMO", email="c.dupont@parisiandigital.fr",
                 phone="+33 1 4200 1002", status="Warm", source="LinkedIn", deal_potential_cents=2_800_000, account=1, tags=["Upsell"]),
            dict(full_name="Klaus Bauer", company_name="BerlinByte GmbH", title="CTO", email="k.bauer@berlinbyte.de",
                 phone="+49 30 1234 1003", status="Qualified", source="Webinar", deal_potential_cents=5_500_000, account=2, tags=["GDPR Compliant"]),
            dict(full_name="Sophie van der Berg", company_name="AmsterdamAI B.V.", title="CEO", email="sophie@amsterdam.ai",
                 phone="+31 20 1234 1004", status="Hot", source="Conference", deal_potential_cents=1_200_000, account=3, tags=[]),
            dict(full_name="Erik Larsen", company_name="Nordic HealthCare AS", title="Head of IT", email="e.larsen@nordichealthcare.no",
                 phone="+47 22 12 1005", status="Warm", source="Referral", deal_potential_cents=9_000_000, account=4, tags=["Renewal"]),
            dict(full_name="María García", company_name="MadridTech S.L.", title="VP Enterprise Sales", email="m.garcia@madridtech.es",
                 phone="+34 91 123 1006", status="Qualified", source="Event", deal_potential_cents=18_000_000, account=5, tags=["Strategic"]),
            dict(full_name="Tomáš Novák", company_name="Prague Analytics s.r.o.", title="Director", email="t.novak@pragueanalytics.cz",
                 phone="+420 2 1234 1007", status="Cold", source="Website", deal_potential_cents=400_000, account=6, tags=["Upsell"]),
            dict(full_name="Hans Müller", company_name="Zurich Capital AG", title="CFO", email="h.muller@zurichcapital.ch",
                 phone="+41 44 123 1008", status="Hot", source="Referral", deal_potential_cents=30_000_000, account=7, tags=["Strategic"]),
            dict(full_name="Ana Ferreira", company_name="LisbonLogic Lda", title="COO", email="a.ferreira@lisbonlogic.pt",
                 phone="+351 21 123 1009", status="Warm", source="LinkedIn", deal_potential_cents=1_800_000, account=8, tags=["Upsell"]),
            dict(full_name="Aleksander Kowalski", company_name="WarsawWave Sp. z o.o.", title="CEO", email="a.kowalski@warsawwave.pl",
                 phone="+48 22 123 1010", status="Natural", source="Cold Call", deal_potential_cents=700_000, account=9, tags=[]),
        ],
        deal_specs=[
            dict(name="BritSoft Security Suite", amount_cents=12_000_000, priority="High", source="Referral",
                 contact_name="Oliver Wright", contact_email="o.wright@britsoft.co.uk", account=0, stage_idx=3),
            dict(name="Parisian CRM Expansion", amount_cents=2_800_000, priority="Medium", source="LinkedIn",
                 contact_name="Camille Dupont", contact_email="c.dupont@parisiandigital.fr", account=1, stage_idx=2),
            dict(name="BerlinByte Fintech Platform", amount_cents=5_500_000, priority="High", source="Webinar",
                 contact_name="Klaus Bauer", contact_email="k.bauer@berlinbyte.de", account=2, stage_idx=2),
            dict(name="AmsterdamAI Pilot", amount_cents=1_200_000, priority="High", source="Conference",
                 contact_name="Sophie van der Berg", contact_email="sophie@amsterdam.ai", account=3, stage_idx=0),
            dict(name="Nordic HealthCare Renewal", amount_cents=9_000_000, priority="High", source="Referral",
                 contact_name="Erik Larsen", contact_email="e.larsen@nordichealthcare.no", account=4, stage_idx=3),
            dict(name="MadridTech Enterprise License", amount_cents=18_000_000, priority="High", source="Event",
                 contact_name="María García", contact_email="m.garcia@madridtech.es", account=5, stage_idx=1),
            dict(name="Prague Analytics Starter", amount_cents=400_000, priority="Low", source="Website",
                 contact_name="Tomáš Novák", contact_email="t.novak@pragueanalytics.cz", account=6, stage_idx=0),
            dict(name="Zurich Capital Data Platform", amount_cents=30_000_000, priority="High", source="Referral",
                 contact_name="Hans Müller", contact_email="h.muller@zurichcapital.ch", account=7, stage_idx=1),
            dict(name="LisbonLogic Fleet Suite", amount_cents=1_800_000, priority="Medium", source="LinkedIn",
                 contact_name="Ana Ferreira", contact_email="a.ferreira@lisbonlogic.pt", account=8, stage_idx=1),
            dict(name="WarsawWave Win-Back", amount_cents=700_000, priority="Low", source="Cold Call",
                 contact_name="Aleksander Kowalski", contact_email="a.kowalski@warsawwave.pl", account=9, stage_idx=0),
        ],
        task_specs=[
            dict(name="Prepare GDPR compliance docs for BritSoft", priority="High", stage_idx=1, parent_kind="account", parent_idx=0),
            dict(name="Send Parisian Digital upsell proposal", priority="Medium", stage_idx=0, parent_kind="deal", parent_idx=1),
            dict(name="BerlinByte legal review (EU contract)", priority="High", stage_idx=2, parent_kind="deal", parent_idx=2),
            dict(name="AmsterdamAI technical scoping call", priority="High", stage_idx=0, parent_kind="lead", parent_idx=3),
            dict(name="Nordic HealthCare renewal negotiation", priority="High", stage_idx=1, parent_kind="deal", parent_idx=4),
            dict(name="MadridTech stakeholder mapping", priority="Medium", stage_idx=0, parent_kind="account", parent_idx=5),
            dict(name="Prague Analytics onboarding checklist", priority="Low", stage_idx=0, parent_kind="lead", parent_idx=6),
            dict(name="Zurich Capital executive briefing", priority="High", stage_idx=3, parent_kind="deal", parent_idx=7),
            dict(name="LisbonLogic demo environment setup", priority="Medium", stage_idx=1, parent_kind="deal", parent_idx=8),
            dict(name="WarsawWave churn analysis report", priority="Low", stage_idx=0, parent_kind="account", parent_idx=9),
        ],
        activities=[
            dict(parent_kind="account", parent_idx=0, kind="meeting", direction=None, subject="GDPR compliance workshop", body="Reviewed data handling requirements and DPA templates."),
            dict(parent_kind="deal", parent_idx=1, kind="email", direction="outbound", subject="Upsell opportunity identified", body="Shared new analytics module pricing."),
            dict(parent_kind="lead", parent_idx=2, kind="call", direction="inbound", subject="Fintech API questions", body="Klaus inquired about real-time data stream APIs."),
            dict(parent_kind="deal", parent_idx=3, kind="email", direction="outbound", subject="Pilot terms sent", body="Sent 90-day pilot agreement with SLA terms."),
            dict(parent_kind="account", parent_idx=4, kind="note", direction=None, subject="Renewal risk flagged", body="Budget approval pending; escalate to VP."),
            dict(parent_kind="deal", parent_idx=5, kind="meeting", direction=None, subject="Executive alignment", body="Product demo delivered to C-suite. Strong interest."),
            dict(parent_kind="lead", parent_idx=6, kind="call", direction="outbound", subject="Discovery call", body="Mapped out current analytics stack gaps."),
            dict(parent_kind="deal", parent_idx=7, kind="meeting", direction=None, subject="CFO briefing", body="Presented ROI case; CFO requested 30-day PoC."),
            dict(parent_kind="deal", parent_idx=8, kind="email", direction="inbound", subject="RFQ received", body="Ana sent formal RFQ for fleet management module."),
            dict(parent_kind="account", parent_idx=9, kind="note", direction=None, subject="Churn analysis", body="Customer left due to pricing; win-back possible via discount."),
        ],
    ),
    # ── Workspace 2: Asia Pacific ────────────────────────────────────────────
    dict(
        tags=[
            ("High Growth", "#10B981"),
            ("Government", "#576BFF"),
            ("Priority", "#FF5E15"),
            ("Partner", "#8B5CF6"),
            ("Compliance", "#F59E0B"),
        ],
        accounts=[
            dict(name="SingTech Pte. Ltd.", industry="Software", segment="Enterprise", status="Champion",
                 size_employees=1500, revenue_cents=18_000_000_000, email="info@singtech.sg",
                 phone="+65 6555 0301", region="Asia Pacific", tags=["High Growth", "Priority"]),
            dict(name="Tokyo Digital K.K.", industry="E-commerce", segment="Enterprise", status="Strategic",
                 size_employees=2800, revenue_cents=35_000_000_000, email="info@tokyodigital.co.jp",
                 phone="+81 3 1234 0302", region="Asia Pacific", tags=["Partner"]),
            dict(name="MumbaiTech Pvt. Ltd.", industry="Fintech", segment="Mid-Market", status="Growth",
                 size_employees=650, revenue_cents=8_000_000_000, email="bd@mumbaitech.in",
                 phone="+91 22 1234 0303", region="Asia Pacific", tags=["High Growth", "Compliance"]),
            dict(name="Seoul Systems Co.", industry="Semiconductors", segment="Enterprise", status="Champion",
                 size_employees=4500, revenue_cents=90_000_000_000, email="global@seoulsystems.kr",
                 phone="+82 2 1234 0304", region="Asia Pacific", tags=["Priority"]),
            dict(name="Sydney Analytics Pty", industry="Data Analytics", segment="Mid-Market", status="Growth",
                 size_employees=290, revenue_cents=3_800_000_000, email="hello@sydneyanalytics.com.au",
                 phone="+61 2 1234 0305", region="Asia Pacific", tags=["Partner"]),
            dict(name="Shanghai CloudCo", industry="Cloud Computing", segment="Enterprise", status="Strategic",
                 size_employees=3600, revenue_cents=55_000_000_000, email="bd@shanghaicloudco.cn",
                 phone="+86 21 1234 0306", region="Asia Pacific", tags=["Government", "Compliance"]),
            dict(name="Jakarta Logistics PT", industry="Logistics", segment="Mid-Market", status="Growth",
                 size_employees=480, revenue_cents=5_200_000_000, email="ops@jakartaLogistics.id",
                 phone="+62 21 1234 0307", region="Asia Pacific", tags=["High Growth"]),
            dict(name="Kuala Lumpur BioTech", industry="Biotechnology", segment="Startup", status="Seed",
                 size_employees=28, revenue_cents=200_000_000, email="team@klbiotech.my",
                 phone="+60 3 1234 0308", region="Asia Pacific", tags=["Compliance"]),
            dict(name="Bangkok Retail Group", industry="Retail", segment="SMB", status="Growth",
                 size_employees=150, revenue_cents=1_200_000_000, email="info@bangkokretail.th",
                 phone="+66 2 1234 0309", region="Asia Pacific", tags=["Partner"]),
            dict(name="Auckland Agri Solutions", industry="Agriculture", segment="SMB", status="Growth",
                 size_employees=60, revenue_cents=500_000_000, email="hello@aucklandagri.nz",
                 phone="+64 9 1234 0310", region="Asia Pacific", tags=["High Growth"]),
        ],
        leads=[
            dict(full_name="Mei Lin", company_name="SingTech Pte. Ltd.", title="CTO", email="mei.lin@singtech.sg",
                 phone="+65 6555 1001", status="Hot", source="Referral", deal_potential_cents=8_500_000, account=0, tags=["Priority"]),
            dict(full_name="Hiroshi Tanaka", company_name="Tokyo Digital K.K.", title="Head of Procurement", email="h.tanaka@tokyodigital.co.jp",
                 phone="+81 3 1234 1002", status="Qualified", source="Event", deal_potential_cents=15_000_000, account=1, tags=["Partner"]),
            dict(full_name="Priya Sharma", company_name="MumbaiTech Pvt. Ltd.", title="CEO", email="priya.s@mumbaitech.in",
                 phone="+91 22 1234 1003", status="Hot", source="Conference", deal_potential_cents=4_500_000, account=2, tags=["High Growth"]),
            dict(full_name="Ji-hoon Park", company_name="Seoul Systems Co.", title="VP Global Sales", email="jihoon.park@seoulsystems.kr",
                 phone="+82 2 1234 1004", status="Warm", source="Referral", deal_potential_cents=20_000_000, account=3, tags=["Priority"]),
            dict(full_name="Emma Thompson", company_name="Sydney Analytics Pty", title="Director", email="emma.t@sydneyanalytics.com.au",
                 phone="+61 2 1234 1005", status="Qualified", source="Webinar", deal_potential_cents=2_200_000, account=4, tags=["Partner"]),
            dict(full_name="Wei Zhang", company_name="Shanghai CloudCo", title="General Manager", email="w.zhang@shanghaicloudco.cn",
                 phone="+86 21 1234 1006", status="Cold", source="LinkedIn", deal_potential_cents=25_000_000, account=5, tags=["Government"]),
            dict(full_name="Budi Santoso", company_name="Jakarta Logistics PT", title="COO", email="budi.s@jakartaLogistics.id",
                 phone="+62 21 1234 1007", status="Warm", source="LinkedIn", deal_potential_cents=3_000_000, account=6, tags=["High Growth"]),
            dict(full_name="Aisha Rahman", company_name="Kuala Lumpur BioTech", title="CEO", email="aisha.r@klbiotech.my",
                 phone="+60 3 1234 1008", status="Hot", source="Website", deal_potential_cents=800_000, account=7, tags=["Compliance"]),
            dict(full_name="Somchai Wongdee", company_name="Bangkok Retail Group", title="Managing Director", email="somchai@bangkokretail.th",
                 phone="+66 2 1234 1009", status="Natural", source="Event", deal_potential_cents=900_000, account=8, tags=[]),
            dict(full_name="Charlotte Brown", company_name="Auckland Agri Solutions", title="Founder", email="charlotte@aucklandagri.nz",
                 phone="+64 9 1234 1010", status="Warm", source="Website", deal_potential_cents=400_000, account=9, tags=["High Growth"]),
        ],
        deal_specs=[
            dict(name="SingTech Platform License", amount_cents=8_500_000, priority="High", source="Referral",
                 contact_name="Mei Lin", contact_email="mei.lin@singtech.sg", account=0, stage_idx=3),
            dict(name="Tokyo Digital Enterprise Suite", amount_cents=15_000_000, priority="High", source="Event",
                 contact_name="Hiroshi Tanaka", contact_email="h.tanaka@tokyodigital.co.jp", account=1, stage_idx=2),
            dict(name="MumbaiTech Fintech Module", amount_cents=4_500_000, priority="High", source="Conference",
                 contact_name="Priya Sharma", contact_email="priya.s@mumbaitech.in", account=2, stage_idx=1),
            dict(name="Seoul Systems Global Deal", amount_cents=20_000_000, priority="High", source="Referral",
                 contact_name="Ji-hoon Park", contact_email="jihoon.park@seoulsystems.kr", account=3, stage_idx=2),
            dict(name="Sydney Analytics Platform", amount_cents=2_200_000, priority="Medium", source="Webinar",
                 contact_name="Emma Thompson", contact_email="emma.t@sydneyanalytics.com.au", account=4, stage_idx=1),
            dict(name="Shanghai Cloud Gov Contract", amount_cents=25_000_000, priority="High", source="LinkedIn",
                 contact_name="Wei Zhang", contact_email="w.zhang@shanghaicloudco.cn", account=5, stage_idx=0),
            dict(name="Jakarta Fleet Management", amount_cents=3_000_000, priority="Medium", source="LinkedIn",
                 contact_name="Budi Santoso", contact_email="budi.s@jakartaLogistics.id", account=6, stage_idx=1),
            dict(name="KL BioTech Pilot", amount_cents=800_000, priority="High", source="Website",
                 contact_name="Aisha Rahman", contact_email="aisha.r@klbiotech.my", account=7, stage_idx=0),
            dict(name="Bangkok Retail POS System", amount_cents=900_000, priority="Low", source="Event",
                 contact_name="Somchai Wongdee", contact_email="somchai@bangkokretail.th", account=8, stage_idx=0),
            dict(name="Auckland Agri IoT Suite", amount_cents=400_000, priority="Low", source="Website",
                 contact_name="Charlotte Brown", contact_email="charlotte@aucklandagri.nz", account=9, stage_idx=0),
        ],
        task_specs=[
            dict(name="Singapore data residency compliance check", priority="High", stage_idx=1, parent_kind="account", parent_idx=0),
            dict(name="Tokyo Digital contract localization (JP)", priority="High", stage_idx=2, parent_kind="deal", parent_idx=1),
            dict(name="MumbaiTech RBI compliance docs", priority="High", stage_idx=0, parent_kind="lead", parent_idx=2),
            dict(name="Seoul executive visit preparation", priority="High", stage_idx=1, parent_kind="deal", parent_idx=3),
            dict(name="Sydney Analytics POC environment", priority="Medium", stage_idx=0, parent_kind="deal", parent_idx=4),
            dict(name="Shanghai gov tender response", priority="High", stage_idx=3, parent_kind="deal", parent_idx=5),
            dict(name="Jakarta logistics API integration spec", priority="Medium", stage_idx=1, parent_kind="account", parent_idx=6),
            dict(name="KL BioTech NDA signing", priority="High", stage_idx=0, parent_kind="lead", parent_idx=7),
            dict(name="Bangkok site assessment visit", priority="Low", stage_idx=0, parent_kind="account", parent_idx=8),
            dict(name="Auckland IoT device compatibility test", priority="Low", stage_idx=0, parent_kind="lead", parent_idx=9),
        ],
        activities=[
            dict(parent_kind="account", parent_idx=0, kind="meeting", direction=None, subject="Singapore compliance briefing", body="Walked through PDPA requirements with legal team."),
            dict(parent_kind="deal", parent_idx=1, kind="email", direction="outbound", subject="Japanese contract draft", body="Sent localized contract draft with JPY pricing."),
            dict(parent_kind="lead", parent_idx=2, kind="call", direction="inbound", subject="Regulatory inquiry", body="Priya asked about RBI compliance certifications."),
            dict(parent_kind="deal", parent_idx=3, kind="meeting", direction=None, subject="Seoul HQ executive visit", body="Hosted Ji-hoon and VP team for product deep-dive."),
            dict(parent_kind="account", parent_idx=4, kind="email", direction="outbound", subject="POC confirmation", body="Emma confirmed POC start date and success criteria."),
            dict(parent_kind="deal", parent_idx=5, kind="note", direction=None, subject="Gov tender received", body="Received 120-page government tender document."),
            dict(parent_kind="account", parent_idx=6, kind="call", direction="outbound", subject="Integration discovery", body="Detailed discussion of ERP integration requirements."),
            dict(parent_kind="lead", parent_idx=7, kind="email", direction="outbound", subject="NDA sent", body="Sent mutual NDA for biotech IP protection."),
            dict(parent_kind="account", parent_idx=8, kind="note", direction=None, subject="Site visit notes", body="Bangkok flagship store assessed; POS migration planned."),
            dict(parent_kind="lead", parent_idx=9, kind="email", direction="outbound", subject="IoT compatibility sheet", body="Shared device compatibility matrix for farm sensors."),
        ],
    ),
    # ── Workspace 3: Enterprise Accounts ─────────────────────────────────────
    dict(
        tags=[
            ("Fortune 500", "#576BFF"),
            ("Multi-Year", "#10B981"),
            ("Expansion", "#F59E0B"),
            ("Executive", "#8B5CF6"),
            ("At Risk", "#EF4444"),
        ],
        accounts=[
            dict(name="Titan Industries", industry="Manufacturing", segment="Enterprise", status="Champion",
                 size_employees=12000, revenue_cents=250_000_000_000, email="procurement@titanind.com",
                 phone="+1 (312) 555-0401", region="North America", tags=["Fortune 500", "Multi-Year"]),
            dict(name="Pinnacle Pharmaceuticals", industry="Pharmaceutical", segment="Enterprise", status="Strategic",
                 size_employees=8500, revenue_cents=180_000_000_000, email="bd@pinnaclepharm.com",
                 phone="+1 (215) 555-0402", region="North America", tags=["Fortune 500", "Expansion"]),
            dict(name="GlobalBank Corp", industry="Banking", segment="Enterprise", status="Champion",
                 size_employees=25000, revenue_cents=500_000_000_000, email="enterprise@globalbankcorp.com",
                 phone="+1 (212) 555-0403", region="North America", tags=["Fortune 500", "Multi-Year"]),
            dict(name="SkyFlight Airlines", industry="Aviation", segment="Enterprise", status="Growth",
                 size_employees=18000, revenue_cents=120_000_000_000, email="tech@skyflightair.com",
                 phone="+1 (404) 555-0404", region="North America", tags=["Expansion"]),
            dict(name="MetaConstruct LLC", industry="Construction", segment="Enterprise", status="Strategic",
                 size_employees=5600, revenue_cents=75_000_000_000, email="it@metaconstruct.com",
                 phone="+1 (713) 555-0405", region="North America", tags=["At Risk"]),
            dict(name="PrimeMedia Group", industry="Media", segment="Enterprise", status="Champion",
                 size_employees=7200, revenue_cents=95_000_000_000, email="partnerships@primemedia.com",
                 phone="+1 (212) 555-0406", region="North America", tags=["Fortune 500", "Executive"]),
            dict(name="AutoDrive Corp", industry="Automotive", segment="Enterprise", status="Growth",
                 size_employees=22000, revenue_cents=320_000_000_000, email="tech@autodrivecorp.com",
                 phone="+1 (313) 555-0407", region="North America", tags=["Expansion", "Executive"]),
            dict(name="NovaMed Health System", industry="Healthcare", segment="Enterprise", status="Strategic",
                 size_employees=14000, revenue_cents=200_000_000_000, email="cio@novamedhealthsystem.com",
                 phone="+1 (617) 555-0408", region="North America", tags=["Fortune 500", "Multi-Year"]),
            dict(name="Pacific Energy Co.", industry="Energy", segment="Enterprise", status="Growth",
                 size_employees=9000, revenue_cents=140_000_000_000, email="bd@pacificenergy.com",
                 phone="+1 (415) 555-0409", region="North America", tags=["Expansion"]),
            dict(name="Crest Retail Chain", industry="Retail", segment="Enterprise", status="At Risk",
                 size_employees=31000, revenue_cents=280_000_000_000, email="enterprise@crestretail.com",
                 phone="+1 (918) 555-0410", region="North America", tags=["At Risk", "Fortune 500"]),
        ],
        leads=[
            dict(full_name="Richard Harmon", company_name="Titan Industries", title="CIO", email="r.harmon@titanind.com",
                 phone="+1 (312) 555-2001", status="Hot", source="Executive Referral", deal_potential_cents=50_000_000, account=0, tags=["Fortune 500"]),
            dict(full_name="Sandra Bell", company_name="Pinnacle Pharmaceuticals", title="SVP Technology", email="s.bell@pinnaclepharm.com",
                 phone="+1 (215) 555-2002", status="Qualified", source="Event", deal_potential_cents=35_000_000, account=1, tags=["Expansion"]),
            dict(full_name="Thomas Grant", company_name="GlobalBank Corp", title="Chief Digital Officer", email="t.grant@globalbankcorp.com",
                 phone="+1 (212) 555-2003", status="Hot", source="Referral", deal_potential_cents=80_000_000, account=2, tags=["Multi-Year"]),
            dict(full_name="Patricia Young", company_name="SkyFlight Airlines", title="CTO", email="p.young@skyflightair.com",
                 phone="+1 (404) 555-2004", status="Warm", source="Conference", deal_potential_cents=28_000_000, account=3, tags=["Executive"]),
            dict(full_name="Kevin Shaw", company_name="MetaConstruct LLC", title="VP IT", email="k.shaw@metaconstruct.com",
                 phone="+1 (713) 555-2005", status="Cold", source="Cold Call", deal_potential_cents=15_000_000, account=4, tags=["At Risk"]),
            dict(full_name="Michelle Stone", company_name="PrimeMedia Group", title="CTO", email="m.stone@primemedia.com",
                 phone="+1 (212) 555-2006", status="Qualified", source="Referral", deal_potential_cents=40_000_000, account=5, tags=["Executive"]),
            dict(full_name="George Adams", company_name="AutoDrive Corp", title="Head of Digital", email="g.adams@autodrivecorp.com",
                 phone="+1 (313) 555-2007", status="Warm", source="LinkedIn", deal_potential_cents=60_000_000, account=6, tags=["Expansion"]),
            dict(full_name="Helen Walker", company_name="NovaMed Health System", title="CIO", email="h.walker@novamedhealthsystem.com",
                 phone="+1 (617) 555-2008", status="Hot", source="Referral", deal_potential_cents=45_000_000, account=7, tags=["Multi-Year"]),
            dict(full_name="Daniel Ross", company_name="Pacific Energy Co.", title="VP Technology", email="d.ross@pacificenergy.com",
                 phone="+1 (415) 555-2009", status="Warm", source="Event", deal_potential_cents=32_000_000, account=8, tags=["Expansion"]),
            dict(full_name="Natalie Brooks", company_name="Crest Retail Chain", title="Head of IT", email="n.brooks@crestretail.com",
                 phone="+1 (918) 555-2010", status="Natural", source="Website", deal_potential_cents=20_000_000, account=9, tags=[]),
        ],
        deal_specs=[
            dict(name="Titan IIoT Platform — 5yr", amount_cents=50_000_000, priority="High", source="Executive Referral",
                 contact_name="Richard Harmon", contact_email="r.harmon@titanind.com", account=0, stage_idx=3),
            dict(name="Pinnacle Pharma SaaS Suite", amount_cents=35_000_000, priority="High", source="Event",
                 contact_name="Sandra Bell", contact_email="s.bell@pinnaclepharm.com", account=1, stage_idx=2),
            dict(name="GlobalBank Digital Transformation", amount_cents=80_000_000, priority="High", source="Referral",
                 contact_name="Thomas Grant", contact_email="t.grant@globalbankcorp.com", account=2, stage_idx=3),
            dict(name="SkyFlight Ops Platform", amount_cents=28_000_000, priority="High", source="Conference",
                 contact_name="Patricia Young", contact_email="p.young@skyflightair.com", account=3, stage_idx=1),
            dict(name="MetaConstruct PM Suite", amount_cents=15_000_000, priority="Medium", source="Cold Call",
                 contact_name="Kevin Shaw", contact_email="k.shaw@metaconstruct.com", account=4, stage_idx=0),
            dict(name="PrimeMedia Analytics Cloud", amount_cents=40_000_000, priority="High", source="Referral",
                 contact_name="Michelle Stone", contact_email="m.stone@primemedia.com", account=5, stage_idx=2),
            dict(name="AutoDrive Connected Platform", amount_cents=60_000_000, priority="High", source="LinkedIn",
                 contact_name="George Adams", contact_email="g.adams@autodrivecorp.com", account=6, stage_idx=1),
            dict(name="NovaMed Care Suite — 3yr", amount_cents=45_000_000, priority="High", source="Referral",
                 contact_name="Helen Walker", contact_email="h.walker@novamedhealthsystem.com", account=7, stage_idx=3),
            dict(name="Pacific Energy Grid Analytics", amount_cents=32_000_000, priority="Medium", source="Event",
                 contact_name="Daniel Ross", contact_email="d.ross@pacificenergy.com", account=8, stage_idx=1),
            dict(name="Crest Retail Omnichannel", amount_cents=20_000_000, priority="Low", source="Website",
                 contact_name="Natalie Brooks", contact_email="n.brooks@crestretail.com", account=9, stage_idx=0),
        ],
        task_specs=[
            dict(name="Titan 5-year contract legal review", priority="High", stage_idx=2, parent_kind="deal", parent_idx=0),
            dict(name="Pinnacle FDA compliance documentation", priority="High", stage_idx=1, parent_kind="account", parent_idx=1),
            dict(name="GlobalBank security audit prep", priority="High", stage_idx=3, parent_kind="deal", parent_idx=2),
            dict(name="SkyFlight air operations requirements", priority="High", stage_idx=0, parent_kind="lead", parent_idx=3),
            dict(name="MetaConstruct stakeholder interviews", priority="Medium", stage_idx=0, parent_kind="account", parent_idx=4),
            dict(name="PrimeMedia cloud architecture review", priority="High", stage_idx=1, parent_kind="deal", parent_idx=5),
            dict(name="AutoDrive connected vehicle specs", priority="High", stage_idx=0, parent_kind="lead", parent_idx=6),
            dict(name="NovaMed HIPAA enterprise agreement", priority="High", stage_idx=2, parent_kind="deal", parent_idx=7),
            dict(name="Pacific Energy grid integration spec", priority="Medium", stage_idx=1, parent_kind="deal", parent_idx=8),
            dict(name="Crest Retail discovery workshop", priority="Low", stage_idx=0, parent_kind="account", parent_idx=9),
        ],
        activities=[
            dict(parent_kind="deal", parent_idx=0, kind="meeting", direction=None, subject="5-year deal negotiation", body="Legal and procurement teams aligned on T&Cs."),
            dict(parent_kind="account", parent_idx=1, kind="email", direction="outbound", subject="Regulatory compliance package", body="Shared FDA 21 CFR Part 11 compliance documentation."),
            dict(parent_kind="deal", parent_idx=2, kind="meeting", direction=None, subject="Digital transformation summit", body="GlobalBank C-suite digital transformation roadmap session."),
            dict(parent_kind="lead", parent_idx=3, kind="call", direction="inbound", subject="Ops platform inquiry", body="Patricia asked about real-time flight ops analytics."),
            dict(parent_kind="account", parent_idx=4, kind="note", direction=None, subject="Risk flag: budget freeze", body="MetaConstruct CFO announced construction budget freeze for Q3."),
            dict(parent_kind="deal", parent_idx=5, kind="meeting", direction=None, subject="Cloud architecture review", body="Reviewed 3-tier cloud architecture with PrimeMedia engineering."),
            dict(parent_kind="lead", parent_idx=6, kind="call", direction="outbound", subject="Connected vehicle roadmap", body="Discussed OTA update requirements and edge compute needs."),
            dict(parent_kind="deal", parent_idx=7, kind="email", direction="inbound", subject="Contract redline received", body="Helen's legal team returned signed redlines."),
            dict(parent_kind="account", parent_idx=8, kind="email", direction="outbound", subject="Grid analytics demo", body="Sent interactive demo link for energy grid visualization."),
            dict(parent_kind="account", parent_idx=9, kind="note", direction=None, subject="Omnichannel gap analysis", body="Documented Crest's current POS and online channel gaps."),
        ],
    ),
    # ── Workspace 4: SMB Pipeline ────────────────────────────────────────────
    dict(
        tags=[
            ("Startup", "#10B981"),
            ("Quick Close", "#FF5E15"),
            ("Trial", "#F59E0B"),
            ("Referral", "#576BFF"),
            ("Churned", "#EF4444"),
        ],
        accounts=[
            dict(name="BrightBee Bakery", industry="Food & Beverage", segment="SMB", status="Growth",
                 size_employees=12, revenue_cents=150_000_000, email="hi@brightbeebakery.com",
                 phone="+1 (503) 555-0501", region="North America", tags=["Quick Close", "Referral"]),
            dict(name="GreenLeaf Landscaping", industry="Landscaping", segment="SMB", status="Growth",
                 size_employees=18, revenue_cents=200_000_000, email="info@greenleaflandscaping.com",
                 phone="+1 (602) 555-0502", region="North America", tags=["Referral"]),
            dict(name="PawPrint Pet Shop", industry="Pet Services", segment="SMB", status="Champion",
                 size_employees=8, revenue_cents=100_000_000, email="hello@pawprintpetshop.com",
                 phone="+1 (720) 555-0503", region="North America", tags=["Trial"]),
            dict(name="TechTutor Online", industry="Education", segment="SMB", status="Growth",
                 size_employees=5, revenue_cents=80_000_000, email="team@techtutor.io",
                 phone="+1 (512) 555-0504", region="North America", tags=["Startup", "Quick Close"]),
            dict(name="FitLife Gym", industry="Fitness", segment="SMB", status="Growth",
                 size_employees=22, revenue_cents=350_000_000, email="members@fitlifegym.com",
                 phone="+1 (305) 555-0505", region="North America", tags=["Trial"]),
            dict(name="Cozy Corner Café", industry="Food & Beverage", segment="SMB", status="Champion",
                 size_employees=10, revenue_cents=120_000_000, email="info@cozycornercafe.com",
                 phone="+1 (415) 555-0506", region="North America", tags=["Referral"]),
            dict(name="FixIt Auto Repairs", industry="Automotive Services", segment="SMB", status="Growth",
                 size_employees=15, revenue_cents=450_000_000, email="service@fixitautorepairs.com",
                 phone="+1 (214) 555-0507", region="North America", tags=["Quick Close"]),
            dict(name="SunRise Spa & Wellness", industry="Wellness", segment="SMB", status="Growth",
                 size_employees=9, revenue_cents=170_000_000, email="book@sunrisespa.com",
                 phone="+1 (480) 555-0508", region="North America", tags=["Trial"]),
            dict(name="LocalBrew Craft Beer", industry="Beverages", segment="SMB", status="Churned",
                 size_employees=7, revenue_cents=90_000_000, email="cheers@localbrewcraft.com",
                 phone="+1 (206) 555-0509", region="North America", tags=["Churned"]),
            dict(name="HomeFix Contractors", industry="Construction", segment="SMB", status="Growth",
                 size_employees=30, revenue_cents=600_000_000, email="info@homefixcontractors.com",
                 phone="+1 (619) 555-0510", region="North America", tags=["Referral", "Quick Close"]),
        ],
        leads=[
            dict(full_name="Sophie Turner", company_name="BrightBee Bakery", title="Owner", email="sophie@brightbeebakery.com",
                 phone="+1 (503) 555-3001", status="Hot", source="Referral", deal_potential_cents=200_000, account=0, tags=["Quick Close"]),
            dict(full_name="Marcus Green", company_name="GreenLeaf Landscaping", title="Owner", email="marcus@greenleaflandscaping.com",
                 phone="+1 (602) 555-3002", status="Warm", source="Website", deal_potential_cents=150_000, account=1, tags=["Referral"]),
            dict(full_name="Lily Chen", company_name="PawPrint Pet Shop", title="Manager", email="lily@pawprintpetshop.com",
                 phone="+1 (720) 555-3003", status="Qualified", source="Trial", deal_potential_cents=100_000, account=2, tags=["Trial"]),
            dict(full_name="Ryan Patel", company_name="TechTutor Online", title="Co-founder", email="ryan@techtutor.io",
                 phone="+1 (512) 555-3004", status="Hot", source="LinkedIn", deal_potential_cents=120_000, account=3, tags=["Startup"]),
            dict(full_name="Amanda Davis", company_name="FitLife Gym", title="Owner", email="amanda@fitlifegym.com",
                 phone="+1 (305) 555-3005", status="Warm", source="Referral", deal_potential_cents=300_000, account=4, tags=["Trial"]),
            dict(full_name="Carlos Rivera", company_name="Cozy Corner Café", title="Owner", email="carlos@cozycornercafe.com",
                 phone="+1 (415) 555-3006", status="Qualified", source="Referral", deal_potential_cents=150_000, account=5, tags=["Referral"]),
            dict(full_name="Tony Moretti", company_name="FixIt Auto Repairs", title="Founder", email="tony@fixitautorepairs.com",
                 phone="+1 (214) 555-3007", status="Hot", source="Cold Call", deal_potential_cents=200_000, account=6, tags=["Quick Close"]),
            dict(full_name="Jasmine Lee", company_name="SunRise Spa & Wellness", title="Owner", email="jasmine@sunrisespa.com",
                 phone="+1 (480) 555-3008", status="Warm", source="Instagram", deal_potential_cents=120_000, account=7, tags=["Trial"]),
            dict(full_name="Pete Novak", company_name="LocalBrew Craft Beer", title="Founder", email="pete@localbrewcraft.com",
                 phone="+1 (206) 555-3009", status="Natural", source="Website", deal_potential_cents=80_000, account=8, tags=[]),
            dict(full_name="Diana Hawkins", company_name="HomeFix Contractors", title="Owner", email="diana@homefixcontractors.com",
                 phone="+1 (619) 555-3010", status="Qualified", source="Referral", deal_potential_cents=400_000, account=9, tags=["Referral"]),
        ],
        deal_specs=[
            dict(name="BrightBee POS & Inventory", amount_cents=200_000, priority="High", source="Referral",
                 contact_name="Sophie Turner", contact_email="sophie@brightbeebakery.com", account=0, stage_idx=2),
            dict(name="GreenLeaf Scheduling Tool", amount_cents=150_000, priority="Medium", source="Website",
                 contact_name="Marcus Green", contact_email="marcus@greenleaflandscaping.com", account=1, stage_idx=1),
            dict(name="PawPrint CRM Starter", amount_cents=100_000, priority="Medium", source="Trial",
                 contact_name="Lily Chen", contact_email="lily@pawprintpetshop.com", account=2, stage_idx=3),
            dict(name="TechTutor LMS Plan", amount_cents=120_000, priority="High", source="LinkedIn",
                 contact_name="Ryan Patel", contact_email="ryan@techtutor.io", account=3, stage_idx=1),
            dict(name="FitLife Member Platform", amount_cents=300_000, priority="Medium", source="Referral",
                 contact_name="Amanda Davis", contact_email="amanda@fitlifegym.com", account=4, stage_idx=2),
            dict(name="Cozy Corner Loyalty App", amount_cents=150_000, priority="Medium", source="Referral",
                 contact_name="Carlos Rivera", contact_email="carlos@cozycornercafe.com", account=5, stage_idx=1),
            dict(name="FixIt Auto Workshop System", amount_cents=200_000, priority="High", source="Cold Call",
                 contact_name="Tony Moretti", contact_email="tony@fixitautorepairs.com", account=6, stage_idx=2),
            dict(name="SunRise Booking Platform", amount_cents=120_000, priority="Medium", source="Instagram",
                 contact_name="Jasmine Lee", contact_email="jasmine@sunrisespa.com", account=7, stage_idx=1),
            dict(name="LocalBrew Win-Back", amount_cents=80_000, priority="Low", source="Website",
                 contact_name="Pete Novak", contact_email="pete@localbrewcraft.com", account=8, stage_idx=0),
            dict(name="HomeFix Project Manager Pro", amount_cents=400_000, priority="High", source="Referral",
                 contact_name="Diana Hawkins", contact_email="diana@homefixcontractors.com", account=9, stage_idx=3),
        ],
        task_specs=[
            dict(name="BrightBee POS demo call", priority="High", stage_idx=0, parent_kind="deal", parent_idx=0),
            dict(name="GreenLeaf free trial setup", priority="Medium", stage_idx=1, parent_kind="deal", parent_idx=1),
            dict(name="PawPrint onboarding walkthrough", priority="Medium", stage_idx=3, parent_kind="account", parent_idx=2),
            dict(name="TechTutor pricing follow-up", priority="High", stage_idx=0, parent_kind="lead", parent_idx=3),
            dict(name="FitLife member import assistance", priority="Medium", stage_idx=1, parent_kind="deal", parent_idx=4),
            dict(name="Cozy Corner app branding review", priority="Low", stage_idx=0, parent_kind="deal", parent_idx=5),
            dict(name="FixIt invoice software migration", priority="High", stage_idx=1, parent_kind="deal", parent_idx=6),
            dict(name="SunRise calendar sync setup", priority="Medium", stage_idx=0, parent_kind="lead", parent_idx=7),
            dict(name="LocalBrew discount offer preparation", priority="Low", stage_idx=0, parent_kind="account", parent_idx=8),
            dict(name="HomeFix team training session", priority="High", stage_idx=2, parent_kind="account", parent_idx=9),
        ],
        activities=[
            dict(parent_kind="deal", parent_idx=0, kind="call", direction="inbound", subject="POS requirements call", body="Sophie explained bakery shift hours and multi-location needs."),
            dict(parent_kind="deal", parent_idx=1, kind="email", direction="outbound", subject="Trial activation link", body="Sent 14-day free trial activation email."),
            dict(parent_kind="account", parent_idx=2, kind="note", direction=None, subject="Trial feedback positive", body="Lily loves the contact timeline; wants bulk import."),
            dict(parent_kind="lead", parent_idx=3, kind="email", direction="inbound", subject="Pricing question", body="Ryan asked if annual plan includes onboarding support."),
            dict(parent_kind="deal", parent_idx=4, kind="meeting", direction=None, subject="Data migration planning", body="Mapped current membership database fields to new system."),
            dict(parent_kind="deal", parent_idx=5, kind="email", direction="outbound", subject="Branding mock-up sent", body="Shared loyalty app mock-up with Cozy Corner branding."),
            dict(parent_kind="deal", parent_idx=6, kind="call", direction="outbound", subject="Migration timeline agreed", body="Tony confirmed 2-week migration window in September."),
            dict(parent_kind="lead", parent_idx=7, kind="email", direction="inbound", subject="Integration question", body="Jasmine asked about Google Calendar two-way sync."),
            dict(parent_kind="account", parent_idx=8, kind="note", direction=None, subject="Churn reason recorded", body="LocalBrew switched to competitor due to pricing."),
            dict(parent_kind="account", parent_idx=9, kind="meeting", direction=None, subject="Team training session", body="Ran 2-hour onboarding training for 8 HomeFix staff."),
        ],
    ),
]


# ---------------------------------------------------------------------------
# Core seeding logic
# ---------------------------------------------------------------------------

async def _get_deal_pipeline_stages(session, workspace_id) -> tuple[list, list]:
    """Return (deal_stages, task_stages) sorted by position."""
    deal_pipeline_row = await session.execute(
        select(Pipeline).where(
            Pipeline.workspace_id == workspace_id,
            Pipeline.kind == "deal",
        )
    )
    deal_pipeline = deal_pipeline_row.scalar_one_or_none()
    task_pipeline_row = await session.execute(
        select(Pipeline).where(
            Pipeline.workspace_id == workspace_id,
            Pipeline.kind == "task",
        )
    )
    task_pipeline = task_pipeline_row.scalar_one_or_none()

    deal_stages, task_stages = [], []
    if deal_pipeline:
        rows = await session.execute(
            select(PipelineStage)
            .where(PipelineStage.pipeline_id == deal_pipeline.id)
            .order_by(PipelineStage.position)
        )
        deal_stages = list(rows.scalars().all())

    if task_pipeline:
        rows = await session.execute(
            select(PipelineStage)
            .where(PipelineStage.pipeline_id == task_pipeline.id)
            .order_by(PipelineStage.position)
        )
        task_stages = list(rows.scalars().all())

    return deal_stages, task_stages, deal_pipeline, task_pipeline


async def seed_workspace(session, ws: Workspace, org_id, owner_id, ws_data: dict) -> str:
    # Skip if already seeded
    existing = await session.execute(
        select(Account.id).where(
            Account.workspace_id == ws.id,
            Account.name == ws_data["accounts"][0]["name"],
        )
    )
    if existing.first():
        return "skipped (already seeded)"

    deal_stages, task_stages, deal_pipeline, task_pipeline = await _get_deal_pipeline_stages(
        session, ws.id
    )

    # --- Tags ---
    tag_by_name: dict[str, Tag] = {}
    for name, color in ws_data["tags"]:
        row = await session.execute(
            select(Tag).where(
                Tag.workspace_id == ws.id,
                Tag.name == name,
                Tag.deleted_at.is_(None),
            )
        )
        tag = row.scalar_one_or_none()
        if tag is None:
            tag = Tag(workspace_id=ws.id, name=name, color=color)
            session.add(tag)
            await session.flush()
        tag_by_name[name] = tag

    def tag_record(kind: str, record_id, names: list[str]) -> None:
        for n in names:
            if n in tag_by_name:
                session.add(RecordTag(
                    workspace_id=ws.id,
                    tag_id=tag_by_name[n].id,
                    record_kind=kind,
                    record_id=record_id,
                    created_at=datetime.datetime.now(UTC),
                ))

    # --- Accounts ---
    accounts: list[Account] = []
    for i, spec in enumerate(ws_data["accounts"]):
        spec = dict(spec)
        tag_names = spec.pop("tags")
        account = Account(
            organization_id=org_id,
            workspace_id=ws.id,
            owner_user_id=owner_id,
            last_activity_at=days_ago(i + 1),
            **spec,
        )
        session.add(account)
        await session.flush()
        tag_record("account", account.id, tag_names)
        accounts.append(account)

    # --- Leads ---
    leads: list[Lead] = []
    for i, spec in enumerate(ws_data["leads"]):
        spec = dict(spec)
        tag_names = spec.pop("tags")
        account_idx = spec.pop("account")
        first_name, middle_name, last_name = split_full_name(spec.get("full_name"))
        lead = Lead(
            organization_id=org_id,
            workspace_id=ws.id,
            owner_user_id=owner_id,
            account_id=accounts[account_idx].id if account_idx is not None else None,
            last_activity_at=days_ago(i + 1),
            first_name=first_name,
            middle_name=middle_name,
            last_name=last_name,
            **spec,
        )
        session.add(lead)
        await session.flush()
        tag_record("lead", lead.id, tag_names)
        leads.append(lead)

    # --- Deals ---
    deals: list[Deal] = []
    if deal_stages and deal_pipeline:
        for i, spec in enumerate(ws_data["deal_specs"]):
            spec = dict(spec)
            account_idx = spec.pop("account")
            stage_idx = spec.pop("stage_idx")
            stage = deal_stages[min(stage_idx, len(deal_stages) - 1)]
            deal = Deal(
                organization_id=org_id,
                workspace_id=ws.id,
                owner_user_id=owner_id,
                account_id=accounts[account_idx].id,
                pipeline_id=deal_pipeline.id,
                stage_id=stage.id,
                close_date=(datetime.date.today() + datetime.timedelta(days=30 * (i + 1))),
                win_probability=min(10 + i * 8, 90),
                last_activity_at=days_ago(i + 1),
                **spec,
            )
            session.add(deal)
            await session.flush()
            deals.append(deal)

    # --- Tasks ---
    tasks: list[Task] = []
    if task_stages and task_pipeline:
        for i, spec in enumerate(ws_data["task_specs"]):
            spec = dict(spec)
            stage_idx = spec.pop("stage_idx")
            parent_kind = spec.pop("parent_kind")
            parent_idx = spec.pop("parent_idx")
            stage = task_stages[min(stage_idx, len(task_stages) - 1)]

            if parent_kind == "account":
                parent_id = accounts[parent_idx].id
            elif parent_kind == "lead":
                parent_id = leads[parent_idx].id
            elif parent_kind == "deal" and deals:
                parent_id = deals[parent_idx].id
            else:
                parent_id = None
                parent_kind = None

            task = Task(
                organization_id=org_id,
                workspace_id=ws.id,
                owner_user_id=owner_id,
                assignee_user_id=owner_id,
                pipeline_id=task_pipeline.id,
                stage_id=stage.id,
                parent_kind=parent_kind,
                parent_id=parent_id,
                due_at=days_ago(-(i + 3)),
                **spec,
            )
            session.add(task)
            await session.flush()
            tasks.append(task)

    # --- Activities ---
    for i, spec in enumerate(ws_data["activities"]):
        spec = dict(spec)
        parent_kind = spec.pop("parent_kind")
        parent_idx = spec.pop("parent_idx")

        if parent_kind == "account":
            parent_id = accounts[parent_idx].id
        elif parent_kind == "lead":
            parent_id = leads[parent_idx].id
        elif parent_kind == "deal" and deals:
            parent_id = deals[parent_idx].id
        else:
            continue

        session.add(Activity(
            organization_id=org_id,
            workspace_id=ws.id,
            actor_user_id=owner_id,
            parent_kind=parent_kind,
            parent_id=parent_id,
            occurred_at=days_ago(i + 1, hour=9 + i % 8),
            **spec,
        ))

    counts = (
        f"{len(accounts)} accounts, {len(leads)} leads, "
        f"{len(deals)} deals, {len(tasks)} tasks, "
        f"{len(ws_data['activities'])} activities"
    )
    return f"seeded {counts}"


async def main(email: str) -> None:
    set_rls_bypass(True)
    async with async_session_factory() as session:
        await apply_session_rls(session)

        # Look up user
        user_row = await session.execute(select(User).where(User.email == email))
        user = user_row.scalar_one_or_none()
        if user is None:
            print(f"User not found: {email}")
            sys.exit(1)

        # Get or create organization
        org_rows = await session.execute(
            select(Organization)
            .join(Membership, Membership.organization_id == Organization.id)
            .where(Membership.user_id == user.id, Membership.status == "active")
        )
        orgs = list(org_rows.scalars().all())
        if not orgs:
            print(f"User {email} has no organizations — please sign up fully in the app first.")
            sys.exit(1)

        org = orgs[0]
        print(f"Using organization: {org.name} ({org.id})")

        # Get existing workspaces
        ws_rows = await session.execute(
            select(Workspace).where(
                Workspace.organization_id == org.id,
                Workspace.deleted_at.is_(None),
            )
        )
        existing_workspaces = {ws.name: ws for ws in ws_rows.scalars().all()}
        print(f"Existing workspaces: {list(existing_workspaces.keys())}")

        # Create missing workspaces (with pipelines)
        from app.modules.workspace.service import WorkspaceService
        ws_service = WorkspaceService(session)

        workspace_list: list[Workspace] = []
        for i, ws_spec in enumerate(WORKSPACES):
            ws_name = ws_spec["name"]
            if ws_name in existing_workspaces:
                ws = existing_workspaces[ws_name]
                print(f"  Workspace exists: {ws_name}")
            else:
                try:
                    ws = await ws_service.create(
                        organization_id=org.id,
                        name=ws_name,
                        timezone=ws_spec.get("timezone"),
                        currency=ws_spec.get("currency"),
                        locale=ws_spec.get("locale"),
                    )
                    print(f"  Created workspace: {ws_name}")
                except Exception as exc:
                    print(f"  Failed to create workspace '{ws_name}': {exc}")
                    continue
            workspace_list.append(ws)

        await session.flush()

        # Seed data into each workspace
        ws_data_list = WS_DATA[: len(workspace_list)]
        for ws, ws_data in zip(workspace_list, ws_data_list):
            result = await seed_workspace(session, ws, org.id, user.id, ws_data)
            print(f"  [{ws.name}] {result}")

        await session.commit()
        print("\nDone.")


if __name__ == "__main__":
    target_email = sys.argv[1] if len(sys.argv) > 1 else "monsieur.sarwar+2@gmail.com"
    asyncio.run(main(target_email))
