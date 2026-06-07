"""Import all ORM models so Alembic metadata is complete."""

from app.modules.audit_log.models import AuditLog
from app.modules.auth.models import OAuthAccount, User, UserSession
from app.modules.invite.models import Invite
from app.modules.organization.models import Membership, Organization, Workspace, WorkspaceMember
from app.modules.role.models import Role, RolePermission

__all__ = [
    "AuditLog",
    "Invite",
    "Membership",
    "OAuthAccount",
    "Organization",
    "Role",
    "RolePermission",
    "User",
    "UserSession",
    "Workspace",
    "WorkspaceMember",
]
