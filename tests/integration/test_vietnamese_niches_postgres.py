"""Atomic label/vector repairs against an isolated schema in NORMALIZATION_TEST_DSN."""
import json
import os
from pathlib import Path
import tempfile
import unittest
import uuid
from unittest.mock import patch

import psycopg2
from psycopg2 import sql
from scripts import normalize_vietnamese_niches as repair


@unittest.skipUnless(os.environ.get("NORMALIZATION_TEST_DSN"), "Requires a disposable PostgreSQL test target")
class VietnameseNichesPostgresTest(unittest.TestCase):
    def setUp(self):
        self.schema = "vi_niche_test_" + uuid.uuid4().hex
        root = psycopg2.connect(os.environ["NORMALIZATION_TEST_DSN"])
        with root, root.cursor() as cursor:
            cursor.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema)))
        root.close()
        self.addCleanup(self.drop_schema)
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "plan.json"
        self.creator = str(uuid.uuid4())
        self.metric = str(uuid.uuid4())
        self.patch = patch.object(repair, "connect_postgres", self.connection)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.execute("""CREATE TABLE creator(id uuid PRIMARY KEY,display_name text,user_name text,embedding vector(768));
            CREATE TABLE public_creator_metric(id uuid PRIMARY KEY,creator_id uuid,category text,niche text,
                content_summary text,collected_at timestamp,freshness_status text,quality_reviewed_at timestamp);
            CREATE TABLE post(id uuid PRIMARY KEY,creator_id uuid,caption text,posted_at text)""")
        self.execute("INSERT INTO creator VALUES (%s,'Demo','demo',%s::vector)", (self.creator, str([0.05]*768)))
        self.execute("INSERT INTO public_creator_metric VALUES (%s,%s,'BEAUTY','SKINCARE','Demo',now(),'STALE',null)",
                     (self.metric, self.creator))
        self.execute("INSERT INTO public_creator_metric VALUES (%s,%s,'BEAUTY','MAKEUP','Old',now()-interval '1 day','STALE',null)",
                     (str(uuid.uuid4()), self.creator))

    def connection(self, *, readonly=True, configuration=None):
        connection = psycopg2.connect(os.environ["NORMALIZATION_TEST_DSN"], options=f"-c search_path={self.schema},public")
        connection.set_session(readonly=readonly, isolation_level="REPEATABLE READ" if readonly else "READ COMMITTED")
        return connection

    def drop_schema(self):
        connection = psycopg2.connect(os.environ["NORMALIZATION_TEST_DSN"])
        with connection, connection.cursor() as cursor:
            cursor.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(self.schema)))
        connection.close()

    def execute(self, query, values=None, fetch=False):
        connection = self.connection(readonly=False)
        try:
            with connection, connection.cursor() as cursor:
                cursor.execute(query, values)
                return cursor.fetchall() if fetch else None
        finally:
            connection.close()

    def test_labels_and_vectors_commit_together_without_altering_old_observations(self):
        original = self.execute("SELECT collected_at,freshness_status FROM public_creator_metric WHERE id=%s", (self.metric,), True)
        plan = repair.preview({})
        result = repair.apply({}, self.path, plan, lambda text: [0.1]*768)
        self.assertEqual(result["applied"], 1)
        self.assertEqual(result["historicalApplied"], 1)
        self.assertEqual(self.execute("SELECT niche FROM public_creator_metric WHERE id=%s", (self.metric,), True)[0][0], "Chăm sóc da")
        self.assertEqual(self.execute("SELECT niche FROM public_creator_metric WHERE id<>%s", (self.metric,), True)[0][0], "Trang điểm")
        self.assertEqual(self.execute("SELECT collected_at,freshness_status FROM public_creator_metric WHERE id=%s", (self.metric,), True), original)
        self.assertTrue(self.path.with_name("plan-backup.json").exists())
        self.assertEqual(repair.preview({})["labelsChanged"], 0)

    def test_concurrent_source_edit_prevents_every_write(self):
        plan = repair.preview({})
        self.execute("UPDATE public_creator_metric SET content_summary='Changed' WHERE id=%s", (self.metric,))
        with self.assertRaisesRegex(ValueError, "Source changed"):
            repair.apply({}, self.path, plan, lambda text: [0.1]*768)
        self.assertEqual(self.execute("SELECT niche FROM public_creator_metric WHERE id=%s", (self.metric,), True)[0][0], "SKINCARE")
        self.assertEqual(self.execute("SELECT niche FROM public_creator_metric WHERE id<>%s", (self.metric,), True)[0][0], "MAKEUP")

    def test_demo_mode_never_embeds_stale_data_or_changes_freshness(self):
        plan = repair.preview({}, rebuild_all=True, fresh_vectors_only=True)
        embed = unittest.mock.Mock(side_effect=AssertionError("Stale data must not be embedded"))
        result = repair.apply({}, self.path, plan, embed)
        self.assertEqual(result["vectorsRebuilt"], 0)
        self.assertEqual(result["staleVectorsCleared"], 1)
        embed.assert_not_called()
        self.assertIsNone(self.execute("SELECT embedding FROM creator", fetch=True)[0][0])
        self.assertEqual(self.execute("SELECT freshness_status FROM public_creator_metric WHERE id=%s", (self.metric,), True)[0][0], "STALE")

    def test_invalid_vector_or_modified_plan_cannot_change_database(self):
        plan = repair.preview({})
        with self.assertRaises(ValueError):
            repair.apply({}, self.path, plan, lambda text: [0.0]*768)
        plan["items"][0]["niche"] = "Made up label"
        with self.assertRaisesRegex(ValueError, "Plan content"):
            repair.apply({}, self.path, plan, lambda text: [0.1]*768)
        self.assertEqual(self.execute("SELECT niche FROM public_creator_metric WHERE id=%s", (self.metric,), True)[0][0], "SKINCARE")
