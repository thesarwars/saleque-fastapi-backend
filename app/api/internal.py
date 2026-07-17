from fastapi import APIRouter

from app.modules.account.api.internal import router as account_router
from app.modules.activity.api.internal import router as activity_router
from app.modules.analytics.api.internal import router as analytics_router
from app.modules.attachment.api.internal import router as attachment_router
from app.modules.audit_log.api.internal import router as audit_log_router
from app.modules.auth.api.internal import router as auth_router
from app.modules.calendar.api.internal import router as calendar_router
from app.modules.csvio.api.internal import record_router as csvio_record_router
from app.modules.csvio.api.internal import router as csvio_router
from app.modules.custom_field.api.internal import cf_router, cf_value_router
from app.modules.deal.api.internal import router as deal_router
from app.modules.email_setup.api.internal import router as email_setup_router
from app.modules.get_started.api.internal import router as get_started_router
from app.modules.integration.api.internal import router as integration_router
from app.modules.invite.api.internal import router as invite_router
from app.modules.lead.api.internal import router as lead_router
from app.modules.mailbox.api.internal import router as mailbox_router
from app.modules.notification.api.internal import (
    preferences_router as notification_pref_router,
)
from app.modules.notification.api.internal import router as notification_router
from app.modules.onboarding.api.internal import router as onboarding_router
from app.modules.organization.api.internal import router as member_router
from app.modules.pipeline.api.internal import router as pipeline_router
from app.modules.realtime.api.internal import router as realtime_router
from app.modules.report.api.internal import router as report_router
from app.modules.search.api.internal import router as search_router
from app.modules.subscription.api.internal import router as billing_router
from app.modules.tag.api.internal import record_tag_router, tag_router
from app.modules.task.api.internal import router as task_router
from app.modules.trash.api.internal import router as trash_router
from app.modules.workspace.api.internal import router as workspace_router

router = APIRouter()

router.include_router(auth_router, prefix="/auth")
router.include_router(workspace_router)
router.include_router(invite_router)
router.include_router(member_router)
router.include_router(lead_router)
router.include_router(tag_router)
router.include_router(record_tag_router)
router.include_router(cf_router)
router.include_router(cf_value_router)
router.include_router(pipeline_router)
router.include_router(account_router)
router.include_router(activity_router)
router.include_router(deal_router)
router.include_router(task_router)
router.include_router(attachment_router)
router.include_router(notification_router)
router.include_router(notification_pref_router)
router.include_router(search_router)
router.include_router(realtime_router)
router.include_router(integration_router)
router.include_router(report_router)
router.include_router(analytics_router)
router.include_router(onboarding_router)
router.include_router(get_started_router)
router.include_router(trash_router)
router.include_router(audit_log_router)
router.include_router(csvio_router)
router.include_router(csvio_record_router)
router.include_router(calendar_router)
router.include_router(billing_router)
router.include_router(email_setup_router)
router.include_router(mailbox_router)
