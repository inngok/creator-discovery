"""Public Threads profile & posts crawler using Playwright."""

import re
from datetime import datetime, timezone
from typing import Any

from playwright.async_api import async_playwright


def _parse_compact_number(text: str | None) -> int:
    if not text:
        return 0
    cleaned = text.strip().upper().replace(",", ".").replace(" ", "")
    match = re.search(r"([\d.]+)\s*([KMB]?)", cleaned)
    if not match:
        return 0
    val = float(match.group(1))
    suffix = match.group(2)
    mult = {"K": 1_000, "M": 1_000_000, "B": 1_000_000_000}.get(suffix, 1)
    return int(val * mult)


async def crawl_threads_profile(username: str) -> dict[str, Any] | None:
    clean_user = username.strip().lstrip("@").split("?")[0].strip("/")
    if not clean_user:
        raise ValueError("Username không hợp lệ")

    profile_url = f"https://www.threads.net/@{clean_user}"
    now_iso = datetime.now(timezone.utc).isoformat()

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/125.0.0.0 Safari/537.36"
            ),
            locale="vi-VN",
        )
        page = await context.new_page()
        try:
            await page.goto(profile_url, wait_until="domcontentloaded", timeout=30_000)
            await page.wait_for_timeout(3_000)

            title = await page.title()
            if "Page not found" in title or "Không tìm thấy" in title:
                return None

            meta = await page.evaluate(
                """() => {
                    const ogTitle = document.querySelector('meta[property="og:title"]')?.content || '';
                    const ogDesc = document.querySelector('meta[property="og:description"]')?.content || '';
                    const ogImage = document.querySelector('meta[property="og:image"]')?.content || '';
                    const bodyText = document.body?.innerText || '';
                    return { ogTitle, ogDesc, ogImage, bodyText: bodyText.slice(0, 6000) };
                }"""
            )
        finally:
            await browser.close()

    display_name = (meta.get("ogTitle") or clean_user).split("(")[0].strip() or clean_user
    bio = meta.get("ogDesc") or ""
    avatar_url = meta.get("ogImage") or ""

    followers = 0
    fl_match = re.search(
        r"([\d.,]+\s*[KMB]?)\s*(?:followers|người theo dõi)",
        meta.get("bodyText", ""),
        re.IGNORECASE,
    )
    if fl_match:
        followers = _parse_compact_number(fl_match.group(1))

    return {
        "creator": {
            "platform": "THREADS",
            "externalId": clean_user,
            "isStableExternalId": False,
            "username": clean_user,
            "displayName": display_name,
            "profileUrl": profile_url,
            "avatarUrl": avatar_url,
            "followers": followers,
            "bio": bio,
            "isVerified": False,
            "publicEmail": None,
            "publicPhone": None,
            "bioCrossLinks": [],
        },
        "recentPosts": [],
        "aiEnrichment": {
            "niche": "Chưa phân loại",
            "category": "LIFESTYLE",
            "creatorType": "KOC",
            "contentSummary": bio[:500],
            "tags": [],
            "suggestedTopic": "",
            "semanticTags": [],
        },
        "source": "threads_public_crawler",
        "crawlRunId": f"threads-{clean_user}-{int(datetime.now(timezone.utc).timestamp())}",
        "observedAt": now_iso,
        "collectedAt": now_iso,
    }
