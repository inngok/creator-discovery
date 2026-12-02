import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.core.candidate_staging import CandidateStagingRecord, staging_repo
from app.api.routers.monitor_router import get_crawl_overview
from app.api.routers.crawl_router import trigger_db_refresh
from app.workers.tasks import auto_refresh_creators_in_db_task, preflight_candidate_task
from app.workers.celery_app import app
from app.ai.rules.rule_config import Decision
from app.ai.rules.rule_engine import RuleDecisionResult


class CrawlTriggerSourceTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        location = patch("app.core.candidate_staging.SQLITE_STAGING_PATH",
                         str(Path(directory.name) / "staging.db"))
        location.start()
        self.addCleanup(location.stop)
        staging_repo._init_sqlite()

    def test_old_schema_is_migrated_without_inventing_origins(self):
        # Simulate an installation created before trigger provenance was recorded.
        with staging_repo._get_connection() as conn:
            conn.execute("ALTER TABLE candidate_staging DROP COLUMN trigger_source")
        staging_repo._init_sqlite()
        staging_repo._init_sqlite()
        staging_repo.upsert_candidate(CandidateStagingRecord(username="legacy"))
        self.assertIsNone(staging_repo.get_candidate("TIKTOK", "legacy").trigger_source)

    def test_source_survives_enrichment_upserts_and_changes_on_next_run(self):
        staging_repo.upsert_candidate(CandidateStagingRecord(
            username="creator", trigger_source="scheduled"))
        staging_repo.upsert_candidate(CandidateStagingRecord(
            username="creator", decision=Decision.AUTO_ACCEPT_KOL, primary_type="KOL"))
        saved = staging_repo.get_candidate("TIKTOK", "creator")
        self.assertEqual(saved.trigger_source, "scheduled")
        staging_repo.set_trigger_source("TIKTOK", "@creator", "manual")
        saved = staging_repo.get_candidate("TIKTOK", "creator")
        self.assertEqual(saved.trigger_source, "manual")
        self.assertEqual(saved.primary_type, "KOL")
        self.assertEqual(saved.decision, Decision.AUTO_ACCEPT_KOL)

    @patch("app.api.routers.monitor_router.list_crawled_results", return_value=([], 0))
    @patch("app.api.routers.monitor_router.metrics_tracker.get_metrics_summary", return_value={})
    def test_overview_exposes_origin_and_marks_legacy_as_unknown(self, *_):
        staging_repo.upsert_candidate(CandidateStagingRecord(username="legacy"))
        staging_repo.upsert_candidate(CandidateStagingRecord(username="new", trigger_source="manual"))
        result = asyncio.run(get_crawl_overview(limit=20))
        sources = {item["username"]: item["triggerSource"] for item in result["activities"]["items"]}
        self.assertEqual(sources, {"legacy": "unknown", "new": "manual"})

    @patch("app.api.routers.crawl_router.is_redis_available", return_value=True)
    @patch("app.workers.tasks.auto_refresh_creators_in_db_task.delay")
    def test_operator_refresh_explicitly_queues_manual_origin(self, enqueue, _):
        enqueue.return_value = SimpleNamespace(id="manual-refresh")
        asyncio.run(trigger_db_refresh(limit=25))
        enqueue.assert_called_once_with(limit=25, trigger_source="manual")

    @patch("app.workers.tasks.process_tiktok_profile.apply_async")
    @patch("app.workers.tasks._fetch_stale_targets_from_pg",
           return_value=[{"platform": "TIKTOK", "username": "creator"}])
    def test_scheduled_refresh_propagates_origin_to_deep_worker(self, _, enqueue):
        schedule = app.conf.beat_schedule["daily-refresh-existing-kocs-in-db"]
        self.assertEqual(schedule["kwargs"], {"trigger_source": "scheduled"})
        auto_refresh_creators_in_db_task.run(limit=1, **schedule["kwargs"])
        enqueue.assert_called_once_with(args=["creator", True],
                                       kwargs={"trigger_source": "scheduled"}, queue="deep_crawl_queue")

    @patch("app.workers.tasks.process_tiktok_profile.apply_async")
    @patch("app.services.preflight_service.preflight_service.run_preflight")
    def test_preflight_preserves_origin_for_the_deep_crawl(self, preflight, enqueue):
        staging_repo.upsert_candidate(CandidateStagingRecord(username="creator"))
        preflight.return_value = RuleDecisionResult(
            decision=Decision.AUTO_ACCEPT_KOC, primary_type="KOC")
        preflight_candidate_task.run("TIKTOK", "creator", trigger_source="scheduled")
        self.assertEqual(staging_repo.get_candidate("TIKTOK", "creator").trigger_source, "scheduled")
        enqueue.assert_called_once_with(args=["creator"],
                                       kwargs={"trigger_source": "scheduled"}, queue="deep_crawl_queue")


if __name__ == "__main__":
    unittest.main()
