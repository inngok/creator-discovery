import re
import unicodedata
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from copy import deepcopy
from itertools import islice
from bs4 import BeautifulSoup
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError, sync_playwright
from playwright_stealth import Stealth

from app.core.logger import setup_logger
from app.core.crawl_progress import (
    build_discovery_rejection_result,
    report_crawl_progress,
    report_discovery_rejection,
)
from app.services.discovery_verification import TopicVerificationUnavailable
from app.core.crawl_concurrency import profile_concurrency, run_profile_work
from app.crawlers.search_extractor import (
    evaluate_tier0_search_card,
    extract_search_card_candidates,
)

logger = setup_logger("tiktok_discovery")


class TikTokDiscoveryError(RuntimeError):
    pass


def _keyword_to_tag(keyword: str) -> str:
    clean = keyword.strip().lstrip("#").strip()
    normalized = unicodedata.normalize("NFKD", clean)
    ascii_text = "".join(char for char in normalized if not unicodedata.combining(char))
    ascii_text = ascii_text.replace("đ", "d").replace("Đ", "D")
    return re.sub(r"[^a-zA-Z0-9_]", "", ascii_text).lower()


def _run_profile_check(check, *args):
    # Discovery thread owns Playwright event loop; run sync runner in separate worker
    with ThreadPoolExecutor(max_workers=1) as worker:
        return worker.submit(copy_context().run, run_profile_work, check, *args).result()


def _iter_checked_candidates(candidates, check, cache, budget, remaining_quota=None):
    """Check small windows concurrently; retain search order and stop at the budget.

    Only plain candidate dictionaries cross thread boundaries, never a search Page.
    All workers finish before yielding a window, so stopping at the output quota
    leaves no abandoned browser work. Each worker receives its own progress context.
    """
    remaining = iter(candidates)
    width = profile_concurrency()
    exhausted = False
    while not exhausted:
        window_width = min(width, max(0, remaining_quota())) if remaining_quota else width
        if not window_width:
            return
        window = []
        pending = []
        keys = set()
        while len(window) < window_width:
            try:
                candidate = next(remaining)
            except StopIteration:
                exhausted = True
                break
            key = candidate["username"].strip().lstrip("@").casefold()
            if key in keys:
                continue
            if key not in cache:
                if budget <= 0:
                    exhausted = True
                    break
                budget -= 1
                pending.append((key, candidate))
            keys.add(key)
            window.append(candidate)
        if not window:
            return
        if pending:
            with ThreadPoolExecutor(max_workers=min(width, len(pending))) as pool:
                futures = [(key, candidate, pool.submit(copy_context().run, _run_profile_check, check, candidate))
                           for key, candidate in pending]
                for key, candidate, future in futures:
                    try:
                        cache[key] = dict(candidate) if future.result() else None
                    except Exception as error:
                        cache[key] = None
                        logger.warning("Parallel profile check failed for @%s: %s", key, type(error).__name__)
                        report_crawl_progress(
                            f"TikTok: không kiểm tra được hồ sơ @{key}.",
                            platform="TIKTOK", keyword=candidate.get("search_keyword"), stage="profile_rejected",
                        )
        yield from window


def _iter_topic_checked_candidates(candidates, cache, budget, topic, remaining_quota=None):
    """Verify topics concurrently within each bounded profile window.

    Keep raw profile snapshots in the shared cache; topic decisions belong to
    the current keyword. AI work does not hold a browser semaphore slot.
    """
    profiles = iter(_iter_checked_candidates(
        candidates, _verify_tiktok_candidate_followers, cache, budget, remaining_quota,
    ))

    def check(candidate):
        key = candidate["username"].strip().lstrip("@").casefold()
        profile = cache[key]
        if profile is None:
            return candidate, False
        candidate = {**deepcopy(profile), **{name: candidate.get(name) for name in
                     ("source", "search_keyword", "requested_category")}}
        if not topic:
            return candidate, True
        # Preserve the Explore gate before spending an AI request.
        if (candidate.get("source") == "TIKTOK_EXPLORE"
                and "NO_CREATOR_EVIDENCE" in
                ((candidate.get("creator_check") or {}).get("reason_codes") or [])):
            return candidate, False
        try:
            return candidate, _trending_matches_topic(candidate, topic)
        except TopicVerificationUnavailable:
            return candidate, None

    while True:
        width = profile_concurrency()
        if remaining_quota:
            width = min(width, max(0, remaining_quota()))
        window = list(islice(profiles, width))
        if not window:
            return
        with ThreadPoolExecutor(max_workers=len(window)) as pool:
            futures = [pool.submit(copy_context().run, check, candidate) for candidate in window]
            results = [future.result() for future in futures]
        yield from results


def _caption_text(value: str) -> str:
    text = (value or "").strip()
    if re.fullmatch(r"(?:(?:nhi\u1ec1u ng\u01b0\u1eddi th\u00edch|likes?)\s*)?[\d.,]+\s*[kmb]?(?:\s*likes?)?", text, re.I):
        return ""
    return text


def _extract_trending_authors(html: str) -> list[dict]:
    """Bóc tách tác giả video nổi bật từ các video card."""
    soup = BeautifulSoup(html, "html.parser")
    for sidebar in soup.select('nav, aside, [role="navigation"], [role="complementary"]'):
        sidebar.decompose()
    soup = soup.select_one('main, [role="main"]') or soup
    # Creator cards are shown above video results in the Top search tab.
    found = {c["username"].casefold(): c
             for c in extract_search_card_candidates(str(soup))}
    for link in soup.select('a[href*="/video/"]'):
        match = re.search(r"/@([\w.]+)/video/(\d+)", link.get("href", ""))
        if not match:
            continue
        card = link
        text = link.get_text(" ", strip=True)
        img = link.find("img")
        img_alt = img.get("alt", "") if img else ""
        link_title = link.get("title", "")
        text = _caption_text(text) or _caption_text(img_alt) or _caption_text(link_title)
        for _ in range(5):
            if text:
                break
            card = card.parent
            if card is None or card.name in {"body", "html"}:
                break
            authors = {
                m.group(1).casefold()
                for a in card.select('a[href*="/video/"]')
                if (m := re.search(r"/@([\w.]+)/video/", a.get("href", "")))
            }
            if authors - {match.group(1).casefold()}:
                break
            candidate_text = _caption_text(card.get_text(" ", strip=True))
            if 1 <= len(candidate_text) <= 2000:
                text = candidate_text
                break
        evidence_text = text
        username = match.group(1)
        found.setdefault(username.casefold(), {
            "username": username,
            "followers": 0,
            "platform": "TIKTOK",
            "profile_url": f"https://www.tiktok.com/@{username}",
            "source_video_url": f"https://www.tiktok.com/@{username}/video/{match.group(2)}",
            "topic_evidence_text": evidence_text,
            "source": "TIKTOK_SEARCH_VIDEO",
        })
    return list(found.values())


def _trending_matches_topic(candidate: dict, keyword: str) -> bool:
    from app.services.discovery_verification import matches_requested_topic
    return matches_requested_topic(candidate, keyword)


def _verify_tiktok_candidate_followers(candidate: dict) -> bool:
    # Verify the whole creator profile, including posts, even when search has followers.
    from app.services.discovery_verification import verify_discovery_profile
    return verify_discovery_profile(candidate, allow_review_candidate=True)


def _mark_topic_auto_accept(candidate: dict) -> None:
    if not candidate.get("requires_manual_review"):
        return
    topic_check = candidate.get("topic_check", {})
    creator_type = topic_check.get("creator_type")
    if creator_type not in {"KOC", "KOL"}:
        return

    candidate["requires_manual_review"] = False
    creator_check = candidate.get("creator_check")
    if isinstance(creator_check, dict):
        creator_check.update(
            decision=f"AUTO_ACCEPT_{creator_type}",
            primary_type=creator_type,
        )
    snapshot = candidate.get("_verified_snapshot")
    if isinstance(snapshot, dict):
        snapshot["topic_auto_accept"] = {
            "creator_type": creator_type,
            "confidence": topic_check.get("confidence"),
            "evidence": topic_check.get("evidence"),
        }


def _search_indexed_tiktok_candidates(
    keywords, max_per_keyword, max_total, requested_category, *,
    checked_profiles=None, verification_budget=None,
):
    """Use public search indexes as a fallback when TikTok search returns no leads."""
    from app.services.crawled_result_service import get_crawled_tiktok_identifiers

    found = []
    seen = get_crawled_tiktok_identifiers()
    checked = 0
    checked_profiles = {} if checked_profiles is None else checked_profiles
    source_available = False
    budget = min(max(max_total * 3, len(keywords) * 3), 30)
    if verification_budget is not None:
        budget = min(budget, max(0, verification_budget))
    if budget <= 0 or not keywords:
        return []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            for keyword in keywords:
                count = 0
                tag = _keyword_to_tag(keyword)
                query = urllib.parse.quote(f"site:tiktok.com/@ {keyword}")
                urls = ([f"https://www.tiktok.com/tag/{tag}"] if tag else [])
                urls.extend((
                    f"https://www.google.com/search?q={query}&num=20",
                    f"https://html.duckduckgo.com/html/?q={query}",
                ))
                for url in urls:
                    source = urllib.parse.urlsplit(url).netloc or "hashtag"
                    report_crawl_progress(
                        f"TikTok: đang tìm trên {source}.",
                        platform="TIKTOK",
                        keyword=keyword,
                        stage="indexed_search",
                    )
                    try:
                        response = page.goto(url, wait_until="domcontentloaded", timeout=15000)
                        status = getattr(response, "status", None)
                        if isinstance(status, int) and status >= 400:
                            continue
                        if source == "www.tiktok.com" and isinstance(page.url, str):
                            if urllib.parse.unquote(urllib.parse.urlsplit(page.url).path).rstrip("/") != f"/tag/{tag}":
                                continue
                        soup = BeautifulSoup(page.content(), "html.parser")
                        if source == "www.tiktok.com":
                            if _login_page(page):
                                continue
                            for sidebar in soup.select('nav, aside, [role="navigation"], [role="complementary"]'):
                                sidebar.decompose()
                            soup = soup.select_one('main, [role="main"]') or soup
                        source_available = True
                        prepared = []
                        for anchor in soup.select("a[href]"):
                            href = urllib.parse.unquote(anchor.get("href", ""))
                            if source == "www.tiktok.com":
                                href = urllib.parse.urljoin(url, href)
                            match = re.search(
                                r"https?://(?:www\.)?tiktok\.com/@([\w.]+)(?:[/?&#]|$)", href
                            )
                            if not match:
                                continue
                            username = match.group(1)
                            key = username.casefold()
                            if key in seen:
                                continue
                            seen.add(key)
                            card = anchor.parent
                            card_text = card.get_text(" ", strip=True) if card else ""
                            candidate = {
                                "username": username,
                                "platform": "TIKTOK",
                                "profile_url": f"https://www.tiktok.com/@{username}",
                                "search_keyword": keyword,
                                "requested_category": requested_category,
                                "bio_snippet": card_text,
                                "topic_evidence_text": card_text,
                                "source": "SEARCH_INDEX_LIVE_VERIFIED",
                            }
                            prepared.append(candidate)
                        cache_size = len(checked_profiles)
                        for candidate, topic_match in _iter_topic_checked_candidates(
                            prepared, checked_profiles, budget - checked,
                            f"{requested_category or ''}; {keyword}",
                            remaining_quota=lambda: min(max_total - len(found), max_per_keyword - count),
                        ):
                            key = candidate["username"].casefold()
                            username = candidate["username"]
                            checked += len(checked_profiles) - cache_size
                            cache_size = len(checked_profiles)
                            if checked_profiles[key] is None:
                                continue
                            if topic_match is None:
                                candidate["requires_manual_review"] = True
                            elif not topic_match:
                                report_crawl_progress(
                                    f"TikTok: @{username} chưa đủ bằng chứng khớp chủ đề.",
                                    platform="TIKTOK",
                                    keyword=keyword,
                                    stage="topic_rejected",
                                )
                                report_discovery_rejection(build_discovery_rejection_result(
                                    candidate,
                                    reason_codes=[
                                        *((candidate.get("creator_check") or {}).get("reason_codes") or []),
                                        "TOPIC_NOT_MATCHED",
                                    ],
                                    summary_reason=f"Nội dung chưa đủ bằng chứng khớp chủ đề '{keyword or requested_category or ''}'.",
                                ))
                                continue
                            else:
                                _mark_topic_auto_accept(candidate)
                            tier0_ok, tier0_reason = evaluate_tier0_search_card(candidate)
                            if not tier0_ok:
                                report_discovery_rejection(build_discovery_rejection_result(
                                    candidate,
                                    reason_codes=[tier0_reason],
                                    summary_reason=f"Bị lọc ở bước Tier-0 ({tier0_reason}).",
                                ))
                                continue
                            found.append(candidate)
                            count += 1
                            if len(found) >= max_total or count >= max_per_keyword:
                                break
                    except TopicVerificationUnavailable:
                        # AI không khả dụng: giữ ứng viên để xét duyệt thủ công, không hủy session
                        candidate["requires_manual_review"] = True
                        if evaluate_tier0_search_card(candidate)[0]:
                            found.append(candidate)
                        count += 1
                        if len(found) >= max_total or count >= max_per_keyword:
                            break
                        continue
                    except Exception as error:
                        logger.warning(
                            "TikTok indexed search failed for %s: %s",
                            source,
                            type(error).__name__,
                        )
                    if len(found) >= max_total or count >= max_per_keyword:
                        break
                    if checked >= budget:
                        return found
                if len(found) >= max_total:
                    break
        finally:
            browser.close()
    if not source_available:
        raise TikTokDiscoveryError("All indexed TikTok search providers are unavailable")
    return found


def _init_discovery_context(p):
    from app.crawlers.tiktok_crawler import _init_playwright_context
    context, _ = _init_playwright_context(p)
    page = context.new_page()
    try:
        page.goto("https://www.tiktok.com/", wait_until="domcontentloaded", timeout=20000)
        page.wait_for_timeout(2000)
    except Exception as error:
        logger.warning("Public TikTok warm-up failed: %s", type(error).__name__)
    finally:
        page.close()
    return context.browser, context


def _login_page(page):
    title = page.title()
    return isinstance(title, str) and title.casefold().strip() in {
        "log in | tiktok", "login | tiktok", "đăng nhập | tiktok",
    }


def _ensure_search_available(page, response):
    if _login_page(page):
        raise TikTokDiscoveryError("TikTok requires login to see search results.")
    status = getattr(response, "status", 200)
    if isinstance(status, int) and status >= 400:
        raise TikTokDiscoveryError(f"TikTok search unavailable (HTTP {status})")
    text = page.locator("body").inner_text(timeout=3000)
    if isinstance(text, str) and any(message in text.casefold() for message in (
        "something went wrong", "verify to continue", "complete the captcha",
        "sorry, something wrong with the server",
        "đã xảy ra lỗi", "có vấn đề với máy chủ", "vui lòng thử lại",
    )):
        raise TikTokDiscoveryError("TikTok không trả kết quả công khai hoặc yêu cầu xác minh. Sẽ thử nguồn tìm kiếm dự phòng.")


def _submit_tiktok_search(page, search_query):
    page.goto("https://www.tiktok.com/", wait_until="domcontentloaded", timeout=20000)
    search = page.locator('input[data-e2e="search-user-input"]:visible, input[type="search"]:visible').first
    page.locator('input[data-e2e="search-user-input"]:visible, input[type="search"]:visible, '
                 '[data-e2e="nav-search"]:visible').first.wait_for(state="visible", timeout=15000)
    # Desktop TikTok can collapse the search form behind the navigation button.
    if not search.is_visible():
        page.locator('[data-e2e="nav-search"]:visible').first.click(timeout=10000)
    search.wait_for(state="visible", timeout=15000)
    search.fill(search_query, timeout=10000)
    search.press("Enter", timeout=10000)
    try:
        page.wait_for_url("**/search**", wait_until="domcontentloaded", timeout=5000)
    except PlaywrightTimeoutError:
        # Enter may select an autocomplete suggestion without submitting the form.
        page.locator('[data-e2e="search-box-button"]:visible').first.click(timeout=10000)
        page.wait_for_url("**/search**", wait_until="domcontentloaded", timeout=20000)


def _open_tiktok_discovery_page(page, keyword: str | None):
    """Use TikTok's own search form, or its Explore feed for trending leads."""
    if keyword is None:
        response = page.goto("https://www.tiktok.com/explore", wait_until="domcontentloaded", timeout=20000)
        page.wait_for_timeout(2500)
        _ensure_search_available(page, response)
        return
    search_query = keyword.strip().lstrip("#").strip() or keyword.strip()
    response = None
    try:
        _submit_tiktok_search(page, search_query)
    except PlaywrightTimeoutError:
        # The desktop search control can be absent or covered by a modal.
        url = "https://www.tiktok.com/search?" + urllib.parse.urlencode({"q": search_query}, quote_via=urllib.parse.quote)
        response = page.goto(url, wait_until="domcontentloaded", timeout=20000)
    page.wait_for_timeout(2500)
    try:
        page.locator('a[href*="/video/"], [data-e2e="search-user-card"], '
                     '[data-e2e="search-user-container"], [data-e2e="search-user-item"]').first.wait_for(
            state="visible", timeout=10000)
    except PlaywrightTimeoutError:
        # An empty result is allowed; keyword searches can still use indexed results.
        pass
    _ensure_search_available(page, response)
    if isinstance(page.url, str):
        actual = urllib.parse.urlsplit(page.url)
        if (actual.path.split("/")[1:2] != ["search"]
                or urllib.parse.parse_qs(actual.query).get("q") != [search_query]):
            raise TikTokDiscoveryError("TikTok redirected away from the requested search.")


def search_new_tiktok_candidates(
    keywords: list[str], max_per_keyword: int = 10, max_total: int = 30,
    requested_category: str | None = None,
) -> list[dict]:
    """
    Quét trang tìm kiếm TikTok theo từ khóa để tìm kiếm các ứng viên KOC MỚI.
    Trả về danh sách dict chứa: {username, display_name, followers, bio_snippet, profile_url, platform}
    """
    keywords = [kw.strip() for kw in keywords or [] if kw.strip().lstrip("#").strip()]
    if not keywords and requested_category and requested_category.strip():
        keywords = [requested_category.strip()]
    discovered: list[dict] = []
    from app.services.crawled_result_service import get_crawled_tiktok_identifiers
    seen_usernames = get_crawled_tiktok_identifiers()
    search_errors = []
    search_source_available = False
    verified_count = 0
    # Output quota must not exhaust the search after the first keyword.
    verification_budget = min(max(max_total * 6, len(keywords) * 6), 60)
    per_keyword_budget = max(3, verification_budget // max(1, 2 * len(keywords)))
    checked_profiles = {}

    with sync_playwright() as p:
        try:
            browser, context = _init_discovery_context(p)
            stealth = Stealth()
            page = context.new_page()
            stealth.apply_stealth_sync(page)

            for kw in keywords or [""]:
                if len(discovered) >= max_total or verified_count >= verification_budget:
                    break

                logger.info(f"[DISCOVERY] Đang quét từ khóa TikTok: '{kw}'...")
                report_crawl_progress(
                    f"TikTok: đang quét từ khóa '{kw}'.",
                    platform="TIKTOK",
                    keyword=kw,
                    stage="search",
                )
                sources = ("search",) if kw.strip() else ("trending",)
                for source in sources:
                    if len(discovered) >= max_total or verified_count >= verification_budget:
                        break
                    source_budget = (
                        (per_keyword_budget if max_total <= 1 else max(6, verification_budget // max(1, len(keywords or [""]))))
                        if source == "search"
                        else per_keyword_budget
                    )
                    try:
                        report_crawl_progress(
                            f"TikTok: {'nhập từ khóa vào ô tìm kiếm' if source == 'search' else 'quét video trending trên Khám phá'}: '{kw}'.",
                            platform="TIKTOK", keyword=kw,
                            stage="search" if source == "search" else "trending",
                        )
                        _open_tiktok_discovery_page(page, kw if source == "search" else None)
                        kw_count = 0
                        kw_verified_count = 0
                        keyword_seen = set()
                        # Read each viewport before scrolling: TikTok can virtualize top cards.
                        for viewport in range(3):
                            candidates = _extract_trending_authors(page.content())
                            if candidates:
                                search_source_available = True
                            prepared = []
                            for cand in candidates:
                                username = cand.get("username", "").strip().lstrip("@")
                                key = username.casefold()
                                if not username or key in seen_usernames or key in keyword_seen:
                                    continue
                                keyword_seen.add(key)
                                cand["source"] = "TIKTOK_UI_SEARCH" if source == "search" else "TIKTOK_EXPLORE"
                                cand["search_keyword"] = kw
                                cand["requested_category"] = requested_category
                                tier0_ok, tier0_reason = evaluate_tier0_search_card(cand)
                                if not tier0_ok:
                                    report_discovery_rejection(build_discovery_rejection_result(
                                        cand,
                                        reason_codes=[tier0_reason],
                                        summary_reason=f"Bị lọc trên kết quả tìm kiếm ({tier0_reason}).",
                                    ))
                                    continue
                                prepared.append(cand)
                            cache_size = len(checked_profiles)
                            topic = f"{requested_category or ''}; {kw}" if requested_category or kw.strip() else None
                            for cand, topic_match in _iter_topic_checked_candidates(
                                prepared, checked_profiles,
                                min(verification_budget - verified_count, source_budget - kw_verified_count),
                                topic,
                                remaining_quota=lambda: min(max_total - len(discovered), max_per_keyword - kw_count),
                            ):
                                key = cand["username"].strip().lstrip("@").casefold()
                                added = len(checked_profiles) - cache_size
                                verified_count += added
                                kw_verified_count += added
                                cache_size = len(checked_profiles)
                                if checked_profiles[key] is None:
                                    continue
                                cand = {**cand, "search_keyword": kw,
                                        "source": "TIKTOK_UI_SEARCH" if source == "search" else "TIKTOK_EXPLORE"}
                                if topic_match is None:
                                    cand["requires_manual_review"] = True
                                elif not topic_match:
                                    report_crawl_progress(
                                        f"TikTok: @{cand['username']} chưa đủ bằng chứng khớp chủ đề.",
                                        platform="TIKTOK",
                                        keyword=kw,
                                        stage="topic_rejected",
                                    )
                                    report_discovery_rejection(build_discovery_rejection_result(
                                        cand,
                                        reason_codes=[
                                            *((cand.get("creator_check") or {}).get("reason_codes") or []),
                                            "TOPIC_NOT_MATCHED",
                                        ],
                                        summary_reason=f"Nội dung chưa đủ bằng chứng khớp chủ đề '{kw or requested_category or ''}'.",
                                    ))
                                    continue
                                if topic_match is not None:
                                    _mark_topic_auto_accept(cand)
                                if not evaluate_tier0_search_card(cand)[0]:
                                    continue
                                cand["platform"] = "TIKTOK"
                                discovered.append(cand)
                                seen_usernames.add(key)
                                kw_count += 1
                                if kw_count >= max_per_keyword or len(discovered) >= max_total:
                                    break
                            if (kw_count >= max_per_keyword or len(discovered) >= max_total
                                    or verified_count >= verification_budget
                                    or kw_verified_count >= source_budget):
                                break
                            if viewport < 2:
                                page.mouse.wheel(0, 650)
                                page.wait_for_timeout(800)

                        logger.info(
                            f"[DISCOVERY] Quét xong từ khóa '{kw}': Tìm thấy {kw_count} ứng viên tiềm năng."
                        )
                        report_crawl_progress(
                            f"TikTok: quét xong '{kw}', có {kw_count} ứng viên đạt điều kiện.",
                            platform="TIKTOK",
                            keyword=kw,
                            stage="search_complete",
                        )
                        if len(discovered) < max_total and verified_count < verification_budget:
                            page.wait_for_timeout(1000)
                        if kw_count:
                            break

                    except TopicVerificationUnavailable:
                        # AI không khả dụng: đánh dấu ứng viên cần duyệt, tiếp tục keyword tiếp theo
                        cand["requires_manual_review"] = True
                        if evaluate_tier0_search_card(cand)[0]:
                            cand["platform"] = "TIKTOK"
                            discovered.append(cand)
                            seen_usernames.add(key)
                            kw_count += 1
                        continue
                    except Exception as kw_err:
                        search_errors.append(f"{kw}: {type(kw_err).__name__}: {str(kw_err)[:250]}")
                        logger.warning(f"[DISCOVERY] Lỗi khi quét từ khóa '{kw}': {kw_err}")
                        report_crawl_progress(
                            f"TikTok: không quét được '{kw}', đang chuyển sang nguồn dự phòng.",
                            platform="TIKTOK",
                            keyword=kw,
                            stage="search_error",
                        )
                        continue

            browser.close()
        except Exception as e:
            search_errors.append(f"Playwright: {type(e).__name__}")
            logger.error(f"[DISCOVERY] Lỗi khởi tạo Playwright Discovery: {e}")

    if not discovered and verified_count < verification_budget and keywords:
        report_crawl_progress(
            "TikTok: đang thử Google và DuckDuckGo làm nguồn tìm kiếm dự phòng.",
            platform="TIKTOK",
            stage="indexed_fallback",
        )
        try:
            discovered = _search_indexed_tiktok_candidates(
                keywords, max_per_keyword, max_total, requested_category,
                checked_profiles=checked_profiles,
                verification_budget=max(0, verification_budget - verified_count),
            )
        except Exception as error:
            search_errors.append(f"Indexed search: {type(error).__name__}: {str(error)[:250]}")
            logger.warning("TikTok indexed fallback unavailable: %s", type(error).__name__)
    elif len(discovered) < max_total and any(k.strip() for k in keywords) and verified_count < verification_budget:
        report_crawl_progress(
            f"TikTok: đang tìm bổ sung {max_total - len(discovered)} kênh từ hashtag/tìm kiếm dự phòng.",
            platform="TIKTOK",
            stage="indexed_fallback",
        )
        try:
            extra = _search_indexed_tiktok_candidates(
                keywords, max_per_keyword, max_total - len(discovered), requested_category,
                checked_profiles=checked_profiles,
                verification_budget=max(0, verification_budget - verified_count),
            )
            existing_keys = {c.get("username", "").strip().lstrip("@").casefold() for c in discovered}
            for item in extra:
                key = item.get("username", "").strip().lstrip("@").casefold()
                if key and key not in existing_keys:
                    discovered.append(item)
                    existing_keys.add(key)
                    if len(discovered) >= max_total:
                        break
        except Exception as error:
            logger.warning("TikTok indexed supplement unavailable: %s", type(error).__name__)

    if not discovered and search_errors and not search_source_available:
        raise TikTokDiscoveryError("TikTok discovery failed: " + "; ".join(search_errors[:5]))
    return discovered
