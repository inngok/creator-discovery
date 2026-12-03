import asyncio
import os
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from app.core import crawl_concurrency as limits
from app.core.crawl_progress import (
    report_crawl_progress, reset_crawl_progress_callback, set_crawl_progress_callback,
)
from app.crawlers import tiktok_discovery as discovery


class CrawlParallelismTest(unittest.TestCase):
    def test_discovery_checks_overlap_preserve_context_order_budget_and_rejections(self):
        barrier = threading.Barrier(3)
        events, checked = [], []
        cache = {}
        candidates = [{"username": str(i)} for i in range(9)]

        def verify(candidate):
            number = int(candidate["username"])
            if number < 3:
                barrier.wait(timeout=5)
            checked.append(number)
            candidate["followers"] = 5000 + number
            report_crawl_progress(candidate["username"], stage="profile")
            return number != 1

        token = set_crawl_progress_callback(events.append)
        try:
            with patch.dict(os.environ, {"CRAWL_PROFILE_CONCURRENCY": "3"}):
                result = list(discovery._iter_checked_candidates(candidates, verify, cache, 5))
        finally:
            reset_crawl_progress_callback(token)
        self.assertEqual([c["username"] for c in result], [str(i) for i in range(5)])
        self.assertEqual(sorted(checked), list(range(5)))
        self.assertIsNone(cache["1"])
        self.assertEqual(cache["2"]["followers"], 5002)
        self.assertEqual(sorted(e["message"] for e in events), [str(i) for i in range(5)])

    def test_output_quota_does_not_launch_the_rest_of_the_candidate_list(self):
        checked = []
        candidates = [{"username": str(i)} for i in range(30)]
        with patch.dict(os.environ, {"CRAWL_PROFILE_CONCURRENCY": "3"}):
            iterator = discovery._iter_checked_candidates(
                candidates, lambda c: checked.append(c["username"]) or True, {}, 30)
            next(iterator)
            iterator.close()
        self.assertEqual(sorted(checked), ["0", "1", "2"])

    def test_cached_profiles_are_not_fetched_again(self):
        cache = {"known": {"username": "known"}, "rejected": None}
        with patch.object(discovery, "_run_profile_check") as check:
            result = list(discovery._iter_checked_candidates(
                [{"username": "known"}, {"username": "rejected"}], check, cache, 0))
        self.assertEqual(len(result), 2)
        check.assert_not_called()

    def test_failed_check_does_not_discard_other_profiles_or_become_an_acceptance(self):
        cache = {}

        def verify(candidate):
            if candidate["username"] == "bad":
                raise RuntimeError("profile unavailable")
            return True

        result = list(discovery._iter_checked_candidates(
            [{"username": "first"}, {"username": "bad"}, {"username": "last"}], verify, cache, 3))
        self.assertEqual(len(result), 3)
        self.assertIsNone(cache["bad"])
        self.assertIsNotNone(cache["first"])
        self.assertIsNotNone(cache["last"])

    def test_different_jobs_share_a_process_browser_limit(self):
        barrier = threading.Barrier(2)
        lock = threading.Lock()
        active = peak = 0

        def crawl():
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            barrier.wait(timeout=5)
            with lock:
                active -= 1

        with patch.object(limits, "_profile_slots", threading.BoundedSemaphore(2)):
            with ThreadPoolExecutor(max_workers=6) as pool:
                futures = [pool.submit(limits.run_profile_work, crawl) for _ in range(6)]
                for future in futures:
                    future.result(timeout=10)
        self.assertEqual(peak, 2)

    def test_settings_have_a_bounded_default_and_sequential_override(self):
        for raw, expected in [("1", 1), ("3", 3), ("99", 4), ("0", 1), ("bad", 3)]:
            with self.subTest(raw=raw), patch.dict(os.environ, {
                "CRAWL_PROFILE_CONCURRENCY": raw, "CELERY_WORKER_CONCURRENCY": raw,
            }):
                self.assertEqual(limits.profile_concurrency(), expected)
                self.assertEqual(limits.worker_concurrency(), expected)


class BatchParallelismTest(unittest.IsolatedAsyncioTestCase):
    async def test_async_batches_overlap_and_keep_result_order(self):
        barrier = asyncio.Barrier(3)
        active = peak = 0

        async def crawl(number):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.wait_for(barrier.wait(), 5)
            active -= 1
            return number

        with patch.dict(os.environ, {"CRAWL_PROFILE_CONCURRENCY": "3"}):
            result = [item async for item in limits.parallel_windows(range(6), crawl)]
        self.assertEqual(result, list(range(6)))
        self.assertEqual(peak, 3)

    async def test_batch_endpoint_keeps_failures_isolated(self):
        from app.api.routers import crawl_router as router
        barrier = threading.Barrier(3)

        def crawl(username, platform, **kwargs):
            barrier.wait(timeout=5)
            if username == "bad":
                raise RuntimeError("source unavailable")
            return {"status": "success", "username": username, "latency_ms": 10,
                    "decision": "AUTO_ACCEPT_KOC", "primary_type": "KOC"}

        request = router.BatchCrawlRequest(usernames=["first", "bad", "last"],
                                          platform="TIKTOK", max_channels=3)
        with patch.dict(os.environ, {"CRAWL_PROFILE_CONCURRENCY": "3"}), \
             patch.object(router, "crawl_single_koc_live", side_effect=crawl):
            result = await router.batch_crawl_kocs(request)
        self.assertEqual(result["summary"]["success_count"], 2)
        self.assertEqual(result["summary"]["failed_count"], 1)
        self.assertEqual([r["username"] for r in result["results"]], ["first", "bad", "last"])
