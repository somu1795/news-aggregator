"""
The archive's search index: built every ARCHIVE_INDEX_SECONDS by the refresher, into a
file next to the archive (INDEX_NAME), which every app worker maps into memory. A
search of older headlines (services/archive_search.py) then finds its matches without
asking SQLite, and the workers share one copy of the index (the system's file cache).

The file holds, for every word of the archive's titles, sources and summaries, and for
every 1-3 letter prefix of them: the headlines that have it, and those that have it in
their title, as compressed bitmaps of their ids (roaring bitmaps, whose AND and OR work
on whole blocks with AVX2). Plus each headline's story, and each story's headlines,
newest first. Words come from SQLite's own full-text index (fts5vocab), so they are
split and folded exactly as SQLite does it.

The refresher writes a new file and renames it over the old one (write()); a worker
checks for a new one every CHECK_SECONDS and maps it (load()), while searches already
running finish on the old one. A bitmap is read from the file when a search needs it
(~1 µs); a worker keeps only the word list in its own memory. Until there is a file,
searches use SQLite alone.
"""

import asyncio
import bisect
import json
import logging
import mmap
import os
import sqlite3
import struct
import sys
import threading
import time
from array import array
from typing import Dict, List, Optional, Tuple

from pyroaring import BitMap

from config import settings

logger = logging.getLogger(__name__)

INDEX_NAME = "search-index.bin"  # Next to ARCHIVE_PATH
MAGIC = b"NAINDEX1"
PREFIX_LETTERS = 3  # Prefixes up to this long are stored; a longer one unions its few words
CHECK_SECONDS = 10
EMPTY = BitMap()


def index_path() -> str:
    return os.path.join(os.path.dirname(settings.ARCHIVE_PATH), INDEX_NAME)


# --- Writing (the refresher, in a process of its own: write_apart) ---

async def write_apart() -> Dict:
    """
    write(), in a process of its own (this module's main), so its memory is given back when it ends, and if memory
    runs out the build is lost, not the refresher. Raises RuntimeError with its last line if it fails.
    """
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "services.archive_index", cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        env={**os.environ, "ARCHIVE_PATH": settings.ARCHIVE_PATH}, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await process.communicate()
    except BaseException:  # The refresh was cut off: never leave the build running
        process.kill()
        await process.wait()
        raise
    if process.returncode != 0:
        raise RuntimeError((err.decode(errors="replace").strip().splitlines() or [f"exit code {process.returncode}"])[-1])
    return json.loads(out)


def write() -> Dict:
    """Builds the index from the archive and puts it in place of the previous one; returns what it measured."""
    started = time.monotonic()
    db = sqlite3.connect(f"file:{settings.ARCHIVE_PATH}?mode=ro", uri=True)
    try:
        sections, headlines, words = _build(db)
    finally:
        db.close()
    path = index_path()
    try:
        with open(path + ".tmp", "wb") as f:
            size = _write_sections(f, sections, {"headlines": headlines})
        os.replace(path + ".tmp", path)
    except BaseException:
        if os.path.exists(path + ".tmp"):  # A disk filled up midway: don't leave 20 MB behind
            os.remove(path + ".tmp")
        raise
    return {"headlines": headlines, "words": words, "mb": round(size / 2**20, 1), "seconds": round(time.monotonic() - started, 2)}


class _Bitmaps:
    """Bitmaps, serialized one after another as they come, and where each starts (one more offset: the end)."""

    def __init__(self) -> None:
        self.data, self.at = bytearray(), array("Q", [0])

    def add(self, bitmap: BitMap) -> None:
        if bitmap:
            self.data += bitmap.serialize()
        self.at.append(len(self.data))


def _build(db: sqlite3.Connection):
    """
    The file's sections, and how many headlines and words it has. Built a word at a time, as SQLite
    reads them: holding every word's bitmaps until the end took over twice the memory (460 MB at 467,000
    headlines, Dec 2026), and the index grows with the archive.
    """
    words: List[str] = []
    counts = array("Q")
    sets = {name: _Bitmaps() for name in ("word_all", "word_title", "prefix_all", "prefix_title")}
    prefixes: Dict[str, Tuple[BitMap, BitMap]] = {}
    db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS temp.words USING fts5vocab(main, items_search, 'instance')")
    for word, docs, titles in db.execute(  # In word order
            "SELECT term, group_concat(doc), group_concat(CASE WHEN col = 'title' THEN doc END) FROM temp.words GROUP BY term"):
        anywhere, in_title = _bitmap_of(docs), _bitmap_of(titles)
        words.append(word)
        counts.append(len(anywhere))
        sets["word_all"].add(anywhere)
        sets["word_title"].add(in_title)
        for n in range(1, min(PREFIX_LETTERS, len(word)) + 1):
            of_prefix = prefixes.setdefault(word[:n], (BitMap(), BitMap()))
            of_prefix[0].update(anywhere)
            of_prefix[1].update(in_title)
    names = sorted(prefixes)
    for prefix in names:
        anywhere, in_title = prefixes.pop(prefix)
        sets["prefix_all"].add(anywhere)
        sets["prefix_title"].add(in_title)
    headlines, story, keys, starts, members = _stories(db)
    sections = {
        "words": "\n".join(words).encode(),
        "counts": counts.tobytes(),
        "prefixes": "\n".join(names).encode(),
        "story": story.tobytes(),
        "story_keys": keys.tobytes(),
        "story_starts": starts.tobytes(),
        "story_members": members.tobytes(),
    }
    for name, bitmaps in sets.items():
        sections[name], sections[name + "_at"] = bitmaps.data, bitmaps.at.tobytes()
    return sections, headlines, len(words)


def _bitmap_of(ids: Optional[str]) -> BitMap:
    """The headline ids of a comma-separated list (SQLite's group_concat; None: no ids)."""
    return BitMap(array("I", map(int, ids.split(",")))) if ids else BitMap()


def _stories(db: sqlite3.Connection):
    """How many headlines there are; each one's story by its id (0: none); and every story, where its headlines start, and those, newest first."""
    headlines = 0
    max_id = db.execute("SELECT max(id) FROM items").fetchone()[0] or 0
    story = array("q", bytes(8 * (max_id + 1)))
    keys, starts, members = array("q"), array("Q"), array("Q")
    for headline, its_story in db.execute("SELECT id, story FROM items ORDER BY story, coalesce(published, first_seen) DESC, id"):
        headlines += 1
        if its_story is None:
            continue
        story[headline] = its_story
        if not keys or keys[-1] != its_story:
            keys.append(its_story)
            starts.append(len(members))
        members.append(headline)
    starts.append(len(members))
    return headlines, story, keys, starts, members


def _write_sections(f, sections: Dict[str, bytes], meta: Dict) -> int:
    """
    MAGIC, the length of a JSON header, the header (each section's offset and length), the
    sections 8-byte aligned, then MAGIC reversed: a file that doesn't end with it was cut short.
    """
    places, offset = {}, 0
    for name, data in sections.items():
        places[name] = [offset, len(data)]
        offset += (len(data) + 7) // 8 * 8
    header = json.dumps({**meta, "sections": places}).encode()
    start = (len(MAGIC) + 4 + len(header) + 7) // 8 * 8
    f.write(MAGIC + struct.pack("<I", len(header)) + header + b"\0" * (start - len(MAGIC) - 4 - len(header)))
    for data in sections.values():
        f.write(data + b"\0" * ((len(data) + 7) // 8 * 8 - len(data)))
    f.write(MAGIC[::-1])  # Last: a file that ends without it was cut short
    return start + offset + 8  # The end marker


# --- Reading (the app's workers) ---

class Index:
    """One index file, mapped into memory: read-only, so a search needs no lock."""

    def __init__(self, path: str) -> None:
        with open(path, "rb") as f:
            self._map = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
        view = memoryview(self._map)
        if bytes(view[:len(MAGIC)]) != MAGIC:
            raise ValueError("not a search index file")
        length = struct.unpack("<I", view[len(MAGIC):len(MAGIC) + 4])[0]
        meta = json.loads(bytes(view[len(MAGIC) + 4:len(MAGIC) + 4 + length]))
        start = (len(MAGIC) + 4 + length + 7) // 8 * 8
        end = start + sum((size + 7) // 8 * 8 for _, size in meta["sections"].values())
        if len(view) != end + 8 or bytes(view[end:]) != MAGIC[::-1]:
            raise ValueError("search index file cut short or damaged")

        def section(name, fmt=None):
            offset, size = meta["sections"][name]
            part = view[start + offset:start + offset + size]
            return part.cast(fmt) if fmt else part
        words = bytes(section("words")).decode()
        self.words = words.split("\n") if words else []
        self.position = {w: i for i, w in enumerate(self.words)}
        self.counts = section("counts", "Q")
        prefixes = bytes(section("prefixes")).decode()
        self.prefixes = {p: i for i, p in enumerate(prefixes.split("\n"))} if prefixes else {}
        self._sets = {name: (section(name), section(name + "_at", "Q"))
                      for name in ("word_all", "word_title", "prefix_all", "prefix_title")}
        self._story = section("story", "q")
        self._story_keys = section("story_keys", "q")
        self._story_starts = section("story_starts", "Q")
        self._story_members = section("story_members", "Q")
        self.headlines = meta["headlines"]

    def _bitmap(self, name: str, i: int) -> BitMap:
        data, at = self._sets[name]
        return BitMap.deserialize(data[at[i]:at[i + 1]]) if at[i + 1] > at[i] else EMPTY

    def prefix(self, start: str) -> Tuple[BitMap, BitMap]:
        """The headlines with a word starting with `start`: anywhere, and in their title."""
        if len(start) <= PREFIX_LETTERS:
            i = self.prefixes.get(start)
            return (EMPTY, EMPTY) if i is None else (self._bitmap("prefix_all", i), self._bitmap("prefix_title", i))
        lo = bisect.bisect_left(self.words, start)
        hi = bisect.bisect_left(self.words, start[:-1] + chr(ord(start[-1]) + 1), lo)
        return (BitMap.union(EMPTY, *[self._bitmap("word_all", i) for i in range(lo, hi)]),
                BitMap.union(EMPTY, *[self._bitmap("word_title", i) for i in range(lo, hi)]))

    def word(self, word: str) -> Tuple[BitMap, BitMap]:
        """The headlines with exactly this word: anywhere, and in their title."""
        i = self.position.get(word)
        return (EMPTY, EMPTY) if i is None else (self._bitmap("word_all", i), self._bitmap("word_title", i))

    def known(self, words) -> Optional[str]:
        """Of these words, the one the most headlines have (ties: the first in order), if any is known."""
        found = [(-self.counts[self.position[w]], w) for w in words if w in self.position]
        return min(found)[1] if found else None

    def story_of(self, headline: int) -> int:
        """Its story; 0 for none (or a headline newer than the index)."""
        return self._story[headline] if headline < len(self._story) else 0

    def members(self, story: int) -> List[int]:
        """The story's headlines, newest first."""
        k = bisect.bisect_left(self._story_keys, story)
        if k == len(self._story_keys) or self._story_keys[k] != story:
            return []
        return list(self._story_members[self._story_starts[k]:self._story_starts[k + 1]])


_index: Optional[Index] = None
_started = False


def current() -> Optional[Index]:
    """The index this worker has mapped, or None before there is one."""
    return _index


def load() -> Index:
    """Maps the index file now and makes it the current one."""
    global _index
    _index = Index(index_path())
    return _index


def start() -> None:
    """Maps the index file in a background thread, and again whenever the refresher has written a new one."""
    global _started
    if _started or not settings.ARCHIVE_PATH:
        return
    _started = True

    def keep_loaded():
        loaded = None
        while True:
            try:
                st = os.stat(index_path())
                if (st.st_ino, st.st_mtime_ns) != loaded:
                    loaded = (st.st_ino, st.st_mtime_ns)  # Tried once: a broken file waits for the next one
                    index = load()
                    logger.info("Archive search index loaded: %d headlines, %d words", index.headlines, len(index.words))
            except FileNotFoundError:
                pass  # Not written yet: searches use SQLite
            except Exception as e:  # Searches keep the index they had, or SQLite
                logger.warning("Archive search index not loaded: %s", e)
            time.sleep(CHECK_SECONDS)

    threading.Thread(target=keep_loaded, name="archive-index", daemon=True).start()


if __name__ == "__main__":
    with open("/proc/self/oom_score_adj", "w") as f:  # If the container runs out of memory, this goes first, not the refresher
        f.write("1000")
    print(json.dumps(write()))
