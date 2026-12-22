"""
Topic tagger service.

Embeds headlines with bge-small-en-v1.5 (on the Intel NPU via OpenVINO, or the
CPU if no NPU is available) and tags them with a classifier trained on our own
stored headlines.

POST /tag     {"items": [{"title", "source", "link", "label"}]} -> {"tags": [[topic, ...], ...], "model": version}
POST /group   {"items": [{"title", "source"}]} -> {"groups": [story id, ...]}: the same id for headlines
              about the same story, from call to call (see stories.py); stores the unsure pairs
POST /stories {"items": [{"title", "source"}]} -> {"stories": [story id, ...]}: the same, without
              storing unsure pairs, for headlines of any age (the archive's)
GET  /story-moves?after=ID -> {"moves": [{"id", "old", "new", "title"}]}: story changes since ID,
              made by verdicts: a story merged into another (title null), or one headline moved out
GET  /story-candidates?limit=N -> {"pairs": [{"a", "b", "similarity"}]}: pairs grouping was unsure of,
              most important first, for a judge (the summarizer's LLM) to decide
POST /story-verdicts {"verdicts": [{"a", "b", "same", "model"}]}: its decisions, used by every later grouping
POST /summaries {"items": [{"title", "source", "summary"}]} -> {"embedded", "candidates"}: articles' summaries,
              which pair headlines worded apart for the judge
POST /embed   {"items": [{"title", "source"}]} -> {"vectors": [base64 of float16[384], ...]}: each headline's
              story-model fingerprint, for the heatmap service (which then needs no model); nothing is stored
GET  /health  device, model version, stored headline count

Storage: every headline is stored once in SQLite (DATA_DIR/tagger.db) with its
embedding, the label its feed implies (a Sports section -> "sport", a national
news section -> "other", most feeds -> none) and the model's tags. A headline
is embedded only the first time it is seen.

Code: this file (the API, topic tagging, retraining), embedder.py (the models
on the NPU), classifier.py (training and scoring), store.py (the database),
stories.py (story grouping and the judge's pairs).

Training: a logistic regression on the stored embeddings of the newest
TRAIN_MAX_ROWS labelled headlines, plus always data/seed.json's. It is retrained every
RETRAIN_INTERVAL_HOURS; the new classifier replaces the current one only if it
scores at least as well on the hand-labelled evaluation set (data/eval.json),
which is never trained on.
"""

import asyncio
import base64
import ctypes
import json
import logging
import os
import pickle
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from typing import List, Optional

import numpy as np
from fastapi import FastAPI
from pydantic import BaseModel

from classifier import OTHER, TOPICS, Classifier, evaluate, label_scores, train
from embedder import SUMMARY_TOKENS, Embedder
from stories import StoryGrouping
from store import clean_title, connect, from_blobs, to_blob

logger = logging.getLogger("tagger")

MODEL_DIR = Path(os.environ.get("MODEL_DIR", "/models/bge-small-en-v1.5"))
# Story grouping needs embeddings that tell stories apart: the topic model is fine-tuned to
# put every football story together. multilingual-e5-small also matches across languages.
STORY_MODEL_DIR = Path(os.environ.get("STORY_MODEL_DIR", "/models/multilingual-e5-small"))
DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
DEVICE = os.environ.get("TAGGER_DEVICE", "NPU")
# Weekly: every daily attempt from Nov 12 to Dec 22, 2026 scored below the classifier it was to replace (0.65-0.67
# against 0.714), at 1-2 minutes of 8 CPUs each
RETRAIN_INTERVAL_HOURS = float(os.environ.get("RETRAIN_INTERVAL_HOURS", "168"))
# Retraining uses the newest labelled headlines only (plus the seed, see Tagger.training_rows): ~5,500
# arrive a day, and all of them would outgrow the container's memory. 100,000 (~2-3 weeks) take
# ~150 MB while it retrains, ~45 s on 8 CPUs. A larger window wasn't shown to help (a small model on
# 384 numbers; older news can weigh it towards last quarter's), so revisit it with a current eval set.
TRAIN_MAX_ROWS = int(os.environ.get("TRAIN_MAX_ROWS", "100000"))
# Headlines first seen longer ago are dropped (but the seed's). Grouping looks back 3 days, verdicts
# last 30, and training takes the newest 100,000 labelled ones (~18 days); a headline seen again later
# is stored afresh. Without it the database grows ~25 MB a day (653 MB after 27 days).
RETENTION_DAYS = float(os.environ.get("RETENTION_DAYS", "35"))
BUNDLED = Path(__file__).parent / "data"


class Tagger(StoryGrouping):
    """
    All database and embedding work runs on one worker thread (one SQLite
    connection, one NPU request at a time); retraining runs on another thread
    with its own read-only connection and swaps the classifier when done.
    """

    def __init__(self, embedder: Embedder, data_dir: Path, story_embedder: Optional[Embedder] = None,
                 summary_embedder: Optional[Embedder] = None) -> None:
        self.embedder = embedder
        self.story_embedder = story_embedder
        self.summary_embedder = summary_embedder  # The story model, for longer texts (articles' summaries)
        self.db_path = data_dir / "tagger.db"
        self.model_path = data_dir / "classifier.pkl"
        self.db = connect(self.db_path)
        eval_rows = json.loads((BUNDLED / "eval.json").read_text())
        self.eval_titles = {row["title"] for row in eval_rows}
        self.seed_titles = {row["title"] for row in json.loads((BUNDLED / "seed.json").read_text())}
        self.eval_X = embedder.embed([row["title"] for row in eval_rows])
        self.eval_gold = [row["tags"] for row in eval_rows]
        self.classifier: Optional[Classifier] = None

    def start(self) -> None:
        """
        Stores the seed headlines (embedding any not stored yet), cuts stories that last too long,
        gives grouped headlines without a story one (a database from before stories) and loads or
        trains the classifier.
        """
        seed = json.loads((BUNDLED / "seed.json").read_text())
        self._store([(row["title"], None, None, row["label"]) for row in seed])
        started = time.monotonic()
        split = self.split_long_stories()
        if split:
            logger.info("Moved %d headlines out of stories that lasted too long", split)
        assigned = self.assign_all()
        if assigned:
            logger.info("Gave %d headlines their stories in %.0fs", assigned, time.monotonic() - started)
        try:
            self.classifier = pickle.loads(self.model_path.read_bytes())
            logger.info("Loaded classifier %s", self.classifier.version)
        except Exception as e:  # Missing, or saved by an incompatible scikit-learn
            logger.info("No usable saved classifier (%s), training one", e)
            self.retrain(force=True)

    def _store(self, items) -> None:
        """Inserts headlines not stored yet; upgrades a stored label from none/"other" to a topic."""
        titles = list(dict.fromkeys(title for title, *_ in items))
        stored = set()
        for start in range(0, len(titles), 500):
            chunk = titles[start:start + 500]
            stored.update(row[0] for row in self.db.execute(
                f"SELECT title FROM headlines WHERE title IN ({','.join('?' * len(chunk))})", chunk))
        new = {title: rest for title, *rest in items if title not in stored}
        if new:
            vectors = self.embedder.embed(list(new))
            now = time.time()
            self.db.executemany(
                "INSERT INTO headlines (title, source, link, label, embedding, first_seen) VALUES (?, ?, ?, ?, ?, ?)",
                [(title, source, link, label, to_blob(v), now) for (title, (source, link, label)), v in zip(new.items(), vectors)],
            )
        self.db.executemany(
            "UPDATE headlines SET label = ? WHERE title = ? AND (label IS NULL OR label = ?)",
            [(label, title, OTHER) for title, _, _, label in items if title in stored and label in TOPICS],
        )
        self.db.commit()

    def tag(self, items: List["Item"]) -> List[List[str]]:
        titles = [clean_title(item.title, item.source) for item in items]
        self._store([(t, item.source, item.link, item.label) for t, item in zip(titles, items)])
        classifier = self.classifier
        rows = {}
        for start in range(0, len(titles), 500):
            chunk = list(dict.fromkeys(titles[start:start + 500]))
            for title, tags, model, blob in self.db.execute(
                f"SELECT title, tags, model, embedding FROM headlines WHERE title IN ({','.join('?' * len(chunk))})", chunk,
            ):
                rows[title] = (tags, model, blob)
        # Tag anything not tagged by the current classifier yet (new, or tagged before a retrain)
        untagged = [title for title, (_, model, _) in rows.items() if model != classifier.version]
        if untagged:
            predicted = classifier.predict(from_blobs([rows[t][2] for t in untagged]))
            self.db.executemany(
                "UPDATE headlines SET tags = ?, model = ? WHERE title = ?",
                [(json.dumps(tags), classifier.version, t) for t, tags in zip(untagged, predicted)],
            )
            self.db.commit()
            for title, tags in zip(untagged, predicted):
                rows[title] = (json.dumps(tags), classifier.version, None)
        return [json.loads(rows[title][0]) for title in titles]


    def embed(self, items: List["Item"]) -> List[str]:
        """
        Each headline's story-model fingerprint, as grouping makes it, of length 1: base64 of little-endian
        float16[384]. A stored headline's is reused, or kept once made, so each is embedded once (the model is
        compiled for summaries' length: ~84 headlines/s on the NPU). No headline is added: tagging stores
        them, with their feed's label.
        """
        titles = [clean_title(item.title, item.source) for item in items]
        if not titles:
            return []
        unique = list(dict.fromkeys(titles))
        vectors = {}
        for start in range(0, len(unique), 500):
            chunk = unique[start:start + 500]
            for title, blob in self.db.execute(
                f"SELECT title, story_embedding FROM headlines WHERE title IN ({','.join('?' * len(chunk))}) "
                "AND story_embedding IS NOT NULL", chunk,
            ):
                vectors[title] = np.frombuffer(blob, dtype=np.float16).astype(np.float32)
        missing = [title for title in unique if title not in vectors]
        if missing:
            vectors.update(zip(missing, self.story_embedder.embed(missing)))
            self.db.executemany("UPDATE headlines SET story_embedding = ? WHERE title = ? AND story_embedding IS NULL",
                                [(to_blob(vectors[t]), t) for t in missing])
            self.db.commit()
        X = np.stack([vectors[t] for t in titles])
        X = X / np.maximum(np.linalg.norm(X, axis=1, keepdims=True), 1e-9)
        return [base64.b64encode(v.astype("<f2").tobytes()).decode() for v in X]

    def label_scores(self, items: List["Item"]) -> List[Optional[float]]:
        """
        For each item labelled with a topic, the classifier's probability of that topic (None for
        "other" or no label): low when its feed misfiled it (a cricket feature in a Technology
        section). The items must be stored already (tag() does it).
        """
        classes = set(self.classifier.topic_model.classes_)
        wanted = {clean_title(item.title, item.source): item.label for item in items if item.label in TOPICS and item.label in classes}
        scored = {}
        titles = list(wanted)
        for start in range(0, len(titles), 500):
            chunk = titles[start:start + 500]
            rows = self.db.execute(f"SELECT title, embedding FROM headlines WHERE title IN ({','.join('?' * len(chunk))})", chunk).fetchall()
            if rows:
                scores = label_scores(self.classifier, from_blobs([blob for _, blob in rows]), [wanted[t] for t, _ in rows])
                scored.update((title, round(score, 4)) for (title, _), score in zip(rows, scores))
        return [scored.get(clean_title(item.title, item.source)) if item.label in TOPICS else None for item in items]

    def training_rows(self, db: sqlite3.Connection):
        """
        The newest TRAIN_MAX_ROWS labelled headlines, plus every seed headline that has aged out of them,
        never the evaluation set's: (float32 embeddings, labels). The seed holds most of the few nature
        and uplifting examples; measured on Oct 27's data, a window without it scored macro F1 0.598
        instead of 0.618. Embeddings are copied straight into one array, so the rows aren't held twice.
        """
        X = np.empty((TRAIN_MAX_ROWS + len(self.seed_titles), 384), dtype=np.float32)
        labels: List[str] = []
        seed_seen = set()

        def add(rows):
            for title, label, blob in rows:
                if title not in self.eval_titles:
                    X[len(labels)] = np.frombuffer(blob, dtype=np.float16)
                    labels.append(label)
                    if title in self.seed_titles:
                        seed_seen.add(title)

        add(db.execute("SELECT title, label, embedding FROM headlines WHERE label IS NOT NULL "
                       "ORDER BY first_seen DESC LIMIT ?", (TRAIN_MAX_ROWS,)))
        aged_out = sorted(self.seed_titles - seed_seen)
        for start in range(0, len(aged_out), 500):
            chunk = aged_out[start:start + 500]
            add(db.execute(f"SELECT title, label, embedding FROM headlines WHERE label IS NOT NULL "
                           f"AND title IN ({','.join('?' * len(chunk))})", chunk))
        return X[:len(labels)], labels

    def retrain(self, force: bool = False) -> None:
        db = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        try:
            X, labels = self.training_rows(db)
        finally:
            db.close()
        candidate = train(X, labels)
        new_score = evaluate(candidate, self.eval_X, self.eval_gold)
        current = self.classifier
        current_score = evaluate(current, self.eval_X, self.eval_gold) if current else None
        if force or current is None or new_score["macro_f1"] >= current_score["macro_f1"]:
            tmp = self.model_path.with_suffix(".tmp")
            tmp.write_bytes(pickle.dumps(candidate))
            tmp.replace(self.model_path)
            self.classifier = candidate
            logger.info("Using classifier %s: %s (previous: %s)", candidate.version, new_score, current_score)
        else:
            logger.warning("Kept classifier %s: %s; candidate %s scored %s",
                           current.version, current_score, candidate.version, new_score)

    def prune(self, now: float) -> int:
        """
        Drops the headlines first seen more than RETENTION_DAYS ago, but the seed's, and the story changes logged
        before then (the archive applies them within minutes), but the last, whose id mustn't be given again.
        Returns how many headlines.
        """
        seed = sorted(self.seed_titles)
        marks = ",".join("?" * len(seed))
        deleted = self.db.execute(f"DELETE FROM headlines WHERE first_seen < ? AND title NOT IN ({marks})",
                                  [now - RETENTION_DAYS * 86400, *seed]).rowcount
        self.db.execute("DELETE FROM story_moves WHERE moved < ? AND id < (SELECT MAX(id) FROM story_moves)",
                        (now - RETENTION_DAYS * 86400,))
        self.db.commit()
        return deleted

    def stats(self) -> dict:
        count = self.db.execute("SELECT COUNT(*) FROM headlines").fetchone()[0]
        story_device = self.story_embedder.device if self.story_embedder else None
        return {"device": self.embedder.device, "story_device": story_device, "model": self.classifier.version,
                "headlines": count}


class Item(BaseModel):
    title: str
    source: Optional[str] = None
    link: Optional[str] = None
    label: Optional[str] = None


class TagRequest(BaseModel):
    items: List[Item]


class Verdict(BaseModel):
    a: str
    b: str
    same: bool
    model: Optional[str] = None


class VerdictRequest(BaseModel):
    verdicts: List[Verdict]


class SummaryItem(BaseModel):
    title: str
    source: Optional[str] = None
    summary: str


class SummaryRequest(BaseModel):
    items: List[SummaryItem]


_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tagger")


async def on_worker(fn, *args):
    return await asyncio.get_running_loop().run_in_executor(_worker, fn, *args)


def retrain_due(tagger: Tagger) -> float:
    """
    When the next retraining is due: RETRAIN_INTERVAL_HOURS after the last attempt, kept or not
    (last_retrain), or after the saved classifier if that's newer. Counted from files, so a restart
    neither postpones it nor, after a rejected attempt left the classifier old, retrains at once.
    """
    marker = tagger.model_path.with_name("last_retrain")
    last = max(path.stat().st_mtime for path in (tagger.model_path, marker) if path.exists())
    return last + RETRAIN_INTERVAL_HOURS * 3600


async def retrain_periodically(tagger: Tagger) -> None:
    while True:
        await asyncio.sleep(max(0.0, retrain_due(tagger) - time.time()))
        tagger.model_path.with_name("last_retrain").touch()  # Also after a rejected or failed attempt: wait a full interval
        try:
            await asyncio.to_thread(tagger.retrain)
        except Exception:
            logger.exception("Retraining failed, keeping the current classifier")


async def prune_daily(tagger: Tagger) -> None:
    while True:
        try:
            logger.info("Dropped %d headlines older than %g days", await on_worker(tagger.prune, time.time()), RETENTION_DAYS)
        except Exception:
            logger.exception("Old headlines not dropped")
        await asyncio.sleep(86400)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    started = time.monotonic()

    def setup():
        # One compile of the story model, at summaries' length, for headlines too: a second at 48 tokens took
        # ~260 MB more of NPU memory. Headlines come out the same (a few long ones are no longer cut), 3.7x slower.
        story = Embedder(STORY_MODEL_DIR, DEVICE, DATA_DIR / "ov_cache", pooling="mean", prefix="query: ", max_tokens=SUMMARY_TOKENS)
        tagger = Tagger(Embedder(MODEL_DIR, DEVICE, DATA_DIR / "ov_cache"), DATA_DIR, story, story)
        tagger.start()
        # The first NPU compile and the training leave ~0.7 GB of freed heap; give it back
        ctypes.CDLL("libc.so.6").malloc_trim(0)
        return tagger

    app.state.tagger = await on_worker(setup)  # The SQLite connection belongs to the worker thread
    logger.info("Tagger ready in %.0fs: %s", time.monotonic() - started, await on_worker(app.state.tagger.stats))
    upkeep = [asyncio.create_task(retrain_periodically(app.state.tagger)), asyncio.create_task(prune_daily(app.state.tagger))]
    yield
    for task in upkeep:
        task.cancel()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.post("/tag")
async def tag(request: TagRequest):
    tagger = app.state.tagger
    tags = await on_worker(tagger.tag, request.items)
    scores = await on_worker(tagger.label_scores, request.items)
    return {"tags": tags, "scores": scores, "model": tagger.classifier.version}


@app.post("/group")
async def group(request: TagRequest):
    return {"groups": await on_worker(app.state.tagger.group, request.items)}


@app.post("/stories")
async def stories(request: TagRequest):
    return {"stories": await on_worker(app.state.tagger.stories, request.items)}


@app.get("/story-moves")
async def story_moves(after: int = 0, limit: int = 1000):
    return {"moves": await on_worker(app.state.tagger.story_moves, after, max(1, min(limit, 5000)))}


@app.get("/story-candidates")
async def story_candidates(limit: int = 20):
    return {"pairs": await on_worker(app.state.tagger.story_candidates, max(1, min(limit, 200)))}


@app.post("/story-verdicts")
async def story_verdicts(request: VerdictRequest):
    return {"stored": await on_worker(app.state.tagger.store_verdicts, request.verdicts)}


@app.post("/summaries")
async def summaries(request: SummaryRequest):
    result = await on_worker(app.state.tagger.add_summaries, request.items)
    if result["embedded"]:
        logger.info("Summaries embedded: %d, pairs for the judge: %d", result["embedded"], result["candidates"])
    return result


@app.post("/embed")
async def embed(request: TagRequest):
    return {"vectors": await on_worker(app.state.tagger.embed, request.items)}


@app.get("/health")
async def health():
    return {"status": "ok", **await on_worker(app.state.tagger.stats)}
