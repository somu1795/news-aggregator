"""
Redis keys shared by the services: one function per kind of key, so a key's
format is written once.
"""
import hashlib

from config import settings


def snapshot_key(view: str) -> str:
    """Redis key holding the latest snapshot of a view ("all", a region id, or a topic_view())."""
    return f"{settings.HEADLINES_KEY}:{view}"


def published_key() -> str:
    """Redis key holding when snapshots were last published (Unix time): the summarizer reads them again only when it changes."""
    return "snapshots-published"


def topic_check_key(topic: str, title: str) -> str:
    """Redis key holding the summarizer's LLM's verdict on a flagged feed item: about its feed's topic or not."""
    return f"topic-check:{topic}:" + hashlib.sha256(title.encode()).hexdigest()[:32]


def topic_checks_pending_key() -> str:
    """Redis key holding the flagged feed items waiting for the LLM's verdict (the refresher's latest list)."""
    return "topic-check:pending"


def top_since_key(view: str) -> str:
    """Redis hash of a view: when each of its headlines (or stories) first reached its top positions."""
    return f"top-since:{view}"


def summary_key(link: str) -> str:
    """Redis key holding an article's summary (or a failure marker), by its link."""
    return "summary:" + hashlib.sha256(link.encode()).hexdigest()[:32]


def subject_key(link: str) -> str:
    """Redis key holding what a headline is about, as the summarizer's LLM named it, by its link."""
    return "subject:" + hashlib.sha256(link.encode()).hexdigest()[:32]


def article_text_key(link: str) -> str:
    """Redis key holding an article's text, read ahead of its summary, and how it was read, by its link."""
    return "article-text:" + hashlib.sha256(link.encode()).hexdigest()[:32]


def feed_text_key(link: str) -> str:
    """Redis key holding the text the feed itself carried for an article, by its link."""
    return "feed-text:" + hashlib.sha256(link.encode()).hexdigest()[:32]


def browser_host_key(host: str) -> str:
    """Redis key marking a site that blocks plain requests (its articles are read with the browser)."""
    return f"browser-host:{host}"


def full_page_host_key(host: str) -> str:
    """Redis key marking a site whose articles the browser can't read without ads and trackers."""
    return f"full-page-host:{host}"


def refresh_started_key() -> str:
    """Redis key holding when the refresher's latest cycle started (Unix time), for a restart to wait for the next."""
    return "refresh:started"


def feed_state_key(url: str) -> str:
    """Redis key holding what the refresher remembers about a feed (headlines, validators, schedule), by its URL."""
    return "feed-state:" + hashlib.sha256(url.encode()).hexdigest()[:32]


TOPIC_BATCH_KEY = "feed-batch:topics"  # When the topic feeds were last fetched (Unix time)


def host_pause_key(scope: str, host: str) -> str:
    """Redis key holding a host's pause and strikes ("feeds" or "links"), so they outlast a refresher restart."""
    return f"host-pause:{scope}:{host}"


GOOGLE_COOKIES_KEY = "google-cookies"  # Google's cookies to link resolution, kept across restarts (services/links/google_news.py)
