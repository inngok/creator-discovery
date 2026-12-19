import unittest
import time
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

from app.ai.rules.rule_config import Decision, ProcessingStatus
from app.ai.rules.rule_engine import RuleDecisionResult
from app.clients.java_client import IngestionResult
from app.core.models import AIEnrichment
from app.services.live_sync_service import sync_creator_to_java_backend


class LiveIngestStatusTest(unittest.TestCase):
    def test_verified_topic_skips_duplicate_ai_review_but_invalid_evidence_does_not(self):
        from app.services import live_crawl_service as live
        from unittest.mock import Mock

        profile = dict(author_id="123", unique_id="fixture", display_name="Fixture",
                       followers=25000, following=0, heart_count=0, video_count=5,
                       bio="Review", avatar_url="", is_verified=False,
                       profile_url="https://www.tiktok.com/@fixture", latency_ms=10)
        posts = [{"platformPostId": str(i), "caption": f"Review kem chống nắng số {i}"}
                 for i in range(5)]
        for valid in (True, False):
            with self.subTest(valid=valid), ExitStack() as stack:
                snapshot = dict(platform="TIKTOK", username="fixture", profile=profile,
                                posts=posts, verified_at=time.time(), topic_auto_accept={
                                    "creator_type": "KOC", "confidence": 0.9,
                                    "evidence": [{"postId": p["platformPostId"],
                                                  "quote": p["caption"] if valid else "invented evidence"}
                                                 for p in posts[:2]]})
                repo = stack.enter_context(patch.object(live, "staging_repo"))
                repo.get_candidate.return_value = None
                stack.enter_context(patch.object(live, "fetch_raw_creator_profile", side_effect=AssertionError("refetch")))
                stack.enter_context(patch.object(live.RuleEngine, "evaluate", return_value=RuleDecisionResult(
                    decision=Decision.NEEDS_MANAGER_REVIEW, primary_type="UNKNOWN")))
                review = stack.enter_context(patch("app.services.ai_candidate_review.review_candidate",
                    return_value=RuleDecisionResult(decision=Decision.NEEDS_MANAGER_REVIEW, primary_type="UNKNOWN")))
                stack.enter_context(patch.dict("sys.modules", {"app.ai.analyzer": SimpleNamespace(get_llm_enrichment=Mock())}))
                stack.enter_context(patch.object(live, "append_to_crawled_results"))
                stack.enter_context(patch.object(live, "metrics_tracker"))
                sync = stack.enter_context(patch.object(live, "sync_creator_to_java_backend",
                    side_effect=lambda **kw: (True, None, kw["decision_result"])))
                result = live.crawl_single_koc_live("fixture", verified_snapshot=snapshot)
                self.assertEqual(review.call_count, 0 if valid else 1)
                self.assertTrue(result["database_synced"])
                sync.assert_called_once()

    def run_sync(self, receipt, staging_error=False):
        profile = {'unique_id': 'skincarecungquin', 'author_id': '6578074642215862273',
                   'display_name': 'Quin', 'profile_url': 'https://www.tiktok.com/@skincarecungquin',
                   'followers': 77100, 'crawl_run_id': 'CR-TC05'}
        decision = RuleDecisionResult(decision=Decision.NEEDS_MANAGER_REVIEW, primary_type='KOC')
        with ExitStack() as stack:
            repo = stack.enter_context(patch('app.services.live_sync_service.staging_repo'))
            repo.get_candidate.return_value = None
            if staging_error:
                repo.update_status_and_decision.side_effect = RuntimeError('local staging unavailable')
            stack.enter_context(patch.dict('sys.modules', {'app.ai.analyzer': SimpleNamespace(
                process_ai_enrichment=lambda *_: AIEnrichment(creatorType='KOC', niche='SKINCARE'))}))
            stack.enter_context(patch('app.services.live_sync_service.append_to_crawled_results'))
            mapper = stack.enter_context(patch('app.services.live_sync_service.JavaMapper.from_ingest_payload',
                side_effect=lambda payload: {'crawlRunId': payload.crawlRunId, 'dataConfidence': 0.9}))
            send = stack.enter_context(patch('app.services.live_sync_service.java_client.ingest_creator', return_value=receipt))
            result = sync_creator_to_java_backend('TIKTOK', profile, [], decision)
        self.assertEqual(send.call_args.args[0]['crawlRunId'], 'CR-TC05')
        self.assertEqual(send.call_args.args[0]['dataConfidence'], 0.65)
        return result, repo

    def test_save_receipt_does_not_approve_a_review_candidate(self):
        (saved, error, decision), repo = self.run_sync(IngestionResult('SAVED', creator_id='creator', metric_id='metric',
            operation='UPDATED', freshness_status='FRESH'))
        self.assertTrue(saved)
        self.assertIsNone(error)
        self.assertEqual(decision.decision, Decision.NEEDS_MANAGER_REVIEW)
        self.assertEqual(decision.evidence['ingestion']['metric_id'], 'metric')
        self.assertEqual(decision.evidence['ingestion']['operation'], 'UPDATED')
        self.assertEqual(decision.evidence['ingestion']['freshness_status'], 'FRESH')
        self.assertEqual(repo.update_status_and_decision.call_args.kwargs['status'], ProcessingStatus.INGESTED)

    def test_uncertain_commit_is_not_recorded_as_failed_or_ingested(self):
        (saved, error, decision), repo = self.run_sync(IngestionResult('UNCONFIRMED', 'JAVA_INGEST_CONFIRMATION_PENDING'))
        self.assertFalse(saved)
        self.assertEqual(error, 'JAVA_INGEST_CONFIRMATION_PENDING')
        self.assertEqual(decision.evidence['ingestion']['status'], 'UNCONFIRMED')
        self.assertEqual(repo.update_status_and_decision.call_args.kwargs['status'], ProcessingStatus.PREFLIGHT_DONE)

    def test_rejected_write_keeps_backend_failure_reason(self):
        (saved, error, decision), repo = self.run_sync(IngestionResult('FAILED', 'CREATOR_IDENTITY_CONFLICT', 409))
        self.assertFalse(saved)
        self.assertEqual(error, 'CREATOR_IDENTITY_CONFLICT')
        self.assertEqual(repo.update_status_and_decision.call_args.kwargs['status'], ProcessingStatus.FAILED)

    def test_staging_failure_does_not_erase_a_confirmed_database_commit(self):
        (saved, error, decision), _ = self.run_sync(IngestionResult('SAVED', creator_id='creator', metric_id='metric'), True)
        self.assertTrue(saved)
        self.assertIsNone(error)
        self.assertEqual(decision.evidence['ingestion']['status'], 'SAVED')

    def test_refreshing_manager_excluded_metrics_never_revives_the_creator(self):
        (saved, error, decision), _ = self.run_sync(IngestionResult('REJECTED', 'JAVA_INGEST_REJECTED', 200, 'creator', 'metric'))
        self.assertTrue(saved)
        self.assertEqual(decision.decision, Decision.AUTO_REJECT)
