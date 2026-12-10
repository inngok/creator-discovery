"""Limits for scheduled discovery; manual collection uses the requested count."""
import os


def daily_discovery_limit() -> int:
    try:
        value = int(os.getenv("DAILY_DISCOVERY_MAX_NEW", "50"))
    except (TypeError, ValueError):
        value = 50
    return max(0, min(value, 100))
