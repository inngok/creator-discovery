import unittest
from datetime import datetime, timezone

from app.core.confidence import compute_data_confidence, explain_data_confidence


class TestConfidenceExplanation(unittest.TestCase):
    def test_components_reconstruct_the_existing_score_and_weights(self):
        as_of = datetime(2026, 12, 18, tzinfo=timezone.utc)
        explanation = explain_data_confidence(
            source_type="PUBLIC",
            observed_at="2026-12-17T00:00:00Z",
            avatar_url="https://example.test/avatar.jpg",
            bio="Creator review; contact for work",
            followers=12000,
            avg_views=5000,
            avg_likes=350,
            category="BEAUTY",
            niche="SKINCARE",
            recent_posts=[{"caption": "Review"}],
            as_of=as_of,
        )

        self.assertEqual([component["weight"] for component in explanation["components"]], [0.35, 0.30, 0.20, 0.15])
        self.assertEqual(explanation["score"], compute_data_confidence(
            source_type="PUBLIC",
            observed_at="2026-12-17T00:00:00Z",
            avatar_url="https://example.test/avatar.jpg",
            bio="Creator review; contact for work",
            followers=12000,
            avg_views=5000,
            avg_likes=350,
            category="BEAUTY",
            niche="SKINCARE",
            recent_posts=[{"caption": "Review"}],
            as_of=as_of,
        ))
        self.assertEqual(explanation["components"][0]["evidence"]["sourceType"], "PUBLIC")
        self.assertEqual(explanation["components"][1]["evidence"]["ageDays"], 1)
        self.assertEqual(explanation["components"][2]["evidence"]["presentFields"], 7)
        self.assertFalse(any(explanation["components"][3]["evidence"]["anomalies"].values()))

    def test_missing_posts_and_followers_are_visible_in_score_breakdown(self):
        explanation = explain_data_confidence(source_type="PUBLIC")
        components = {component["key"]: component for component in explanation["components"]}

        self.assertEqual(components["freshness"]["score"], 0.0)
        self.assertIsNone(components["freshness"]["evidence"]["ageDays"])
        self.assertEqual(components["completeness"]["evidence"]["presentFields"], 0)
        self.assertTrue(components["sanity"]["evidence"]["anomalies"]["missing_followers"])
        self.assertTrue(components["sanity"]["evidence"]["anomalies"]["missing_posts"])


if __name__ == "__main__":
    unittest.main()
