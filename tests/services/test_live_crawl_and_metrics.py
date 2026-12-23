import unittest
from unittest.mock import patch
from fastapi.testclient import TestClient
from main import app


class TestLiveCrawlAndMetrics(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)

    @patch("app.services.live_crawl_service.staging_repo.upsert_candidate")
    @patch("app.services.live_crawl_service.fetch_raw_creator_profile")
    def test_empty_facebook_profile_is_not_staged(self, fetch, stage):
        from app.services.live_crawl_service import crawl_single_koc_live
        fetch.return_value = ({"followers": 0}, [], None)
        result = crawl_single_koc_live("schannel", "FACEBOOK")
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["username"], "schannel")
        stage.assert_not_called()

    @patch("app.services.live_crawl_service.metrics_tracker")
    @patch("app.services.live_crawl_service.append_to_crawled_results")
    @patch("app.services.live_crawl_service.sync_creator_to_java_backend")
    @patch("app.services.live_crawl_service.staging_repo")
    @patch("app.services.live_crawl_service.fetch_raw_creator_profile")
    def test_manual_instagram_crawl_is_not_rejected_by_vietnam_market_filter(
        self, fetch, staging, sync, _append, _metrics
    ):
        from app.services.live_crawl_service import crawl_single_koc_live
        staging.get_candidate.return_value = None
        sync.side_effect = lambda **kw: (True, None, kw["decision_result"])
        profile = {
            "author_id": "1938954265",
            "unique_id": "vuduy2412",
            "display_name": "Call me Duy",
            "followers": 247454,
            "following": 0,
            "heart_count": 0,
            "video_count": 1,
            "bio": "Your Debonair Asian standards",
            "avatar_url": "",
            "is_verified": False,
            "profile_url": "https://www.instagram.com/vuduy2412",
            "latency_ms": 50.0,
        }
        posts = [{"platformPostId": "p1", "caption": "English caption only", "views": 0, "likes": 100}]
        fetch.return_value = (profile, posts, None)

        with patch("app.services.ai_candidate_review.review_candidate", side_effect=lambda _m, _p, d, _llm: d):
            manual_res = crawl_single_koc_live("vuduy2412", "INSTAGRAM", trigger_source="manual")
        self.assertEqual(manual_res["status"], "success")
        self.assertEqual(manual_res["followers"], 247454)

        discovery_res = crawl_single_koc_live("vuduy2412", "INSTAGRAM", trigger_source="discovery")
        self.assertEqual(discovery_res["status"], "error")
        self.assertIn("thị trường Việt Nam", discovery_res["error"])

    @patch("app.api.routers.crawl_router.crawl_single_koc_live")
    def test_batch_crawl_sets_manual_trigger_source_for_usernames(self, mock_live):
        mock_live.return_value = {
            "status": "success",
            "platform": "INSTAGRAM",
            "username": "vuduy2412",
            "display_name": "Call me Duy",
            "followers": 247454,
            "video_count": 11,
            "bio": "Visit @mammamia.clinic 🇻🇳",
            "decision": "NEEDS_MANAGER_REVIEW",
            "primary_type": "KOL",
            "database_synced": True,
            "latency_ms": 120.0,
        }
        res = self.client.post(
            "/api/v1/crawl/batch-crawl",
            json={"platform": "INSTAGRAM", "usernames": ["vuduy2412"], "max_channels": 1},
        )
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["summary"]["success_count"], 1)
        self.assertEqual(body["results"][0]["followers"], 247454)
        self.assertEqual(mock_live.call_args.kwargs.get("trigger_source"), "manual")

    @patch.dict("os.environ", {"DB_NORMALIZATION_API_KEY": "test-key"})
    @patch("app.api.routers.crawl_router.crawl_single_koc_live")
    @patch("app.services.linked_channel_metrics.fetch_raw_creator_profile")
    def test_linked_channel_metrics_require_service_key_and_skip_live_ingestion(self, fetch, legacy_crawl):
        body = {"profile_url": "demo", "platform": "TIKTOK", "expected_external_id": "123"}
        url = "/api/v1/crawl/test-scrape"
        denied = self.client.post(url, json=body)
        self.assertEqual(denied.status_code, 403)
        fetch.assert_not_called()
        fetch.return_value = (
            {"author_id": "123", "followers": 0},
            [
                {"platformPostId": "1", "views": 100, "postedAt": "2026-11-25T00:00:00Z"},
                {"platformPostId": "2", "views": None, "postedAt": "2026-12-03T00:00:00Z"},
                *[{"platformPostId": str(day), "views": 0, "postedAt": f"2026-12-0{day}T00:00:00Z"}
                  for day in range(3, 8)],
            ],
            None,
        )
        result = self.client.post(url, json=body, headers={"X-Service-Key": "test-key"})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json(), {
            "status": "success", "platform": "TIKTOK", "author_id": "123",
            "followers": 0, "avgViews": 0.0, "videoCount": 5,
        })
        self.assertTrue(fetch.call_args.kwargs["metrics_only"])
        legacy_crawl.assert_not_called()

    @patch.dict("os.environ", {"DB_NORMALIZATION_API_KEY": "test-key"})
    @patch("app.services.linked_channel_metrics.fetch_raw_creator_profile")
    def test_empty_tiktok_requires_an_explicit_video_total(self, fetch):
        body = {"profile_url": "demo", "platform": "TIKTOK", "expected_external_id": "123"}
        for video_total, expected in [(None, None), (7, None), (False, None), (0, 0.0)]:
            with self.subTest(video_total=video_total):
                fetch.return_value = ({"author_id": "123", "video_count": video_total}, [], None)
                response = self.client.post("/api/v1/crawl/test-scrape", json=body,
                                            headers={"X-Service-Key": "test-key"})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["avgViews"], expected)
                self.assertEqual(response.json()["videoCount"], 0)

    @patch.dict("os.environ", {"DB_NORMALIZATION_API_KEY": "test-key"})
    @patch("app.services.linked_channel_metrics.fetch_raw_creator_profile")
    def test_linked_facebook_returns_no_data_and_rejects_wrong_page(self, fetch):
        body = {"profile_url": "123", "platform": "FACEBOOK", "expected_external_id": "123"}
        url = "/api/v1/crawl/test-scrape"
        headers = {"X-Service-Key": "test-key"}
        fetch.return_value = ({"author_id": "123", "followers": 20},
                              [{"platformPostId": "1", "views": None}], None)
        result = self.client.post(url, json=body, headers=headers)
        self.assertEqual(result.status_code, 200)
        self.assertIsNone(result.json()["avgViews"])
        self.assertEqual(result.json()["videoCount"], 0)
        self.assertIsNone(result.json()["followers"])
        fetch.return_value = ({"author_id": "999"}, [], None)
        self.assertEqual(self.client.post(url, json=body, headers=headers).status_code, 409)

    def test_get_metrics(self):
        res = self.client.get("/api/v1/monitor/metrics")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertIn("total_requests", data)
        self.assertIn("rate_limit_429_count", data)
        self.assertIn("avg_latency_ms", data)

    def test_get_overview_has_metrics_and_stats(self):
        res = self.client.get("/api/v1/monitor/overview")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertIn("stats", data)
        self.assertIn("metrics", data)
        self.assertIn("activities", data)
        self.assertIn("crawled_data", data)

    @patch("app.services.live_crawl_service.fetch_raw_creator_profile")
    def test_test_scrape_success(self, mock_fetch):
        mock_fetch.return_value = (
            {
                "author_id": "11223344",
                "unique_id": "test_beauty_koc",
                "display_name": "Test Beauty KOC",
                "followers": 150000,
                "following": 200,
                "heart_count": 1200000,
                "video_count": 80,
                "bio": "Review mỹ phẩm xịn",
                "avatar_url": "",
                "is_verified": True,
                "profile_url": "https://www.tiktok.com/@test_beauty_koc",
                "latency_ms": 100.0,
            },
            [
                {
                    "platformPostId": "v123",
                    "caption": "Top 5 son dưỡng môi tốt nhất",
                    "views": 50000,
                    "likes": 3500,
                    "comments": 120,
                    "shares": 45,
                    "postedAt": "2024-01-01T00:00:00Z",
                }
            ],
            None,
        )

        res = self.client.post("/api/v1/crawl/test-scrape", json={"profile_url": "test_beauty_koc", "platform": "TIKTOK"})
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["status"], "success")
        self.assertEqual(data["username"], "test_beauty_koc")
        self.assertEqual(data["followers"], 150000)
        self.assertEqual(len(data["recent_posts"]), 1)
        self.assertEqual(data["recent_posts"][0]["caption"], "Top 5 son dưỡng môi tốt nhất")

    @patch("app.api.routers.crawl_router.crawl_single_koc_live")
    @patch("app.api.routers.crawl_router.category_discovery_service.get_candidates_by_category")
    def test_partial_discovery_preserves_requested_count(self, discover, crawl):
        discover.return_value = [{"username": "food.creator", "platform": "FACEBOOK"}]
        crawl.return_value = {"status": "success", "username": "food.creator", "latency_ms": 1}
        response = self.client.post("/api/v1/crawl/batch-crawl", json={
            "platform": "FACEBOOK", "category": "FOOD", "max_channels": 3})
        self.assertEqual(response.status_code, 200)
        summary = response.json()["summary"]
        self.assertEqual(summary["total_requested"], 3)
        self.assertEqual(summary["attempted_count"], 1)
        self.assertEqual(summary["discovery_shortfall"], 2)
        self.assertEqual(summary["failed_count"], 0)

    def test_manual_facebook_display_names_fail_before_queue_or_crawl(self):
        body = {"platform": "FACEBOOK", "usernames": ["Mẹ Bối Bối", "Góc Của Rư"], "max_channels": 2}
        for endpoint in ("/api/v1/crawl/batch-crawl", "/api/v1/crawl/batch-crawl/jobs"):
            response = self.client.post(endpoint, json=body)
            self.assertEqual(response.status_code, 400)
            self.assertIn("username hoặc link hồ sơ", response.json()["detail"])

    @patch("app.api.routers.crawl_router.category_discovery_service.get_candidates_by_category", return_value=[])
    def test_empty_discovery_is_completed_not_reported_as_interrupted(self, discover):
        response = self.client.post("/api/v1/crawl/batch-crawl", json={
            "platform": "TIKTOK", "category": "LIFESTYLE", "max_channels": 1})

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["status"], "success")
        self.assertEqual(data["summary"]["discovery_status"], "NO_MATCHES")
        self.assertEqual(data["summary"]["attempted_count"], 0)
        self.assertEqual(data["summary"]["failed_count"], 0)
        self.assertEqual(data["summary"]["discovery_shortfall"], 1)
        self.assertEqual(data["results"], [])

    @patch("app.api.routers.crawl_router.category_discovery_service.get_candidates_by_category")
    @patch("app.services.live_crawl_service.fetch_raw_creator_profile")
    def test_batch_crawl_by_category(self, mock_fetch, mock_discover):
        mock_discover.return_value = [
            {"username": "sample_creator_1", "platform": "TIKTOK"},
            {"username": "sample_creator_2", "platform": "TIKTOK"},
        ]
        mock_fetch.return_value = (
            {
                "author_id": "99887766",
                "unique_id": "sample_creator",
                "display_name": "Sample Creator",
                "followers": 85000,
                "following": 100,
                "heart_count": 500000,
                "video_count": 50,
                "bio": "Bio",
                "avatar_url": "",
                "is_verified": False,
                "profile_url": "https://www.tiktok.com/@sample_creator",
                "latency_ms": 120.0,
            },
            [],
            None,
        )

        res = self.client.post(
            "/api/v1/crawl/batch-crawl",
            json={"platform": "TIKTOK", "category": "BEAUTY", "max_channels": 2},
        )
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["status"], "success")
        self.assertEqual(data["category"], "BEAUTY")
        self.assertIn("summary", data)
        self.assertEqual(data["summary"]["total_requested"], 2)
        self.assertEqual(len(data["results"]), 2)

    @patch("app.api.routers.crawl_router.crawl_single_koc_live")
    @patch("app.api.routers.crawl_router.category_discovery_service.get_candidates_by_category")
    def test_batch_crawl_includes_discovery_rejections_without_syncing_db(self, discover, crawl):
        from app.core.crawl_progress import report_discovery_rejection

        def fake_discover(*args, **kwargs):
            report_discovery_rejection({
                "status": "success",
                "platform": "TIKTOK",
                "username": "offtopic_creator",
                "display_name": "Offtopic",
                "followers": 20000,
                "decision": "AUTO_REJECT",
                "primary_type": "UNKNOWN",
                "reason_codes": ["TOPIC_NOT_MATCHED"],
                "database_synced": False,
                "sync_error": "Nội dung chưa khớp chủ đề",
            })
            return [{"username": "tech_creator", "platform": "TIKTOK"}]

        discover.side_effect = fake_discover
        crawl.return_value = {
            "status": "success",
            "platform": "TIKTOK",
            "username": "tech_creator",
            "decision": "AUTO_ACCEPT_KOC",
            "primary_type": "KOC",
            "database_synced": True,
            "latency_ms": 12.0,
        }
        response = self.client.post("/api/v1/crawl/batch-crawl", json={
            "platform": "TIKTOK", "category": "TECH", "keywords": ["review"], "max_channels": 3})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["summary"]["attempted_count"], 1)
        self.assertEqual(data["summary"]["failed_count"], 0)
        self.assertEqual([r["username"] for r in data["results"]], ["tech_creator", "offtopic_creator"])
        self.assertEqual(data["results"][1]["decision"], "AUTO_REJECT")
        self.assertFalse(data["results"][1]["database_synced"])
        crawl.assert_called_once()


if __name__ == "__main__":
    unittest.main()

