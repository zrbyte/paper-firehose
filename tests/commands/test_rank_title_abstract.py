"""Tests for ranking on the title AND the abstract (``commands/rank.py``).

Each entry is scored on its title and on its title followed by its abstract
(the fetched ``abstract``, else the feed's ``summary``); it keeps the higher
score. ``ranking.title_only: true`` (or ``defaults.ranking_title_only``)
restores ranking on the title alone.

The real embedding model is not needed: a stand-in ranker scores a text by
how dense the word "graphene" is in it. Like the real model, it gives a short
title that names the topic a HIGH score and the same title followed by a long
abstract a LOWER one (the topic is diluted), which is exactly why the stage
keeps the higher of the two instead of using the longer text alone.
"""

import sqlite3
import sys
import textwrap
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = PROJECT_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from paper_firehose.commands import filter as filter_cmd  # noqa: E402
from paper_firehose.commands import rank  # noqa: E402
import paper_firehose.core.config as core_config  # noqa: E402
from paper_firehose.core import model_manager  # noqa: E402

LONG_ABSTRACT = (
    "We study electronic correlations in a low-angle moire superlattice built from "
    "rhombohedral graphene, where flat bands emerge and interactions dominate the "
    "kinetic energy at low carrier density in the samples."
)
assert len(LONG_ABSTRACT) >= rank.MIN_BODY_CHARS


# ---------------------------------------------------------------------------
# Which text is read besides the title
# ---------------------------------------------------------------------------

class TestEntryBody:
    def test_fetched_abstract_is_preferred_over_the_summary(self):
        entry = {"abstract": "A" * 120, "summary": "S" * 120}
        assert rank._entry_body(entry) == "A" * 120

    def test_summary_is_used_when_there_is_no_abstract(self):
        # The usual case: rank runs right after filter, before abstracts.
        entry = {"abstract": None, "summary": LONG_ABSTRACT}
        assert rank._entry_body(entry) == LONG_ABSTRACT

    def test_short_abstract_falls_back_to_a_long_summary(self):
        entry = {"abstract": "No abstract available.", "summary": LONG_ABSTRACT}
        assert rank._entry_body(entry) == LONG_ABSTRACT

    def test_short_texts_are_not_used(self):
        entry = {"abstract": "Short.", "summary": "Nature Physics, Volume 22, Issue 1"}
        assert rank._entry_body(entry) == ""

    def test_length_is_counted_after_cleaning(self):
        # 120 characters of markup and an arXiv header around a short text:
        # what is left is under the limit, so nothing is used.
        raw = "arXiv:2501.00001v1 Announce Type: new Abstract: <p>" + "<b></b>" * 15 + "Tiny.</p>"
        assert len(raw) >= rank.MIN_BODY_CHARS
        assert rank._entry_body({"summary": raw}) == ""

    def test_arxiv_header_and_tags_are_removed(self):
        raw = "arXiv:2501.00001v1 Announce Type: new Abstract: <p>" + LONG_ABSTRACT + "</p>"
        assert rank._entry_body({"summary": raw}) == LONG_ABSTRACT

    def test_tags_become_spaces_not_glued_words(self):
        raw = "<p>" + LONG_ABSTRACT + "</p><p>Second paragraph.</p>"
        body = rank._entry_body({"summary": raw})
        assert "samples. Second paragraph." in body

    def test_non_text_values_are_ignored(self):
        assert rank._entry_body({"abstract": 42, "summary": ["x"]}) == ""


class TestTitleText:
    def test_tags_and_entities_are_removed_from_the_title(self):
        entry = {"title": "Ferroelectric <i>3R</i>-MoS<sub>2</sub> &amp; graphene"}
        assert rank._build_entry_text(entry) == "Ferroelectric 3R -MoS 2 & graphene"

    def test_mathml_title_keeps_its_words(self):
        entry = {"title": 'Spin waves in <mml:math xmlns:mml="http://www.w3.org/1998/Math/MathML">'
                          '<mml:mi>Fe</mml:mi><mml:mi>Se</mml:mi></mml:math> films'}
        assert rank._build_entry_text(entry) == "Spin waves in Fe Se films"

    def test_a_title_may_begin_with_the_word_abstract(self):
        assert rank._build_entry_text({"title": "Abstract algebra of anyons"}) == "Abstract algebra of anyons"

    def test_missing_or_odd_title(self):
        assert rank._build_entry_text({}) == ""
        assert rank._build_entry_text({"title": None}) == ""


class TestBuildEntryTexts:
    def test_title_alone_when_there_is_no_body(self):
        assert rank._build_entry_texts({"title": " Graphene "}) == ["Graphene"]

    def test_title_and_title_plus_body(self):
        texts = rank._build_entry_texts({"title": "Moire flat bands", "summary": LONG_ABSTRACT})
        assert texts == ["Moire flat bands", "Moire flat bands. " + LONG_ABSTRACT]

    def test_no_doubled_full_stop(self):
        texts = rank._build_entry_texts({"title": "Is it flat?", "summary": LONG_ABSTRACT})
        assert texts[1] == "Is it flat? " + LONG_ABSTRACT

    def test_title_only_reads_the_title_alone(self):
        entry = {"title": "Moire flat bands", "summary": LONG_ABSTRACT}
        assert rank._build_entry_texts(entry, title_only=True) == ["Moire flat bands"]

    def test_entry_without_title_is_scored_on_its_body(self):
        assert rank._build_entry_texts({"title": "", "summary": LONG_ABSTRACT}) == ["", LONG_ABSTRACT]


class TestTitleOnlySetting:
    def test_default_reads_the_abstract(self):
        assert rank._title_only({}, {}) is False

    def test_global_default(self):
        assert rank._title_only({}, {"defaults": {"ranking_title_only": True}}) is True

    def test_topic_wins_over_the_global_default(self):
        config = {"defaults": {"ranking_title_only": True}}
        assert rank._title_only({"title_only": False}, config) is False
        assert rank._title_only({"title_only": True}, {}) is True

    @pytest.mark.parametrize("value", ["true", "yes", 1, "false"])
    def test_only_a_real_true_counts(self, value):
        assert rank._title_only({"title_only": value}, {}) is False


class TestBestScores:
    def test_keeps_the_highest_row_per_entry_in_entry_order(self):
        entries = [{"id": "a", "topic": "t"}, {"id": "b", "topic": "t"}]
        raw = [("b", "t", 0.2), ("a", "t", 0.9), ("a", "t", 0.4), ("b", "t", 0.6)]
        assert rank._best_scores(entries, raw) == [("a", "t", 0.9), ("b", "t", 0.6)]

    def test_same_id_in_two_topics_is_kept_apart(self):
        entries = [{"id": "a", "topic": "t1"}, {"id": "a", "topic": "t2"}]
        raw = [("a", "t1", 0.1), ("a", "t2", 0.8)]
        assert rank._best_scores(entries, raw) == [("a", "t1", 0.1), ("a", "t2", 0.8)]

    def test_entry_without_a_score_is_left_out(self):
        entries = [{"id": "a", "topic": "t"}, {"id": "b", "topic": "t"}]
        assert rank._best_scores(entries, [("a", "t", 0.5)]) == [("a", "t", 0.5)]


# ---------------------------------------------------------------------------
# The whole stage, with a stand-in ranker
# ---------------------------------------------------------------------------

class DensityRanker:
    """Scores a text by how dense the word 'graphene' is in it (0..1)."""

    seen_texts = []

    def __init__(self, model_name="unused"):
        self.model_name = model_name

    def available(self):
        return True

    def score_entries(self, query, entries, *, use_summary=False):
        out = []
        for eid, topic, text in entries:
            DensityRanker.seen_texts.append(text)
            words = text.lower().replace(".", " ").split()
            hits = sum(w.startswith("graphene") for w in words)
            out.append((eid, topic, min(1.0, 2.0 * hits / max(1, len(words)))))
        return out


FEED = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
  <title>Local Test Feed</title><link>http://example.com</link><description>t</description>
  <item>
    <title>Graphene superconductivity</title>
    <link>http://example.com/1</link>
    <description>{long}</description>
    <guid>1</guid>
  </item>
  <item>
    <title>Correlated insulators in low-angle moire superlattices</title>
    <link>http://example.com/2</link>
    <description>{long}</description>
    <guid>2</guid>
  </item>
  <item>
    <title>Graphene nanoribbons</title>
    <link>http://example.com/3</link>
    <description>Short graphene note.</description>
    <guid>3</guid>
  </item>
</channel></rss>
"""


def _run_stage(tmp_path, monkeypatch, ranking_extra="", defaults_extra=""):
    data_dir = tmp_path / "data"
    topics_dir = tmp_path / "config" / "topics"
    topics_dir.mkdir(parents=True)
    feed_path = tmp_path / "feed.xml"
    feed_path.write_text(FEED.format(long=LONG_ABSTRACT), encoding="utf-8")
    config_path = tmp_path / "config" / "config.yaml"
    # Dedent the template FIRST, then fill it in: the extra lines carry their
    # own (dedented) indentation and would otherwise upset the dedent.
    config_path.write_text(textwrap.dedent("""
        database:
          path: "papers.db"
          all_feeds_path: "all_feed_entries.db"
          history_path: "matched_entries_history.db"
        feeds:
          local_feed:
            name: "Local Test Feed"
            url: "FEED_URI"
            enabled: true
        defaults:
          rank_threshold: 0.3DEFAULTS_EXTRA
        """).strip().replace("FEED_URI", feed_path.resolve().as_uri())
        .replace("DEFAULTS_EXTRA", defaults_extra) + "\n", encoding="utf-8")
    (topics_dir / "test_topic.yaml").write_text(textwrap.dedent("""
        name: "Test Topic"
        feeds:
          - "local_feed"
        filter:
          pattern: "graphene"
          fields: ["title", "summary"]
        ranking:
          query: "graphene"
          model: "dummy-model"RANKING_EXTRA
        output:
          filename: "test.html"
          archive: true
        """).strip().replace("RANKING_EXTRA", ranking_extra) + "\n", encoding="utf-8")
    monkeypatch.setattr(core_config, "_copy_tree", lambda src, dest: False)
    monkeypatch.setenv("PAPER_FIREHOSE_DATA_DIR", str(data_dir))
    monkeypatch.setattr(model_manager, "ensure_local_model", lambda spec: spec)
    monkeypatch.setattr(rank, "ensure_local_model", lambda spec: spec)
    monkeypatch.setattr(rank, "STRanker", DensityRanker)
    DensityRanker.seen_texts = []

    filter_cmd.run(str(config_path))
    rank.run(str(config_path))
    with sqlite3.connect(data_dir / "papers.db") as conn:
        rows = dict(conn.execute("SELECT title, rank_score FROM entries"))
    with sqlite3.connect(data_dir / "matched_entries_history.db") as conn:
        history = dict(conn.execute("SELECT title, rank_score FROM matched_entries"))
    return rows, history


TITLE_NAMES_IT = "Graphene superconductivity"
TITLE_HIDES_IT = "Correlated insulators in low-angle moire superlattices"
NO_BODY = "Graphene nanoribbons"


def test_abstract_lifts_a_title_that_does_not_name_the_topic(tmp_path, monkeypatch):
    rows, history = _run_stage(tmp_path, monkeypatch)
    # The title alone scores 0; with the abstract (which names graphene) it is lifted.
    assert rows[TITLE_HIDES_IT] > 0.05
    assert history[TITLE_HIDES_IT] == pytest.approx(rows[TITLE_HIDES_IT])


def test_a_title_that_names_the_topic_is_not_pushed_down(tmp_path, monkeypatch):
    rows, _ = _run_stage(tmp_path, monkeypatch)
    # Title alone: 2 * 1/2 = 1.0. Title + abstract would be far lower (diluted);
    # the higher of the two is kept.
    assert rows[TITLE_NAMES_IT] == pytest.approx(1.0)
    assert rows[NO_BODY] == pytest.approx(1.0)


def test_both_texts_are_scored_and_a_short_summary_is_not(tmp_path, monkeypatch):
    _run_stage(tmp_path, monkeypatch)
    seen = DensityRanker.seen_texts
    assert TITLE_HIDES_IT in seen
    assert f"{TITLE_HIDES_IT}. {LONG_ABSTRACT}" in seen
    assert not any(t.startswith(NO_BODY + ".") for t in seen)  # "Short graphene note." is under the limit


def test_topic_title_only_restores_title_ranking(tmp_path, monkeypatch):
    rows, _ = _run_stage(tmp_path, monkeypatch, ranking_extra="\n  title_only: true")
    assert rows[TITLE_HIDES_IT] == pytest.approx(0.0)
    assert rows[TITLE_NAMES_IT] == pytest.approx(1.0)
    assert all("." not in t for t in DensityRanker.seen_texts)


def test_global_title_only_default(tmp_path, monkeypatch):
    rows, _ = _run_stage(tmp_path, monkeypatch, defaults_extra="\n  ranking_title_only: true")
    assert rows[TITLE_HIDES_IT] == pytest.approx(0.0)


def test_topic_setting_overrides_global_default(tmp_path, monkeypatch):
    rows, _ = _run_stage(
        tmp_path, monkeypatch,
        ranking_extra="\n  title_only: false",
        defaults_extra="\n  ranking_title_only: true",
    )
    assert rows[TITLE_HIDES_IT] > 0.05
