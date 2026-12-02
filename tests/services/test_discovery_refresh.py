import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from app.services.discovery_refresh_service import refresh_discovery_creator


class DiscoveryRefreshTest(unittest.TestCase):
    def posts(self, days, count=3, pinned=False):
        return [{"platformPostId": str(i), "caption": "review sản phẩm",
                 "postedAt": (datetime.now(UTC) - timedelta(days=days+i)).isoformat(),
                 "isPinned": pinned} for i in range(count)]

    def run_refresh(self, posts, author="123", error=None):
        profile = {"author_id": author, "unique_id": "creator"}
        with patch("app.services.discovery_refresh_service.fetch_raw_creator_profile",
                   return_value=(profile, posts, error)), patch(
                       "app.services.discovery_refresh_service.crawl_single_koc_live",
                       return_value={"database_synced": True}) as crawl:
            result = refresh_discovery_creator("TIKTOK", "creator", "123", 90)
            return result, crawl

    def test_recent_post_is_live_and_is_persisted_before_accepting(self):
        result, crawl = self.run_refresh(self.posts(1))
        self.assertEqual(result["status"], "ACTIVE")
        self.assertTrue(result["databaseSynced"])
        self.assertEqual(crawl.call_args.kwargs["trigger_source"], "discovery")
        self.assertEqual(len(crawl.call_args.kwargs["verified_snapshot"]["posts"]), 3)

    def test_old_complete_sample_is_inactive(self):
        result, crawl = self.run_refresh(self.posts(91))
        self.assertEqual(result["status"], "INACTIVE")
        self.assertEqual(result["unpinnedPostCount"], 3)
        self.assertTrue(result["allPostDatesKnown"])
        crawl.assert_called_once()

    def test_pinned_only_old_sample_cannot_establish_inactivity(self):
        result, crawl = self.run_refresh(self.posts(100, pinned=True))
        self.assertEqual(result["status"], "UNVERIFIED")
        crawl.assert_not_called()

    def test_partial_or_missing_dates_cannot_hide_account(self):
        for posts in [self.posts(100, count=2), self.posts(100) + [{"platformPostId": "missing"}]]:
            result, crawl = self.run_refresh(posts)
            self.assertEqual(result["status"], "UNVERIFIED")
            crawl.assert_not_called()

    def test_wrong_account_is_never_synced(self):
        result, crawl = self.run_refresh(self.posts(1), author="other")
        self.assertEqual(result["reason"], "IDENTITY_MISMATCH")
        crawl.assert_not_called()

    def test_fetch_error_is_unverified_not_deleted(self):
        result, crawl = self.run_refresh([], error={"error": "404 or blocked"})
        self.assertEqual(result["status"], "UNVERIFIED")
        crawl.assert_not_called()

    def test_recent_unpinned_post_overrides_old_pinned_posts(self):
        result, _ = self.run_refresh(self.posts(120, pinned=True) + self.posts(2, count=1))
        self.assertEqual(result["status"], "ACTIVE")

    @patch("app.services.discovery_refresh_service.refresh_discovery_creator")
    @patch("app.workers.tasks.discovery_refresh_job.update_state")
    def test_job_reports_progress_and_isolates_one_failed_profile(self, progress, refresh):
        from app.workers.tasks import discovery_refresh_job
        refresh.side_effect = [RuntimeError("temporary block"), {"status": "ACTIVE", "databaseSynced": True}]
        targets = [{"platform": "TIKTOK", "username": name, "creator_id": name,
                    "expected_external_id": "123", "inactive_days": 90} for name in ("one", "two")]
        result = discovery_refresh_job.run(targets)
        self.assertEqual([item["status"] for item in result["results"]], ["UNVERIFIED", "ACTIVE"])
        self.assertEqual([item["creatorId"] for item in result["results"]], ["one", "two"])
        self.assertEqual(progress.call_args.kwargs["meta"], {"processed": 2, "total": 2})


if __name__ == "__main__":
    unittest.main()
