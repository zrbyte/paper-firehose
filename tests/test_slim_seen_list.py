"""Tests for the slim "seen" list (``database.all_feeds_slim``) and for
filling search indexes that are empty.

The seen list (all_feed_entries.db) remembers every feed entry so that it is
not matched twice. A slim list keeps only what that needs: no summaries or
authors, no search indexes. Everything runs on real SQLite files.
"""

import hashlib
import json
import logging
import os
import sqlite3
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

import paper_firehose
from paper_firehose.core import config as core_config
from paper_firehose.core import database as database_module
from paper_firehose.core.config import ConfigManager
from paper_firehose.core.database import DatabaseManager
from paper_firehose.commands import status as status_cmd


SEARCH_OBJECTS = {
    'feed_entries_fts', 'feed_entries_kw',
    'feed_entries_fts_ai', 'feed_entries_fts_ad', 'feed_entries_fts_au',
    'feed_entries_kw_ai', 'feed_entries_kw_ad', 'feed_entries_kw_au',
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _config(tmp_path: Path, slim=None) -> dict:
    """A config dict whose databases live under *tmp_path*."""
    database = {
        "path": str(tmp_path / "papers.db"),
        "all_feeds_path": str(tmp_path / "all_feed_entries.db"),
        "history_path": str(tmp_path / "matched_entries_history.db"),
    }
    if slim is not None:
        database["all_feeds_slim"] = slim
    return {"database": database}


def _entry(i: int, published="2026-03-20", summary_chars=200) -> dict:
    """A feed entry shaped like feedparser's."""
    link = f"https://journal.example/article/{i}"
    return {
        "title": f"Graphene paper number {i}",
        "link": link,
        "id": link,
        "summary": ("Graphene twisted bilayer superconductivity " * 50)[:summary_chars],
        "authors": [{"name": f"Author {i}"}, {"name": "Second Author"}],
        "published_parsed": time.strptime(published, "%Y-%m-%d"),
    }


def _save(db: DatabaseManager, entries) -> None:
    db.save_feed_entries([(e, "Test Journal", db.compute_entry_id(e)) for e in entries])


def _list_path(tmp_path: Path) -> Path:
    return tmp_path / "all_feed_entries.db"


def _objects(path: Path) -> set:
    with sqlite3.connect(path) as conn:
        return {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}


def _rows(path: Path) -> list:
    """Every kept column of every row, with its row number."""
    with sqlite3.connect(path) as conn:
        return conn.execute(
            "SELECT rowid, entry_id, feed_name, title, link, published_date, first_seen, last_seen "
            "FROM feed_entries ORDER BY rowid"
        ).fetchall()


def _texts(path: Path) -> list:
    with sqlite3.connect(path) as conn:
        return conn.execute("SELECT summary, authors FROM feed_entries ORDER BY rowid").fetchall()


def _pragma(path: Path, name: str) -> int:
    with sqlite3.connect(path) as conn:
        return conn.execute(f"PRAGMA {name}").fetchone()[0]


def _full_list(tmp_path: Path, count=50, summary_chars=200, published="2026-03-20") -> Path:
    """A full seen list with *count* entries, written by the package itself."""
    db = DatabaseManager(_config(tmp_path))
    _save(db, [_entry(i, published=published, summary_chars=summary_chars) for i in range(count)])
    return _list_path(tmp_path)


def _sha256(path: Path) -> str:
    """Fingerprint of the file after its 100-byte header.

    The header holds SQLite's change counter, which every open moves (the
    package's ``PRAGMA auto_vacuum`` at each open does that, as it did
    before slim lists existed); every page of data comes after it.
    """
    return hashlib.sha256(path.read_bytes()[100:]).hexdigest()


# ---------------------------------------------------------------------------
# An empty search index is filled (the bug of versions up to 0.5.3)
# ---------------------------------------------------------------------------

class TestEmptySearchIndexIsFilled:
    """A search index made again on a table with rows is filled.

    Up to 0.5.3 the check was COUNT(*) on the index — which, for these
    external-content indexes, reads the TABLE: an empty index was never
    filled, and deleting an old row then failed ("malformed").
    """

    def _drop(self, path: Path, index: str) -> None:
        """Remove one search index and its triggers, as `migrate` does."""
        with sqlite3.connect(path) as conn:
            for suffix in ("_ai", "_ad", "_au"):
                conn.execute(f"DROP TRIGGER IF EXISTS {index}{suffix}")
            conn.execute(f"DROP TABLE IF EXISTS {index}")

    @pytest.mark.parametrize("index, option", [("feed_entries_fts", "fuzzy"),
                                               ("feed_entries_kw", "search")])
    def test_an_index_made_again_finds_the_old_rows(self, tmp_path, index, option):
        path = _full_list(tmp_path, count=20)
        self._drop(path, index)
        db = DatabaseManager(_config(tmp_path))
        rows, total = db.query_entries("all_feeds", **{option: "Graphene paper"}, limit=0, order_by="published_date DESC")
        assert total == 20

    def test_the_prune_of_an_old_row_works_afterwards(self, tmp_path):
        """The failure the bug led to: 'database disk image is malformed'."""
        path = _full_list(tmp_path, count=20, published="2020-01-01")
        self._drop(path, "feed_entries_fts")
        db = DatabaseManager(_config(tmp_path))
        assert db.delete_all_feeds_older_than(365) == 20
        with sqlite3.connect(path) as conn:
            assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"

    def test_the_history_index_is_filled_too(self, tmp_path):
        db = DatabaseManager(_config(tmp_path))
        entry = _entry(1)
        db.save_matched_entry(entry, "Test Journal", "topic_a", db.compute_entry_id(entry))
        self._drop(tmp_path / "matched_entries_history.db", "matched_entries_kw")
        db = DatabaseManager(_config(tmp_path))
        rows, total = db.query_entries("history", search="graphene", limit=0, order_by="published_date DESC")
        assert total == 1

    def test_a_filled_index_is_left_alone(self, tmp_path, caplog):
        _full_list(tmp_path, count=5)
        caplog.set_level(logging.INFO, logger="paper_firehose.core.database")
        DatabaseManager(_config(tmp_path))
        assert "Building the search index" not in caplog.text

    def test_the_check_reads_the_index_not_the_table(self, tmp_path):
        """COUNT(*) on an empty external-content index reports the TABLE's rows."""
        path = _full_list(tmp_path, count=5)
        self._drop(path, "feed_entries_kw")
        with sqlite3.connect(path) as conn:
            conn.execute("CREATE VIRTUAL TABLE feed_entries_kw USING fts5(title, summary, authors, "
                         "content='feed_entries', content_rowid='rowid', tokenize='porter unicode61')")
            assert conn.execute("SELECT COUNT(*) FROM feed_entries_kw").fetchone()[0] == 5
            assert DatabaseManager._index_needs_filling(conn, "feed_entries", "feed_entries_kw")


# ---------------------------------------------------------------------------
# The option
# ---------------------------------------------------------------------------

def _write_config(tmp_path: Path, slim_line: str) -> str:
    config_dir = tmp_path / "config"
    (config_dir / "topics").mkdir(parents=True)
    (config_dir / "config.yaml").write_text(textwrap.dedent(f"""
        database:
          path: "papers.db"
          all_feeds_path: "all_feed_entries.db"
          history_path: "matched_entries_history.db"
          {slim_line}
        feeds:
          local_feed:
            name: "Test Feed"
            url: "http://example.com/rss"
            enabled: true
    """).strip() + "\n", encoding="utf-8")
    (config_dir / "topics" / "t.yaml").write_text(textwrap.dedent("""
        name: "t"
        feeds: ["local_feed"]
        filter:
          pattern: "graphene"
    """).strip() + "\n", encoding="utf-8")
    return str(config_dir / "config.yaml")


class TestTheOption:

    @pytest.fixture(autouse=True)
    def _data_dir(self, tmp_path, monkeypatch):
        monkeypatch.setenv("PAPER_FIREHOSE_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setattr(core_config, "_copy_tree", lambda src, dest: False)

    @pytest.mark.parametrize("value", ["true", "false"])
    def test_true_and_false_are_accepted_without_a_warning(self, tmp_path, value):
        manager = ConfigManager(_write_config(tmp_path, f"all_feeds_slim: {value}"))
        assert manager.validate_config() is True
        assert manager.check_unknown_keys() == []

    @pytest.mark.parametrize("value", ['"true"', "1", "yes please", "[true]"])
    def test_anything_else_is_refused(self, tmp_path, value):
        manager = ConfigManager(_write_config(tmp_path, f"all_feeds_slim: {value}"))
        assert manager.validate_config() is False

    @pytest.mark.parametrize("value", ["true", 1, "yes", None])
    def test_only_a_real_true_makes_a_slim_list(self, tmp_path, value):
        DatabaseManager(_config(tmp_path, slim=value))
        assert SEARCH_OBJECTS <= _objects(_list_path(tmp_path))

    def test_the_status_api_lists_paths_only(self, tmp_path):
        info = paper_firehose.status(_write_config(tmp_path, "all_feeds_slim: true"))
        assert set(info["db_paths"]) == {"path", "all_feeds_path", "history_path"}
        assert info["all_feeds_slim"] is True


# ---------------------------------------------------------------------------
# Without the option: as before
# ---------------------------------------------------------------------------

class TestTheFullListIsUnchanged:

    def test_it_has_both_search_indexes_and_their_triggers(self, tmp_path):
        _full_list(tmp_path, count=3)
        assert SEARCH_OBJECTS <= _objects(_list_path(tmp_path))

    def test_it_stores_summaries_and_authors(self, tmp_path):
        _full_list(tmp_path, count=1)
        summary, authors = _texts(_list_path(tmp_path))[0]
        assert summary.startswith("Graphene twisted")
        assert authors == "Author 0, Second Author"

    def test_search_and_fuzzy_work(self, tmp_path):
        _full_list(tmp_path, count=4)
        db = DatabaseManager(_config(tmp_path))
        assert db.query_entries("all_feeds", search="superconductivity", limit=0, order_by="published_date DESC")[1] == 4
        assert db.query_entries("all_feeds", fuzzy="raphen", limit=0, order_by="published_date DESC")[1] == 4


# ---------------------------------------------------------------------------
# A slim list
# ---------------------------------------------------------------------------

class TestASlimList:

    def test_it_has_no_search_objects_after_saving_and_pruning(self, tmp_path):
        db = DatabaseManager(_config(tmp_path, slim=True))
        _save(db, [_entry(i, published="2020-01-01") for i in range(5)] + [_entry(9)])
        db.delete_all_feeds_older_than(365)
        assert not SEARCH_OBJECTS & _objects(_list_path(tmp_path))
        assert len(_rows(_list_path(tmp_path))) == 1

    def test_it_keeps_the_plain_indexes(self, tmp_path):
        DatabaseManager(_config(tmp_path, slim=True))
        names = _objects(_list_path(tmp_path))
        assert {"idx_feed_entries_title", "idx_feed_entries_feed_name",
                "idx_feed_entries_first_seen"} <= names

    def test_it_stores_empty_texts_not_none(self, tmp_path):
        db = DatabaseManager(_config(tmp_path, slim=True))
        _save(db, [_entry(1)])
        assert _texts(_list_path(tmp_path)) == [("", "")]
        row = db.query_entries("all_feeds", limit=0, order_by="published_date DESC")[0][0]
        assert row["summary"] == "" and row["authors"] == ""
        assert row["title"] == "Graphene paper number 1"

    def test_seen_titles_are_still_recognised(self, tmp_path):
        db = DatabaseManager(_config(tmp_path, slim=True))
        _save(db, [_entry(1)])
        assert db.filter_new_titles(["Graphene paper number 1", "Something new"]) == {"Something new"}
        assert db.is_new_entry("Graphene paper number 1") is False

    def test_first_seen_is_kept_when_a_title_comes_again(self, tmp_path):
        db = DatabaseManager(_config(tmp_path, slim=True))
        _save(db, [_entry(1)])
        with sqlite3.connect(_list_path(tmp_path)) as conn:
            conn.execute("UPDATE feed_entries SET first_seen = '2026-01-01 00:00:00'")
        _save(db, [_entry(1)])
        assert _rows(_list_path(tmp_path))[0][6] == "2026-01-01 00:00:00"

    def test_search_and_fuzzy_say_why_they_cannot_work(self, tmp_path):
        db = DatabaseManager(_config(tmp_path, slim=True))
        _save(db, [_entry(1)])
        for option in ("search", "fuzzy"):
            with pytest.raises(ValueError, match="slim"):
                db.query_entries("all_feeds", **{option: "graphene"})

    def test_browsing_works(self, tmp_path):
        db = DatabaseManager(_config(tmp_path, slim=True))
        _save(db, [_entry(i) for i in range(3)])
        rows, total = db.query_entries("all_feeds", order_by="published_date DESC", limit=2)
        assert total == 3 and len(rows) == 2

    def test_the_history_keeps_its_search(self, tmp_path):
        db = DatabaseManager(_config(tmp_path, slim=True))
        entry = _entry(1)
        db.save_matched_entry(entry, "Test Journal", "topic_a", db.compute_entry_id(entry))
        assert db.query_entries("history", search="graphene", limit=0, order_by="published_date DESC")[1] == 1


# ---------------------------------------------------------------------------
# Converting a full list
# ---------------------------------------------------------------------------

class FailingConnection(sqlite3.Connection):
    """A connection that fails at the first statement containing ``FAIL_AT``."""
    FAIL_AT = None

    def execute(self, sql, *args):
        if FailingConnection.FAIL_AT and FailingConnection.FAIL_AT in sql:
            raise sqlite3.OperationalError("failure injected by the test")
        return super().execute(sql, *args)


class TestConversion:

    def test_every_kept_column_and_row_number_is_unchanged(self, tmp_path):
        path = _full_list(tmp_path, count=60)
        with sqlite3.connect(path) as conn:   # gaps, as pruning leaves them
            conn.execute("DELETE FROM feed_entries WHERE rowid IN (1, 2, 30)")
        before = _rows(path)
        assert before[0][0] == 3
        DatabaseManager(_config(tmp_path, slim=True))
        assert _rows(path) == before
        assert set(_texts(path)) == {("", "")}

    def test_no_search_object_is_left(self, tmp_path):
        path = _full_list(tmp_path, count=10)
        DatabaseManager(_config(tmp_path, slim=True))
        assert not SEARCH_OBJECTS & _objects(path)
        assert "feed_entries_slim_new" not in _objects(path)
        with sqlite3.connect(path) as conn:
            assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"

    def test_the_unique_indexes_keep_their_names(self, tmp_path):
        path = _full_list(tmp_path, count=3)
        DatabaseManager(_config(tmp_path, slim=True))
        names = _objects(path)
        assert {"sqlite_autoindex_feed_entries_1", "sqlite_autoindex_feed_entries_2"} <= names

    def test_the_file_gets_much_smaller(self, tmp_path):
        path = _full_list(tmp_path, count=400, summary_chars=1500)
        size_before = path.stat().st_size
        DatabaseManager(_config(tmp_path, slim=True))
        assert path.stat().st_size < size_before / 4
        assert _pragma(path, "freelist_count") == 0

    def test_the_vacuum_takes_whole_chunks(self, tmp_path, monkeypatch):
        """One step frees up to SLIM_VACUUM_CHUNK_PAGES pages.

        Run through execute() instead of executescript(), the pragma frees
        one page per call: the loop would still get there, one page at a
        time.
        """
        path = _full_list(tmp_path, count=400, summary_chars=1500)
        steps = []

        class CountingConnection(sqlite3.Connection):
            def executescript(self, sql):
                steps.append(sql)
                return super().executescript(sql)

        real_connect = sqlite3.connect
        monkeypatch.setattr(database_module.sqlite3, "connect",
                            lambda *a, **k: real_connect(*a, factory=CountingConnection, **k))
        DatabaseManager(_config(tmp_path, slim=True))
        monkeypatch.undo()
        assert _pragma(path, "freelist_count") == 0
        assert len(steps) == 1 and "incremental_vacuum(2048)" in steps[0]

    def test_new_entries_can_be_saved_afterwards(self, tmp_path):
        """Fails if a trigger of a dropped index were left behind."""
        _full_list(tmp_path, count=5)
        db = DatabaseManager(_config(tmp_path, slim=True))
        _save(db, [_entry(100)])
        assert db.is_new_entry("Graphene paper number 100") is False
        assert db.delete_all_feeds_older_than(10000) == 0

    def test_a_second_open_changes_no_page(self, tmp_path):
        path = _full_list(tmp_path, count=30)
        DatabaseManager(_config(tmp_path, slim=True))
        digest = _sha256(path)
        DatabaseManager(_config(tmp_path, slim=True))
        assert _sha256(path) == digest

    @pytest.mark.parametrize("fail_at", [
        "DROP TABLE IF EXISTS feed_entries_fts",      # after the first DROP TRIGGER
        "INSERT INTO feed_entries_slim_new",
        "ALTER TABLE feed_entries_slim_new",
        "CREATE INDEX IF NOT EXISTS idx_feed_entries_title",   # after the rename
    ])
    def test_a_failure_anywhere_leaves_the_list_as_it_was(self, tmp_path, monkeypatch, fail_at):
        path = _full_list(tmp_path, count=20)
        rows, texts, objects = _rows(path), _texts(path), _objects(path)

        real_connect = sqlite3.connect
        monkeypatch.setattr(database_module.sqlite3, "connect",
                            lambda *a, **k: real_connect(*a, factory=FailingConnection, **k))
        monkeypatch.setattr(FailingConnection, "FAIL_AT", fail_at)
        with pytest.raises(sqlite3.OperationalError, match="injected"):
            DatabaseManager(_config(tmp_path, slim=True))
        monkeypatch.undo()

        assert _rows(path) == rows and _texts(path) == texts and _objects(path) == objects
        # ... and the next open converts it
        DatabaseManager(_config(tmp_path, slim=True))
        assert not SEARCH_OBJECTS & _objects(path)
        assert _rows(path) == rows

    def test_a_copy_that_lost_a_row_is_not_used(self, tmp_path, monkeypatch):
        path = _full_list(tmp_path, count=20)
        rows, texts = _rows(path), _texts(path)

        class LosingConnection(sqlite3.Connection):
            def execute(self, sql, *args):
                if "INSERT INTO feed_entries_slim_new" in sql:
                    sql = sql.replace("ORDER BY rowid", "WHERE rowid > 1 ORDER BY rowid")
                return super().execute(sql, *args)

        real_connect = sqlite3.connect
        monkeypatch.setattr(database_module.sqlite3, "connect",
                            lambda *a, **k: real_connect(*a, factory=LosingConnection, **k))
        with pytest.raises(RuntimeError, match="19 rows, not 20"):
            DatabaseManager(_config(tmp_path, slim=True))
        monkeypatch.undo()
        assert _rows(path) == rows and _texts(path) == texts
        assert SEARCH_OBJECTS <= _objects(path)

    def test_a_process_killed_in_the_middle_leaves_a_list_that_converts_later(self, tmp_path):
        path = _full_list(tmp_path, count=40)
        rows, texts = _rows(path), _texts(path)
        script = textwrap.dedent(f"""
            import os, sqlite3, sys
            from paper_firehose.core import database
            real_connect = sqlite3.connect
            class Dying(sqlite3.Connection):
                def execute(self, sql, *args):
                    if 'ALTER TABLE feed_entries_slim_new' in sql:
                        os._exit(3)   # no clean-up of any kind
                    return super().execute(sql, *args)
            database.sqlite3.connect = lambda *a, **k: real_connect(*a, factory=Dying, **k)
            database.DatabaseManager({json.dumps(_config(tmp_path, slim=True))!s})
        """).replace("true", "True")
        env = dict(os.environ, PYTHONPATH=os.pathsep.join(p for p in sys.path if p))
        result = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True)
        assert result.returncode == 3, result.stderr
        assert Path(str(path) + "-journal").exists()          # a hot journal was left

        # SQLite rolls the half-done conversion back at the next open ...
        assert _rows(path) == rows and _texts(path) == texts
        assert SEARCH_OBJECTS <= _objects(path)
        # ... and the next slim open converts it
        DatabaseManager(_config(tmp_path, slim=True))
        assert not SEARCH_OBJECTS & _objects(path)
        assert _rows(path) == rows

    def test_a_list_without_incremental_vacuum_is_converted_but_not_vacuumed(self, tmp_path):
        path = _list_path(tmp_path)
        with sqlite3.connect(path) as conn:   # made by hand, auto_vacuum off
            conn.execute("PRAGMA auto_vacuum = NONE")
            conn.execute(database_module._FEED_ENTRIES_TABLE_SQL.format(name="feed_entries"))
        _full_list(tmp_path, count=200, summary_chars=1500)
        assert _pragma(path, "auto_vacuum") == 0
        rows = _rows(path)
        DatabaseManager(_config(tmp_path, slim=True))
        assert _rows(path) == rows
        assert not SEARCH_OBJECTS & _objects(path)
        assert _pragma(path, "freelist_count") > 0      # left for SQLite to reuse

    def test_a_vacuum_cut_short_is_finished_at_a_later_open(self, tmp_path, monkeypatch):
        path = _full_list(tmp_path, count=300, summary_chars=1500)
        monkeypatch.setattr(DatabaseManager, "SLIM_VACUUM_SECONDS", 0.0)
        DatabaseManager(_config(tmp_path, slim=True))
        assert _pragma(path, "freelist_count") > 0.2 * _pragma(path, "page_count")
        monkeypatch.undo()
        DatabaseManager(_config(tmp_path, slim=True))
        assert _pragma(path, "freelist_count") == 0

    def test_a_few_free_pages_do_not_set_off_a_vacuum(self, tmp_path):
        db = DatabaseManager(_config(tmp_path, slim=True))
        _save(db, [_entry(i) for i in range(2000)])
        path = _list_path(tmp_path)
        with sqlite3.connect(path) as conn:   # what a daily prune does: a few old rows go
            conn.execute("DELETE FROM feed_entries WHERE rowid <= 200")
        free = _pragma(path, "freelist_count")
        assert 0 < free <= 0.2 * _pragma(path, "page_count")
        DatabaseManager(_config(tmp_path, slim=True))
        assert _pragma(path, "freelist_count") == free


# ---------------------------------------------------------------------------
# Back to full, and back and forth
# ---------------------------------------------------------------------------

class TestBackToFull:

    def test_the_search_indexes_come_back_filled(self, tmp_path, caplog):
        _full_list(tmp_path, count=10)
        DatabaseManager(_config(tmp_path, slim=True))
        caplog.set_level(logging.WARNING, logger="paper_firehose.core.database")
        db = DatabaseManager(_config(tmp_path))
        assert "was slim" in caplog.text
        assert SEARCH_OBJECTS <= _objects(_list_path(tmp_path))
        # rows saved while slim are found by their title
        assert db.query_entries("all_feeds", search="graphene", limit=0, order_by="published_date DESC")[1] == 10
        assert db.query_entries("all_feeds", fuzzy="paper number", limit=0, order_by="published_date DESC")[1] == 10

    def test_the_prune_works_after_going_back(self, tmp_path):
        _full_list(tmp_path, count=10, published="2020-01-01")
        DatabaseManager(_config(tmp_path, slim=True))
        db = DatabaseManager(_config(tmp_path))
        assert db.delete_all_feeds_older_than(365) == 10

    def test_back_and_forth_keeps_every_row(self, tmp_path):
        path = _full_list(tmp_path, count=25)
        rows = _rows(path)
        for slim in (True, None, True, None, True):
            DatabaseManager(_config(tmp_path, slim=slim))
            assert _rows(path) == rows
        assert not SEARCH_OBJECTS & _objects(path)


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------

class TestStatus:

    @pytest.fixture(autouse=True)
    def _data_dir(self, tmp_path, monkeypatch):
        monkeypatch.setenv("PAPER_FIREHOSE_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setattr(core_config, "_copy_tree", lambda src, dest: False)

    @pytest.mark.parametrize("line, slim", [("all_feeds_slim: true", True), ("", False)])
    def test_json_says_whether_the_list_is_slim(self, tmp_path, capsys, line, slim):
        status_cmd.run(_write_config(tmp_path, line), output_json=True)
        data = json.loads(capsys.readouterr().out)
        assert data["databases"]["all_feeds"]["slim"] is slim

    def test_the_text_output_says_so(self, tmp_path, capsys):
        status_cmd.run(_write_config(tmp_path, "all_feeds_slim: true"))
        assert "Slim: no summaries, no search index" in capsys.readouterr().out
