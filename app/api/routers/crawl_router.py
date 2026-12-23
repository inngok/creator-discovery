import asyncio
import time
from typing import Any, Optional
from fastapi import APIRouter, HTTPException, Depends, Header
from pydantic import BaseModel, ConfigDict, Field

from app.core.models import IngestPayload
from app.crawlers.facebook_crawler import crawl_facebook_profile
from app.crawlers.instagram_crawler import crawl_instagram_profile
from app.crawlers.tiktok_crawler import crawl_tiktok_profile
from app.services.preflight_service import PreflightService
from app.core.logger import setup_logger
from app.core.crawl_concurrency import parallel_windows, run_profile_work
from app.workers.tasks import (
    preflight_candidate_task,
    process_facebook_profile,
    process_instagram_profile,
    process_tiktok_profile,
)

router = APIRouter(prefix="/api/v1/crawl", tags=["Crawl"])
logger = setup_logger("crawl_router")


DEEP_CRAWL_TASKS = {
    "TIKTOK": process_tiktok_profile,
    "FACEBOOK": process_facebook_profile,
    "INSTAGRAM": process_instagram_profile,
}


def is_redis_available() -> bool:
    from urllib.parse import urlparse
    import os
    import socket
    broker = urlparse(os.environ.get("REDIS_URL", "redis://localhost:6379/0"))
    try:
        with socket.create_connection((broker.hostname or "localhost", broker.port or 6379), timeout=0.5):
            return True
    except (socket.timeout, ConnectionRefusedError, OSError):
        return False


def _dispatch_enqueue(platform: str, username: str, force_deep_crawl: bool = False) -> dict:
    plat = (platform or "TIKTOK").upper()
    from app.core.profile_identifiers import normalize_profile_identifier
    try:
        clean_user = normalize_profile_identifier(plat, username)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    if not clean_user:
        raise HTTPException(status_code=400, detail="Username không được để trống")

    task_fn = DEEP_CRAWL_TASKS.get(plat)
    if not task_fn:
        supported = ", ".join(DEEP_CRAWL_TASKS)
        raise HTTPException(
            status_code=400,
            detail=f"Nền tảng {plat} không được hỗ trợ. Vui lòng chọn: {supported}",
        )

    from app.core.candidate_staging import CandidateStagingRecord, staging_repo
    from app.ai.rules.rule_config import Decision, ProcessingStatus
    existing = staging_repo.get_candidate(plat, clean_user)
    if existing and existing.decision == Decision.MANAGER_REJECTED:
        raise HTTPException(status_code=409, detail="Hồ sơ đã bị chuyên viên từ chối; không thể tự động đưa lại vào hàng đợi.")
    if force_deep_crawl and (not existing or existing.decision not in (
        Decision.AUTO_ACCEPT_KOC, Decision.AUTO_ACCEPT_KOL, Decision.MANAGER_APPROVED
    )):
        if existing:
            staging_repo.update_status_and_decision(
                plat,
                clean_user,
                status=ProcessingStatus.DEEP_CRAWL_QUEUED,
                decision=Decision.MANAGER_APPROVED,
            )
        else:
            staging_repo.upsert_candidate(
                CandidateStagingRecord(
                    platform=plat,
                    username=clean_user,
                    processing_status=ProcessingStatus.DEEP_CRAWL_QUEUED,
                    decision=Decision.MANAGER_APPROVED,
                )
            )

    if is_redis_available():
        try:
            if force_deep_crawl:
                task = task_fn.delay(clean_user, is_refresh=True, trigger_source="manual")
                return {
                    "status": "success",
                    "platform": plat,
                    "username": clean_user,
                    "mode": "FORCE_DEEP_CRAWL",
                    "task_id": task.id,
                    "message": f"Đã ép buộc đưa {clean_user} ({plat}) vào hàng đợi Deep Crawl (is_refresh=True).",
                }

            task = preflight_candidate_task.delay(plat, clean_user, trigger_source="manual")
            return {
                "status": "success",
                "platform": plat,
                "username": clean_user,
                "mode": "PREFLIGHT_GATE",
                "task_id": task.id,
                "message": f"Đã đưa {clean_user} ({plat}) vào Preflight Gate để phân loại trước khi cào sâu.",
            }
        except Exception as e:
            logger.warning(f"[ENQUEUE] Không thể đưa tác vụ vào hàng đợi: {e}")
            raise HTTPException(status_code=503, detail="Không thể đưa tác vụ vào hàng đợi. Vui lòng thử lại sau.") from e

    raise HTTPException(status_code=503, detail="Hàng đợi cào dữ liệu chưa sẵn sàng. Chưa lưu hoặc tự duyệt hồ sơ.")


class EnqueueCandidateRequest(BaseModel):
    platform: str = Field(default="TIKTOK", description="Nền tảng: TIKTOK, FACEBOOK, INSTAGRAM")
    username: str = Field(..., description="Username hoặc handle của Creator")
    force_deep_crawl: bool = Field(default=False, description="Bỏ qua Preflight Gate, cào sâu ngay lập tức")


@router.post("/enqueue", summary="Đưa Creator (TikTok / Facebook / Instagram) vào hàng đợi Celery Preflight Gate")
async def enqueue_candidate(req: EnqueueCandidateRequest) -> dict:
    return _dispatch_enqueue(req.platform, req.username, req.force_deep_crawl)


@router.get("/tiktok", response_model=IngestPayload)
async def crawl_tiktok(username: str):
    try:
        profile = await crawl_tiktok_profile(username)
        if not profile:
            raise HTTPException(
                status_code=404,
                detail="TikTok profile not found or could not extract data",
            )
        return profile
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to crawl TikTok: {e}")


@router.get("/facebook", response_model=IngestPayload, summary="Cào trực tiếp Facebook")
async def crawl_facebook(username: str):
    try:
        profile = await crawl_facebook_profile(username)
        if not profile:
            raise HTTPException(
                status_code=404,
                detail="Facebook profile not found or could not extract data",
            )
        return profile
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to crawl Facebook: {e}")


@router.get("/instagram", response_model=IngestPayload, summary="Cào trực tiếp Instagram")
async def crawl_instagram(username: str):
    try:
        profile = await crawl_instagram_profile(username)
        if not profile:
            raise HTTPException(
                status_code=404,
                detail="Instagram profile not found or could not extract data",
            )
        return profile
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to crawl Instagram: {e}")


@router.get("/threads", summary="Cào trực tiếp Threads")
async def crawl_threads(username: str):
    from app.crawlers.threads_crawler import crawl_threads_profile

    try:
        profile = await crawl_threads_profile(username)
        if not profile:
            raise HTTPException(
                status_code=404,
                detail="Threads profile not found or could not extract data",
            )
        return profile
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to crawl Threads: {e}")


from app.services.shortlist_crawl_service import trigger_shortlist_crawl_background


class ShortlistTriggerRequest(BaseModel):
    platform: str = "TIKTOK"
    username: str
    creatorId: Optional[str] = None
    campaignId: Optional[str] = None


def require_refresh_service_key(x_service_key: Optional[str] = Header(default=None)):
    import os
    import hmac
    configured = os.environ.get("DB_NORMALIZATION_API_KEY") or os.environ.get("JAVA_BACKEND_SECRET")
    if not configured:
        raise HTTPException(status_code=503, detail="Refresh service authentication is not configured")
    if not x_service_key or not hmac.compare_digest(x_service_key, configured):
        raise HTTPException(status_code=403, detail="Backend service authentication required")


class DiscoveryRefreshRequest(BaseModel):
    platform: str
    username: str = Field(min_length=1, max_length=500)
    expected_external_id: str = Field(min_length=1, max_length=200)
    inactive_days: int = Field(default=90, ge=1, le=3650)


@router.post("/discovery-refresh", dependencies=[Depends(require_refresh_service_key)])
async def refresh_discovery_candidate(request: DiscoveryRefreshRequest) -> dict:
    from app.services.discovery_refresh_service import refresh_discovery_creator
    if request.platform.upper() not in DEEP_CRAWL_TASKS:
        raise HTTPException(status_code=400, detail="Unsupported discovery platform")
    return await asyncio.to_thread(refresh_discovery_creator, request.platform,
                                   request.username, request.expected_external_id, request.inactive_days)


class DiscoveryRefreshTarget(DiscoveryRefreshRequest):
    creator_id: str = Field(min_length=1, max_length=40)


class DiscoveryRefreshJobRequest(BaseModel):
    targets: list[DiscoveryRefreshTarget] = Field(max_length=50)


@router.post("/discovery-refresh/jobs", dependencies=[Depends(require_refresh_service_key)])
async def start_discovery_refresh_job(request: DiscoveryRefreshJobRequest) -> dict:
    if not is_redis_available():
        raise HTTPException(status_code=503, detail="Discovery refresh queue is unavailable")
    from app.workers.tasks import discovery_refresh_job
    task = discovery_refresh_job.delay([target.model_dump() for target in request.targets])
    return {"taskId": task.id, "status": "QUEUED"}


@router.get("/discovery-refresh/jobs/{task_id}", dependencies=[Depends(require_refresh_service_key)])
async def get_discovery_refresh_job(task_id: str) -> dict:
    import uuid
    try:
        uuid.UUID(task_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid discovery task ID")
    from app.workers.celery_app import app as celery_app
    task = celery_app.AsyncResult(task_id)
    if task.state == "SUCCESS":
        return {"status": "COMPLETED", "result": task.result}
    if task.state in {"FAILURE", "REVOKED"}:
        return {"status": "FAILED"}
    info = task.info if isinstance(task.info, dict) else {}
    return {"status": "RUNNING", "processed": info.get("processed", 0), "total": info.get("total", 0)}


@router.post("/shortlist-trigger", summary="Cập nhật dữ liệu theo yêu cầu đã kiểm tra quota ở backend",
             dependencies=[Depends(require_refresh_service_key)])
async def trigger_shortlist_crawl(request: ShortlistTriggerRequest) -> dict:
    try:
        clean_user = request.username.removeprefix("@").strip()
        trigger_shortlist_crawl_background(
            platform=request.platform,
            username=clean_user,
            creator_id=request.creatorId,
        )
        return {
            "status": "QUEUED",
            "message": f"Đã tiếp nhận yêu cầu cào dữ liệu cho @{clean_user} ({request.platform}) khi vào Shortlist.",
            "platform": request.platform.upper(),
            "username": clean_user,
            "creatorId": request.creatorId,
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


class TriggerWeeklyDiscoveryRequest(BaseModel):
    max_new_kocs: int = Field(default=30, description="Số lượng KOC mới tối đa cần khám phá")
    keywords: Optional[list[str]] = Field(
        default=None,
        description="Danh sách từ khóa săn lùng chỉ định (nếu bỏ trống sẽ lấy từ DB discovery_keyword hoặc mặc định)",
    )
    platform: Optional[str] = Field(
        default="ALL",
        description="Nền tảng săn lùng KOC mới: ALL, TIKTOK, FACEBOOK hoặc INSTAGRAM",
    )


@router.post("/trigger-weekly-discovery", summary="Kích hoạt thủ công luồng cào tự động tìm KOC mới (Weekly Discovery)")
async def trigger_weekly_discovery(req: Optional[TriggerWeeklyDiscoveryRequest] = None) -> dict:
    """Cho phép kích hoạt ngay luồng cào tự động KOC mới theo từ khóa và nền tảng (ALL / TIKTOK / FACEBOOK / INSTAGRAM)."""
    max_kocs = req.max_new_kocs if req and req.max_new_kocs > 0 else 30
    kw = req.keywords if req else None
    plat = (req.platform if req and req.platform else "ALL").strip().upper()

    if is_redis_available():
        try:
            from app.workers.tasks import weekly_discover_new_creators_task

            task = weekly_discover_new_creators_task.delay(
                max_new_kocs=max_kocs, keywords=kw, platform=plat, trigger_source="manual"
            )
            return {
                "status": "QUEUED",
                "message": f"Đã kích hoạt luồng cào KOC mới tự động ({plat}) vào Celery! Task ID: {task.id}",
                "taskId": task.id,
                "maxNewKocs": max_kocs,
                "platform": plat,
                "keywords": kw,
            }
        except Exception as e:
            logger.warning(f"[DISCOVERY TRIGGER] Celery/Redis không khả dụng: {e}")

    return {
        "status": "QUEUED",
        "message": f"Đã ghi nhận yêu cầu săn KOC mới ({plat}) trong chế độ độc lập.",
        "maxNewKocs": max_kocs,
        "platform": plat,
        "keywords": kw,
    }


@router.post("/trigger-db-refresh", summary="Kích hoạt thủ công luồng cào làm mới (refresh) KOC cũ trong DB")
async def trigger_db_refresh(limit: int = 25) -> dict:
    """Cho phép kích hoạt ngay luồng cào làm mới KOC cũ trong DB."""
    if is_redis_available():
        try:
            from app.workers.tasks import auto_refresh_creators_in_db_task

            task = auto_refresh_creators_in_db_task.delay(limit=limit, trigger_source="manual")
            return {
                "status": "QUEUED",
                "message": f"Đã kích hoạt luồng cào làm mới KOC cũ trong DB! Task ID: {task.id}",
                "taskId": task.id,
                "limit": limit,
            }
        except Exception as e:
            logger.warning(f"[DB REFRESH] Celery/Redis không khả dụng: {e}")

    return {
        "status": "QUEUED",
        "message": f"Đã ghi nhận làm mới cho {limit} KOC trong cơ sở dữ liệu hệ thống.",
        "limit": limit,
    }




class ResolveAuthorRequest(BaseModel):
    username: str = Field(..., description="Username hiện tại của KOC trên TikTok (ví dụ: domixi hoặc @domixi)")
    expected_external_id: Optional[str] = Field(
        default=None,
        description="External ID (Author ID số cố định) lưu trong DB để đối soát"
    )
    auto_update_staging: bool = Field(
        default=True,
        description="Tự động cập nhật username mới vào DB Staging nếu trùng khớp Author ID"
    )


@router.post(
    "/tiktok/resolve-author",
    summary="Bóc tách Author ID TikTok qua SSR và đối soát KOC đổi tên",
    response_description="Fresh SSR identity: numeric author_id, actual resolved_username, id_type=TIKTOK_USER_ID and observed_at UTC. Missing identity returns 404; input username is never used as proof.",
    description="Sử dụng Lightweight Preflight SSR để lấy Author ID (dãy số cố định) cho username TikTok mới (ví dụ: domixi), phục vụ đối soát với external_id trong DB khi KOC đổi tên trước khi đăng nhập TikTok OAuth.",
)
async def resolve_tiktok_author(req: ResolveAuthorRequest) -> dict:
    clean_user = req.username.removeprefix("@").strip()
    if not clean_user:
        raise HTTPException(status_code=400, detail="Username không được để trống")

    result = await asyncio.to_thread(
        PreflightService.resolve_author_id,
        platform="TIKTOK",
        username=clean_user,
        expected_external_id=req.expected_external_id,
        auto_update_staging=req.auto_update_staging,
    )
    if result.get("status") == "error":
        raise HTTPException(status_code=404, detail=result.get("message", "Không thể lấy thông tin tác giả"))
    return result


# ============================================================================
# LUỒNG DM-05: CÀO THỬ NGHIỆM & CÀO HÀNG LOẠT THEO NGÀNH NGHỀ THỜI GIAN THỰC
# ============================================================================

from app.services.category_discovery_service import category_discovery_service
from app.services.live_crawl_service import crawl_single_koc_live
from app.core.metrics_tracker import metrics_tracker
from app.core.crawl_progress import (
    report_crawl_progress,
    reset_discovery_rejection_callback,
    set_discovery_rejection_callback,
)


class TestScrapeRequest(BaseModel):
    profile_url: str = Field(..., description="URL kênh hoặc @username (VD: https://www.tiktok.com/@schannelvn hoặc schannelvn)")
    platform: str = Field(default="TIKTOK", description="Nền tảng: TIKTOK, FACEBOOK, INSTAGRAM")
    expected_external_id: str | None = Field(default=None, pattern=r"^[0-9]{1,255}$")


class BatchCrawlRequest(BaseModel):
    platform: str = Field(default="TIKTOK", description="Nền tảng: TIKTOK, FACEBOOK, INSTAGRAM")
    category: Optional[str] = Field(default=None, description="Managed crawl category name or legacy category code")
    usernames: list[str] = Field(default=[], description="Danh sách link hoặc username cụ thể do người dùng nhập")
    keywords: list[str] = Field(default_factory=list, max_length=30, description="Search keywords configured for this hunt")
    max_channels: int = Field(default=5, ge=1, le=20, description="Số lượng kênh tối đa cào trong 1 lượt")


class CollectProfileRequest(BaseModel):
    platform: str = "TIKTOK"
    username: str = Field(min_length=1, max_length=500)
    allow_cached: bool = False
    max_age_hours: int = Field(default=168, ge=1, le=720)


def validate_manual_facebook_accounts(req: BatchCrawlRequest) -> None:
    if req.platform.upper() != "FACEBOOK" or not req.usernames:
        return
    from app.core.profile_identifiers import normalize_profile_identifier

    invalid = []
    for value in req.usernames[:req.max_channels]:
        try:
            normalize_profile_identifier("FACEBOOK", value)
        except ValueError:
            invalid.append(value)
    if invalid:
        examples = ", ".join(invalid[:3])
        raise HTTPException(
            status_code=400,
            detail=f"Facebook cần username hoặc link hồ sơ, không dùng tên hiển thị. Hãy sửa {len(invalid)} mục: {examples}",
        )


@router.get("/connections", summary="Check public collection mode for all platforms")
async def collection_connections() -> dict:
    from app.services.collection_service import PLATFORMS, session_status
    return {"connections": [session_status(platform) for platform in PLATFORMS],
            "note": "TikTok reuses an existing operator session when available. Session presence does not prove live access; use /collect to verify."}


@router.post("/collect", summary="Collect a profile with explicit snapshot fallback")
async def collect_profile_endpoint(req: CollectProfileRequest) -> dict:
    from app.services.collection_service import collect_profile
    try:
        result = await collect_profile(req.platform, req.username, req.allow_cached, req.max_age_hours)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    if result["status"] == "error":
        raise HTTPException(status_code=502, detail=result)
    return result


@router.post(
    "/test-scrape",
    summary="Cào thử nghiệm 1 KOC thời gian thực (Test Scrape)",
    description="Nhận URL/username bất kỳ, cào trực tiếp Profile + 10 clip thật và trả về kết quả ngay lập tức.",
)
async def test_scrape_koc(req: TestScrapeRequest, x_service_key: Optional[str] = Header(default=None)) -> dict:
    url_or_user = req.profile_url.strip()
    if not url_or_user:
        raise HTTPException(status_code=400, detail="Vui lòng cung cấp URL kênh hoặc username")

    if req.expected_external_id is not None:
        require_refresh_service_key(x_service_key)
        from app.services.linked_channel_metrics import crawl_linked_channel_metrics
        return await asyncio.to_thread(
            crawl_linked_channel_metrics, url_or_user, req.platform, req.expected_external_id
        )
    result = await asyncio.to_thread(crawl_single_koc_live, url_or_user, req.platform)
    if result.get("status") == "error":
        raise HTTPException(status_code=400, detail=result.get("error", "Lỗi khi cào dữ liệu"))
    return result


@router.post(
    "/batch-crawl",
    summary="Cào hàng loạt KOC trực tiếp theo ngành hàng hoặc danh sách (Batch Crawl)",
    description="Cào trực tiếp nhiều KOC trong 1 lượt theo ngành hàng (Taxonomy) hoặc theo danh sách nhập vào.",
)
async def batch_crawl_kocs(req: BatchCrawlRequest) -> dict:
    validate_manual_facebook_accounts(req)
    started_at = time.perf_counter()
    target_candidates: list[dict[str, Any]] = []

    rejected_candidates: list[dict[str, Any]] = []

    # 1. Nếu người dùng tự nhập danh sách username/link
    if req.usernames:
        for u in req.usernames[:req.max_channels]:
            if u.strip().lstrip("@").strip():
                target_candidates.append({
                    "username": u.strip(),
                    "platform": req.platform.upper(),
                })

    # 2. Nếu người dùng chọn theo ngành nghề (Taxonomy)
    elif req.category or req.keywords:
        from app.crawlers.discovery_crawler import (
            FacebookDiscoveryError, TikTokDiscoveryError, InstagramDiscoveryError,
        )
        seen_rejected: set[tuple[str, str]] = set()

        def _collect_rejection(item: dict[str, Any]) -> None:
            uname = (item.get("username") or "").strip().lstrip("@").casefold()
            plat = (item.get("platform") or req.platform).upper()
            if not uname or (plat, uname) in seen_rejected:
                return
            seen_rejected.add((plat, uname))
            rejected_candidates.append(item)

        rejection_token = set_discovery_rejection_callback(_collect_rejection)
        try:
            report_crawl_progress(
                f"Đang tìm hồ sơ theo {len(req.keywords) if req.keywords else 0} từ khóa.",
                platform=req.platform.upper(),
                stage="discovery",
            )
            target_candidates = await asyncio.to_thread(
                category_discovery_service.get_candidates_by_category, req.category or " ".join(req.keywords),
                keywords=req.keywords,
                limit=req.max_channels,
                platform=req.platform.upper(),
            )
            target_candidates = [candidate for candidate in target_candidates
                                 if (candidate.get("username") or "").strip().lstrip("@").strip()]
        except (FacebookDiscoveryError, TikTokDiscoveryError, InstagramDiscoveryError) as error:
            raise HTTPException(status_code=502, detail=str(error)) from error
        finally:
            reset_discovery_rejection_callback(rejection_token)

    accepted_keys = {
        (
            c.get("platform", req.platform).upper(),
            (c.get("username") or "").strip().lstrip("@").casefold(),
        )
        for c in target_candidates
    }
    discovery_ms = round((time.perf_counter() - started_at) * 1000, 2)
    excluded_results = [
        item
        for item in rejected_candidates
        if (
            (item.get("platform") or req.platform).upper(),
            (item.get("username") or "").strip().lstrip("@").casefold(),
        ) not in accepted_keys
    ][:15]

    report_crawl_progress(
        f"Hoàn tất tìm kiếm; có {len(target_candidates)} hồ sơ để xử lý.",
        platform=req.platform.upper(),
        stage="profiles",
    )

    if not target_candidates:
        if (req.category or req.keywords) and not req.usernames:
            report_crawl_progress(
                "Không có hồ sơ mới đạt điều kiện trong lượt tìm này.",
                platform=req.platform.upper(),
                stage="no_matches",
            )
            return {
                "status": "success",
                "category": req.category,
                "platform": req.platform.upper(),
                "summary": {
                    "total_requested": req.max_channels,
                    "attempted_count": 0,
                    "discovery_shortfall": req.max_channels,
                    "success_count": 0,
                    "failed_count": 0,
                    "avg_latency_ms": 0.0,
                    "discovery_ms": discovery_ms,
                    "total_elapsed_ms": round((time.perf_counter() - started_at) * 1000, 2),
                    "discovery_status": "NO_MATCHES",
                },
                "results": excluded_results,
                "metrics": metrics_tracker.get_metrics_summary(),
            }
        raise HTTPException(status_code=400, detail="Vui lòng chọn ngành nghề hợp lệ hoặc nhập ít nhất 1 username/link để cào.")

    results = []
    success_count = 0
    failed_count = 0
    total_latency = 0.0

    async def collect_profile(entry):
        index, c = entry
        c_plat = c.get("platform", req.platform.upper())
        if c_plat == "ALL":
            c_plat = "TIKTOK"
        report_crawl_progress(
            f"Đang thu thập hồ sơ {index}/{len(target_candidates)}: @{c['username']}.",
            platform=c_plat,
            keyword=c.get("search_keyword"),
            stage="profile",
        )
        crawl_trigger_source = "manual" if req.usernames else "discovery"
        try:
            if c.get("_verified_snapshot"):
                res = await asyncio.to_thread(run_profile_work, crawl_single_koc_live, c["username"], c_plat,
                                              verified_snapshot=c["_verified_snapshot"],
                                              trigger_source=crawl_trigger_source)
            else:
                res = await asyncio.to_thread(run_profile_work, crawl_single_koc_live, c["username"], c_plat,
                                              trigger_source=crawl_trigger_source)
        except Exception as error:
            logger.warning("Batch profile failed (%s): %s", c_plat, type(error).__name__)
            res = {"status": "error", "platform": c_plat, "username": c["username"],
                   "error": "Không lấy được dữ liệu công khai. Nguồn có thể đang chặn truy cập; thử lại sau."}
        if not (res.get("username") or "").strip().lstrip("@").strip():
            res["username"] = c["username"]
        if c.get("search_keyword"):
            res["search_keyword"] = c["search_keyword"]
        return c, c_plat, res

    async for c, c_plat, res in parallel_windows(enumerate(target_candidates, start=1), collect_profile):
        decision = res.get("decision")
        if res.get("status") != "success":
            completion_message = f"Không thu thập được @{c['username']}: {res.get('error', 'lỗi nguồn dữ liệu')}."
        elif decision in {"AUTO_ACCEPT_KOC", "AUTO_ACCEPT_KOL"}:
            completion_message = f"Đã cào @{c['username']}: đạt chuẩn {res.get('primary_type')}."
        elif decision in {"SKIP_INSUFFICIENT", "NEEDS_MANAGER_REVIEW", "RETRY_PREFLIGHT"}:
            completion_message = f"Đã cào @{c['username']}: cần kiểm định thêm ({decision})."
        elif decision in {"AUTO_REJECT", "MANAGER_REJECTED"}:
            completion_message = f"Đã cào @{c['username']}: bị loại ({decision})."
        else:
            completion_message = f"Đã cào @{c['username']}: chưa có kết luận phân loại."
        report_crawl_progress(
            completion_message,
            platform=c_plat,
            keyword=c.get("search_keyword"),
            stage="profile_complete",
        )
        if res.get("status") == "success":
            success_count += 1
            total_latency += res.get("latency_ms", 0.0)
        else:
            failed_count += 1
        results.append(res)

    results.extend(excluded_results)

    avg_latency = round(total_latency / success_count, 2) if success_count > 0 else 0.0

    return {
        "status": "success",
        "category": req.category,
        "platform": req.platform.upper(),
        "summary": {
            "total_requested": (req.max_channels if (req.category or req.keywords) and not req.usernames
                                else len(target_candidates)),
            "attempted_count": len(target_candidates),
            "discovery_shortfall": (max(0, req.max_channels - len(target_candidates))
                                    if (req.category or req.keywords) and not req.usernames else 0),
            "success_count": success_count,
            "failed_count": failed_count,
            "avg_latency_ms": avg_latency,
            "discovery_ms": discovery_ms,
            "total_elapsed_ms": round((time.perf_counter() - started_at) * 1000, 2),
        },
        "results": results,
        "metrics": metrics_tracker.get_metrics_summary(),
    }


# Gắn router cào thông số bài đăng đơn lẻ (WF-03 Post Metrics)
from app.api.routers.post_metrics_router import (
    SinglePostMetricsRequest,
    router as post_metrics_router,
    track_single_post_metrics,
)

router.include_router(post_metrics_router)



@router.post("/batch-crawl/jobs", status_code=202)
async def start_batch_crawl_job(req: BatchCrawlRequest) -> dict:
    """Queue a batch without holding an HTTP connection during browser/AI work."""
    validate_manual_facebook_accounts(req)
    if not is_redis_available():
        raise HTTPException(status_code=503, detail="Crawler queue is unavailable")
    from app.workers.tasks import batch_crawl_job
    try:
        task = batch_crawl_job.apply_async(args=[req.model_dump()], queue="default")
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Could not enqueue crawl") from exc
    return {"status": "QUEUED", "task_id": task.id,
            "status_url": f"/api/v1/crawl/batch-crawl/jobs/{task.id}"}


@router.get("/batch-crawl/jobs/{task_id}")
async def get_batch_crawl_job(task_id: str) -> dict:
    from uuid import UUID
    try:
        UUID(task_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid task ID")
    from app.workers.celery_app import app as celery_app
    task = celery_app.AsyncResult(task_id)
    try:
        state = await asyncio.to_thread(lambda: task.state)
        task_info = await asyncio.to_thread(lambda: getattr(task, "info", None))
        progress = task_info.get("progress") if isinstance(task_info, dict) else None
        if state == "SUCCESS":
            result = await asyncio.to_thread(lambda: task.result)
            if isinstance(result, dict) and result.get("status") == "error":
                return {
                    "status": "FAILED",
                    "task_id": task_id,
                    "error": result.get("error", "Batch crawl failed"),
                    "progress": result.get("progress", progress),
                }
            return {"status": "COMPLETED", "task_id": task_id, "result": result}
        if state == "FAILURE":
            from celery.exceptions import NotRegistered, WorkerLostError

            if isinstance(task_info, NotRegistered):
                error = "Worker chưa đăng ký tác vụ cào. Cần cập nhật và khởi động lại crawler worker cùng phiên bản API."
            elif isinstance(task_info, WorkerLostError):
                error = "Crawler worker dừng đột ngột trong lúc thu thập. Kiểm tra tài nguyên và khởi động lại worker."
            else:
                error_type = type(task_info).__name__ if isinstance(task_info, BaseException) else "UnknownError"
                error = f"Thu thập thất bại ({error_type}); mã tác vụ: {task_id}"
            logger.error("Batch crawl task %s failed: %r", task_id, task_info)
            response: dict[str, Any] = {
                "status": "FAILED",
                "task_id": task_id,
                "error": error,
            }
            if progress:
                response["progress"] = progress
            return response
        response: dict[str, Any] = {"status": state, "task_id": task_id}
        if progress:
            response["progress"] = progress
        return response
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Crawler result store is unavailable") from exc
