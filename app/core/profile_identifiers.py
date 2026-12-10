import re
from urllib.parse import parse_qs, urlsplit


def normalize_profile_identifier(platform: str, raw: str) -> str:
    platform = platform.strip().upper()
    domains = {"TIKTOK": "tiktok.com", "FACEBOOK": "facebook.com", "INSTAGRAM": "instagram.com"}
    if platform not in domains:
        raise ValueError("Supported platforms: TIKTOK, FACEBOOK, INSTAGRAM")
    value = raw.strip()
    if "://" in value or "/" in value or value.lower().startswith(domains[platform]):
        parsed = urlsplit(value if "://" in value else "https://" + value)
        host = (parsed.hostname or "").lower()
        domain = domains[platform]
        if host != domain and not host.endswith("." + domain):
            raise ValueError("Profile URL does not match the selected platform")
        parts = parsed.path.strip("/").split("/")
        value = parts[0]
        if platform == "FACEBOOK" and value == "profile.php":
            value = parse_qs(parsed.query).get("id", [""])[0]
            if not value.isdigit():
                raise ValueError("Invalid Facebook profile ID")
        elif platform == "FACEBOOK" and value == "people" and len(parts) == 3 and parts[2].isdigit():
            value = parts[2]
        elif len(parts) > 1:
            raise ValueError("Provide a profile URL, not a post or search URL")
    value = value.lstrip("@")
    reserved = {"search", "explore", "accounts", "login", "reel", "reels", "p", "watch", "share", "video", "videos"}
    if value.casefold() in reserved or not re.fullmatch(r"[A-Za-z0-9._]{1,100}", value):
        raise ValueError("Invalid profile username or URL")
    return value


def facebook_profile_reference(raw: str) -> tuple[str, str]:
    """Keep Facebook's /people/name/id profile route when supplied by search."""
    identifier = normalize_profile_identifier("FACEBOOK", raw)
    parsed = urlsplit(raw if "://" in raw else "https://" + raw)
    if parsed.path.strip("/").startswith("people/"):
        return identifier, "https://www.facebook.com/" + parsed.path.strip("/") + "/"
    if identifier.isdigit():
        return identifier, f"https://www.facebook.com/profile.php?id={identifier}"
    return identifier, f"https://www.facebook.com/{identifier}"
