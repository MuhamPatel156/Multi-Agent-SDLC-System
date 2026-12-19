"""Thread-safe sliding-window and database-backed distributed rate limiter."""

from __future__ import annotations

import threading
import time
from collections import deque
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from multi_agent_sdlc.domain.models import RateLimitBucket


class RateLimiter:
    """In-memory sliding-window rate limiter (used as fallback or single-process mode)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hits: dict[str, deque[float]] = {}

    def check(self, key: str, limit: int, window_seconds: int = 60) -> tuple[bool, int]:
        """Return (allowed, retry_after_seconds)."""
        if limit <= 0:
            return True, 0
        now = time.monotonic()
        cutoff = now - window_seconds
        with self._lock:
            bucket = self._hits.setdefault(key, deque())
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= limit:
                retry_after = max(1, int(window_seconds - (now - bucket[0])) + 1)
                return False, retry_after
            bucket.append(now)
            if len(self._hits) > 10_000:
                stale = [k for k, v in self._hits.items() if not v or v[-1] <= cutoff]
                for k in stale:
                    del self._hits[k]
            return True, 0

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


rate_limiter = RateLimiter()


def _utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def check_rate_limit_db(
    db: Session,
    key: str,
    limit: int,
    window_seconds: int = 60,
) -> tuple[bool, int]:
    """Enforce a fixed-window rate limit backed by PostgreSQL/SQLite.

    Uses row locking on PostgreSQL and atomic insert/retry on SQLite so limits
    remain consistent across multiple API worker processes.
    """
    if limit <= 0:
        return True, 0
    now = datetime.now(UTC)
    window_delta = timedelta(seconds=window_seconds)

    for _ in range(3):
        stmt = select(RateLimitBucket).where(RateLimitBucket.bucket_key == key)
        if db.bind is not None and db.bind.dialect.name == "postgresql":
            stmt = stmt.with_for_update()
        bucket = db.scalar(stmt)
        if bucket is None:
            db.add(RateLimitBucket(bucket_key=key, window_started_at=now, hit_count=1))
            try:
                db.commit()
                return True, 0
            except IntegrityError:
                db.rollback()
                continue

        started = _utc(bucket.window_started_at)
        elapsed = now - started
        if elapsed >= window_delta:
            bucket.window_started_at = now
            bucket.hit_count = 1
            db.commit()
            return True, 0

        if bucket.hit_count >= limit:
            retry_after = max(1, int((window_delta - elapsed).total_seconds()) + 1)
            db.rollback()
            return False, retry_after

        bucket.hit_count += 1
        db.commit()
        return True, 0

    return False, window_seconds
