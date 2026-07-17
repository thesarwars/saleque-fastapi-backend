"""Celery task modules — imported so @celery_app.task decorators register with the worker."""

from app.workers.tasks import attachments as attachments  # noqa: F401
from app.workers.tasks import billing as billing  # noqa: F401
from app.workers.tasks import calendar_sync as calendar_sync  # noqa: F401
from app.workers.tasks import csvio as csvio  # noqa: F401
from app.workers.tasks import email as email  # noqa: F401
from app.workers.tasks import integrations as integrations  # noqa: F401
from app.workers.tasks import mail_bin_purge as mail_bin_purge  # noqa: F401
from app.workers.tasks import mail_scheduled_send as mail_scheduled_send  # noqa: F401
from app.workers.tasks import mail_sync as mail_sync  # noqa: F401
from app.workers.tasks import notifications as notifications  # noqa: F401
from app.workers.tasks import recurring_tasks as recurring_tasks  # noqa: F401
from app.workers.tasks import search as search  # noqa: F401
from app.workers.tasks import task_timers as task_timers  # noqa: F401
from app.workers.tasks import trash_purge as trash_purge  # noqa: F401
