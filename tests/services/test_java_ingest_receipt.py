import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import httpx
from app.clients.java_client import JavaClient


def ack(status="SUCCESS"):
    return httpx.Response(200, json={"success": True, "data": {
        "status": status, "creatorId": "creator", "metricId": "metric"}})


class JavaIngestReceiptTest(unittest.TestCase):
    def test_update_receipt_preserves_identity_and_freshness(self):
        response = httpx.Response(200, json={"success": True, "data": {
            "status": "SUCCESS", "creatorId": "existing-id", "metricId": "same-metric",
            "operation": "UPDATED", "freshnessStatus": "FRESH"}})
        with patch("app.clients.java_client.httpx.post", return_value=response):
            result = JavaClient().ingest_creator({"crawlRunId": "refresh"})
        self.assertTrue(result.saved)
        self.assertEqual((result.operation, result.freshness_status, result.creator_id),
                         ("UPDATED", "FRESH", "existing-id"))

    def setUp(self):
        self.client = JavaClient()
        self.payload = {"crawlRunId": "CR-test", "platform": "TIKTOK", "userName": "@skincarecungquin"}

    def test_lost_ack_retries_the_same_run_and_accepts_idempotent_ack(self):
        with patch("app.clients.java_client.httpx.post", side_effect=[httpx.ReadTimeout("lost ack"), ack("SKIPPED")]) as post:
            result = self.client.ingest_creator(self.payload)
        self.assertTrue(result.saved)
        self.assertEqual(result.metric_id, "metric")
        self.assertEqual(post.call_count, 2)
        self.assertEqual(post.call_args_list[0].kwargs["json"], post.call_args_list[1].kwargs["json"])
        self.assertEqual(post.call_args.kwargs["json"]["crawlRunId"], "CR-test")
        self.assertEqual(self.payload["userName"], "@skincarecungquin")

    def test_timeout_does_not_claim_failed_rollback_or_saved(self):
        with patch("app.clients.java_client.httpx.post", side_effect=httpx.ReadTimeout("slow")) as post:
            result = self.client.ingest_creator(self.payload)
        self.assertEqual(post.call_count, 2)
        self.assertEqual(result.status, "UNCONFIRMED")
        self.assertFalse(result.saved)

    def test_payload_without_idempotency_key_is_never_retried(self):
        with patch("app.clients.java_client.httpx.post", side_effect=httpx.ReadTimeout("slow")) as post:
            self.assertFalse(self.client.ingest_creator({"userName": "creator"}).saved)
        post.assert_called_once()

    def test_identity_conflict_keeps_backend_code_and_does_not_retry(self):
        with patch("app.clients.java_client.httpx.post", return_value=httpx.Response(409, json={"code": "CREATOR_IDENTITY_CONFLICT"})) as post:
            result = self.client.ingest_creator(self.payload)
        self.assertEqual((result.status, result.error_code, result.http_status),
                         ("FAILED", "CREATOR_IDENTITY_CONFLICT", 409))
        post.assert_called_once()

    def test_invalid_ack_is_unconfirmed_not_saved(self):
        for data in ([], {"success": False}, {"success": True, "data": {"status": "SUCCESS"}},
                     {"success": True, "data": {"status": "SUCCESS", "creatorId": "creator"}}):
            with self.subTest(data=data), patch("app.clients.java_client.httpx.post", return_value=httpx.Response(200, json=data)):
                result = self.client.ingest_creator(self.payload)
                self.assertEqual(result.status, "UNCONFIRMED")
                self.assertFalse(result.saved)

    def test_manager_exclusion_can_refresh_metrics_without_becoming_accepted(self):
        with patch("app.clients.java_client.httpx.post", return_value=ack("REJECTED")):
            result = self.client.ingest_creator(self.payload)
        self.assertEqual(result.status, "REJECTED")
        self.assertTrue(result.saved)

    def test_real_http_ack_after_the_previous_eight_second_timeout_succeeds(self):
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers['Content-Length']))
                time.sleep(8.2)
                body = json.dumps({"success": True, "data": {"status": "SUCCESS", "creatorId": "creator", "metricId": "metric"}}).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            self.client.backend_url = f'http://127.0.0.1:{server.server_port}/ingest'
            self.assertTrue(self.client.ingest_creator(self.payload).saved)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()
