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
    def test_small_quota_checks_only_missing_profiles_and_topics(self):
        checked, topics, accepted = [], [], []
        candidates = [{"username": str(i)} for i in range(10)]

        def verify(candidate):
            checked.append(candidate["username"])
            return True

        def topic(candidate, requested_topic):
            topics.append(candidate["username"])
            return candidate["username"] != "0"

        with patch.dict(os.environ, {"CRAWL_PROFILE_CONCURRENCY": "3"}), \
             patch.object(discovery, "_run_profile_check", side_effect=lambda check, c: verify(c)), \
             patch.object(discovery, "_trending_matches_topic", side_effect=topic):
            for candidate, matched in discovery._iter_topic_checked_candidates(
                candidates, {}, 10, "travel", remaining_quota=lambda: 2 - len(accepted),
            ):
                if matched:
                    accepted.append(candidate["username"])
        self.assertEqual(accepted, ["1", "2"])
        self.assertEqual(sorted(checked), ["0", "1", "2"])
        self.assertEqual(sorted(topics), ["0", "1", "2"])

    def test_topic_checks_overlap_keep_order_and_propagate_progress(self):
        barrier = threading.Barrier(3)
        events = []
        candidates = [{"username": str(i), "search_keyword": "travel"} for i in range(3)]

        def topic(candidate, requested_topic):
            barrier.wait(timeout=5)
            report_crawl_progress(candidate["username"], stage="topic")
            return candidate["username"] != "1"

        token = set_crawl_progress_callback(events.append)
        try:
            with patch.dict(os.environ, {"CRAWL_PROFILE_CONCURRENCY": "3"}), \
                 patch.object(discovery, "_run_profile_check", return_value=True), \
                 patch.object(discovery, "_trending_matches_topic", side_effect=topic):
                result = list(discovery._iter_topic_checked_candidates(candidates, {}, 3, "travel"))
        finally:
            reset_crawl_progress_callback(token)
        self.assertEqual([c["username"] for c, _ in result], ["0", "1", "2"])
        self.assertEqual([matched for _, matched in result], [True, False, True])
        self.assertEqual(sorted(e["message"] for e in events), ["0", "1", "2"])

    def test_topic_outage_does_not_discard_other_candidates(self):
        def topic(candidate, requested_topic):
            if candidate["username"] == "unavailable":
                raise discovery.TopicVerificationUnavailable("AI unavailable")
            candidate["topic_check"] = {"creator_type": "KOC"}
            return True

        cache = {}
        with patch.object(discovery, "_run_profile_check", return_value=True), \
             patch.object(discovery, "_trending_matches_topic", side_effect=topic):
            result = list(discovery._iter_topic_checked_candidates(
                [{"username": "unavailable"}, {"username": "accepted"}], cache, 2, "travel"))
        self.assertEqual([matched for _, matched in result], [None, True])
        self.assertNotIn("topic_check", cache["accepted"])
        self.assertEqual(result[1][0]["topic_check"]["creator_type"], "KOC")

    def test_cached_profile_checks_new_topic_without_refetching(self):
        cache = {"known": {"username": "known", "search_keyword": "old"}, "rejected": None}
        candidates = [{"username": "known", "search_keyword": "new"}, {"username": "rejected"}]
        with patch.object(discovery, "_run_profile_check") as fetch, \
             patch.object(discovery, "_trending_matches_topic", return_value=True) as topic:
            result = list(discovery._iter_topic_checked_candidates(candidates, cache, 0, "new"))
        fetch.assert_not_called()
        topic.assert_called_once()
        self.assertEqual(topic.call_args.args[1], "new")
        self.assertEqual(result[0][0]["search_keyword"], "new")
        self.assertEqual([matched for _, matched in result], [True, False])

    def test_topic_auto_accept_does_not_change_cached_creator_verdict(self):
        cache = {"known": {
            "username": "known", "requires_manual_review": True,
            "creator_check": {"decision": "NEEDS_MANAGER_REVIEW"},
            "_verified_snapshot": {"profile": {}, "posts": []},
        }}

        def topic(candidate, requested_topic):
            candidate["topic_check"] = {"creator_type": "KOC", "confidence": 0.9, "evidence": []}
            return True

        with patch.object(discovery, "_trending_matches_topic", side_effect=topic):
            result = list(discovery._iter_topic_checked_candidates(
                [{"username": "known"}], cache, 0, "beauty"))
        discovery._mark_topic_auto_accept(result[0][0])
        self.assertEqual(result[0][0]["creator_check"]["decision"], "AUTO_ACCEPT_KOC")
        self.assertEqual(cache["known"]["creator_check"]["decision"], "NEEDS_MANAGER_REVIEW")
        self.assertNotIn("topic_auto_accept", cache["known"]["_verified_snapshot"])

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

    async def test_batch_preserves_requested_username_when_crawler_omits_it(self):
        from app.api.routers import crawl_router as router
        request = router.BatchCrawlRequest(usernames=["schannel"], platform="FACEBOOK", max_channels=1)
        with patch.object(router, "crawl_single_koc_live", return_value={"status": "error", "username": "", "error": "blocked"}):
            result = await router.batch_crawl_kocs(request)
        self.assertEqual(result["results"][0]["username"], "schannel")
