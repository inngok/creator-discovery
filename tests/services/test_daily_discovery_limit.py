import os
import unittest
from contextlib import ExitStack
from unittest.mock import patch

from app.core.discovery_limits import daily_discovery_limit
from app.workers.tasks import weekly_discover_new_creators_task


class DailyDiscoveryLimitTest(unittest.TestCase):
    def run_discovery(self, limit, source="scheduled", requested=100, results=None):
        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, {"DAILY_DISCOVERY_MAX_NEW": str(limit)}))
            stack.enter_context(patch("app.workers.tasks.staging_repo.get_candidate", return_value=None))
            enqueue = stack.enter_context(patch("app.workers.tasks.preflight_candidate_task.delay"))
            runners = {}
            for platform in ("TIKTOK", "FACEBOOK", "INSTAGRAM"):
                runners[platform] = stack.enter_context(patch(
                    f"app.crawlers.discovery_crawler.search_new_{platform.lower()}_candidates",
                    return_value=(results or {}).get(platform, [])))
            result = weekly_discover_new_creators_task.run(
                max_new_kocs=requested, keywords=["review"], trigger_source=source)
        return result, runners, enqueue

    def test_invalid_configuration_uses_fifty_and_zero_can_disable(self):
        for raw, expected in [("bad", 50), ("", 50), ("0", 0), ("-5", 0), ("5", 5), ("1000", 100)]:
            with self.subTest(raw=raw), patch.dict(os.environ, {"DAILY_DISCOVERY_MAX_NEW": raw}):
                self.assertEqual(daily_discovery_limit(), expected)

    def test_old_beat_request_for_one_hundred_is_capped_in_worker(self):
        candidates = [{"username": f"creator_{i}", "platform": "TIKTOK"} for i in range(3)]
        result, runners, enqueue = self.run_discovery(3, results={"TIKTOK": candidates})
        self.assertEqual(result["new_kocs_enqueued"], 3)
        self.assertEqual(enqueue.call_count, 3)
        runners["TIKTOK"].assert_called_once_with(keywords=["review"], max_per_keyword=3, max_total=3)
        runners["FACEBOOK"].assert_not_called()
        runners["INSTAGRAM"].assert_not_called()

    def test_platforms_share_remaining_quota(self):
        candidates = {platform: [{"username": f"creator_{platform}", "platform": platform}]
                      for platform in ("TIKTOK", "FACEBOOK", "INSTAGRAM")}
        result, runners, _ = self.run_discovery(3, results=candidates)
        self.assertEqual(result["new_kocs_enqueued"], 3)
        self.assertEqual([runners[p].call_args.kwargs["max_total"]
                          for p in ("TIKTOK", "FACEBOOK", "INSTAGRAM")], [3, 2, 1])

    def test_zero_stops_before_search_or_enqueue(self):
        result, runners, enqueue = self.run_discovery(0)
        self.assertEqual(result["status"], "SKIPPED")
        self.assertEqual(result["reason"], "DAILY_DISCOVERY_DISABLED")
        for runner in runners.values():
            runner.assert_not_called()
        enqueue.assert_not_called()

    def test_manual_selection_is_not_capped_by_daily_setting(self):
        candidates = [{"username": f"creator_{i}", "platform": "TIKTOK"} for i in range(5)]
        result, _, enqueue = self.run_discovery(1, source="manual", requested=5, results={"TIKTOK": candidates})
        self.assertEqual(result["new_kocs_enqueued"], 5)
        self.assertEqual(enqueue.call_count, 5)
