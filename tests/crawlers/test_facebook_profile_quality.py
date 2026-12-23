import unittest
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

from app.crawlers import facebook_crawler as crawler
from app.services.discovery_verification import verify_discovery_profile


class FacebookProfileQualityTest(unittest.TestCase):
    def test_profile_reference_keeps_people_route_and_numeric_identity(self):
        from app.core.profile_identifiers import facebook_profile_reference
        route = "https://www.facebook.com/people/Tech-Creator/61578040316052/"
        self.assertEqual(facebook_profile_reference(route + "?ref=feed"), ("61578040316052", route))
        self.assertEqual(crawler.clean_facebook_username(route), "61578040316052")
        for invalid in (route + "posts/123", "https://evil.test/facebook.com/creator", "https://facebook.com/profile.php?id=bad"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                facebook_profile_reference(invalid)

    def test_verification_fetches_original_people_route(self):
        route = "https://www.facebook.com/people/Tech-Creator/61578040316052/"
        candidate = dict(platform="FACEBOOK", username="61578040316052", profile_url=route)
        with patch("app.services.live_fetcher_service.fetch_raw_creator_profile", return_value=(None, [], {"error": "blocked"})) as fetch:
            self.assertFalse(verify_discovery_profile(candidate))
        self.assertEqual(fetch.call_args.args[:2], (route, "FACEBOOK"))

    def crawl(self, mobile_title, final_url="https://www.facebook.com/HonaPerfumeUSA"):
        page, context = MagicMock(), MagicMock()
        context.new_page.return_value = page
        page.url = final_url
        page.content.side_effect = [
            '<title>Đăng nhập vào Facebook</title>'
            '<meta property="og:description" content="Westminster, California. 24 người theo dõi.">',
            f'<meta property="og:title" content="{mobile_title}">'
            '<meta property="og:description" content="Westminster, California. 24 người theo dõi.">',
        ]
        with ExitStack() as stack:
            stack.enter_context(patch.object(crawler, "sync_playwright"))
            stack.enter_context(patch.object(crawler, "_init_facebook_playwright_context", return_value=(context, None)))
            stack.enter_context(patch.object(crawler, "Stealth"))
            stack.enter_context(patch.object(crawler, "dismiss_facebook_dialogs"))
            stack.enter_context(patch.object(crawler, "extract_facebook_posts", return_value=[]))
            stack.enter_context(patch("app.crawlers.meta_public_data.facebook_structured_posts", return_value=[]))
            public = stack.enter_context(patch("app.crawlers.meta_public_data.fetch_facebook_public_html", return_value=None))
            payload = crawler._crawl_facebook_profile_sync("HonaPerfumeUSA")
        context.browser.close.assert_called_once()
        return payload, public

    def test_login_wall_with_follower_metadata_is_not_a_creator_profile(self):
        payload, public = self.crawl("Log in to Facebook | Facebook")
        self.assertIsNone(payload)
        public.assert_not_called()

    def test_real_mobile_title_can_recover_desktop_login_title(self):
        payload, _ = self.crawl("Hona Perfume USA")
        self.assertIsNotNone(payload)
        self.assertEqual(payload.creator.displayName, "Hona Perfume USA")

    def test_unverified_market_leads_do_not_enter_review_queue(self):
        for platform in ("FACEBOOK", "INSTAGRAM"):
            with self.subTest(platform=platform):
                candidate = dict(platform=platform, username="foreign.page", source="BING")
                profile = dict(unique_id="foreign.page", author_id="123", followers=24,
                               display_name="Hona Perfume USA", bio="Westminster, California. Perfume imported from Korea.")
                with patch("app.services.live_fetcher_service.fetch_raw_creator_profile", return_value=(profile, [], None)), \
                     patch("app.core.candidate_staging.staging_repo.upsert_candidate") as save:
                    self.assertFalse(verify_discovery_profile(candidate))
                save.assert_not_called()
                self.assertFalse(candidate["market_check"]["matches"])

    def test_facebook_redirect_to_a_different_page_is_refused(self):
        payload, _ = self.crawl("Another Page", final_url="https://www.facebook.com/AnotherPage")
        self.assertIsNone(payload)

    def test_facebook_numeric_identity_accepts_the_canonical_people_route(self):
        from bs4 import BeautifulSoup
        soup = BeautifulSoup('<meta property="fb:profile_id" content="100012345">', "html.parser")
        self.assertTrue(crawler._facebook_identity_matches(
            "100012345", "https://www.facebook.com/people/Hona-Perfume-USA/100012345/", soup))
        self.assertFalse(crawler._facebook_identity_matches(
            "100012345", "https://www.facebook.com/people/Another-Page/999999/", soup))

    def test_structured_post_merges_with_scrolled_dom_posts_instead_of_discarding_them(self):
        from app.core.models import Post
        page, context = MagicMock(), MagicMock()
        context.new_page.return_value = page
        page.url = "https://www.facebook.com/schannel.vn"
        page.content.return_value = (
            '<title>Schannel | Facebook</title>'
            '<meta property="og:title" content="Schannel">'
            '<meta property="og:description" content="1,2 triệu người theo dõi. Công nghệ và giải trí.">'
        )
        structured = [Post(platformPostId="p1", postUrl="https://www.facebook.com/schannel.vn/posts/p1",
                           caption="Bài viết đầu tiên trên Schannel về công nghệ", likes=500)]
        dom_posts = [
            Post(platformPostId="fb_dup", postUrl="https://www.facebook.com/schannel.vn/posts/p1",
                 caption="Bài viết đầu tiên trên Schannel về công nghệ", likes=10),
            Post(platformPostId="p2", postUrl="https://www.facebook.com/schannel.vn/posts/p2",
                 caption="Bài viết thứ hai review điện thoại mới ra mắt", likes=300),
            Post(platformPostId="p3", postUrl="https://www.facebook.com/schannel.vn/posts/p3",
                 caption="Bài viết thứ ba trải nghiệm thực tế tại Việt Nam", likes=250),
        ]
        with ExitStack() as stack:
            stack.enter_context(patch.object(crawler, "sync_playwright"))
            stack.enter_context(patch.object(crawler, "_init_facebook_playwright_context", return_value=(context, None)))
            stack.enter_context(patch.object(crawler, "Stealth"))
            stack.enter_context(patch.object(crawler, "dismiss_facebook_dialogs"))
            stack.enter_context(patch.object(crawler, "extract_facebook_posts", return_value=dom_posts))
            stack.enter_context(patch("app.crawlers.meta_public_data.facebook_structured_posts", return_value=structured))
            stack.enter_context(patch("app.crawlers.meta_public_data.fetch_facebook_public_html", return_value=None))
            payload = crawler._crawl_facebook_profile_sync("schannel.vn")
        self.assertIsNotNone(payload)
        self.assertEqual([p.platformPostId for p in payload.recentPosts], ["p1", "p2", "p3"])
        self.assertEqual(payload.recentPosts[0].likes, 500)
