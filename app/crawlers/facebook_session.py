"""Load the operator's Facebook browser state for profile and discovery crawls."""
import json
import os
import time
from pathlib import Path
from urllib.parse import urlsplit

DATA_DIR = Path(__file__).resolve().parents[2] / "data"


def _facebook_host(host):
    return isinstance(host, str) and (host.lstrip(".") == "facebook.com"
                                      or host.lstrip(".").endswith(".facebook.com"))


def load_facebook_session():
    if os.getenv("FACEBOOK_USE_SAVED_SESSION", "true").lower() not in {"1", "true", "yes"}:
        return None
    path = Path(os.getenv("FACEBOOK_SESSION_PATH") or DATA_DIR / "playwright_fb_state.json")
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        now = time.time()
        cookies = [cookie for cookie in state.get("cookies", [])
                   if _facebook_host(cookie.get("domain"))
                   and (cookie.get("expires", -1) <= 0 or cookie["expires"] > now)]
        if not {"c_user", "xs"}.issubset({cookie.get("name") for cookie in cookies}):
            return None
        origins = [origin for origin in state.get("origins", [])
                   if _facebook_host(urlsplit(origin.get("origin", "")).hostname)]
        return {"cookies": cookies, "origins": origins}
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def create_facebook_context(playwright):
    from app.crawlers.public_browser import create_browser_context
    return create_browser_context(playwright, storage_state=load_facebook_session())
