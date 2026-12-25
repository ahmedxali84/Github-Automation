"""Counts LLM calls and waits out Groq's per-minute limits; stops cleanly at the daily limit."""
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

from src import llm

MINUTE_RETRIES = 6
MINUTE_WAIT = 30.0


class DailyLimitReached(RuntimeError):
    """Groq's requests-per-day or tokens-per-day limit: nothing more can run today."""


def is_daily_limit(exc: BaseException) -> bool:
    text = str(exc).lower()
    return "per day" in text or "(rpd)" in text or "(tpd)" in text


def is_rate_limit(exc: BaseException) -> bool:
    status = getattr(exc, "status_code", None)
    return status in (429, 413) or "rate limit" in str(exc).lower()


def with_rate_limits(fn: Callable[[], str], sleep: Callable[[float], None] = time.sleep) -> str:
    """Call *fn*; on a per-minute 429/413 sleep and retry, on a daily limit raise DailyLimitReached."""
    for attempt in range(1, MINUTE_RETRIES + 1):
        try:
            return fn()
        except Exception as exc:
            if is_daily_limit(exc):
                raise DailyLimitReached(str(exc)) from exc
            if not is_rate_limit(exc) or attempt == MINUTE_RETRIES:
                raise
            sleep(MINUTE_WAIT * attempt)
    raise AssertionError("unreachable")


class Meter:
    def __init__(self) -> None:
        self.calls = 0
        self.daily_limit = False  # set when Groq's daily limit stopped a call, even if the caller caught it


@contextmanager
def metered(sleep: Callable[[float], None] = time.sleep) -> Iterator[Meter]:
    """Patch src.llm.chat so every call (planning and AI text) is counted and rate limits are handled."""
    meter, original = Meter(), llm.chat

    def chat(*args, **kwargs):
        meter.calls += 1
        try:
            return with_rate_limits(lambda: original(*args, **kwargs), sleep)
        except DailyLimitReached:
            meter.daily_limit = True
            raise

    llm.chat = chat
    try:
        yield meter
    finally:
        llm.chat = original
