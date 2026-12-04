"""Rate limiting (slowapi) shared by the app and the routers.

Uvicorn runs without ``--proxy-headers`` behind Railway's edge, so
``request.client.host`` is the proxy address shared by every user. The key
function reads the client IP that the edge forwards instead.
"""

from fastapi import Request
from slowapi import Limiter
from slowapi.util import get_remote_address

from app.core.config import settings


def client_ip(request: Request) -> str:
    """Best-effort real client IP behind Railway's proxy."""
    real_ip = request.headers.get("x-real-ip")
    if real_ip:
        return real_ip.strip()
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return get_remote_address(request)


limiter = Limiter(
    key_func=client_ip,
    default_limits=[f"{settings.RATE_LIMIT_PER_MINUTE}/minute"],
    storage_uri=settings.REDIS_URL,
    # If Redis is unavailable, keep limiting in memory instead of failing
    # every request.
    in_memory_fallback_enabled=True,
)

# Limits for sensitive endpoints (per client IP).
LOGIN_LIMIT = "10/minute;60/hour"
REGISTER_LIMIT = "5/minute;30/hour"
REFRESH_LIMIT = "30/minute"
OTP_LIMIT = "10/minute;30/hour"
