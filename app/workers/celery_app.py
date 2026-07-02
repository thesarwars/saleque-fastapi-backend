from celery import Celery

from app.core.config import get_settings

settings = get_settings()

celery_app = Celery(
    "saleque",
    broker=settings.redis_url,
    backend=settings.redis_url,
)

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
)

celery_app.autodiscover_tasks(["app.workers"], related_name="tasks")

# P3 (EPIC-19 sign-off) — import beat schedules so `celery_app.conf.beat_schedule`
# is actually populated as soon as this module loads. `autodiscover_tasks`
# above only imports `app.workers.tasks` (the `related_name="tasks"` package),
# never `app.workers.schedules` — without this explicit import,
# `schedules.py`'s `celery_app.conf.beat_schedule = {...}` assignment never
# runs and any `celery -A app.workers.celery_app:celery_app beat` invocation
# would see an empty schedule (the sweeps would silently never run). Must be
# imported LAST (after `celery_app` is fully constructed above) because
# `schedules.py` imports `celery_app` back from this module — importing any
# earlier would hit a partially-initialized module.
from app.workers import schedules as schedules  # noqa: E402,F401
