from datetime import datetime, timezone
import re

SOURCE_WEIGHTS = {
    # 1. API chính thức: 1.00
    "OFFICIAL_API": 1.00,
    "API": 1.00,
    "TIKTOK_API": 1.00,
    "INSTAGRAM_GRAPH_API": 1.00,
    "YOUTUBE_DATA_API": 1.00,
    # 2. Creator tự xác minh / OAuth: 0.85
    "AUTHORIZED": 0.85,
    "CLAIMED": 0.85,
    "OAUTH": 0.85,
    # 3. Cào Web public / Import: 0.70
    "PUBLIC": 0.70,
    "WEB_CRAWL": 0.70,
    "PLAYWRIGHT_STEALTH": 0.70,
    "EXCEL_IMPORT": 0.70,
    "PLAYWRIGHT_STEALTH_TIKTOK": 0.70,
}

CONTACT_REGEX = re.compile(
    r"(?i)(booking|contact|zalo|liên hệ|work|hợp tác|[\w\.-]+@[\w\.-]+\.\w+|0\d{9,10})"
)


def compute_data_confidence(
    source_type: str = "PUBLIC",
    observed_at=None,
    avatar_url: str = "",
    bio: str = "",
    followers: int = 0,
    avg_views: float = 0.0,
    avg_likes: float = 0.0,
    category: str = "",
    niche: str = "",
    contact: str = "",
    recent_posts: list = None,
    er: float = 0.0,
    as_of=None,
) -> float:
    return explain_data_confidence(
        source_type=source_type,
        observed_at=observed_at,
        avatar_url=avatar_url,
        bio=bio,
        followers=followers,
        avg_views=avg_views,
        avg_likes=avg_likes,
        category=category,
        niche=niche,
        contact=contact,
        recent_posts=recent_posts,
        er=er,
        as_of=as_of,
    )["score"]


def explain_data_confidence(
    source_type: str = "PUBLIC",
    observed_at=None,
    avatar_url: str = "",
    bio: str = "",
    followers: int = 0,
    avg_views: float = 0.0,
    avg_likes: float = 0.0,
    category: str = "",
    niche: str = "",
    contact: str = "",
    recent_posts: list = None,
    er: float = 0.0,
    as_of=None,
) -> dict:
    """
    Return the unchanged confidence score together with its reproducible factors.
    ``as_of`` is injectable so the explanation can be tested deterministically.
    """
    posts = recent_posts or []
    bio_text = str(bio or "").strip()

    # 1. Nguồn dữ liệu (35%) - Dùng dictionary lookup thay vì if-else
    src_key = str(source_type or "").upper()
    source_score = SOURCE_WEIGHTS.get(src_key, 0.40)

    # 2. Độ tươi (30%) - Tính toán khoảng cách ngày
    # Unknown observation time is not evidence that a record is fresh.
    freshness_score = 0.00
    age_days = None
    if observed_at:
        try:
            dt = datetime.fromisoformat(observed_at.replace("Z", "+00:00")) if isinstance(observed_at, str) else observed_at
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            reference = as_of or datetime.now(timezone.utc)
            if reference.tzinfo is None:
                reference = reference.replace(tzinfo=timezone.utc)
            age_days = max(0, (reference - dt).days)
            freshness_score = 1.00 if age_days <= 7 else (round(1.0 - 0.5 * ((age_days - 7) / 23.0), 2) if age_days <= 30 else 0.20)
        except Exception:
            freshness_score = 0.00

    # 3. Độ đầy đủ (20%) - Tỷ lệ 7 trường cốt lõi không rỗng
    has_contact = bool(contact or CONTACT_REGEX.search(bio_text))
    completeness_fields = {
        "avatar": bool(avatar_url and str(avatar_url).strip()),
        "bio": bool(bio_text),
        "followers": followers > 0,
        "views": avg_views > 0,
        "likes": avg_likes > 0,
        "classification": category not in ["", "UNKNOWN", "Khác"] and niche not in ["", "UNKNOWN", "General"],
        "contact": has_contact,
    }
    completeness_score = sum(completeness_fields.values()) / len(completeness_fields)

    # 4. Tính hợp lý (15%) - Phát hiện chỉ số ảo/buff ảo nhưng không phạt oan KOC viral tự nhiên
    # Trên TikTok/Reels, video viral có thể đạt lượt xem gấp hàng trăm lần followers (ví dụ 2k followers, 300k views).
    # Chỉ coi là view ảo / bot buff nếu lượt xem cực cao mà lượt like/tương tác bằng 0 hoặc dưới 0.1% views.
    er_views = ((avg_likes / avg_views) * 100.0) if avg_views > 0 else 0.0
    is_fake_engagement = (
        (avg_views > 0 and er_views > 50.0)
        or (avg_views == 0 and er > 100.0)
        or (bool(posts) and avg_views > 0 and avg_likes == 0 and er == 0.0)
    )
    is_fake_views = (
        (followers > 1000 and avg_views > followers * 1000 and avg_likes < avg_views * 0.001)
        or (avg_views > 5000 and avg_likes == 0)
        or (avg_views == 0 and avg_likes > 1000)
    )
    anomalies = {
        "engagement_ratio_outlier": is_fake_engagement,
        "views_likes_mismatch": is_fake_views,
        "missing_followers": followers <= 0,
        "missing_posts": not posts,
    }
    sanity_score = max(0.0, 1.0 - sum(anomalies.values()) * 0.25)

    # Tổng trọng số chuẩn hóa [0.0, 1.0]
    components = [
        {"key": "source", "label": "Nguồn dữ liệu", "weight": 0.35, "score": source_score,
         "contribution": round(0.35 * source_score, 4), "evidence": {"sourceType": src_key}},
        {"key": "freshness", "label": "Độ mới", "weight": 0.30, "score": freshness_score,
         "contribution": round(0.30 * freshness_score, 4), "evidence": {"ageDays": age_days}},
        {"key": "completeness", "label": "Độ đầy đủ", "weight": 0.20, "score": round(completeness_score, 4),
         "contribution": round(0.20 * completeness_score, 4),
         "evidence": {"presentFields": sum(completeness_fields.values()), "totalFields": len(completeness_fields),
                      "fields": completeness_fields}},
        {"key": "sanity", "label": "Tính hợp lý của chỉ số", "weight": 0.15, "score": sanity_score,
         "contribution": round(0.15 * sanity_score, 4), "evidence": {"anomalies": anomalies}},
    ]
    total_conf = (0.35 * source_score + 0.30 * freshness_score
                  + 0.20 * completeness_score + 0.15 * sanity_score)
    score = round(min(max(total_conf, 0.0), 1.0), 2)
    return {"version": "data-confidence-v1", "score": score, "scorePercent": round(score * 100),
            "components": components, "formula": "0.35 × source + 0.30 × freshness + 0.20 × completeness + 0.15 × sanity"}
