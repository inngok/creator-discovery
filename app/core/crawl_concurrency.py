"""Bounded crawl settings shared by discovery, batch jobs and Celery."""
import os
import asyncio
from itertools import islice
from threading import BoundedSemaphore


def bounded_setting(name: str, default: int = 3, maximum: int = 8) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        value = default
    return max(1, min(value, maximum))


def profile_concurrency() -> int:
    return bounded_setting("CRAWL_PROFILE_CONCURRENCY", maximum=4)


def worker_concurrency() -> int:
    return bounded_setting("CELERY_WORKER_CONCURRENCY", maximum=4)


_profile_slots = BoundedSemaphore(profile_concurrency())


def run_profile_work(function, *args, **kwargs):
    """Share browser slots across concurrent jobs in this worker process."""
    with _profile_slots:
        return function(*args, **kwargs)


async def parallel_windows(items, work):
    """Yield results in input order with at most one small window in flight."""
    remaining = iter(items)
    while window := list(islice(remaining, profile_concurrency())):
        for result in await asyncio.gather(*(work(item) for item in window)):
            yield result
