"""
The summarizer's LLM: an Ollama server (SUMMARIZER_LLM_URL) asked, with the
prompts of prompts.yaml, for an article's summary, whether two headlines are
the same story, what a headline is about, or whether it is about a topic.
"""

import re
from typing import Optional

import httpx

from config import settings
from site_config import get_site


SUBJECT_MAX_WORDS = 6  # The prompt asks for 1-3; a longer answer is a sentence, not a name


class LLMUnavailable(Exception):
    pass


async def check_llm(client: httpx.AsyncClient) -> None:
    """Raises LLMUnavailable unless the LLM server answers, so nothing is fetched for nothing."""
    try:
        response = await client.get(f"{settings.SUMMARIZER_LLM_URL}/api/tags", timeout=httpx.Timeout(10.0, connect=5.0))
        response.raise_for_status()
    except httpx.HTTPError as e:
        raise LLMUnavailable(str(e) or type(e).__name__)


async def _chat(client: httpx.AsyncClient, system: str, user: str, max_tokens: int, temperature: float = 0) -> str:
    """The model's answer, without any thinking. Raises LLMUnavailable."""
    try:
        response = await client.post(
            f"{settings.SUMMARIZER_LLM_URL}/api/chat",
            json={
                "model": settings.SUMMARIZER_MODEL,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                "stream": False,
                "think": False,
                "keep_alive": "2m",  # Frees the GPU soon after a batch
                # The same context size for every question: another one makes Ollama reload the model (~7 s)
                "options": {"temperature": temperature, "num_ctx": 4096, "num_predict": max_tokens},
            },
            timeout=httpx.Timeout(settings.SUMMARY_LLM_TIMEOUT, connect=5.0),
        )
        response.raise_for_status()
    except httpx.HTTPError as e:
        raise LLMUnavailable(str(e) or type(e).__name__) from e
    return re.sub(r"<think>.*?</think>", "", response.json()["message"]["content"], flags=re.S).strip()


async def summarize(client: httpx.AsyncClient, title: str, text: str) -> str:
    summary = await _chat(client, get_site().prompts.summary, f"Headline: {title}\n\nArticle:\n{text}", max_tokens=200, temperature=0.2)
    if not summary:
        raise LLMUnavailable("empty response")
    return summary


async def same_story(client: httpx.AsyncClient, a: str, b: str, summary_a: Optional[str] = None, summary_b: Optional[str] = None) -> bool:
    """
    The LLM's verdict on two headlines: the same story or not (anything but a yes counts as not). With both
    articles' summaries it reads them too, and finds the same news worded differently.
    """
    prompts = get_site().prompts
    if summary_a and summary_b:
        system, question = prompts.same_story_articles, f"Article 1: {a}\nSummary: {summary_a}\n\nArticle 2: {b}\nSummary: {summary_b}"
    else:
        system, question = prompts.same_story, f"Headline 1: {a}\nHeadline 2: {b}"
    return _is_yes(await _chat(client, system, question, max_tokens=3))


async def subject(client: httpx.AsyncClient, title: str) -> str:
    """What the headline is about, in a few words ("GTA 6"); "" if the answer is more than a name."""
    name = (await _chat(client, get_site().prompts.subject, f"Headline: {title}", max_tokens=16)).strip("\"'.")
    return name if 0 < len(name.split()) <= SUBJECT_MAX_WORDS else ""


async def topic_check(client: httpx.AsyncClient, question: str, title: str) -> bool:
    """The LLM's answer to a topic's yes/no question (prompts.yaml topic_checks) about a headline."""
    return _is_yes(await _chat(client, question, f"Headline: {title}", max_tokens=3))


def _is_yes(answer: str) -> bool:
    return answer.lower().startswith("yes")
