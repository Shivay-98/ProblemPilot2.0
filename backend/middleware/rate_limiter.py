"""
Problem2Project AI — Security Middleware: Rate Limiting & Request Size Governance.
Protects backend APIs from brute-force authentication, scraping, and DOS payload exhaustion.
Supports proxy-forwarded client IP extraction (Render / Vercel) and optional Redis sliding windows.
"""
import time
import uuid
import logging
from collections import defaultdict
from typing import Dict, Tuple, List, Optional
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from backend.config import settings

logger = logging.getLogger(__name__)

# Max body payload limit: 10 Megabytes
MAX_BODY_SIZE_BYTES = 10 * 1024 * 1024


class RateLimiterMiddleware(BaseHTTPMiddleware):
    """
    Sliding-window rate limiter keyed by IP and user token.
    Uses Redis sorted sets when REDIS_URL is configured; otherwise falls back to bounded in-memory tracking.
    """

    def __init__(self, app, enabled: bool = True):
        super().__init__(app)
        self.enabled = enabled
        self._history: Dict[str, List[float]] = defaultdict(list)
        self._last_clean = time.time()
        self._redis_client = None
        self._redis_init_attempted = False

    def _get_redis_client(self):
        if self._redis_init_attempted or not settings.REDIS_URL:
            return self._redis_client
        self._redis_init_attempted = True
        try:
            import redis.asyncio as aioredis
            self._redis_client = aioredis.from_url(settings.REDIS_URL, decode_responses=True)
        except Exception as exc:
            logger.warning("Redis rate limiter unavailable (%s); using in-memory limiter.", exc)
            self._redis_client = None
        return self._redis_client

    @staticmethod
    def _extract_client_ip(request: Request) -> str:
        """Extract client IP, honoring X-Forwarded-For / X-Real-IP when TRUST_PROXY_HEADERS is enabled."""
        if settings.TRUST_PROXY_HEADERS:
            xff = request.headers.get("x-forwarded-for")
            if xff:
                first_ip = xff.split(",")[0].strip()
                if first_ip:
                    return first_ip
            real_ip = request.headers.get("x-real-ip")
            if real_ip and real_ip.strip():
                return real_ip.strip()
        return request.client.host if request.client else "127.0.0.1"

    def _clean_old_history(self, now: float):
        """Purge entries older than 2 minutes to keep memory bounded."""
        if now - self._last_clean < 60.0:
            return
        cutoff = now - 120.0
        keys_to_del = []
        for key, timestamps in list(self._history.items()):
            valid = [ts for ts in timestamps if ts > cutoff]
            if valid:
                self._history[key] = valid
            else:
                keys_to_del.append(key)
        for k in keys_to_del:
            self._history.pop(k, None)
        self._last_clean = now

    def _get_rate_limit_rule(self, path: str, method: str) -> Tuple[int, int]:
        """
        Return (max_requests, window_seconds) based on target endpoint sensitivity.
        - Auth login/register: 15 req / 60s (strict brute-force defense)
        - Heavy compute (research session / build / AI): 40 req / 60s
        - Default API: 150 req / 60s
        """
        if path.startswith("/api/auth/login") or path.startswith("/api/auth/register"):
            return 15, 60
        elif "/research/sessions" in path or "/build" in path or "/diagnose" in path:
            return 40, 60
        return 150, 60

    async def _check_redis_limit(
        self,
        client,
        bucket_key: str,
        max_requests: int,
        window_seconds: int,
        now: float,
    ) -> Optional[Tuple[bool, int, int]]:
        redis_key = f"pp:ratelimit:{bucket_key}"
        window_start = now - window_seconds
        try:
            pipe = client.pipeline()
            pipe.zremrangebyscore(redis_key, 0, window_start)
            pipe.zcard(redis_key)
            _, current_count = await pipe.execute()

            if int(current_count) >= max_requests:
                oldest = await client.zrange(redis_key, 0, 0, withscores=True)
                oldest_ts = float(oldest[0][1]) if oldest else now
                retry_after = max(1, int(window_seconds - (now - oldest_ts)))
                return False, 0, retry_after

            member = f"{now}:{uuid.uuid4().hex[:8]}"
            pipe2 = client.pipeline()
            pipe2.zadd(redis_key, {member: now})
            pipe2.expire(redis_key, window_seconds + 5)
            await pipe2.execute()
            remaining = max(0, max_requests - (int(current_count) + 1))
            return True, remaining, 0
        except Exception as exc:
            logger.warning("Redis rate limit check failed, falling back to in-memory: %s", exc)
            return None

    async def dispatch(self, request: Request, call_next) -> Response:
        if not self.enabled:
            return await call_next(request)

        # 1. Enforce payload size limit
        content_length = request.headers.get("content-length")
        if content_length:
            try:
                length_int = int(content_length)
                if length_int > MAX_BODY_SIZE_BYTES:
                    return JSONResponse(
                        status_code=413,
                        content={
                            "detail": f"Request body size exceeds maximum limit of {MAX_BODY_SIZE_BYTES // (1024*1024)}MB.",
                            "error": "payload_too_large",
                            "message": f"Request body size exceeds maximum limit of {MAX_BODY_SIZE_BYTES // (1024*1024)}MB.",
                        },
                    )
            except ValueError:
                pass

        path = request.url.path
        # Exclude static assets and health/readiness probes from rate limits
        if (
            path.startswith("/assets")
            or path.startswith("/css")
            or path.startswith("/js")
            or path in ("/api/health", "/api/health/ready", "/api/v1/health")
        ):
            return await call_next(request)

        # 2. Derive rate limiting bucket key
        auth_header = request.headers.get("Authorization", "")
        client_ip = self._extract_client_ip(request)

        segment = path.split("/")[2] if len(path.split("/")) > 2 else "root"
        bucket_key = f"{client_ip}:{segment}"
        if auth_header.startswith("Bearer "):
            token_snippet = auth_header.split(" ", 1)[1][:16]
            bucket_key = f"usr:{token_snippet}:{segment}"

        now = time.time()
        max_requests, window_seconds = self._get_rate_limit_rule(path, request.method)

        allowed = True
        remaining = max_requests
        retry_after = 0

        redis_client = self._get_redis_client()
        redis_result = (
            await self._check_redis_limit(redis_client, bucket_key, max_requests, window_seconds, now)
            if redis_client is not None
            else None
        )

        if redis_result is not None:
            allowed, remaining, retry_after = redis_result
        else:
            self._clean_old_history(now)
            window_start = now - window_seconds
            timestamps = [ts for ts in self._history[bucket_key] if ts > window_start]
            self._history[bucket_key] = timestamps

            if len(timestamps) >= max_requests:
                oldest_in_window = timestamps[0]
                retry_after = max(1, int(window_seconds - (now - oldest_in_window)))
                allowed = False
                remaining = 0
            else:
                self._history[bucket_key].append(now)
                remaining = max(0, max_requests - len(self._history[bucket_key]))

        if not allowed:
            logger.warning(f"Rate limit exceeded for key {bucket_key} on {path} (limit={max_requests})")
            return JSONResponse(
                status_code=429,
                content={
                    "error": "rate_limit_exceeded",
                    "limit": max_requests,
                    "window_seconds": window_seconds,
                    "retry_after": retry_after,
                    "message": f"Rate limit exceeded. Maximum {max_requests} requests per {window_seconds}s allowed. Try again in {retry_after}s.",
                },
                headers={
                    "Retry-After": str(retry_after),
                    "X-RateLimit-Limit": str(max_requests),
                    "X-RateLimit-Remaining": "0",
                },
            )

        response = await call_next(request)
        response.headers["X-RateLimit-Limit"] = str(max_requests)
        response.headers["X-RateLimit-Remaining"] = str(max(0, remaining))
        return response
