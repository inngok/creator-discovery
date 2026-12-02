"""Live, identity-bound verification; missing pages are not proof of deletion."""
import time
from datetime import UTC, datetime, timedelta

from app.core.post_dates import normalize_post_date
from app.services.live_fetcher_service import fetch_raw_creator_profile
from app.services.live_crawl_service import crawl_single_koc_live


def refresh_discovery_creator(platform: str, username: str, expected_external_id: str,
                              inactive_days: int) -> dict:
    platform = platform.upper()
    username = username.strip().lstrip("@")
    profile, posts, error = fetch_raw_creator_profile(username, platform, time.time())
    if error or not profile:
        return {"status": "UNVERIFIED", "reason": "PROFILE_UNAVAILABLE"}
    if (not expected_external_id or str(profile.get("author_id", "")) != expected_external_id
            or (platform in {"TIKTOK", "INSTAGRAM"}
                and str(profile.get("unique_id", "")).casefold() != username.casefold())):
        return {"status": "UNVERIFIED", "reason": "IDENTITY_MISMATCH"}

    now = datetime.now(UTC)
    cutoff = now - timedelta(days=inactive_days)
    unique_posts = {str(p.get("platformPostId")): p for p in posts if p.get("platformPostId")}
    dates = [normalize_post_date(p.get("postedAt"), now=now) for p in unique_posts.values()]
    known_dates = [datetime.fromisoformat(value.replace("Z", "+00:00")) for value in dates if value]
    last_post = max(known_dates) if known_dates else None
    if last_post is None:
        return {"status": "UNVERIFIED", "reason": "POST_DATES_UNAVAILABLE"}

    # Old pinned cards or a partial/undated sample cannot establish inactivity.
    unpinned = [p for p in unique_posts.values() if not p.get("isPinned")]
    inactive = last_post <= cutoff
    if inactive and (len(unpinned) < 3 or any(value is None for value in dates)):
        return {"status": "UNVERIFIED", "reason": "INSUFFICIENT_ACTIVITY_EVIDENCE"}

    snapshot = {"platform": platform, "username": username, "profile": profile,
                "posts": posts, "verified_at": time.time()}
    result = crawl_single_koc_live(username, platform, verified_snapshot=snapshot,
                                   trigger_source="discovery")
    return {"status": "INACTIVE" if inactive else "ACTIVE",
            "reason": "NO_RECENT_POSTS" if inactive else "LIVE_POST_VERIFIED",
            "externalId": str(profile["author_id"]),
            "lastPostedAt": last_post.isoformat(),
            "datedPostCount": len(known_dates), "unpinnedPostCount": len(unpinned),
            "allPostDatesKnown": all(value is not None for value in dates),
            "databaseSynced": result.get("database_synced") is True}
