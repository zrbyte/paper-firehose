"""
Rank command: compute and write rank scores into papers.db (``rank_score``).

What it does
------------

- Read per-topic ranking config (query, model).
- Fetch entries with ``status='filtered'`` for the topic(s).
- Compute cosine similarity (Sentence-Transformers) between the query and the
  title, and between the query and the title followed by the paper's abstract
  (the fetched ``abstract`` when there is one, else the feed's ``summary``).
  The entry's score is the HIGHER of the two, so the abstract can only lift a
  paper, never push it down. A title that names the topic keeps its score; a
  paper whose title does not name the topic but whose abstract does is lifted.
  Set ``ranking.title_only: true`` (or ``defaults.ranking_title_only: true``)
  to rank on the title alone, as earlier versions did.
- Titles and abstracts are read as plain text: tags (``<i>``, ``<sub>``,
  MathML) become spaces and entities are decoded. Earlier versions gave the
  model the title's raw markup.
- Write scores to ``rank_score`` (no status change).

Why the higher of the two and not the title + abstract alone: a short query
against a long text gives lower numbers than against a title, so a title that
names the topic would lose part of its score in the longer text. Measured on
two real topics against blind human judgements made with the abstracts: the
chance that a wanted paper scores above an unwanted one rose from 0.87 to
0.92 and from 0.52 to 0.70; papers whose title did not name the topic moved
from the 24th to the 56th percentile. Scores only go up, so more papers pass
a threshold that was set on title scores.

Notes
-----

- If Sentence-Transformers is unavailable or model download fails, the command logs
  and skips scoring without raising.
"""

from __future__ import annotations

# Set before any heavy imports to silence HF tokenizers warning.
import os as _os
_os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")

import logging
from typing import Optional, List, Dict, Any
import unicodedata
import re
import html as htmllib

from ..core.config import ConfigManager
from ..core.database import DatabaseManager
from ..core.command_utils import resolve_topics
from ..core.text_utils import (
    strip_accents, normalize_name, parse_name_parts, names_match, clean_abstract_for_db,
)
from ..core.model_manager import ensure_local_model
from ..processors.st_ranker import STRanker

logger = logging.getLogger(__name__)


# A summary or abstract shorter than this (after cleaning) is not used for
# ranking: such a text is usually a stub ("No abstract available", a journal
# and volume line, a single sentence of a table of contents), and comparing
# the query with it says little more than the title does.
MIN_BODY_CHARS = 100

# HTML tags are replaced by a space before the text is cleaned, so that
# "<p>first</p><p>second</p>" does not become "firstsecond".
_TAG_RE = re.compile(r"<[^>]+>")


def _build_entry_text(entry: Dict[str, Any]) -> str:
    """Return the entry's title as plain text: the text every entry is ranked on.

    Feeds put markup into titles (``<i>``, ``<sub>``, whole MathML formulas)
    and entities (``&amp;``); the model should read the words, not the tags.
    Tags become spaces, entities are decoded, whitespace is collapsed. (Not
    ``clean_abstract_for_db``: it also drops a leading word "Abstract", which
    can begin a real title.)
    """
    title = entry.get("title")
    if not isinstance(title, str):
        return ""
    return re.sub(r"\s+", " ", htmllib.unescape(_TAG_RE.sub(" ", title))).strip()


def _entry_body(entry: Dict[str, Any]) -> str:
    """Return the longer text the rank stage reads besides the title.

    The fetched ``abstract`` when there is one, else the feed's ``summary``;
    an empty string when neither is at least ``MIN_BODY_CHARS`` long once
    tags, entities and the arXiv announcement header are removed.

    When the stage runs right after ``filter`` (the usual order: filter, rank,
    abstracts), ``abstract`` is still empty and the feed's summary is used.
    That matters: ``abstracts`` fetches an abstract only for entries already at
    or above the rank threshold, so the summary is the only text that can lift
    an entry over the threshold. Running ``rank`` again after ``abstracts``
    re-scores the same entries with the fetched abstract.
    """
    for field in ("abstract", "summary"):
        raw = entry.get(field)
        if not isinstance(raw, str) or not raw.strip():
            continue
        text = clean_abstract_for_db(_TAG_RE.sub(" ", raw)) or ""
        if len(text) >= MIN_BODY_CHARS:
            return text
    return ""


def _build_entry_texts(entry: Dict[str, Any], *, title_only: bool = False) -> List[str]:
    """Return the texts an entry is scored on; its score is the highest of them.

    Always the title; unless *title_only*, also the title followed by the
    entry's abstract or summary (``_entry_body``), when it has one.
    """
    title = _build_entry_text(entry)
    texts = [title]
    if title_only:
        return texts
    body = _entry_body(entry)
    if body:
        if not title:
            texts.append(body)
        else:
            # "Title. Abstract", without doubling a title's own full stop.
            sep = " " if title.endswith((".", "?", "!")) else ". "
            texts.append(f"{title}{sep}{body}")
    return texts


def _title_only(ranking_cfg: Dict[str, Any], config: Dict[str, Any]) -> bool:
    """Return True when the topic ranks on the title alone.

    The topic's ``ranking.title_only`` wins; without it the global
    ``defaults.ranking_title_only``; without either, False (title and
    abstract). Only a real ``true`` counts: the config check refuses any
    other value, and a stray string must not switch the abstract off.
    """
    value = ranking_cfg.get("title_only")
    if value is None:
        value = (config.get("defaults") or {}).get("ranking_title_only", False)
    return value is True


def _best_scores(
    entries: List[Dict[str, Any]],
    raw_scores: List[tuple],
) -> List[tuple]:
    """Reduce several (id, topic, score) rows per entry to the highest one.

    *raw_scores* holds one row per text of ``_build_entry_texts``; the result
    has one row per entry, in the order of *entries*. An entry the ranker
    returned nothing for is left out (as before: it keeps no score).
    """
    best: Dict[tuple, float] = {}
    for eid, tname, score in raw_scores:
        key = (eid, tname)
        value = float(score)
        if key not in best or value > best[key]:
            best[key] = value
    out = []
    for e in entries:
        key = (e["id"], e["topic"])
        if key in best:
            out.append((e["id"], e["topic"], best[key]))
    return out


def _entry_has_preferred_author(entry: Dict[str, Any], preferred_authors: List[str]) -> bool:
    """Return True when entry authors overlap with the preferred author patterns."""
    if not preferred_authors:
        return False
    authors_blob = entry.get("authors") or ""
    parts = re.split(r"[,;]", authors_blob)
    authors = [p.strip() for p in parts if p.strip()]
    if not authors:
        return False
    for want in preferred_authors:
        for have in authors:
            if names_match(have, want):
                return True
    return False


def run(
    config_path: str,
    topic: Optional[str] = None,
    *,
    output_json: bool = False,
) -> Optional[Dict[str, Any]]:
    """
    Compute rank scores and write them into papers.db (rank_score).

    Args:
        config_path: Path to main config
        topic: Optional topic name; if None, process all topics
        output_json: When True, suppress log noise and return a result dict.

    Returns:
        Result dict when *output_json* is True, otherwise None.
    """
    if output_json:
        logging.getLogger("paper_firehose").setLevel(logging.WARNING)
    logger.info("Starting rank command (write scores only)")

    cfg_mgr = ConfigManager(config_path)
    if not cfg_mgr.validate_config():
        raise ValueError("Configuration validation failed")

    config = cfg_mgr.load_config()
    db = DatabaseManager(config)

    topics = resolve_topics(cfg_mgr, topic)
    topic_results: Dict[str, Dict[str, int]] = {}

    for topic_name in topics:
        try:
            tcfg = cfg_mgr.load_topic_config(topic_name)
        except Exception as e:
            logger.error("Failed to load topic '%s': %s", topic_name, e)
            continue

        ranking_cfg = (tcfg.get("ranking") or {}) if isinstance(tcfg, dict) else {}
        query = ranking_cfg.get("query") or ""
        model_spec = ranking_cfg.get("model") or "all-MiniLM-L6-v2"
        # Ensure local vendored model (best-effort); falls back to spec on failure
        model_name = ensure_local_model(model_spec)
        if model_name != model_spec:
            logger.info("Topic '%s': using local model at %s", topic_name, model_name)
        negative_terms = [
            t.strip() for t in (ranking_cfg.get("negative_queries") or []) if isinstance(t, str) and t.strip()
        ]
        preferred_authors = [
            t.strip() for t in (ranking_cfg.get("preferred_authors") or []) if isinstance(t, str) and t.strip()
        ]
        author_boost = float(ranking_cfg.get("priority_author_boost") or 0.0)

        # Global priority journal boost
        prio_keys = set(config.get("priority_journals", []) or [])
        feeds_cfg = (config.get("feeds") or {})
        prio_display_names = set()
        for k in prio_keys:
            feed = feeds_cfg.get(k)
            if isinstance(feed, dict):
                name = feed.get("name")
                if name:
                    prio_display_names.add(str(name))
        journal_boost = float(config.get("priority_journal_boost") or 0.0)

        if not query:
            logger.warning("Topic '%s' has no ranking.query; skipping.", topic_name)
            continue

        # Load candidate entries from papers.db
        entries = db.get_current_entries(topic=topic_name, status="filtered")
        if not entries:
            logger.info("No filtered entries for topic '%s'", topic_name)
            continue

        # Prepare ranker
        ranker = STRanker(model_name=model_name)
        if not ranker.available():
            logger.warning("Ranker unavailable for topic '%s'; skipping.", topic_name)
            continue

        # Build batch (id, topic, text): one row per text of each entry (the
        # title, and unless title_only the title + abstract or summary); the
        # entry's score is the highest of its rows.
        title_only = _title_only(ranking_cfg, config)
        batch = [
            (e["id"], e["topic"], text)
            for e in entries
            for text in _build_entry_texts(e, title_only=title_only)
        ]
        scores = _best_scores(entries, ranker.score_entries(query, batch))
        logger.info(
            "Topic '%s': scored %d entries (%s; %d texts)",
            topic_name,
            len(scores),
            "title only" if title_only else "higher of title and title + abstract",
            len(batch),
        )

        # Apply simple downweight for entries containing any negative term in title or summary
        if negative_terms:
            neg_set = {t.lower() for t in negative_terms}
            # Build quick lookup from (id, topic) -> entry for text access
            entry_by_key = {(e["id"], e["topic"]): e for e in entries}
            adjusted: list[tuple[str, str, float]] = []
            penalized = 0
            # Negative penalty configurable: topic.ranking.negative_penalty or defaults.ranking_negative_penalty (global), default 0.25
            global_neg_pen = float((config.get("defaults") or {}).get("ranking_negative_penalty", 0.25))
            neg_penalty = float(ranking_cfg.get("negative_penalty", global_neg_pen))
            for eid, tname, score in scores:
                entry = entry_by_key.get((eid, tname)) or {}
                title = (entry.get("title") or "").lower()
                summary = (entry.get("summary") or "").lower()
                blob = f"{title} {summary}"
                has_negative = any(term in blob for term in neg_set)
                if has_negative:
                    # Subtract a configurable penalty and clamp to [0, 1]
                    new_score = max(0.0, float(score) - neg_penalty)
                    penalized += 1
                else:
                    new_score = float(score)
                adjusted.append((eid, tname, new_score))
            logger.info(
                "Topic '%s': applied negative term penalty to %d entries", topic_name, penalized
            )
            scores = adjusted

        # Write scores with boosts
        updated = 0
        boosted_auth = 0
        boosted_jour = 0
        entry_by_key = {(e["id"], e["topic"]): e for e in entries}
        for eid, tname, score in scores:
            s = float(score)
            entry = entry_by_key.get((eid, tname)) or {}
            # Preferred author boost
            if preferred_authors and author_boost > 0 and _entry_has_preferred_author(entry, preferred_authors):
                s += author_boost
                boosted_auth += 1
            # Priority journal boost by display name
            if journal_boost > 0:
                feed_name = (entry.get("feed_name") or "").strip()
                if feed_name in prio_display_names:
                    s += journal_boost
                    boosted_jour += 1
            s = max(0.0, min(1.0, s))
            try:
                db.update_entry_rank(eid, tname, s)
                try:
                    db.update_history_rank(eid, s)
                except Exception as history_err:
                    logger.debug(
                        "Topic '%s': failed to persist rank_score to history for %s: %s",
                        tname,
                        eid[:8],
                        history_err,
                    )
                updated += 1
            except Exception as e:
                logger.error("Failed to update rank for %s/%s: %s", eid[:8], tname, e)

        if preferred_authors and author_boost > 0:
            logger.info(
                "Topic '%s': applied preferred author boost to %d entries (+%.2f)",
                topic_name,
                boosted_auth,
                author_boost,
            )
        if journal_boost > 0:
            logger.info(
                "Topic '%s': applied priority journal boost to %d entries (+%.2f)",
                topic_name,
                boosted_jour,
                journal_boost,
            )
        logger.info("Topic '%s': wrote rank_score for %d entries", topic_name, updated)
        topic_results[topic_name] = {
            "ranked": updated,
            "boosted_author": boosted_auth,
            "boosted_journal": boosted_jour,
        }

        # HTML generation moved to the standalone `html` command.

    db.close_all_connections()
    logger.info("Rank command completed")

    if output_json:
        return {
            "command": "rank",
            "topics": topic_results,
            "total_ranked": sum(t["ranked"] for t in topic_results.values()),
        }
    return None
