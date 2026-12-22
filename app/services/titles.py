"""Headline titles."""


def clean_title(title: str, source: str) -> str:
    """The title without the " - Publisher" Google News appends (the page drops it too: static/retro.js cleanTitle)."""
    suffix = f" - {source}"
    return title[:-len(suffix)] if source and len(title) > len(suffix) and title.endswith(suffix) else title
