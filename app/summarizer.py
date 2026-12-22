"""
Background article summarizer.

Runs as its own container (a single replica), as two loops:
- reading: every SUMMARY_INTERVAL_SECONDS it reads the published snapshots and
  reads the text of the first SUMMARY_TOP_N items of every view that have
  neither a summary nor a text yet: the main views first, then the topic views,
  top positions first. Several sites are read at once (SUMMARY_READ_CONCURRENCY),
  each site's articles one at a time. The text is kept for ARTICLE_TEXT_TTL_SECONDS.
- summaries: the read items, in the same order, SUMMARY_BATCH at a time, each
  asked of an LLM (an Ollama server at SUMMARIZER_LLM_URL) for 2-3 sentences.
  Summaries are stored in Redis at summary_key(link) for SUMMARY_TTL_SECONDS,
  with how the text was read; the refresher adds them to the items it publishes.

The LLM server may be a machine that's often off: reading goes on without it,
so when it's back the articles are ready and it summarizes one after another.

An article's text is read, each step only if the previous ones failed:
1. directly (a plain request);
2. with a headless browser (FlareSolverr, at SUMMARIZER_BROWSER_URL), which gets
   through sites' bot checks. Its only way out is a proxy that refuses private
   addresses (Smokescreen), as pages run their own JavaScript. A site that
   blocked a plain request is remembered for BROWSER_HOST_TTL_SECONDS: its
   articles go to the browser first. Once that expires, the next article tries
   a plain request again (and the site is remembered again if it's refused).
   The browser first loads the page without ads, trackers and video players
   (through a second proxy that refuses them, SUMMARIZER_BROWSER_FILTERED_PROXY):
   lighter and faster. If that fails, it loads the whole page ("browser-full"),
   and a site that only works that way is remembered for BROWSER_HOST_TTL_SECONDS;
   If it fails, a second browser with a different engine (Byparr, a modified
   Firefox, at SUMMARIZER_BROWSER2_URL, behind the same proxy) tries: it gets
   past some checks the first doesn't, but is slower;
3. from the text the feed itself carried (stored by the refresher);
4. from the latest archive.ph snapshot.
Paywalled sites (site.yaml paywalled_hosts) go direct, archive, then feed text: a
browser doesn't get past a paywall. Articles none of these can read are marked
and retried after SUMMARY_RETRY_SECONDS.

When nothing waits to be summarized, the same LLM answers a topic's yes/no
question (prompts.yaml topic_checks) about the feed items the refresher left
out of it because the tagger's model doubted them (topics.yaml min_feed_score;
the refresher lists them at topic_checks_pending_key()): a yes puts one back in
the topic's tabs on the refresher's next cycle. Verdicts are stored at
topic_check_key(topic, title) for SUMMARY_TTL_SECONDS.

Then it names what each topic tab
headline is about, in a few words (services/subjects.py: a tab shows at most
SUBJECT_CAP headlines about one subject), SUBJECT_BATCH at a time, top positions
first; stored at subject_key(link) for SUMMARY_TTL_SECONDS.

When there is nothing to name either, the same LLM judges pairs of headlines
that story grouping was unsure of (the tagger's /story-candidates: similar, but
not similar enough to group): same story or not. The verdicts go back to the
tagger (/story-verdicts), and every later grouping follows them, so such stories
come together on a later refresh. Only a yes or no comes back from the LLM.
"""

import asyncio
import json
import logging
import re
from collections import Counter as Tally
from typing import List, Optional

import httpx
import redis.asyncio as aioredis
import structlog

from catalog import get_catalog
from config import settings
from keys import article_text_key, published_key, snapshot_key, subject_key, summary_key, topic_check_key, topic_checks_pending_key
from logging_config import configure_logging
from services.redis_client import create_redis_client
from services.google import is_google_link
from services.safe_fetch import public_client
from services.summaries.llm import LLMUnavailable, check_llm, same_story, subject, summarize, topic_check
from services.summaries.reading import ArticleUnusable, fetch_text
from services.titles import clean_title
from site_config import get_site

logger = structlog.get_logger(__name__)

LINK = re.compile(r"https?://|www\.", re.IGNORECASE)
UNREADABLE = re.compile(r"\s*UNREADABLE\W*$")  # The summary prompt's answer for a block, error or cookie page
# An answer about the text it was given rather than news: what the LLM writes for a page with no story in it
# (TSN's video pages read as a playlist of clip lengths) instead of answering UNREADABLE
ABOUT_THE_TEXT = re.compile(
    r"\s*(it (looks|seems|appears)( like)? you|you('ve| have) (provided|shared|pasted|given|sent)|"
    r"the (text|content|input|list) you('ve| have)? (provided|shared|pasted|gave|sent))", re.IGNORECASE)
# An article the LLM fails on this many passes in a row (while it answers its check) is set aside
# and retried later: it is first in every pass, so nothing after it would be summarized
LLM_FAILURES_MAX = 3
_llm_failures: Tally = Tally()  # By link


_read: dict = {}  # The tabs as last read: {"published": published_key() then, "views": {view: its headlines}}


async def tabs(redis_client: aioredis.Redis, views: List[str]) -> List[List[dict]]:
    """
    These views' headlines, as published. All of them (~2 MB) are read again only once the refresher has published:
    read at every pass, they were most of what Redis sent (~480 MB an hour, Dec 2026).
    """
    published = await redis_client.get(published_key())  # Before them: a newer snapshot is only read again
    if published is None or _read.get("published") != published:
        catalog = get_catalog()
        every = catalog.view_ids + catalog.topic_view_ids
        found = await redis_client.mget([snapshot_key(view) for view in every])
        _read.update(published=published, views={view: json.loads(raw)["data"] if raw else [] for view, raw in zip(every, found)})
    return [_read["views"][view] for view in views]


async def top_items(redis_client: aioredis.Redis) -> List[dict]:
    """
    The first SUMMARY_TOP_N items of every published view, main views first, by position; unique links.
    Not those still with Google's link: the refresher puts in the publisher's soon (services/links), and
    the summarizer never asks Google (services/google.py paces everything sent to it).
    """
    catalog = get_catalog()
    views = catalog.view_ids + catalog.topic_view_ids
    tops = [items[:settings.SUMMARY_TOP_N] for items in await tabs(redis_client, views)]
    main, topics = tops[:len(catalog.view_ids)], tops[len(catalog.view_ids):]
    items = {}
    for group in (main, topics):
        for rank in range(settings.SUMMARY_TOP_N):
            for view_items in group:
                if rank < len(view_items) and not is_google_link(view_items[rank]["link"]):
                    items.setdefault(view_items[rank]["link"], view_items[rank])
    return list(items.values())


async def check_topics(client: httpx.AsyncClient, redis_client: aioredis.Redis) -> int:
    """
    Answers, once each, the topic's question about the feed items the refresher left out of it as
    doubtful. Returns how many; raises LLMUnavailable (asked only when there is one to answer).
    """
    raw = await redis_client.get(topic_checks_pending_key())
    questions = get_site().prompts.topic_checks
    pending = [p for p in json.loads(raw) if p["topic"] in questions] if raw else []
    if not pending:
        return 0
    found = await redis_client.mget([topic_check_key(p["topic"], p["title"]) for p in pending])
    todo = [p for p, verdict in zip(pending, found) if verdict is None]
    if not todo:
        return 0
    await check_llm(client)
    for p in todo:
        title = clean_title(p["title"], p.get("source") or "")
        yes = await topic_check(client, questions[p["topic"]], title)
        await redis_client.set(topic_check_key(p["topic"], p["title"]), json.dumps({"yes": yes}), ex=settings.SUMMARY_TTL_SECONDS)
    logger.info("Checked doubtful feed items", checked=len(todo))
    return len(todo)


async def name_subjects(client: httpx.AsyncClient, redis_client: aioredis.Redis) -> int:
    """
    Names the subject of up to SUBJECT_BATCH topic tab headlines that have none yet, top positions
    first. Returns how many; raises LLMUnavailable (asked only when there is one to name).
    """
    topic_tabs = await tabs(redis_client, get_catalog().topic_view_ids)
    items = {}
    for rank in range(max((len(tab) for tab in topic_tabs), default=0)):
        for tab in topic_tabs:
            if rank < len(tab):
                items.setdefault(tab[rank]["link"], tab[rank])
    if not items:
        return 0
    found = await redis_client.mget([subject_key(link) for link in items])
    todo = [item for item, named in zip(items.values(), found) if named is None][:settings.SUBJECT_BATCH]
    if not todo:
        return 0
    await check_llm(client)
    for item in todo:
        name = await subject(client, item["title"])  # "" when it gave none: not asked again, never capped
        await redis_client.set(subject_key(item["link"]), json.dumps({"subject": name}), ex=settings.SUMMARY_TTL_SECONDS)
    logger.info("Named subjects", named=len(todo))
    return len(todo)


_unsent: List[dict] = []  # Summaries the tagger didn't take (down, or still starting): they go with the next ones


async def send_summaries(client: httpx.AsyncClient, summarized: List[tuple]) -> None:
    """
    Gives the tagger new summaries, [(item, summary)], and any it missed before: it pairs headlines whose
    articles' summaries are close for the judge (its /summaries), so the same news worded differently can
    join one story. Those it can't take now wait for the next call.
    """
    _unsent.extend({"title": item["title"], "source": item.get("source"), "summary": text} for item, text in summarized)
    try:
        while _unsent:
            chunk = _unsent[:200]
            response = await client.post(f"{settings.TAGGER_URL}/summaries", json={"items": chunk}, timeout=60.0)
            response.raise_for_status()
            del _unsent[:len(chunk)]
    except httpx.HTTPError as e:
        logger.warning("Summaries not sent to the tagger yet", waiting=len(_unsent), error=str(e) or type(e).__name__)


async def send_tab_summaries(client: httpx.AsyncClient, redis_client: aioredis.Redis) -> None:
    """At start: the tabs' summaries made before, so the tagger can pair them (it skips those it has)."""
    items = await top_items(redis_client)
    if not items:
        return
    found = await redis_client.mget([summary_key(item["link"]) for item in items])
    summarized = []
    for item, raw in zip(items, found):
        text = json.loads(raw).get("text") if raw else None
        if text:
            summarized.append((item, text))
    await send_summaries(client, summarized)


async def judge_stories(client: httpx.AsyncClient, redis_client: aioredis.Redis) -> int:
    """
    Judges the tagger's unsure pairs, most important first, for up to STORY_JUDGE_SECONDS or
    until none are left: with both articles' summaries when they have them, else the headlines.
    Returns how many were judged; raises LLMUnavailable. If the tagger can't be reached, nothing
    is judged this time.
    """
    await send_summaries(client, [])  # Any it missed first: their pairs are judged too
    loop, judged = asyncio.get_running_loop(), Tally()
    started = loop.time()
    while loop.time() - started < settings.STORY_JUDGE_SECONDS:
        try:
            response = await client.get(f"{settings.TAGGER_URL}/story-candidates",
                                        params={"limit": settings.STORY_JUDGE_BATCH}, timeout=15.0)
            response.raise_for_status()
            pairs = response.json()["pairs"]
            if not pairs:
                break
            verdicts = []
            for pair in pairs:
                summaries = await _summaries_of(redis_client, pair.get("link_a"), pair.get("link_b"))
                same = await same_story(client, pair["a"], pair["b"], *summaries)
                verdicts.append({"a": pair["a"], "b": pair["b"], "same": same, "model": settings.SUMMARIZER_MODEL})
                if all(summaries):
                    judged["with_summaries"] += 1
            response = await client.post(f"{settings.TAGGER_URL}/story-verdicts", json={"verdicts": verdicts}, timeout=15.0)
            response.raise_for_status()
        except httpx.HTTPError as e:  # The tagger, not the LLM (that raises LLMUnavailable)
            logger.warning("Story pairs not judged: tagger unavailable", error=str(e) or type(e).__name__)
            break
        for pair, verdict in zip(pairs, verdicts):
            outcome = "same" if verdict["same"] else "different"
            judged[outcome] += 1
            if pair.get("kind") == "summary":  # Paired by their articles' summaries (the tagger's /summaries)
                judged[f"summary_pairs_{outcome}"] += 1
    if judged:
        logger.info("Judged story pairs", **judged)
    return judged["same"] + judged["different"]


async def _summaries_of(redis_client: aioredis.Redis, *links: Optional[str]) -> List[Optional[str]]:
    """The summaries of these links' articles (None for one without, or no link)."""
    known = [link for link in links if link]
    found = dict(zip(known, await redis_client.mget([summary_key(link) for link in known]))) if known else {}
    return [(json.loads(found[link]).get("text") if found.get(link) else None) if link else None for link in links]


async def _unsummarized(redis_client: aioredis.Redis) -> List[tuple]:
    """(item, its read text or None) for the top items without a summary, in top_items' order."""
    items = await top_items(redis_client)
    if not items:
        return []
    links = [item["link"] for item in items]
    # One command: a summary saved (and its text deleted) meanwhile is never seen half done
    found = await redis_client.mget([summary_key(link) for link in links] + [article_text_key(link) for link in links])
    return [(item, read and json.loads(read)) for item, summary, read in zip(items, found[:len(items)], found[len(items):])
            if summary is None]


async def read_ahead(client: httpx.AsyncClient, redis_client: aioredis.Redis) -> int:
    """
    One pass reading the top items' text, LLM or not. Returns how many were read; those that
    can't be are marked, as summaries, and retried later.
    """
    todo = [item["link"] for item, read in await _unsummarized(redis_client) if read is None]
    if not todo:
        return 0
    reads = Tally()
    slots = asyncio.Semaphore(settings.SUMMARY_READ_CONCURRENCY)
    sites = {}  # A site's articles one at a time: the first teaches the next (a bot check, the whole page)

    async def read(link: str) -> None:
        async with sites.setdefault(httpx.URL(link).host, asyncio.Lock()), slots:
            try:
                text, method = await fetch_text(client, redis_client, link)
            except ArticleUnusable as e:
                reads["failed"] += 1
                retry = settings.SUMMARY_FAILED_TTL_SECONDS if e.final else settings.SUMMARY_RETRY_SECONDS
                await redis_client.set(summary_key(link), json.dumps({"failed": str(e)}), ex=retry)
                return
            reads[method] += 1
            await redis_client.set(article_text_key(link), json.dumps({"text": text, "via": method}),
                                   ex=settings.ARTICLE_TEXT_TTL_SECONDS)

    await asyncio.gather(*(read(link) for link in todo))
    read_count = sum(reads.values()) - reads["failed"]
    logger.info("Read articles", read=dict(reads), pending_before=len(todo))
    return read_count


async def summarize_ready(client: httpx.AsyncClient, redis_client: aioredis.Redis) -> int:
    """
    Summarizes up to SUMMARY_BATCH read items, top first. Returns how many were summarized;
    raises LLMUnavailable (asked only when something is ready).
    """
    ready = [(item, read) for item, read in await _unsummarized(redis_client) if read][:settings.SUMMARY_BATCH]
    if not ready:
        return 0
    await check_llm(client)
    done, summarized = 0, []
    for item, read in ready:
        key = summary_key(item["link"])
        try:
            summary = await summarize(client, item["title"], read["text"])
        except LLMUnavailable as e:
            _llm_failures[item["link"]] += 1
            if _llm_failures[item["link"]] < LLM_FAILURES_MAX:
                raise
            logger.warning("Article set aside: the LLM keeps failing on it", link=item["link"], error=str(e))
            del _llm_failures[item["link"]]
            await redis_client.set(key, json.dumps({"failed": "the LLM failed on it"}), ex=settings.SUMMARY_RETRY_SECONDS)
            await redis_client.delete(article_text_key(item["link"]))
            continue
        _llm_failures.pop(item["link"], None)
        if LINK.search(summary):  # Articles can steer the model (prompt injection); a summary never needs a link
            await redis_client.set(key, json.dumps({"failed": "summary contains a link"}), ex=settings.SUMMARY_FAILED_TTL_SECONDS)
        elif UNREADABLE.match(summary) or ABOUT_THE_TEXT.match(summary):  # What was read wasn't the article
            await redis_client.set(key, json.dumps({"failed": "not the article"}), ex=settings.SUMMARY_FAILED_TTL_SECONDS)
        else:
            await redis_client.set(key, json.dumps({"text": summary, "model": settings.SUMMARIZER_MODEL, "via": read["via"]}),
                                   ex=settings.SUMMARY_TTL_SECONDS)
            summarized.append((item, summary))
            done += 1
        await redis_client.delete(article_text_key(item["link"]))
    logger.info("Summarized articles", summarized=done, batch=len(ready))
    await send_summaries(client, summarized)
    return done


async def read_loop(client: httpx.AsyncClient, redis_client: aioredis.Redis) -> None:
    while True:
        try:
            await read_ahead(client, redis_client)
        except Exception as e:
            logger.error("Reading articles failed", error=str(e), exc_info=True)
        await asyncio.sleep(settings.SUMMARY_INTERVAL_SECONDS)


async def summary_loop(client: httpx.AsyncClient, redis_client: aioredis.Redis) -> None:
    available: Optional[bool] = None
    while True:
        done = 0
        try:
            done = await summarize_ready(client, redis_client)
            if not done:  # Summaries come first: only once there are none to make
                done = await check_topics(client, redis_client)
            if not done:
                done = await name_subjects(client, redis_client)
            if not done:
                done = await judge_stories(client, redis_client)  # It may take minutes: articles read meanwhile are next
            if available is False:
                logger.info("LLM server is back")
            available = True
        except LLMUnavailable as e:
            if available is not False:  # Log the change, not every retry
                logger.warning("LLM server unavailable, will retry", error=str(e))
            available = False
        except Exception as e:
            logger.error("Summarizer pass failed", error=str(e), exc_info=True)
        if not done:  # After a batch, subjects or pairs, the next pass at once (the tabs' order of now)
            await asyncio.sleep(settings.SUMMARY_INTERVAL_SECONDS)


async def run() -> None:
    configure_logging(settings.LOG_LEVEL)
    logging.getLogger("trafilatura").setLevel(logging.CRITICAL)  # It logs every page it can't parse
    if not settings.SUMMARIZER_LLM_URL:
        logger.info("SUMMARIZER_LLM_URL is not set, summaries are disabled")
        await asyncio.Event().wait()  # Stay up (restart: unless-stopped) without doing anything
    get_catalog(), get_site()  # A broken config folder stops the summarizer at once, with its error
    redis_client = create_redis_client(socket_timeout=10, retries=3)
    # Articles are other people's servers: public addresses only, but for our own services
    services = [settings.SUMMARIZER_LLM_URL, settings.TAGGER_URL, settings.SUMMARIZER_BROWSER_URL, settings.SUMMARIZER_BROWSER2_URL]
    async with public_client(services, timeout=15.0) as client:
        logger.info("Summarizer started", llm=settings.SUMMARIZER_LLM_URL, model=settings.SUMMARIZER_MODEL,
                    browser=settings.SUMMARIZER_BROWSER_URL or None, browser2=settings.SUMMARIZER_BROWSER2_URL or None)
        await send_tab_summaries(client, redis_client)  # Those made before this start, for the tagger's pairs
        await asyncio.gather(read_loop(client, redis_client), summary_loop(client, redis_client))


if __name__ == "__main__":
    asyncio.run(run())
