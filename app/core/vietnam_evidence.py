"""Conservative Vietnam market evidence; never infer country from a person's name."""
import re
import unicodedata


def _plain(text):
    text = re.sub(r"https?://\S+|#[\w]+", " ", text or "")
    return " ".join("".join(c for c in unicodedata.normalize("NFD", text.casefold().replace("đ", "d"))
                            if unicodedata.category(c) != "Mn").split())


_FLAG_RE = re.compile(r"[\U0001F1E6-\U0001F1FF]{2}")
_VN_PHONE_RE = re.compile(
    r"(?<!\d)\+84[\s.\-()]*(?:\(?0\)?[\s.\-]*)?\d{2,3}[\s.\-]?\d{3}[\s.\-]?\d{3,4}(?!\d)"
)
_VN_DOMAIN_OR_EMAIL_RE = re.compile(
    r"(?:[\w.%+-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)*\.vn(?![a-z0-9])"
    r"|(?:https?://|www\.)[a-z0-9-]+(?:\.[a-z0-9-]+)*\.vn(?:/|$|[\s,;)\\]|(?![a-z0-9])))",
    re.IGNORECASE,
)


def _vietnamese(text):
    original = re.sub(r"https?://\S+|#[\w]+", " ", text or "")
    words = set(re.findall(r"[a-z]+", _plain(original)))
    common = {
        "minh", "cua", "voi", "duoc", "khong", "nhung", "mot", "nay", "cho",
        "cac", "ban", "cung", "trai", "nghiem", "chia", "se", "lam", "dep",
        "pham", "thuc", "nhan", "lien", "he", "nhat",
        "nguoi", "moi", "hom", "ngay", "yeu", "thich", "xinh", "ngon", "nhieu",
        "luon", "nhe", "nha", "chua", "roi", "dang", "trong", "khi", "nen",
        "rat", "qua", "lai", "thay", "biet", "muon", "phai", "dung", "chiec",
        "toi", "vao", "truoc", "giua", "nao", "vay", "vua", "xong", "het",
        "ung", "thoi", "trang", "lich", "mua", "kham", "pha", "chup", "hinh",
        "sieu", "cuc", "troi", "nua", "cuoi", "tuan", "chieu", "thang", "tuoi",
        "phong", "cach", "kieu", "mau", "mui", "huong", "cham", "soc", "duong",
        "diem", "kem", "sua", "rua", "toc", "quan", "giay", "tui", "nhau",
        "chao", "mung", "chuc", "giup", "nhanh", "tiet", "kiem", "chon", "lua",
        "chat", "luong", "chinh", "hang", "gia", "dinh", "cuoc", "song",
    }
    return bool(re.search(r"[ăâđêôơưĂÂĐÊÔƠƯ\u1ea0-\u1ef9]", original)) and len(words & common) >= 3


def vietnam_market_evidence(profile, posts):
    from app.core.location_resolver import resolve_location
    bio = profile.get("bio") or ""
    bio_links = " ".join(str(link) for link in (profile.get("bio_links") or []) if link)
    contact_text = f"{bio} {bio_links} {profile.get('public_email') or ''} {profile.get('public_phone') or ''}"
    location = str(profile.get("location") or profile.get("country") or "")
    declared = str(profile.get("country_code") or "").upper()
    if declared and declared not in {"VN", "VNM", "VIETNAM", "VIET NAM"}:
        return {"matches": False, "market": "FOREIGN", "reasons": ["EXPLICIT_FOREIGN_COUNTRY"]}
    combined = _plain(location + " " + bio)
    foreign_base = re.search(r"\b(?:based in|living in|located in)\s+(?:usa|united states|uk|london|singapore|thailand|indonesia|malaysia|australia|canada|japan|korea)\b", combined)
    if foreign_base:
        return {"matches": False, "market": "FOREIGN", "reasons": ["EXPLICIT_FOREIGN_BASE"]}
    has_country = bool(re.search(r"\b(?:viet nam|vietnam)\b", _plain(location)))
    bio_country = bool(re.search(r"(?:^|[|;\n])\s*(?:📍\s*)?(?:viet nam|vietnam)\s*(?:$|[|;\n])", bio.casefold()))
    bio_country = bio_country or bool(re.search(r"\b(?:based in|living in|located in)\s+(?:viet nam|vietnam)\b|\bvietnam.based\b", _plain(bio)))
    bio_flags = set(_FLAG_RE.findall(bio))
    bio_vn_flag = bio_flags == {"🇻🇳"}
    has_vn_contact = bool(_VN_PHONE_RE.search(contact_text) or _VN_DOMAIN_OR_EMAIL_RE.search(contact_text))
    city = resolve_location(bio=bio, extra_texts=[location], default="")
    # Do not read display name, username, search snippets or search terms as evidence.
    captions = {p.get("caption", "").strip() for p in posts if p.get("caption", "").strip()}
    vietnamese_posts = sum(_vietnamese(caption) for caption in captions)
    vn_flag_posts = sum(
        set(_FLAG_RE.findall(caption)) == {"🇻🇳"}
        for caption in captions
    )
    reasons = []
    if declared in {"VN", "VNM", "VIETNAM", "VIET NAM"}:
        reasons.append("DECLARED_VIETNAM")
    if has_country or bio_country or bio_vn_flag or (city and (_vietnamese(bio) or vietnamese_posts >= 2)):
        reasons.append("PROFILE_VIETNAM_LOCATION")
    if has_vn_contact:
        reasons.append("PROFILE_VIETNAM_CONTACT")
    # Repeated original Vietnamese captions remain evidence when a profile bio
    # is empty or only contains business contact information.
    if vietnamese_posts >= 2 or (vietnamese_posts >= 1 and vn_flag_posts >= 2):
        reasons.append("REPEATED_VIETNAMESE_CONTENT")
    return {"matches": bool(reasons), "market": "VN" if reasons else "UNKNOWN",
            "reasons": reasons or ["INSUFFICIENT_VIETNAM_EVIDENCE"], "vietnamese_posts": vietnamese_posts}
