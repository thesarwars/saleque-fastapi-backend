"""AuthService — business logic for EPIC-01 (implemented per story PR)."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.audit_log.service import AuditLogService
from app.modules.auth.repository import OAuthAccountRepository, SessionRepository, UserRepository
from app.modules.organization.service import OrganizationService


class AuthService:
    """Public auth contract; methods ship in PR1–PR6."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self.users = UserRepository(session)
        self.sessions = SessionRepository(session)
        self.oauth_accounts = OAuthAccountRepository(session)
        self.organizations = OrganizationService(session)
        self.audit = AuditLogService(session)
