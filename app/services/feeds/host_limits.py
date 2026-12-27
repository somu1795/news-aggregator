"""Being polite to a host: a gap between requests, and a pause when it asks to slow down (HostLimits)."""

import asyncio
import email.utils
import json
import time
from dataclasses import dataclass
from typing import Dict, Optional

import httpx
import redis.asyncio as aioredis
import structlog

from config import settings
from keys import host_pause_key

logger = structlog.get_logger(__name__)


@dataclass
class _HostBackoff:
    until: float = 0.0  # time.monotonic()
    strikes: int = 0  # Consecutive 429/503s, for the backoff when there's no Retry-After


def _retry_after(response: httpx.Response) -> Optional[float]:
    """Retry-After in seconds (it's either seconds or an HTTP date), or None."""
    value = response.headers.get("retry-after", "").strip()
    if value.isdigit():
        return float(value)
    try:
        return max(0.0, email.utils.parsedate_to_datetime(value).timestamp() - time.time())
    except (TypeError, ValueError, IndexError):
        return None


class HostLimits:
    """
    Being polite to hosts: requests to one start at least a gap apart (take_turn), and one that
    answers 429/503 is paused (back_off: its Retry-After if above 0, or 10 min doubling up to 2 h or max_pause), its
    strikes forgotten at its first answer after the pause (answered), or, with forgive_after, at its first
    answer that long after the pause.

    Pauses and strikes are also kept in Redis (remember, restore), under a scope of their own
    (the feeds', Google's: services/google.py), so a restarted refresher doesn't ask a host that is still
    paused: forgetting it asked Google again 13 s before its pause ended, and drew another 429.
    Memory stays the authority; Redis is written only when a host's pause changes, and if it's
    unavailable a restart just starts without the pauses, as before.
    """

    def __init__(self, scope: str = "feeds", max_pause: Optional[int] = None, forgive_after: float = 0):
        self.scope = scope
        self.max_pause = max_pause or settings.FEED_BACKOFF_MAX_SECONDS  # The longest pause
        self.forgive_after = forgive_after  # Seconds after a pause before an answer forgets its strikes
        self.backoff: Dict[str, _HostBackoff] = {}  # By host
        self.next_turn: Dict[str, float] = {}  # By host: when its next request may start (time.monotonic())
        self.saved: Dict[str, Optional[tuple]] = {}  # By host: its pause as last written to Redis

    def paused(self, host: str) -> bool:
        return time.monotonic() < self.backoff.get(host, _HostBackoff()).until

    async def take_turn(self, host: str, gap: float) -> None:
        """Waits until this host's next request may start, and books the one after."""
        now = time.monotonic()
        start = max(now, self.next_turn.get(host, now))
        self.next_turn[host] = start + gap
        if start > now:
            await asyncio.sleep(start - now)

    def back_off(self, host: str, response: httpx.Response) -> float:
        """
        Pauses a host that answered 429/503 and returns for how many seconds. Answers to
        requests sent before the pause began don't double it again.
        """
        state = self.backoff.setdefault(host, _HostBackoff())
        if self.paused(host):
            return state.until - time.monotonic()
        state.strikes += 1
        seconds = _retry_after(response)
        if not seconds:  # None given, or no time at all (0, or a date already past): nature.com's, for days (Dec 2026)
            seconds = min(self.max_pause, settings.FEED_BACKOFF_SECONDS * 2 ** (state.strikes - 1))
        seconds = min(seconds, self.max_pause)
        state.until = time.monotonic() + seconds
        return seconds

    def answered(self, host: str) -> None:
        """
        A host answered other than 429/503: its strikes are forgotten, unless the answer was on its way before a
        pause or came within forgive_after of its end.
        """
        state = self.backoff.get(host)
        if state and time.monotonic() >= state.until + self.forgive_after:
            self.backoff.pop(host, None)

    async def remember(self, redis_client: aioredis.Redis, host: str) -> None:
        """Writes a host's pause and strikes to Redis if they changed (or deletes them once forgotten)."""
        state = self.backoff.get(host)
        current = (state.until, state.strikes) if state else None
        if current == self.saved.get(host, None):
            return
        try:
            if state:
                left = state.until - time.monotonic()
                # Kept after the pause ends, so the strikes still double the next one if the host refuses again
                await redis_client.set(host_pause_key(self.scope, host),
                                       json.dumps({"until": time.time() + left, "strikes": state.strikes}),
                                       ex=max(1, int(left + settings.FEED_BACKOFF_MAX_SECONDS)))
            else:
                await redis_client.delete(host_pause_key(self.scope, host))
            self.saved[host] = current
        except aioredis.RedisError as e:
            logger.warning("Host pause not saved", host=host, error=str(e))

    async def restore(self, redis_client: aioredis.Redis) -> None:
        """Takes up the pauses and strikes a previous run left in Redis (at a restart)."""
        prefix = host_pause_key(self.scope, "")
        try:
            async for key in redis_client.scan_iter(match=prefix + "*"):
                key = key.decode() if isinstance(key, bytes) else key
                value = await redis_client.get(key)
                if not value:
                    continue
                saved = json.loads(value)
                host = key[len(prefix):]
                self.backoff[host] = _HostBackoff(until=time.monotonic() + saved["until"] - time.time(),
                                                  strikes=int(saved["strikes"]))
                self.saved[host] = (self.backoff[host].until, self.backoff[host].strikes)
                if self.paused(host):
                    logger.info("Host still paused from before the restart", scope=self.scope, host=host,
                                seconds=round(self.backoff[host].until - time.monotonic()))
        except (aioredis.RedisError, ValueError, KeyError, TypeError) as e:
            logger.warning("Host pauses not restored", scope=self.scope, error=str(e))
