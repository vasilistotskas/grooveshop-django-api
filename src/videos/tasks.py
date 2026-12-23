from core import celery_app
from core.monitored_task import MonitoredTask
from core.retry import TRANSIENT_ERRORS, TRANSIENT_HTTP_ERRORS
from tenant.celery import TenantTask, run_for_all_tenants
from videos import youtube


@celery_app.task(
    base=MonitoredTask,
    name="blog.tasks.fetch_new_youtube_videos",
    autoretry_for=(*TRANSIENT_ERRORS, *TRANSIENT_HTTP_ERRORS),
    max_retries=3,
    retry_backoff=60,
    retry_backoff_max=900,
    retry_jitter=True,
)
def fetch_new_youtube_videos(video_ids: list[str]) -> None:
    """Look up the videos of a text just saved, those the store does not know
    yet (``videos.youtube``)."""
    youtube.fetch_unknown(video_ids)


@celery_app.task(
    base=MonitoredTask,
    name="blog.tasks.refresh_youtube_videos",
    autoretry_for=(*TRANSIENT_ERRORS, *TRANSIENT_HTTP_ERRORS),
    max_retries=3,
    retry_backoff=60,
    retry_backoff_max=900,
    retry_jitter=True,
)
def refresh_youtube_videos() -> None:
    """Look every video the store's texts embed up again, and drop those no
    text embeds any more (``videos.youtube``)."""
    try:
        youtube.refresh_all()
    except youtube.NotFetched as problem:
        youtube.report_once(problem)


@celery_app.task(
    base=MonitoredTask,
    name="blog.tasks.purge_expired_youtube_videos",
    autoretry_for=TRANSIENT_ERRORS,
    max_retries=3,
    retry_backoff=True,
)
def purge_expired_youtube_videos() -> dict[str, int]:
    """Delete what could not be refreshed within
    ``YOUTUBE_DETAILS_MAX_AGE_DAYS`` (``videos.youtube``)."""
    return {"deleted": youtube.purge_expired()}


@celery_app.task(
    base=TenantTask, name="tenant.tasks.fanout_refresh_youtube_videos"
)
def fanout_refresh_youtube_videos():
    return run_for_all_tenants("blog.tasks.refresh_youtube_videos")


@celery_app.task(
    base=TenantTask, name="tenant.tasks.fanout_purge_expired_youtube_videos"
)
def fanout_purge_expired_youtube_videos():
    return run_for_all_tenants(
        "blog.tasks.purge_expired_youtube_videos", include_suspended=True
    )
