import os

from celery import Celery
from dotenv import load_dotenv

load_dotenv()

from app.workers import crawl_pacing  # noqa: F401
from app.core.crawl_concurrency import worker_concurrency
from app.core.discovery_limits import daily_discovery_limit

redis_url = os.environ.get("REDIS_URL", "redis://localhost:6379/0")

app = Celery(
    "crawler_tasks", broker=redis_url, backend=redis_url, include=["app.workers.tasks"]
)

from kombu import Queue

app.conf.update(
    broker_connection_retry_on_startup=True,
    broker_connection_max_retries=None,
    broker_transport_options={
        "socket_timeout": 1.5,
        "socket_connect_timeout": 1.5,
    },
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="Asia/Ho_Chi_Minh",
    enable_utc=True,
    worker_concurrency=worker_concurrency(),
    task_acks_late=True,
    worker_prefetch_multiplier=1,
    task_queues=(
        Queue("preflight_queue"),
        Queue("deep_crawl_queue"),
        Queue("default"),
        Queue("celery"),
    ),
    task_routes={
        "app.workers.tasks.preflight_candidate_task": {"queue": "preflight_queue"},
        "app.workers.tasks.process_tiktok_profile": {"queue": "deep_crawl_queue"},
        "app.workers.tasks.process_facebook_profile": {"queue": "deep_crawl_queue"},
        "app.workers.tasks.process_instagram_profile": {"queue": "deep_crawl_queue"},
        "app.workers.tasks.run_retrain_pipeline": {"queue": "default"},
        "app.workers.tasks.weekly_discover_new_creators_task": {"queue": "default"},
        "app.workers.tasks.auto_refresh_creators_in_db_task": {"queue": "default"},
    },
)

from celery.schedules import crontab

app.conf.beat_schedule = {
    # 1. Tự động retrain AI lúc 2h sáng Chủ Nhật hàng tuần
    "auto-retrain-every-sunday": {
        "task": "app.workers.tasks.run_retrain_pipeline",
        "schedule": crontab(
            hour=2, minute=0, day_of_week="sun"
        ),
    },
    # 2. Cào mới lúc 3h sáng; hạn mức có thể chỉnh qua DAILY_DISCOVERY_MAX_NEW.
    "daily-auto-discover-new-kocs": {
        "task": "app.workers.tasks.weekly_discover_new_creators_task",
        "schedule": crontab(
            hour=3, minute=0
        ),
        "args": (daily_discovery_limit(),),
        "kwargs": {"trigger_source": "scheduled"},
    },
    # 3. Tự động cào lại (refresh) KOC CŨ ĐÃ CÓ TRONG DB hàng ngày lúc 4h sáng (100 KOC cũ nhất xoay vòng)
    "daily-refresh-existing-kocs-in-db": {
        "task": "app.workers.tasks.auto_refresh_creators_in_db_task",
        "schedule": crontab(
            hour=4, minute=0
        ),
        "args": (100,),  # Cào làm mới 100 KOC cũ nhất mỗi ngày xoay vòng theo chu kỳ
        "kwargs": {"trigger_source": "scheduled"},
    },
}


