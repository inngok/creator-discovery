import unittest
from unittest.mock import patch

from app.core.discovery_contract import vietnamese_niche
from app.core.creator_search_document import build_creator_search_document
from scripts.normalize_vietnamese_niches import propose, validate_vector, evidenced_beauty_niches


class VietnameseNichesTest(unittest.TestCase):
    def test_translates_aliases_without_inventing_narrower_topics(self):
        self.assertEqual(vietnamese_niche("SKINCARE, MAKEUP, Chăm sóc da"), "Chăm sóc da, Trang điểm")
        self.assertEqual(vietnamese_niche("BEAUTY"), "Làm đẹp")
        self.assertEqual(vietnamese_niche("Ẩm thực miền Tây"), "Ẩm thực miền Tây")
        self.assertEqual(vietnamese_niche("UNKNOWN"), "UNKNOWN")
        self.assertEqual(vietnamese_niche("Đời sống, Sức khỏe & Gia đình"), "Đời sống, Sức khỏe & Gia đình")
        self.assertEqual(vietnamese_niche("Mỹ phẩm, Sức khỏe, SKINCARE"), "Mỹ phẩm, Sức khỏe, Chăm sóc da")

    def test_rebuild_uses_vietnamese_and_stored_evidence(self):
        text = build_creator_search_document("Demo", "BEAUTY", "SKINCARE", "Review mỹ phẩm",
                                              ["Kem chống nắng dành cho da dầu"])
        self.assertIn("Ngành: Làm đẹp. Ngách: Chăm sóc da", text)
        self.assertIn("Kem chống nắng dành cho da dầu", text)
        self.assertNotIn("SKINCARE", text)

    def test_preview_preserves_broad_classification_and_reports_recrawl_separately(self):
        row = dict(creator_id="c", metric_id="m", category="BEAUTY", niche="BEAUTY", display_name="Demo",
                   user_name="demo", content_summary="Review mỹ phẩm", posts=[], freshness_status="STALE")
        result = propose(row)
        self.assertEqual(result["category"], "BEAUTY")
        self.assertEqual(result["niche"], "Làm đẹp")
        self.assertTrue(result["needsContentReview"])
        self.assertTrue(result["recrawlRecommended"])
        self.assertNotIn("freshness_status", result)

    def test_rejects_wrong_models_vector_shapes_and_nonfinite_values(self):
        for vector in ([], [0.0]*768, [float("nan")]*768, [True]*768, [0.2]*384):
            with self.assertRaises(ValueError):
                validate_vector(vector)
        self.assertEqual(validate_vector([0.1]*768), [0.1]*768)

    def test_narrowing_requires_two_distinct_captions_and_ignores_hashtag_only_evidence(self):
        first = {"id": "1", "caption": "Mình review kem chống nắng dành cho da dầu"}
        second = {"id": "2", "caption": "Cách chọn kem chống nắng cho da nhạy cảm"}
        self.assertIn("SKINCARE", evidenced_beauty_niches([first, second]))
        self.assertFalse(evidenced_beauty_niches([first]))
        self.assertFalse(evidenced_beauty_niches([first, {**first, "id": "2"}]))
        self.assertFalse(evidenced_beauty_niches([
            {"id": "1", "caption": "Hôm nay mình đi chơi #makeup"},
            {"id": "2", "caption": "Chia sẻ một ngày đi làm #makeup"}]))
