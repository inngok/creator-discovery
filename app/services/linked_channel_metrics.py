"""Read public metrics for an OAuth-verified channel without staging or ingestion."""
import logging
import re
import time
from decimal import Decimal, ROUND_HALF_UP

from fastapi import HTTPException

from app.services.live_fetcher_service import fetch_raw_creator_profile

logger = logging.getLogger(__name__)


def crawl_linked_channel_metrics(target: str, platform: str, expected_id: str) -> dict:
    platform = platform.upper()
    if platform not in {"FACEBOOK", "INSTAGRAM", "TIKTOK"}:
        raise HTTPException(status_code=400, detail="Unsupported metrics platform")
    if (
        not re.fullmatch(r"[A-Za-z0-9_.]{1,100}|[0-9]{101,255}", target)
        or (platform == "FACEBOOK" and target != expected_id)
    ):
        raise HTTPException(status_code=400, detail="Invalid metrics target")
    try:
        profile, posts, error = fetch_raw_creator_profile(
            target, platform, time.time(), metrics_only=True, expected_external_id=expected_id
        )
    except Exception as failure:
        logger.warning("Linked channel metrics unavailable: platform=%s, errorType=%s",
                       platform, type(failure).__name__)
        raise HTTPException(status_code=502, detail="Public channel metrics unavailable") from None
    if error or profile is None:
        logger.warning("Linked channel metrics unavailable: platform=%s, reason=NO_PUBLIC_PROFILE", platform)
        raise HTTPException(status_code=502, detail="Public channel metrics unavailable")
    if profile.get("author_id") != expected_id:
        logger.warning("Linked channel metrics unavailable: platform=%s, reason=IDENTITY_MISMATCH", platform)
        raise HTTPException(status_code=409, detail="Public channel identity could not be verified")

    measured = {}
    for post in sorted(posts, key=lambda item: item.get("postedAt") or "", reverse=True):
        views = post.get("views")
        post_id = post.get("platformPostId")
        if post_id and type(views) is int and 0 <= views <= 2**63 - 1:
            measured.setdefault(post_id, views)
            if len(measured) == 5:
                break
    count = len(measured)
    if count:
        average = (Decimal(sum(measured.values())) / count).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
    else:
        # An empty measurement sample alone does not establish an empty channel.
        video_total = profile.get("video_count")
        no_videos = platform == "TIKTOK" and type(video_total) is int and video_total == 0 and not posts
        average = Decimal(0) if no_videos else None
    return {
        "status": "success",
        "platform": platform,
        "author_id": expected_id,
        "followers": profile.get("followers") if platform == "TIKTOK" else None,
        "avgViews": float(average) if average is not None else None,
        "videoCount": count,
    }
