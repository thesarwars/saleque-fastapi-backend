from fastapi import APIRouter

from app.modules.auth.api.internal import router as auth_router

router = APIRouter()

router.include_router(auth_router, prefix="/auth")
