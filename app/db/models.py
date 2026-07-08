"""Import all ORM models so Alembic metadata is complete."""

from app.modules.account.models import Account
from app.modules.activity.models import Activity
from app.modules.attachment.models import Attachment, AttachmentLink
from app.modules.audit_log.models import AuditLog
from app.modules.auth.models import OAuthAccount, User, UserSession
from app.modules.csvio.models import CsvJob
from app.modules.custom_field.models import CustomField, CustomFieldValue
from app.modules.invite.models import Invite
from app.modules.lead.models import Lead
from app.modules.organization.models import Membership, Organization, Workspace, WorkspaceMember
from app.modules.pipeline.models import Pipeline, PipelineStage
from app.modules.realtime.models import WebPushSubscription
from app.modules.report.models import Report
from app.modules.role.models import Role, RolePermission
from app.modules.subscription.models import (
    BillingMethod,
    CreditBalance,
    CreditLedger,
    Invoice,
    Subscription,
)
from app.modules.tag.models import RecordTag, Tag
from app.modules.task.models import Task, TaskTimeEntry

__all__ = [
    "Account",
    "Activity",
    "Attachment",
    "AttachmentLink",
    "AuditLog",
    "BillingMethod",
    "CreditBalance",
    "CreditLedger",
    "CsvJob",
    "CustomField",
    "CustomFieldValue",
    "Invite",
    "Invoice",
    "Lead",
    "Membership",
    "OAuthAccount",
    "Organization",
    "Pipeline",
    "PipelineStage",
    "RecordTag",
    "Report",
    "Role",
    "RolePermission",
    "Subscription",
    "Tag",
    "Task",
    "TaskTimeEntry",
    "User",
    "UserSession",
    "WebPushSubscription",
    "Workspace",
    "WorkspaceMember",
]
