"""Seed DISTINCT deal/task pipelines into each workspace of a given user.

Each workspace gets a different pipeline template (cycled by index) so the
workspace-scoping is visibly different when switching workspaces.

Usage:
    python -m scripts.seed_pipelines monsieur.sarwar+2@gmail.com
"""

from __future__ import annotations

import asyncio
import sys

from sqlalchemy import select

from app.db.rls import apply_session_rls, set_rls_bypass
from app.db.session import async_session_factory
from app.modules.auth.models import User
from app.modules.organization.models import Membership, Organization, Workspace
from app.modules.pipeline.models import Pipeline
from app.modules.pipeline.repository import PipelineRepository

# Each template is a list of pipelines. A pipeline is a dict with:
#   kind: "deal" | "task"
#   name: str
#   stages: list of (name, color, is_terminal, win)
TEMPLATES: list[dict] = [
    {
        "label": "Enterprise Sales",
        "pipelines": [
            {
                "kind": "deal",
                "name": "Enterprise Sales",
                "stages": [
                    ("Prospecting", "#94A3B8", False, False),
                    ("Discovery", "#576BFF", False, False),
                    ("Proposal", "#F59E0B", False, False),
                    ("Contract", "#8B5CF6", False, False),
                    ("Closed Won", "#10B981", True, True),
                    ("Closed Lost", "#EF4444", True, False),
                ],
            },
            {
                "kind": "task",
                "name": "Engineering Board",
                "stages": [
                    ("Backlog", "#94A3B8", False, False),
                    ("In Progress", "#576BFF", False, False),
                    ("Code Review", "#F59E0B", False, False),
                    ("Shipped", "#10B981", True, False),
                ],
            },
        ],
    },
    {
        "label": "Inbound Growth",
        "pipelines": [
            {
                "kind": "deal",
                "name": "Inbound Funnel",
                "stages": [
                    ("New Lead", "#94A3B8", False, False),
                    ("Contacted", "#576BFF", False, False),
                    ("Demo Booked", "#F42AA4", False, False),
                    ("Trial", "#F59E0B", False, False),
                    ("Won", "#10B981", True, True),
                    ("Lost", "#EF4444", True, False),
                ],
            },
            {
                "kind": "task",
                "name": "Marketing Board",
                "stages": [
                    ("Ideas", "#94A3B8", False, False),
                    ("Drafting", "#576BFF", False, False),
                    ("Scheduled", "#F59E0B", False, False),
                    ("Published", "#10B981", True, False),
                ],
            },
        ],
    },
    {
        "label": "Partnerships",
        "pipelines": [
            {
                "kind": "deal",
                "name": "Channel Pipeline",
                "stages": [
                    ("Sourced", "#94A3B8", False, False),
                    ("Vetting", "#576BFF", False, False),
                    ("Co-Sell", "#8B5CF6", False, False),
                    ("Agreement", "#F59E0B", False, False),
                    ("Activated", "#10B981", True, True),
                    ("Dropped", "#EF4444", True, False),
                ],
            },
            {
                "kind": "task",
                "name": "Operations Board",
                "stages": [
                    ("To Triage", "#94A3B8", False, False),
                    ("Working", "#576BFF", False, False),
                    ("Blocked", "#EF4444", False, False),
                    ("Done", "#10B981", True, False),
                ],
            },
        ],
    },
]


async def seed_workspace(session, ws: Workspace, org_id, template: dict) -> str:
    # Idempotent: skip if this workspace already has any non-deleted pipeline.
    existing = await session.execute(
        select(Pipeline.id).where(
            Pipeline.workspace_id == ws.id, Pipeline.deleted_at.is_(None)
        )
    )
    if existing.first():
        return "skipped (already has pipelines)"

    repo = PipelineRepository(session)
    created = []
    for spec in template["pipelines"]:
        pipeline = await repo.create(
            organization_id=org_id,
            workspace_id=ws.id,
            kind=spec["kind"],
            name=spec["name"],
            is_default=True,
        )
        for i, (name, color, is_terminal, win) in enumerate(spec["stages"]):
            await repo.create_stage(
                pipeline_id=pipeline.id,
                workspace_id=ws.id,
                name=name,
                color=color,
                position=i,
                is_default=(i == 0),
                is_terminal=is_terminal,
                win=win,
            )
        created.append(f"{spec['name']} ({len(spec['stages'])} stages)")
    return f"seeded [{template['label']}]: " + ", ".join(created)


async def main(email: str) -> None:
    set_rls_bypass(True)
    async with async_session_factory() as session:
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

        # Flatten all workspaces across orgs so each gets a distinct template.
        ws_index = 0
        for org in orgs:
            ws_rows = await session.execute(
                select(Workspace)
                .where(Workspace.organization_id == org.id, Workspace.deleted_at.is_(None))
                .order_by(Workspace.created_at)
            )
            for ws in ws_rows.scalars().all():
                template = TEMPLATES[ws_index % len(TEMPLATES)]
                result = await seed_workspace(session, ws, org.id, template)
                print(f"[{org.name} / {ws.name}] {result}")
                ws_index += 1

        await session.commit()
        print("Done.")


if __name__ == "__main__":
    target_email = sys.argv[1] if len(sys.argv) > 1 else "monsieur.sarwar+2@gmail.com"
    asyncio.run(main(target_email))
