import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from app.api.routers.crawl_router import router


class DiscoveryRefreshApiTest(unittest.TestCase):
    def setUp(self):
        app = FastAPI()
        app.include_router(router)
        self.client = TestClient(app)
        self.env = patch.dict(os.environ, {"DB_NORMALIZATION_API_KEY": "test-discovery-key"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.headers = {"X-Service-Key": "test-discovery-key"}
        self.target = {"creator_id": "creator-id", "platform": "TIKTOK", "username": "creator",
                       "expected_external_id": "123", "inactive_days": 90}

    @patch("app.workers.tasks.discovery_refresh_job.delay")
    def test_service_key_is_required_before_dispatch(self, enqueue):
        response = self.client.post('/api/v1/crawl/discovery-refresh/jobs', json={"targets": [self.target]})
        self.assertEqual(response.status_code, 403)
        enqueue.assert_not_called()

    @patch("app.api.routers.crawl_router.is_redis_available", return_value=False)
    @patch("app.workers.tasks.discovery_refresh_job.delay")
    def test_queue_unavailable_does_not_claim_crawl_is_queued(self, enqueue, _):
        response = self.client.post('/api/v1/crawl/discovery-refresh/jobs', headers=self.headers,
                                    json={"targets": [self.target]})
        self.assertEqual(response.status_code, 503)
        enqueue.assert_not_called()

    @patch("app.api.routers.crawl_router.is_redis_available", return_value=True)
    @patch("app.workers.tasks.discovery_refresh_job.delay")
    def test_identity_and_threshold_are_forwarded_without_crawling_in_request(self, enqueue, _):
        enqueue.return_value = SimpleNamespace(id="12345678-1234-1234-1234-123456789abc")
        response = self.client.post('/api/v1/crawl/discovery-refresh/jobs', headers=self.headers,
                                    json={"targets": [self.target]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['status'], 'QUEUED')
        enqueue.assert_called_once_with([self.target])

    @patch("app.workers.celery_app.app.AsyncResult")
    def test_progress_and_completion_are_distinct(self, result):
        task_id = "12345678-1234-1234-1234-123456789abc"
        result.return_value = SimpleNamespace(state='PROGRESS', info={"processed": 1, "total": 2})
        url = f'/api/v1/crawl/discovery-refresh/jobs/{task_id}'
        pending = self.client.get(url, headers=self.headers).json()
        self.assertEqual(pending, {"status": "RUNNING", "processed": 1, "total": 2})
        result.return_value = SimpleNamespace(state='SUCCESS', result={"results": []})
        self.assertEqual(self.client.get(url, headers=self.headers).json(),
                         {"status": "COMPLETED", "result": {"results": []}})

    def test_more_than_fifty_targets_is_rejected(self):
        response = self.client.post('/api/v1/crawl/discovery-refresh/jobs', headers=self.headers,
                                    json={"targets": [self.target] * 51})
        self.assertEqual(response.status_code, 422)
