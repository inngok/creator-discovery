import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from app.crawlers import facebook_session as session
from app.services.collection_service import session_status


class FacebookSessionTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        self.path = Path(self.root.name) / "playwright_fb_state.json"
        self.env = patch.dict(os.environ, {
            "FACEBOOK_USE_SAVED_SESSION": "true",
            "FACEBOOK_SESSION_PATH": str(self.path),
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    def cookie(self, name, domain=".facebook.com", expires=-1):
        return {
            "name": name, "value": "private-test-value", "domain": domain,
            "path": "/", "expires": expires, "httpOnly": True,
            "secure": True, "sameSite": "Lax",
        }

    def save(self):
        self.path.write_text(json.dumps({
            "cookies": [
                self.cookie("c_user"),
                self.cookie("xs"),
                self.cookie("expired", expires=time.time() - 100),
                self.cookie("other", domain=".example.test"),
                self.cookie("lookalike", domain="facebook.com.evil.test"),
            ],
            "origins": [
                {"origin": "https://www.facebook.com", "localStorage": []},
                {"origin": "https://example.test", "localStorage": []},
            ],
        }), encoding="utf-8")

    def test_saved_session_filters_expired_and_other_domains_without_overwriting_file(self):
        self.save()
        original = self.path.read_bytes()
        state = session.load_facebook_session()
        self.assertEqual([c["name"] for c in state["cookies"]], ["c_user", "xs"])
        self.assertEqual(len(state["origins"]), 1)
        self.assertEqual(self.path.read_bytes(), original)

    def test_missing_corrupt_or_incomplete_session_returns_none(self):
        self.assertIsNone(session.load_facebook_session())
        self.path.write_text("invalid json", encoding="utf-8")
        self.assertIsNone(session.load_facebook_session())
        self.path.write_text(json.dumps({"cookies": [self.cookie("c_user")]}), encoding="utf-8")
        self.assertIsNone(session.load_facebook_session())

    def test_public_mode_does_not_read_saved_session(self):
        self.save()
        with patch.dict(os.environ, {"FACEBOOK_USE_SAVED_SESSION": "false"}), patch.object(
                Path, "read_text", side_effect=AssertionError("Unexpected session read")):
            self.assertIsNone(session.load_facebook_session())
            self.assertEqual(session_status("FACEBOOK")["mode"], "PUBLIC_ONLY")

    def test_facebook_crawler_uses_saved_session_loader(self):
        from app.crawlers.facebook_crawler import _init_facebook_playwright_context
        self.save()
        context = MagicMock()
        with patch("app.crawlers.public_browser.create_browser_context", return_value=context) as create:
            self.assertEqual(_init_facebook_playwright_context(MagicMock()), (context, None))
            names = [c["name"] for c in create.call_args.kwargs["storage_state"]["cookies"]]
            self.assertEqual(names, ["c_user", "xs"])
        create.assert_called_once()

    def test_status_reports_session_presence_without_claiming_live_access(self):
        self.save()
        status = session_status("FACEBOOK")
        self.assertEqual(status["mode"], "SAVED_SESSION")
        self.assertTrue(status["uses_saved_session"])
        self.assertFalse(status["remotely_verified"])
        self.assertNotIn("private-test-value", str(status))
