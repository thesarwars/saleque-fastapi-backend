from fastapi import APIRouter

from app.modules.auth.api.internal import router as auth_router
from app.modules.invite.api.internal import router as invite_router
from app.modules.organization.api.internal import router as member_router
from app.modules.workspace.api.internal import router as workspace_router

router = APIRouter()

router.include_router(auth_router, prefix="/auth")
router.include_router(workspace_router)
router.include_router(invite_router)
router.include_router(member_router)
