"""
Database management for the three-database approach:
- all_feed_entries.db: All RSS entries for deduplication
- matched_entries_history.db: Historical matches across all topics
- papers.db: Current run processing data
"""

import sqlite3
import os
import time
import datetime
import hashlib
import json
import re
import urllib.parse
from typing import Dict, List, Any, Optional, Iterator
from contextlib import contextmanager
import logging
import glob

from .paths import resolve_data_file
from .doi_utils import extract_doi_from_entry

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# The "seen" list (all_feed_entries.db)
# ---------------------------------------------------------------------------
# One definition of its table, used when a list is created AND when a list
# is rebuilt slim (see DatabaseManager._rebuild_all_feeds_slim). ``{name}``
# is the table's name: ``feed_entries``, or a temporary name during the
# rebuild.
_FEED_ENTRIES_TABLE_SQL = '''
    CREATE TABLE IF NOT EXISTS {name} (
        entry_id TEXT PRIMARY KEY,
        feed_name TEXT NOT NULL,
        title TEXT NOT NULL,
        link TEXT NOT NULL,
        summary TEXT,
        authors TEXT,
        published_date TEXT,
        first_seen TEXT DEFAULT (datetime('now')),
        last_seen TEXT DEFAULT (datetime('now')),
        UNIQUE(feed_name, entry_id)
    )
'''

# Its plain indexes. The one on ``title`` is what makes "seen before?"
# fast (filter_new_titles, and the first_seen lookup in save_feed_entries);
# without it every lookup is a full table scan.
_FEED_ENTRIES_INDEX_SQL = (
    'CREATE INDEX IF NOT EXISTS idx_feed_entries_feed_name ON feed_entries(feed_name)',
    'CREATE INDEX IF NOT EXISTS idx_feed_entries_first_seen ON feed_entries(first_seen)',
    'CREATE INDEX IF NOT EXISTS idx_feed_entries_title ON feed_entries(title)',
)

# Its two full-text search indexes (``query --all-feeds --search`` uses
# ``_kw``, ``--fuzzy`` uses ``_fts``) and the triggers that keep them in
# step with the table. A slim list has none of them.
_FEED_ENTRIES_SEARCH_TABLES = ('feed_entries_fts', 'feed_entries_kw')
_FEED_ENTRIES_SEARCH_TRIGGERS = tuple(
    f'{index}{suffix}'
    for index in _FEED_ENTRIES_SEARCH_TABLES
    for suffix in ('_ai', '_ad', '_au')
)


class DatabaseManager:
    """Manages the three-database system for feed processing."""

    # Giving the pages a slim list no longer needs back to the disk
    # (see _give_back_free_pages): pages per step — each step is its own
    # small transaction —, the most time one open may spend on it, and the
    # share of free pages above which a later open does it again (a share,
    # so that the pages the daily prune frees do not set it off every day;
    # they are reused by the next entries anyway).
    SLIM_VACUUM_CHUNK_PAGES = 2048
    SLIM_VACUUM_SECONDS = 60.0
    SLIM_VACUUM_FREE_SHARE = 0.2

    def __init__(self, config: Dict[str, Any]):
        """Resolve database file paths from config and ensure schemas exist."""
        self.config = config
        self.db_paths = {
            'all_feeds': str(resolve_data_file(config['database']['all_feeds_path'], ensure_parent=True)),
            'history': str(resolve_data_file(config['database']['history_path'], ensure_parent=True)),
            'current': str(resolve_data_file(config['database']['path'], ensure_parent=True)),
        }
        # ``database.all_feeds_slim: true`` keeps the "seen" list slim: only
        # what "was this entry seen before?" needs — no summaries or authors,
        # no search indexes (about a tenth of the size). Only a real boolean
        # true switches it on; anything else (missing, "yes" as text, 1)
        # keeps the full list, which every older version wrote.
        self.all_feeds_slim = config['database'].get('all_feeds_slim') is True

        self._init_databases()
    
    def _init_databases(self):
        """Initialize all three databases with proper schemas."""
        # Initialize all_feed_entries.db
        self._init_all_feeds_db()

        # Initialize matched_entries_history.db
        self._init_history_db()

        # Initialize papers.db (current run)
        self._init_current_db()

    @staticmethod
    def _apply_pragmas(conn: sqlite3.Connection) -> None:
        """Apply performance pragmas to a database connection.

        ``page_size`` only takes effect on a freshly created (empty) database
        or after a subsequent VACUUM on an existing one; setting it here is
        therefore a no-op for databases that already contain data, but it
        ensures new databases start with the larger page size.
        """
        conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
        conn.execute("PRAGMA page_size = 8192")

    @staticmethod
    def _index_needs_filling(conn: sqlite3.Connection, table: str, index: str) -> bool:
        """True if *table* has rows and its search index *index* has none.

        Why not ``COUNT(*)`` on the index: these are "external content"
        indexes (``content='<table>'``), and a query on one reads its rows
        FROM THE TABLE — so ``SELECT COUNT(*) FROM feed_entries_fts`` gives
        the table's row count even when the index is empty. (Versions up to
        0.5.3 compared exactly that, so an index that had been dropped and
        created again was never filled.) An empty index with live triggers
        is worse than none: deleting a row the index never saw — the daily
        prune of old entries does that — fails with "database disk image is
        malformed".

        What does tell: FTS5 keeps one row per indexed document in its own
        ``<index>_docsize`` table. Both checks read at most one row.
        """
        has_rows = conn.execute(f"SELECT EXISTS(SELECT 1 FROM {table})").fetchone()[0]
        if not has_rows:
            return False
        try:
            indexed = conn.execute(
                f"SELECT EXISTS(SELECT 1 FROM {index}_docsize)"
            ).fetchone()[0]
        except sqlite3.OperationalError:
            # No such table: an index made with other options than ours.
            # Leave it as it is.
            return False
        return not indexed

    @staticmethod
    def _create_fts5_trigram(conn: sqlite3.Connection, table: str, columns: list[str]) -> None:
        """Create an FTS5 external-content virtual table with trigram tokenizer.

        The virtual table references *table* via ``content=`` so no data is
        duplicated — only the trigram inverted index is stored.  INSERT /
        DELETE / UPDATE triggers keep the index in sync automatically.

        If the main table has rows but the index is empty (a new index on an
        existing table — a "seen" list that was slim, a migration that dropped
        it — or one an older version left empty), the index is filled; see
        :meth:`_index_needs_filling`.
        """
        fts_table = f"{table}_fts"
        col_list = ", ".join(columns)

        conn.execute(
            f"CREATE VIRTUAL TABLE IF NOT EXISTS {fts_table} "
            f"USING fts5({col_list}, content='{table}', content_rowid='rowid', tokenize='trigram')"
        )

        # Sync triggers — idempotent thanks to IF NOT EXISTS-style naming.
        conn.execute(
            f"""CREATE TRIGGER IF NOT EXISTS {fts_table}_ai AFTER INSERT ON {table} BEGIN
                INSERT INTO {fts_table}(rowid, {col_list})
                VALUES (new.rowid, {', '.join('new.' + c for c in columns)});
            END"""
        )
        conn.execute(
            f"""CREATE TRIGGER IF NOT EXISTS {fts_table}_ad AFTER DELETE ON {table} BEGIN
                INSERT INTO {fts_table}({fts_table}, rowid, {col_list})
                VALUES ('delete', old.rowid, {', '.join('old.' + c for c in columns)});
            END"""
        )
        conn.execute(
            f"""CREATE TRIGGER IF NOT EXISTS {fts_table}_au AFTER UPDATE ON {table} BEGIN
                INSERT INTO {fts_table}({fts_table}, rowid, {col_list})
                VALUES ('delete', old.rowid, {', '.join('old.' + c for c in columns)});
                INSERT INTO {fts_table}(rowid, {col_list})
                VALUES (new.rowid, {', '.join('new.' + c for c in columns)});
            END"""
        )

        # Fill the index if the table has rows the index has never seen.
        if DatabaseManager._index_needs_filling(conn, table, fts_table):
            logger.info("Building the search index %s for the rows of %s", fts_table, table)
            conn.execute(f"INSERT INTO {fts_table}({fts_table}) VALUES('rebuild')")

    @staticmethod
    def _create_fts5_keyword(conn: sqlite3.Connection, table: str, columns: list[str]) -> None:
        """Create an FTS5 external-content virtual table with porter stemming.

        Same pattern as :meth:`_create_fts5_trigram` but uses the ``porter
        unicode61`` tokenizer for keyword search with stemming, BM25 ranking,
        phrase queries, prefix matching, and boolean operators.
        """
        kw_table = f"{table}_kw"
        col_list = ", ".join(columns)

        conn.execute(
            f"CREATE VIRTUAL TABLE IF NOT EXISTS {kw_table} "
            f"USING fts5({col_list}, content='{table}', content_rowid='rowid', "
            f"tokenize='porter unicode61')"
        )

        conn.execute(
            f"""CREATE TRIGGER IF NOT EXISTS {kw_table}_ai AFTER INSERT ON {table} BEGIN
                INSERT INTO {kw_table}(rowid, {col_list})
                VALUES (new.rowid, {', '.join('new.' + c for c in columns)});
            END"""
        )
        conn.execute(
            f"""CREATE TRIGGER IF NOT EXISTS {kw_table}_ad AFTER DELETE ON {table} BEGIN
                INSERT INTO {kw_table}({kw_table}, rowid, {col_list})
                VALUES ('delete', old.rowid, {', '.join('old.' + c for c in columns)});
            END"""
        )
        conn.execute(
            f"""CREATE TRIGGER IF NOT EXISTS {kw_table}_au AFTER UPDATE ON {table} BEGIN
                INSERT INTO {kw_table}({kw_table}, rowid, {col_list})
                VALUES ('delete', old.rowid, {', '.join('old.' + c for c in columns)});
                INSERT INTO {kw_table}(rowid, {col_list})
                VALUES (new.rowid, {', '.join('new.' + c for c in columns)});
            END"""
        )

        # Fill the index if the table has rows the index has never seen.
        if DatabaseManager._index_needs_filling(conn, table, kw_table):
            logger.info("Building the search index %s for the rows of %s", kw_table, table)
            conn.execute(f"INSERT INTO {kw_table}({kw_table}) VALUES('rebuild')")

    def _backup_sqlite(self, src_path: str, dest_path: str) -> None:
        """Create a consistent backup copy of a SQLite database.

        Creates a consistent copy of `src_path` at `dest_path` using the
        SQLite backup API. Overwrites any existing backup file at dest_path.
        """
        os.makedirs(os.path.dirname(dest_path), exist_ok=True)
        # Use SQLite backup API for safety
        src_conn = sqlite3.connect(src_path)
        try:
            # Remove existing backup to avoid appending old pages
            if os.path.exists(dest_path):
                os.remove(dest_path)
            dest_conn = sqlite3.connect(dest_path)
            try:
                src_conn.backup(dest_conn)
            finally:
                dest_conn.close()
        finally:
            src_conn.close()

    def _rotate_backups(self, directory: str, stem: str, keep: int = 1) -> None:
        """Keep only the newest `keep` backups matching the given stem.

        Backup files are expected to match pattern: f"{stem}.YYYYMMDD-HHMMSS.backup.db".
        Older files beyond the `keep` most recent (by filename) are deleted.
        """
        pattern = os.path.join(directory, f"{stem}.*.backup.db")
        files = sorted(glob.glob(pattern))
        if len(files) <= keep:
            return
        to_delete = files[0 : len(files) - keep]
        for fp in to_delete:
            try:
                os.remove(fp)
                logger.info(f"Pruned old backup: {fp}")
            except Exception as e:
                logger.warning(f"Failed to remove old backup {fp}: {e}")

    def backup_important_databases(self, once_per_day: bool = False) -> Dict[str, str]:
        """Backup history and all_feeds databases with timestamped rotation.

        - Writes timestamped backups alongside the source DBs in the runtime data directory.
        - Keeps only the most recent backup per database, pruning older ones.
        - With ``once_per_day=True``, a database that already has a backup
          from today is not copied again (the copy is as large as the
          database itself); the existing backup's path is returned instead.

        Returns a dict mapping logical db keys to the backup file paths.
        """
        backups = {}
        now = datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
        today = now.split('-')[0]
        mappings = {
            'all_feeds': ('all_feed_entries', self.db_paths['all_feeds']),
            'history': ('matched_entries_history', self.db_paths['history']),
        }
        for key, (stem, path) in mappings.items():
            # Skip if source DB does not yet exist
            if not os.path.exists(path):
                continue
            directory = os.path.dirname(path)
            if once_per_day:
                todays = sorted(glob.glob(os.path.join(directory, f"{stem}.{today}-*.backup.db")))
                if todays:
                    backups[key] = todays[-1]
                    logger.info(f"Database '{key}' already backed up today ({todays[-1]}), skipping")
                    continue
            dest = os.path.join(directory, f"{stem}.{now}.backup.db")
            try:
                self._backup_sqlite(path, dest)
                backups[key] = dest
                logger.info(f"Backed up database '{key}' to {dest}")
                # Rotate: keep only the newest backup
                self._rotate_backups(directory, stem, keep=1)
            except Exception as e:
                logger.error(f"Failed to backup database '{key}' from {path} to {dest}: {e}")
        return backups
    
    def _init_all_feeds_db(self):
        """Initialize the "seen" list (all_feed_entries.db).

        Full (the default): the table, its plain indexes and two search
        indexes. Slim (``database.all_feeds_slim: true``): the same table and
        plain indexes, no search indexes; a full list found here is converted
        (see :meth:`_make_all_feeds_slim`).
        """
        conn = sqlite3.connect(self.db_paths['all_feeds'])
        try:
            self._apply_pragmas(conn)
            conn.execute(_FEED_ENTRIES_TABLE_SQL.format(name='feed_entries'))
            for statement in _FEED_ENTRIES_INDEX_SQL:
                conn.execute(statement)
            conn.commit()

            if self.all_feeds_slim:
                self._make_all_feeds_slim(conn)
            else:
                if self._all_feeds_was_slim(conn):
                    # Going back to a full list: the search indexes are made
                    # and filled now (_index_needs_filling). Rows saved while
                    # the list was slim have no summary and no authors, so a
                    # search finds them by their title only.
                    logger.warning(
                        "The seen list %s has no search index (it was slim, "
                        "database.all_feeds_slim); building it now",
                        self.db_paths['all_feeds'],
                    )
                self._create_fts5_trigram(conn, 'feed_entries', ['title', 'summary', 'authors'])
                self._create_fts5_keyword(conn, 'feed_entries', ['title', 'summary', 'authors'])
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _search_objects(conn: sqlite3.Connection) -> List[str]:
        """Names of the seen list's search indexes and triggers that exist."""
        names = _FEED_ENTRIES_SEARCH_TABLES + _FEED_ENTRIES_SEARCH_TRIGGERS
        placeholders = ','.join('?' * len(names))
        return [
            row[0] for row in conn.execute(
                f"SELECT name FROM sqlite_master WHERE name IN ({placeholders})", names
            )
        ]

    def _all_feeds_was_slim(self, conn: sqlite3.Connection) -> bool:
        """True if the list has rows and none of its search indexes."""
        has_rows = conn.execute("SELECT EXISTS(SELECT 1 FROM feed_entries)").fetchone()[0]
        present = self._search_objects(conn)
        return bool(has_rows) and not any(n in _FEED_ENTRIES_SEARCH_TABLES for n in present)

    def _make_all_feeds_slim(self, conn: sqlite3.Connection) -> None:
        """Make sure the seen list is slim; convert a full one.

        Decided by the database itself, not by remembering anything: a list
        that still has any search index or trigger is converted. Once
        converted, an open does nothing but look at ``sqlite_master`` (and,
        rarely, give free pages back to the disk).
        """
        # Explicit transactions from here on: Python's sqlite3 (3.11) runs
        # CREATE/DROP outside any transaction unless told otherwise, and the
        # conversion must be all or nothing.
        conn.isolation_level = None
        converted = False
        if self._search_objects(conn):
            self._rebuild_all_feeds_slim(conn)
            converted = True
        self._give_back_free_pages(conn, converted)

    def _rebuild_all_feeds_slim(self, conn: sqlite3.Connection) -> None:
        """Convert a full seen list into a slim one, in ONE transaction.

        1. Drop the six triggers, then the two search indexes. (The triggers
           belong to ``feed_entries`` and would also go with it in step 3;
           dropped first, nothing can fire into an index that is gone.)
        2. Copy the rows into a new table with the same definition, keeping
           every column and every row number except summary and authors,
           which become empty text. A copy and not an UPDATE: emptying the
           texts in place leaves each page as full of gaps as before
           (measured: 30.5 MB of table became 30.2 MB); the copy packs the
           rows (the largest list on the site: 132 MB → 11 MB).
        3. Replace the old table by the new one and make its indexes again.

        If anything fails, or the process is killed, nothing has changed:
        the transaction is rolled back (at the next open, by SQLite, from the
        journal). While it runs, that journal — next to the list — can be as
        large as the list itself.
        """
        path = self.db_paths['all_feeds']
        logger.info("Converting the seen list %s into a slim one (database.all_feeds_slim)", path)
        conn.execute('BEGIN IMMEDIATE')
        try:
            for name in _FEED_ENTRIES_SEARCH_TRIGGERS:
                conn.execute(f'DROP TRIGGER IF EXISTS {name}')
            for name in _FEED_ENTRIES_SEARCH_TABLES:
                conn.execute(f'DROP TABLE IF EXISTS {name}')

            before = conn.execute('SELECT COUNT(*) FROM feed_entries').fetchone()[0]
            conn.execute('DROP TABLE IF EXISTS feed_entries_slim_new')
            conn.execute(_FEED_ENTRIES_TABLE_SQL.format(name='feed_entries_slim_new'))
            conn.execute(
                """
                INSERT INTO feed_entries_slim_new
                    (rowid, entry_id, feed_name, title, link, summary, authors,
                     published_date, first_seen, last_seen)
                SELECT rowid, entry_id, feed_name, title, link, '', '',
                       published_date, first_seen, last_seen
                FROM feed_entries ORDER BY rowid
                """
            )
            after = conn.execute('SELECT COUNT(*) FROM feed_entries_slim_new').fetchone()[0]
            if after != before:
                raise RuntimeError(f'slim copy of the seen list has {after} rows, not {before}')

            conn.execute('DROP TABLE feed_entries')
            # Renames the table's own unique indexes along with it
            conn.execute('ALTER TABLE feed_entries_slim_new RENAME TO feed_entries')
            for statement in _FEED_ENTRIES_INDEX_SQL:
                conn.execute(statement)
            conn.execute('COMMIT')
        except BaseException:
            if conn.in_transaction:
                conn.execute('ROLLBACK')
            raise
        logger.info("Seen list %s is slim now (%d entries kept)", path, before)

    def _give_back_free_pages(self, conn: sqlite3.Connection, converted: bool) -> None:
        """Hand the seen list's unused pages back to the disk.

        Dropping or shrinking tables does not make a SQLite file smaller: the
        pages go on a free list. ``PRAGMA incremental_vacuum`` moves them to
        the end of the file and cuts them off — possible only in a database
        made with ``auto_vacuum = INCREMENTAL`` (2), which this package has
        asked for since its 0.4 releases. Never a full ``VACUUM``: it builds a
        complete temporary copy, which may not fit where temporary files go.

        Done right after a conversion, and at a later open when more than
        ``SLIM_VACUUM_FREE_SHARE`` of the file is free (a conversion whose
        vacuum was cut short). In steps of ``SLIM_VACUUM_CHUNK_PAGES`` pages,
        each its own transaction, for at most ``SLIM_VACUUM_SECONDS``.
        """
        if conn.execute('PRAGMA auto_vacuum').fetchone()[0] != 2:
            return
        free = conn.execute('PRAGMA freelist_count').fetchone()[0]
        pages = conn.execute('PRAGMA page_count').fetchone()[0]
        if not free:
            return
        if not converted and free <= pages * self.SLIM_VACUUM_FREE_SHARE:
            return
        deadline = time.monotonic() + self.SLIM_VACUUM_SECONDS
        while free and time.monotonic() < deadline:
            # executescript, not execute: run through execute() the pragma
            # frees ONE page per call, whatever number it is given (Python's
            # sqlite3 steps the statement once).
            conn.executescript(f'PRAGMA incremental_vacuum({self.SLIM_VACUUM_CHUNK_PAGES});')
            remaining = conn.execute('PRAGMA freelist_count').fetchone()[0]
            if remaining >= free:
                break   # no progress: leave it for another time
            free = remaining

    def _init_history_db(self):
        """Initialize the historical matches database.

        Creates the `matched_entries` table if missing. If present but
        missing required columns (abstract, doi, topics), it recreates the
        table for testing simplicity.
        """
        conn = sqlite3.connect(self.db_paths['history'])
        self._apply_pragmas(conn)
        cursor = conn.cursor()

        # Inspect existing table
        cursor.execute("PRAGMA table_info(matched_entries)")
        info = cursor.fetchall()
        columns = {row[1] for row in info}

        required_columns = {
            'entry_id', 'feed_name', 'topics', 'title', 'link', 'summary',
            'authors', 'abstract', 'doi', 'published_date', 'matched_date',
            'llm_summary', 'paper_qa_summary', 'rank_score'
        }

        # If table exists, try lightweight migrations for new columns; otherwise recreate
        if len(columns) > 0:
            # Add new optional columns if missing (non-destructive)
            if 'llm_summary' not in columns:
                try:
                    cursor.execute("ALTER TABLE matched_entries ADD COLUMN llm_summary TEXT")
                    columns.add('llm_summary')
                except Exception as e:
                    logger.debug(f"Column llm_summary may already exist: {e}")
            if 'paper_qa_summary' not in columns:
                try:
                    cursor.execute("ALTER TABLE matched_entries ADD COLUMN paper_qa_summary TEXT")
                    columns.add('paper_qa_summary')
                except Exception as e:
                    logger.debug(f"Column paper_qa_summary may already exist: {e}")
            if 'rank_score' not in columns:
                try:
                    cursor.execute("ALTER TABLE matched_entries ADD COLUMN rank_score REAL")
                    columns.add('rank_score')
                except Exception as e:
                    logger.debug(f"Column rank_score may already exist: {e}")

        need_recreate = (len(columns) == 0) or (not required_columns.issubset(columns))

        if need_recreate:
            cursor.execute('''
                CREATE TABLE matched_entries (
                    entry_id TEXT PRIMARY KEY,
                    feed_name TEXT NOT NULL,
                    topics TEXT NOT NULL,
                    title TEXT NOT NULL,
                    link TEXT NOT NULL,
                    summary TEXT,
                    authors TEXT,
                    abstract TEXT,
                    doi TEXT,
                    published_date TEXT,
                    matched_date TEXT DEFAULT (datetime('now')),
                    llm_summary TEXT,
                    paper_qa_summary TEXT,
                    rank_score REAL
                )
            ''')
        
        cursor.execute('''
            CREATE INDEX IF NOT EXISTS idx_matched_entries_topics 
            ON matched_entries(topics)
        ''')
        
        cursor.execute('''
            CREATE INDEX IF NOT EXISTS idx_matched_entries_matched_date 
            ON matched_entries(matched_date)
        ''')
        
        cursor.execute('''
            CREATE INDEX IF NOT EXISTS idx_matched_entries_entry_id
            ON matched_entries(entry_id)
        ''')

        self._create_fts5_trigram(conn, 'matched_entries', ['title', 'summary', 'abstract', 'authors'])
        self._create_fts5_keyword(conn, 'matched_entries', ['title', 'summary', 'abstract', 'authors'])

        # Cross-paper syntheses (the ``synthesize`` command): one row per
        # generated text. ``content`` is a JSON object, see save_synthesis().
        # IF NOT EXISTS brings databases of earlier versions up to date.
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS syntheses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                topic TEXT NOT NULL,
                period_start TEXT NOT NULL,
                period_end TEXT NOT NULL,
                paper_count INTEGER NOT NULL,
                model TEXT,
                created TEXT NOT NULL DEFAULT (datetime('now')),
                content TEXT NOT NULL
            )
        ''')
        cursor.execute('''
            CREATE INDEX IF NOT EXISTS idx_syntheses_topic_created
            ON syntheses(topic, created)
        ''')

        conn.commit()
        conn.close()

    def _init_current_db(self):
        """Initialize the current run processing database.

        Uses a composite primary key on (id, topic) so the same entry can
        exist once per topic.
        Creates the `entries` table if missing. If present but missing
        required columns (abstract, doi), it recreates the table for
        testing simplicity.
        """
        conn = sqlite3.connect(self.db_paths['current'])
        self._apply_pragmas(conn)
        cursor = conn.cursor()

        # Inspect existing table
        cursor.execute("PRAGMA table_info(entries)")
        info = cursor.fetchall()
        columns = {row[1] for row in info}

        required_columns = {
            'id', 'topic', 'feed_name', 'title', 'link', 'summary', 'authors',
            'abstract', 'doi', 'published_date', 'discovered_date', 'status',
            'rank_score', 'rank_reasoning', 'llm_summary'
        }
        need_recreate = (len(columns) == 0) or (not required_columns.issubset(columns))

        if need_recreate:
            # Drop ALL FTS virtual tables and sync triggers that reference 'entries'
            cursor.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND (name LIKE 'entries_fts%' OR name LIKE 'entries_kw%')"
            )
            for (fts_name,) in cursor.fetchall():
                cursor.execute(f'DROP TABLE IF EXISTS {fts_name}')
            cursor.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' "
                "AND name LIKE 'entries_%'"
            )
            for (trig_name,) in cursor.fetchall():
                cursor.execute(f'DROP TRIGGER IF EXISTS {trig_name}')
            cursor.execute('DROP TABLE IF EXISTS entries')
            cursor.execute('''
                CREATE TABLE entries (
                    id TEXT NOT NULL,
                    topic TEXT NOT NULL,
                    feed_name TEXT NOT NULL,
                    title TEXT NOT NULL,
                    link TEXT NOT NULL,
                    summary TEXT,
                    authors TEXT,
                    abstract TEXT,
                    doi TEXT,
                    published_date TEXT,
                    discovered_date TEXT DEFAULT (datetime('now')),
                    status TEXT DEFAULT 'new' CHECK(status IN ('new', 'filtered', 'ranked', 'summarized')),
                    rank_score REAL,
                    rank_reasoning TEXT,
                    llm_summary TEXT,
                    paper_qa_summary TEXT,
                    PRIMARY KEY (id, topic),
                    UNIQUE(feed_name, topic, id)
                )
            ''')
        else:
            # Lightweight migrations for new optional columns
            if 'paper_qa_summary' not in columns:
                try:
                    cursor.execute("ALTER TABLE entries ADD COLUMN paper_qa_summary TEXT")
                except Exception as e:
                    logger.debug(f"Column paper_qa_summary may already exist in entries table: {e}")

        cursor.execute('''
            CREATE INDEX IF NOT EXISTS idx_entries_topic_status
            ON entries(topic, status)
        ''')

        self._create_fts5_trigram(conn, 'entries', ['title', 'summary', 'abstract', 'authors'])
        self._create_fts5_keyword(conn, 'entries', ['title', 'summary', 'abstract', 'authors'])
        conn.commit()
        conn.close()

    # Query parameters that publishers append to feed links for tracking only
    # (Wiley/Atypon ``?af=R``, Cell ``?rss=yes``, ``utm_*``). They are removed
    # before hashing; every other parameter is kept, because some feeds
    # (Optica ``abstract.cfm?URI=...``, WordPress ``/?p=...``) tell their
    # papers apart only by the query string.
    TRACKING_QUERY_PARAMS = frozenset({
        "af", "rss", "ref", "source", "via",
        "fbclid", "gclid", "mc_cid", "mc_eid", "cookieset",
    })

    @classmethod
    def _strip_tracking_params(cls, query: str) -> str:
        """Drop tracking parameters from a raw query string, keeping the rest verbatim."""
        kept = []
        for part in query.split("&"):
            if not part:
                continue
            key = urllib.parse.unquote_plus(part.split("=", 1)[0]).lower()
            if key.startswith("utm_") or key in cls.TRACKING_QUERY_PARAMS:
                continue
            kept.append(part)
        return "&".join(kept)

    def compute_entry_id(self, entry: Dict[str, Any]) -> str:
        """Generate a stable SHA-1 based ID for a feed entry.

        Hashes the entry's ``id`` (or ``link``) without its fragment and
        tracking query parameters. A link whose query held only tracking
        parameters hashes exactly as it did when the whole query was dropped,
        so existing rows keep their keys.
        """
        candidate = entry.get("id") or entry.get("link")
        if candidate:
            parsed = urllib.parse.urlparse(candidate)
            candidate = urllib.parse.urlunparse(
                parsed._replace(query=self._strip_tracking_params(parsed.query), fragment="")
            )
            return hashlib.sha1(candidate.encode("utf-8")).hexdigest()

        parts = [
            entry.get("title", ""),
            entry.get("published", entry.get("updated", "")),
        ]
        concat = "||".join(parts)
        return hashlib.sha1(concat.encode("utf-8")).hexdigest()
    
    def is_new_entry(self, title: str) -> bool:
        """Check if an entry is new (title not in all_feed_entries.db)."""
        with self.get_connection('all_feeds', row_factory=False) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT 1 FROM feed_entries WHERE title = ?",
                (title,)
            )
            result = cursor.fetchone()
            return result is None

    def filter_new_titles(self, titles: List[str]) -> set:
        """Return the subset of *titles* not yet in all_feed_entries.db.

        Uses one connection for the whole batch instead of one per title.
        """
        unique = set(titles)
        if not unique:
            return set()
        with self.get_connection('all_feeds', row_factory=False) as conn:
            cursor = conn.cursor()
            known = {
                t for t in unique
                if cursor.execute(
                    "SELECT 1 FROM feed_entries WHERE title = ? LIMIT 1", (t,)
                ).fetchone() is not None
            }
        return unique - known

    def save_feed_entry(self, entry: Dict[str, Any], feed_name: str, entry_id: str):
        """Save an entry to all_feed_entries.db with proper date formatting."""
        self.save_feed_entries([(entry, feed_name, entry_id)])

    def save_feed_entries(self, items: List[tuple]) -> None:
        """Save ``(entry, feed_name, entry_id)`` tuples to all_feed_entries.db.

        Uses a single connection and ``executemany``. ``first_seen`` is kept
        from any earlier row with the same title. A slim list
        (``database.all_feeds_slim``) stores no summary and no authors: empty
        text, as a full list stores a missing one.
        """
        rows = []
        for entry, feed_name, entry_id in items:
            title = entry.get('title', '').strip()
            if self.all_feeds_slim:
                summary, authors = '', ''
            else:
                summary = entry.get('summary', entry.get('description', ''))
                authors = self._extract_authors(entry)
            rows.append((
                entry_id, feed_name,
                title,
                entry.get('link', ''),
                summary,
                authors,
                # Ensure published_date is in YYYY-MM-DD format
                self._format_published_date(entry),
                title,  # for COALESCE subquery
            ))
        if not rows:
            return
        with self.get_connection('all_feeds', row_factory=False) as conn:
            conn.executemany('''
                INSERT OR REPLACE INTO feed_entries
                (entry_id, feed_name, title, link, summary, authors, published_date,
                 first_seen, last_seen)
                VALUES (?, ?, ?, ?, ?, ?, ?,
                        COALESCE((SELECT first_seen FROM feed_entries WHERE title = ?), datetime('now')),
                        datetime('now'))
            ''', rows)

    # Note: helper methods `is_entry_in_history` and `get_entry_topics_from_history`
    # were unused and have been removed to reduce surface area.
    
    def save_matched_entry(self, entry: Dict[str, Any], feed_name: str, topic: str, entry_id: str):
        """Save a matched entry to matched_entries_history.db, merging topics if entry already exists."""
        with self.get_connection('history', row_factory=False) as conn:
            cursor = conn.cursor()

            # Check if entry already exists in history
            cursor.execute(
                "SELECT topics FROM matched_entries WHERE entry_id = ?",
                (entry_id,)
            )
            existing = cursor.fetchone()

            if existing:
                # Entry exists, merge the new topic with existing topics
                existing_topics = existing[0].split(', ') if existing[0] else []
                if topic not in existing_topics:
                    existing_topics.append(topic)
                    merged_topics = ', '.join(sorted(existing_topics))

                    cursor.execute('''
                        UPDATE matched_entries
                        SET topics = ?, matched_date = datetime('now')
                        WHERE entry_id = ?
                    ''', (merged_topics, entry_id))

                    logger.debug(f"Updated entry {entry_id[:8]}... with merged topics: {merged_topics}")
                else:
                    logger.debug(f"Entry {entry_id[:8]}... already has topic '{topic}', skipping")
            else:
                # New entry, insert it
                authors = self._extract_authors(entry)
                published_date = self._format_published_date(entry)
                doi = self._extract_doi(entry)
                rank_value = entry.get('rank_score')
                if rank_value is not None:
                    try:
                        rank_value = float(rank_value)
                    except (TypeError, ValueError):
                        rank_value = None

                cursor.execute('''
                    INSERT INTO matched_entries
                    (entry_id, feed_name, topics, title, link, summary, authors, abstract, doi,
                     published_date, matched_date, rank_score)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'), ?)
                ''', (
                    entry_id, feed_name, topic,
                    entry.get('title', ''),
                    entry.get('link', ''),
                    entry.get('summary', entry.get('description', '')),
                    authors,
                    None,  # abstract to be populated later (Crossref)
                    doi,
                    published_date,
                    rank_value
                ))

                logger.debug(f"Added new entry {entry_id[:8]}... to history database with topic: {topic}")
    
    def save_current_entry(self, entry: Dict[str, Any], feed_name: str, topic: str, entry_id: str):
        """Save an entry to papers.db for current run processing."""
        with self.get_connection('current', row_factory=False) as conn:
            cursor = conn.cursor()

            authors = self._extract_authors(entry)
            published_date = self._format_published_date(entry)
            doi = self._extract_doi(entry)

            cursor.execute('''
                INSERT OR REPLACE INTO entries
                (id, topic, feed_name, title, link, summary, authors, abstract, doi,
                 published_date, discovered_date, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'), 'filtered')
            ''', (
                entry_id, topic, feed_name,
                entry.get('title', ''),
                entry.get('link', ''),
                entry.get('summary', entry.get('description', '')),
                authors,
                None,  # abstract to be populated later (Crossref)
                doi,
                published_date,
            ))
    
    def get_current_entries(self, topic: str = None, status: str = None) -> List[Dict[str, Any]]:
        """Get entries from papers.db with optional filtering."""
        with self.get_connection('current', row_factory=True) as conn:
            cursor = conn.cursor()

            query = "SELECT * FROM entries WHERE 1=1"
            params = []

            if topic:
                query += " AND topic = ?"
                params.append(topic)

            if status:
                query += " AND status = ?"
                params.append(status)

            query += " ORDER BY discovered_date DESC"

            cursor.execute(query, params)
            rows = cursor.fetchall()

            # Convert Row objects to dicts
            return [dict(row) for row in rows]
    
    # Note: `get_entries_for_html_generation` has been removed; HTML generation
    # reads via `get_current_entries` directly.
    
    def clear_current_db(self):
        """Clear the current run database.

        Drops and recreates the entries table (and its FTS indexes)
        rather than issuing DELETE, which avoids FTS corruption if
        the index is out of sync with the content table.
        """
        with self.get_connection('current', row_factory=False) as conn:
            cursor = conn.cursor()
            # Drop FTS virtual tables
            for suffix in ('_fts', '_kw'):
                cursor.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    f"AND name LIKE 'entries{suffix}%'"
                )
                for (name,) in cursor.fetchall():
                    cursor.execute(f"DROP TABLE IF EXISTS {name}")
            # Drop sync triggers
            cursor.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' "
                "AND name LIKE 'entries_%'"
            )
            for (name,) in cursor.fetchall():
                cursor.execute(f"DROP TRIGGER IF EXISTS {name}")
            cursor.execute("DROP TABLE IF EXISTS entries")
        # Reinitialize clean table + FTS indexes
        self._init_current_db()

    def update_entry_rank(self, entry_id: str, topic: str, score: float | None, reasoning: str | None = None) -> None:
        """Update rank_score (and optionally rank_reasoning) for a single entry.

        Args:
            entry_id: Entry identifier (sha1 or normalized link id)
            topic: Topic name (composite key component)
            score: Rank score to persist (cosine similarity or None)
            reasoning: Optional concise reasoning string
        """
        with self.get_connection('current', row_factory=False) as conn:
            cursor = conn.cursor()
            if reasoning is None:
                cursor.execute(
                    "UPDATE entries SET rank_score = ?, status = 'ranked' WHERE id = ? AND topic = ?",
                    (score, entry_id, topic),
                )
            else:
                cursor.execute(
                    "UPDATE entries SET rank_score = ?, rank_reasoning = ?, status = 'ranked' WHERE id = ? AND topic = ?",
                    (score, reasoning, entry_id, topic),
                )

    def update_history_rank(self, entry_id: str, score: float | None) -> None:
        """Update the historical rank_score, keeping the highest score seen."""
        with self.get_connection('history', row_factory=False) as conn:
            cursor = conn.cursor()
            if score is None:
                cursor.execute(
                    "UPDATE matched_entries SET rank_score = NULL WHERE entry_id = ?",
                    (entry_id,),
                )
            else:
                score_val = float(score)
                cursor.execute(
                    """
                    UPDATE matched_entries
                    SET rank_score = CASE
                        WHEN rank_score IS NULL OR rank_score < ?
                        THEN ?
                        ELSE rank_score
                    END
                    WHERE entry_id = ?
                    """,
                    (score_val, score_val, entry_id),
                )
    
    def purge_old_entries(self, days: int):
        """Remove entries from the most recent N days (including today) based on publication date (YYYY-MM-DD)."""
        start_date = (datetime.datetime.now().date() - datetime.timedelta(days=days - 1)).isoformat()
        end_date = datetime.datetime.now().date().isoformat()
        
        logger.info(f"Purging entries from {start_date} to {end_date} (last {days} days)")

        # Purge from all_feed_entries.db based on publication_date
        with self.get_connection('all_feeds', row_factory=False) as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                DELETE FROM feed_entries
                WHERE published_date IS NOT NULL
                  AND TRIM(published_date) != ''
                  AND DATE(published_date) BETWEEN DATE(?) AND DATE(?)
                """,
                (start_date, end_date),
            )
            deleted_count = cursor.rowcount
            logger.info(f"Purged {deleted_count} entries from all_feed_entries.db")

        # Purge from matched_entries_history.db based on published_date
        with self.get_connection('history', row_factory=False) as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                DELETE FROM matched_entries
                WHERE published_date IS NOT NULL
                  AND TRIM(published_date) != ''
                  AND DATE(published_date) BETWEEN DATE(?) AND DATE(?)
                """,
                (start_date, end_date),
            )
            deleted_count = cursor.rowcount
            logger.info(f"Purged {deleted_count} entries from matched_entries_history.db")

        # Purge from papers.db based on published_date
        with self.get_connection('current', row_factory=False) as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                DELETE FROM entries
                WHERE published_date IS NOT NULL
                  AND TRIM(published_date) != ''
                  AND DATE(published_date) BETWEEN DATE(?) AND DATE(?)
                """,
                (start_date, end_date),
            )
            deleted_count = cursor.rowcount
            logger.info(f"Purged {deleted_count} entries from papers.db")

    def delete_all_feeds_older_than(self, days: int) -> int:
        """Delete entries from all_feed_entries.db older than `days` days.

        Removes rows whose publication date is strictly older than
        ``today - days`` (based on YYYY-MM-DD ``published_date``). Rows with a
        missing/blank ``published_date`` are left untouched. Returns the number
        of rows deleted.
        """
        cutoff_date = (datetime.datetime.now().date() - datetime.timedelta(days=days)).isoformat()
        logger.info(f"Deleting all_feed_entries older than {cutoff_date} (> {days} days)")

        with self.get_connection('all_feeds', row_factory=False) as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                DELETE FROM feed_entries
                WHERE published_date IS NOT NULL
                  AND TRIM(published_date) != ''
                  AND DATE(published_date) < DATE(?)
                """,
                (cutoff_date,),
            )
            deleted_count = cursor.rowcount
            logger.info(f"Deleted {deleted_count} old entries from all_feed_entries.db")
        return deleted_count

    def _extract_authors(self, entry: Dict[str, Any]) -> str:
        """Extract authors string from entry."""
        authors = entry.get('authors', [])
        if authors:
            return ', '.join(author.get('name', '') for author in authors)
        return entry.get('author', '')
    
    def _format_published_date(self, entry: Dict[str, Any]) -> str:
        """Ensure published date is in YYYY-MM-DD format."""
        import time
        
        # Try to get parsed date first
        entry_published = entry.get('published_parsed') or entry.get('updated_parsed')
        if entry_published and isinstance(entry_published, time.struct_time):
            return datetime.date(*entry_published[:3]).isoformat()
        
        # Try string dates
        published_str = entry.get('published') or entry.get('updated', '')
        if published_str:
            try:
                # Try parsing common date formats
                for fmt in ['%Y-%m-%d', '%Y-%m-%dT%H:%M:%S%z', '%a, %d %b %Y %H:%M:%S %z']:
                    try:
                        dt = datetime.datetime.strptime(published_str[:19], fmt[:19])
                        return dt.date().isoformat()
                    except ValueError:
                        continue
                
                # If all parsing fails, try to extract YYYY-MM-DD if present
                import re
                match = re.search(r'(\d{4}-\d{2}-\d{2})', published_str)
                if match:
                    return match.group(1)
            except (ValueError, TypeError, re.error) as e:
                logger.debug(f"Failed to parse published date '{published_str}': {e}")

        # Fallback to current date
        return datetime.date.today().isoformat()

    def _extract_doi(self, entry: Dict[str, Any]) -> Optional[str]:
        """Best-effort DOI extraction from common RSS fields.

        Enhanced to also scan text-bearing fields often used by publishers,
        including 'summary', 'summary_detail.value', and 'content[].value'.
        Returns a DOI string if found, otherwise None.
        """
        return extract_doi_from_entry(entry)

    @contextmanager
    def get_connection(self, db_key: str = 'current', row_factory: bool = True):
        """Context manager for database connections with automatic commit/rollback.

        Args:
            db_key: Which database to connect to ('current', 'history', 'all_feeds')
            row_factory: If True, use sqlite3.Row factory for dict-like row access

        Yields:
            sqlite3.Connection: Database connection

        Example:
            with db.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT * FROM entries")
                # Auto-commits on success, auto-closes always
        """
        conn = sqlite3.connect(self.db_paths[db_key])
        if row_factory:
            conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def iter_targets(self, topic: Optional[str] = None, min_rank: Optional[float] = None) -> Iterator[sqlite3.Row]:
        """Iterator for entries that need abstract fetching.

        Args:
            topic: Optional topic filter (if None, fetches all topics)
            min_rank: Optional minimum rank score filter

        Yields:
            sqlite3.Row: Database rows with dict-like access
        """
        with self.get_connection('current') as conn:
            cursor = conn.cursor()

            query = """
                SELECT id, topic, doi, abstract, rank_score, title,
                       feed_name, summary, link, authors, published_date
                FROM entries
                WHERE 1=1
            """
            params = []

            if topic:
                query += " AND topic = ?"
                params.append(topic)

            if min_rank is not None:
                query += " AND rank_score >= ?"
                params.append(min_rank)

            query += " ORDER BY rank_score DESC"

            cursor.execute(query, params)
            for row in cursor:
                yield row

    def update_abstracts_batch(self, updates: List[tuple]) -> int:
        """Batch update abstracts for multiple entries.

        Args:
            updates: List of (abstract, doi, entry_id, topic) tuples

        Returns:
            Number of rows updated
        """
        if not updates:
            return 0

        with self.get_connection('current') as conn:
            cursor = conn.cursor()
            cursor.executemany(
                "UPDATE entries SET abstract = ?, doi = ? WHERE id = ? AND topic = ?",
                updates
            )
            return cursor.rowcount

    def update_history_abstracts_batch(self, updates: List[tuple]) -> int:
        """Batch update abstracts in history database.

        Args:
            updates: List of (abstract, doi, entry_id) tuples

        Returns:
            Number of rows updated
        """
        if not updates:
            return 0

        with self.get_connection('history') as conn:
            cursor = conn.cursor()
            cursor.executemany(
                "UPDATE matched_entries SET abstract = ?, doi = ? WHERE entry_id = ?",
                updates
            )
            return cursor.rowcount

    def get_entries_by_criteria(self,
                                 topic: Optional[str] = None,
                                 min_rank: Optional[float] = None,
                                 status: Optional[str] = None,
                                 has_doi: Optional[bool] = None,
                                 order_by: str = 'rank_score DESC') -> List[sqlite3.Row]:
        """Flexible query builder for entries with various criteria.

        Args:
            topic: Optional topic filter
            min_rank: Optional minimum rank score
            status: Optional status filter
            has_doi: If True, only entries with DOI; if False, only without DOI
            order_by: ORDER BY clause (default: 'rank_score DESC')

        Returns:
            List of sqlite3.Row objects with dict-like access
        """
        with self.get_connection('current') as conn:
            cursor = conn.cursor()

            query = "SELECT * FROM entries WHERE 1=1"
            params = []

            if topic:
                query += " AND topic = ?"
                params.append(topic)

            if min_rank is not None:
                query += " AND rank_score >= ?"
                params.append(min_rank)

            if status:
                query += " AND status = ?"
                params.append(status)

            if has_doi is True:
                query += " AND doi IS NOT NULL AND doi != ''"
            elif has_doi is False:
                query += " AND (doi IS NULL OR doi = '')"

            query += f" ORDER BY {order_by}"

            cursor.execute(query, params)
            return cursor.fetchall()

    def iter_history_entries(self, entry_ids: List[str]) -> Iterator[sqlite3.Row]:
        """Iterator for history entries by ID.

        Args:
            entry_ids: List of entry IDs to fetch

        Yields:
            sqlite3.Row: Database rows with dict-like access
        """
        if not entry_ids:
            return

        with self.get_connection('history') as conn:
            cursor = conn.cursor()
            placeholders = ','.join(['?'] * len(entry_ids))
            query = f"""
                SELECT entry_id, feed_name, topics, title, link, summary,
                       doi, matched_date, abstract, rank_score
                FROM matched_entries
                WHERE entry_id IN ({placeholders})
            """
            cursor.execute(query, entry_ids)
            for row in cursor:
                yield row

    # ------------------------------------------------------------------
    # Cross-paper synthesis (used by the ``synthesize`` command)
    # ------------------------------------------------------------------

    @staticmethod
    def _sqlite_datetime(value) -> str:
        """Format a datetime (naive = UTC) or pass a string through, as SQLite's ``datetime('now')`` writes it."""
        if isinstance(value, datetime.datetime):
            if value.tzinfo is not None:
                value = value.astimezone(datetime.timezone.utc).replace(tzinfo=None)
            return value.strftime('%Y-%m-%d %H:%M:%S')
        return str(value)

    def get_history_matches(
        self,
        topic: str,
        since=None,
        until=None,
        min_rank: Optional[float] = None,
        limit: Optional[int] = None,
    ) -> tuple:
        """Papers of *topic* in the history database, by the time they were matched.

        Args:
            topic: Topic key. Matched as an exact member of the comma-joined
                ``topics`` column — ``rg`` does not match a paper of ``org``.
            since: Only papers with ``matched_date`` later than this (UTC
                datetime or ``'YYYY-MM-DD HH:MM:SS'`` string). None = no lower bound.
            until: Only papers with ``matched_date`` up to and including this.
            min_rank: Only papers with at least this ``rank_score`` (papers
                without a score are left out when a minimum is given).
            limit: At most this many rows (best score first).

        Returns:
            ``(rows, total)``: the rows (highest ``rank_score`` first, unscored
            papers last) and the number of papers that satisfied the
            conditions before ``limit`` was applied.
        """
        # ``topics`` holds e.g. "catalysis, primary". Strip the blanks and wrap
        # both sides in commas, then look for ",<topic>,": exact membership
        # without LIKE (a topic key may contain "_" or "%").
        conditions = ["instr(',' || REPLACE(topics, ' ', '') || ',', ',' || ? || ',') > 0"]
        params: List[Any] = [str(topic).replace(' ', '')]
        if since is not None:
            conditions.append("matched_date > ?")
            params.append(self._sqlite_datetime(since))
        if until is not None:
            conditions.append("matched_date <= ?")
            params.append(self._sqlite_datetime(until))
        if min_rank is not None:
            conditions.append("rank_score >= ?")
            params.append(float(min_rank))
        where = " AND ".join(conditions)

        query = f"""
            SELECT entry_id, feed_name, topics, title, link, summary, authors,
                   abstract, doi, published_date, matched_date, rank_score
            FROM matched_entries
            WHERE {where}
            ORDER BY rank_score IS NULL, rank_score DESC, matched_date DESC, entry_id
        """
        row_params = list(params)
        if limit is not None:
            query += " LIMIT ?"
            row_params.append(int(limit))

        with self.get_connection('history') as conn:
            cursor = conn.cursor()
            total = cursor.execute(
                f"SELECT COUNT(*) FROM matched_entries WHERE {where}", params
            ).fetchone()[0]
            rows = cursor.execute(query, row_params).fetchall()
        return rows, total

    def save_synthesis(
        self,
        topic: str,
        period_start,
        period_end,
        paper_count: int,
        model: Optional[str],
        content: Dict[str, Any],
    ) -> int:
        """Store one cross-paper synthesis in the history database; returns its row id.

        ``content`` is stored as JSON. The ``synthesize`` command writes::

            {"overview": str,
             "themes": [{"title": str, "description": str, "papers": [int, ...]}],
             "papers": [{"entry_id": str, "title": str, "link": str, "feed_name": str}, ...]}

        where the numbers in ``themes[].papers`` are positions in ``papers``
        (0-based).
        """
        with self.get_connection('history', row_factory=False) as conn:
            cursor = conn.execute(
                """
                INSERT INTO syntheses (topic, period_start, period_end, paper_count, model, content)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    topic,
                    self._sqlite_datetime(period_start),
                    self._sqlite_datetime(period_end),
                    int(paper_count),
                    model,
                    json.dumps(content, ensure_ascii=False),
                ),
            )
            return cursor.lastrowid

    def get_latest_synthesis(self, topic: str) -> Optional[Dict[str, Any]]:
        """The most recently stored synthesis of *topic*, or None.

        Returns a dict with ``topic``, ``period_start``, ``period_end``,
        ``paper_count``, ``model``, ``created`` (all as stored) and
        ``content`` (the parsed JSON object). A row whose content is not a
        JSON object is treated as absent.
        """
        with self.get_connection('history') as conn:
            row = conn.execute(
                """
                SELECT topic, period_start, period_end, paper_count, model, created, content
                FROM syntheses
                WHERE topic = ?
                ORDER BY created DESC, id DESC
                LIMIT 1
                """,
                (topic,),
            ).fetchone()
        if row is None:
            return None
        try:
            content = json.loads(row['content'])
        except (TypeError, ValueError):
            return None
        if not isinstance(content, dict):
            return None
        result = {key: row[key] for key in ('topic', 'period_start', 'period_end', 'paper_count', 'model', 'created')}
        result['content'] = content
        return result

    # ------------------------------------------------------------------
    # General-purpose query (used by the ``query`` CLI command)
    # ------------------------------------------------------------------

    _TABLE_MAP = {
        'current': 'entries',
        'history': 'matched_entries',
        'all_feeds': 'feed_entries',
    }

    _DATE_COL_MAP = {
        'current': 'published_date',
        'history': 'published_date',
        'all_feeds': 'published_date',
    }

    def query_entries(
        self,
        db_key: str = 'current',
        topic: Optional[str] = None,
        min_rank: Optional[float] = None,
        status: Optional[str] = None,
        has_doi: Optional[bool] = None,
        has_abstract: Optional[bool] = None,
        since: Optional[str] = None,
        until: Optional[str] = None,
        search: Optional[str] = None,
        fuzzy: Optional[str] = None,
        order_by: str = 'rank_score DESC',
        limit: int = 20,
        offset: int = 0,
    ) -> tuple:
        """General-purpose query across any of the three databases.

        Args:
            db_key: ``'current'``, ``'history'``, or ``'all_feeds'``
            topic: Topic filter (exact match for current, LIKE for history)
            min_rank: Minimum rank_score threshold
            status: Status filter (current DB only)
            has_doi: If True only entries with DOI, if False only without
            has_abstract: If True only entries with abstract
            since: Published on or after this date (YYYY-MM-DD)
            until: Published on or before this date (YYYY-MM-DD)
            search: FTS5 keyword search on title + abstract/summary (supports
                phrases ``"..."``, prefix ``term*``, boolean ``AND/OR/NOT``)
            fuzzy: Fuzzy text search via FTS5 trigram (min 3 chars, mutually
                exclusive with *search*)
            order_by: SQL ORDER BY clause
            limit: Max rows (0 = unlimited)
            offset: Skip first N rows

        Returns:
            ``(rows, total_count)`` where *rows* is a list of dicts and
            *total_count* is the count before LIMIT/OFFSET.
        """
        if search and fuzzy:
            raise ValueError("--search and --fuzzy are mutually exclusive")
        if fuzzy and len(fuzzy) < 3:
            raise ValueError("--fuzzy requires at least 3 characters (trigram tokenizer minimum)")
        table = self._TABLE_MAP[db_key]
        date_col = self._DATE_COL_MAP[db_key]

        conditions: list[str] = []
        params: list = []

        # Topic
        if topic:
            if db_key == 'history':
                conditions.append("topics LIKE ?")
                params.append(f"%{topic}%")
            elif db_key == 'current':
                conditions.append("topic = ?")
                params.append(topic)
            # all_feeds has no topic column — silently ignored

        # Rank
        if min_rank is not None:
            conditions.append("rank_score >= ?")
            params.append(min_rank)

        # Status
        if status:
            conditions.append("status = ?")
            params.append(status)

        # DOI
        if has_doi is True:
            conditions.append("doi IS NOT NULL AND doi != ''")
        elif has_doi is False:
            conditions.append("(doi IS NULL OR doi = '')")

        # Abstract
        if has_abstract is True:
            conditions.append("abstract IS NOT NULL AND abstract != ''")

        # Date range
        if since:
            conditions.append(f"{date_col} >= ?")
            params.append(since)
        if until:
            conditions.append(f"{date_col} <= ?")
            params.append(until)

        # Keyword search via FTS5 (porter stemming, BM25 ranking)
        kw_table = f"{table}_kw"
        if search:
            conditions.append(
                f"rowid IN (SELECT rowid FROM {kw_table} WHERE {kw_table} MATCH ?)"
            )
            params.append(search)

        # Fuzzy search via FTS5 trigram
        fts_table = f"{table}_fts"
        if fuzzy:
            # Escape double quotes in the search term for FTS5 phrase matching
            escaped = fuzzy.replace('"', '""')
            conditions.append(
                f"rowid IN (SELECT rowid FROM {fts_table} WHERE {fts_table} MATCH ?)"
            )
            params.append(f'"{escaped}"')

        where = (" WHERE " + " AND ".join(conditions)) if conditions else ""

        with self.get_connection(db_key) as conn:
            cursor = conn.cursor()

            # A search needs its index. A slim seen list
            # (database.all_feeds_slim) has none: say so, instead of
            # SQLite's "no such table". Decided from the database itself.
            needed = ([kw_table] if search else []) + ([fts_table] if fuzzy else [])
            for index in needed:
                exists = cursor.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (index,)
                ).fetchone()
                if not exists:
                    option = '--search' if index == kw_table else '--fuzzy'
                    if db_key == 'all_feeds':
                        raise ValueError(
                            f"{option} is not available for --all-feeds here: this seen list "
                            "is slim (database.all_feeds_slim: true) and keeps no search index. "
                            "Browse it without the option, or search the history with --history."
                        )
                    raise ValueError(f"{option} is not available: the database has no search index")

            # Total count (before limit/offset)
            cursor.execute(f"SELECT COUNT(*) FROM {table}{where}", params)
            total = cursor.fetchone()[0]

            # Fetch rows
            query = f"SELECT * FROM {table}{where} ORDER BY {order_by}"
            if limit:
                query += f" LIMIT {int(limit)}"
            if offset:
                query += f" OFFSET {int(offset)}"
            cursor.execute(query, params)
            columns = [desc[0] for desc in cursor.description]
            rows = [dict(zip(columns, row)) for row in cursor.fetchall()]

            # Attach BM25 scores when keyword search is active
            if search and rows:
                rowids = [r.get("rowid") for r in rows]
                # rows from SELECT * may not include rowid; fetch separately
                id_col = "id" if "id" in rows[0] else None
                if id_col and not any(r.get("rowid") for r in rows):
                    # Retrieve rowids for returned rows via their id
                    placeholders = ",".join("?" * len(rows))
                    id_vals = [r[id_col] for r in rows]
                    cursor.execute(
                        f"SELECT rowid, {id_col} FROM {table} WHERE {id_col} IN ({placeholders})",
                        id_vals,
                    )
                    id_to_rowid = {row[1]: row[0] for row in cursor.fetchall()}
                    rowids = [id_to_rowid.get(r[id_col]) for r in rows]

                if rowids and rowids[0] is not None:
                    bm25_map: dict[int, float] = {}
                    for rid in rowids:
                        cursor.execute(
                            f"SELECT rank FROM {kw_table} WHERE {kw_table} MATCH ? AND rowid = ?",
                            (search, rid),
                        )
                        bm25_row = cursor.fetchone()
                        if bm25_row:
                            bm25_map[rid] = bm25_row[0]
                    for r, rid in zip(rows, rowids):
                        r["bm25_score"] = bm25_map.get(rid)

        return rows, total

    def close_all_connections(self):
        """Close any open database connections (placeholder for connection pooling)."""
        pass
