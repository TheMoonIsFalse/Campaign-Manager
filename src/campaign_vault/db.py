"""SQLite schema. Migrations only ever move forward and are never edited after release."""
from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

APPLICATION_ID = 0x43545631     # "CTV1": proves a database belongs to this app


class VaultError(Exception):
    """A problem to show to the user as written."""


def _record(table, cols):
    return f"""CREATE TABLE {table} (
  id INTEGER PRIMARY KEY, campaign_id INTEGER NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
  name TEXT NOT NULL, {cols}, tags TEXT NOT NULL DEFAULT '', player_text TEXT NOT NULL DEFAULT '',
  player_visible INTEGER NOT NULL DEFAULT 0 CHECK (player_visible IN (0,1)),
  source_note TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX {table}_campaign ON {table}(campaign_id);"""


def _t(*names):
    return ", ".join(f"{n} TEXT NOT NULL DEFAULT ''" for n in names)


MIGRATIONS = [
    # 1: first release
    "\n".join([
        """CREATE TABLE campaigns (id INTEGER PRIMARY KEY, name TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'Active',
  rules_system TEXT NOT NULL DEFAULT '', tone TEXT NOT NULL DEFAULT '', party TEXT NOT NULL DEFAULT '',
  summary TEXT NOT NULL DEFAULT '', archived INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);""",
        _record("sessions", "date TEXT, " + _t("opening_scene", "choices", "secrets", "fallbacks", "recap", "events",
                "player_actions", "discoveries", "consequences", "hooks", "next_prep")),
        _record("locations", _t("region", "mood", "description", "threats", "open_hooks", "secrets")),
        _record("factions", _t("goals", "resources", "allies", "enemies", "current_moves", "secrets")),
        _record("npcs", _t("role", "attitude", "status", "last_seen", "description", "secrets") +
                ", location_id INTEGER REFERENCES locations(id) ON DELETE SET NULL"
                ", faction_id INTEGER REFERENCES factions(id) ON DELETE SET NULL"),
        _record("threads", _t("status", "last_update", "description", "next_beat")),
        _record("threats", _t("status", "description", "goal", "next_move", "secrets")),
        _record("items", _t("holder", "status", "description", "secrets")),
        _record("timeline_events", _t("event_date", "description") + ", sort_order INTEGER NOT NULL DEFAULT 0"),
        _record("encounters", _t("objectives", "terrain", "monsters", "phases", "rewards", "notes")),
        _record("handouts", _t("handout_type", "notes")),
        """CREATE TABLE links (id INTEGER PRIMARY KEY,
  campaign_id INTEGER NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
  a_kind TEXT NOT NULL, a_id INTEGER NOT NULL, b_kind TEXT NOT NULL, b_id INTEGER NOT NULL,
  UNIQUE (a_kind, a_id, b_kind, b_id));
CREATE TABLE attachments (id INTEGER PRIMARY KEY,
  campaign_id INTEGER NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
  filename TEXT NOT NULL, stored_name TEXT NOT NULL UNIQUE, note TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL);
CREATE TABLE export_packets (id INTEGER PRIMARY KEY,
  campaign_id INTEGER NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
  type TEXT NOT NULL, title TEXT NOT NULL, player_safe INTEGER NOT NULL, sections TEXT NOT NULL,
  output_path TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE reference_sources (id INTEGER PRIMARY KEY,
  campaign_id INTEGER REFERENCES campaigns(id) ON DELETE SET NULL,
  source_title TEXT NOT NULL, source_author TEXT, source_publisher TEXT, source_filename TEXT,
  source_status TEXT NOT NULL DEFAULT 'Unknown', license_notes TEXT, tags TEXT NOT NULL DEFAULT '',
  package_version TEXT, created_at TEXT, imported_at TEXT NOT NULL, page_count INTEGER,
  chunk_count INTEGER NOT NULL DEFAULT 0, ocr_used INTEGER NOT NULL DEFAULT 0, warnings TEXT NOT NULL DEFAULT '[]',
  review_state TEXT NOT NULL DEFAULT 'ready', content_hash TEXT NOT NULL, source_sha256 TEXT,
  original_manifest TEXT, stored_dir TEXT NOT NULL);
CREATE INDEX reference_sources_hash ON reference_sources(content_hash);
CREATE TABLE reference_chunks (id INTEGER PRIMARY KEY,
  source_id INTEGER NOT NULL REFERENCES reference_sources(id) ON DELETE CASCADE,
  chunk_id TEXT NOT NULL, page_start INTEGER, page_end INTEGER, section TEXT,
  tags TEXT NOT NULL DEFAULT '', text TEXT NOT NULL, quality TEXT);
CREATE INDEX reference_chunks_source ON reference_chunks(source_id);
CREATE VIRTUAL TABLE reference_fts USING fts5(section, text, content='reference_chunks', content_rowid='id',
  tokenize="unicode61 remove_diacritics 2");
CREATE TRIGGER reference_chunks_ai AFTER INSERT ON reference_chunks BEGIN
  INSERT INTO reference_fts(rowid, section, text) VALUES (new.id, new.section, new.text); END;
CREATE TRIGGER reference_chunks_ad AFTER DELETE ON reference_chunks BEGIN
  INSERT INTO reference_fts(reference_fts, rowid, section, text) VALUES ('delete', old.id, old.section, old.text); END;
CREATE TRIGGER reference_chunks_au AFTER UPDATE ON reference_chunks BEGIN
  INSERT INTO reference_fts(reference_fts, rowid, section, text) VALUES ('delete', old.id, old.section, old.text);
  INSERT INTO reference_fts(rowid, section, text) VALUES (new.id, new.section, new.text); END;
CREATE VIRTUAL TABLE canon_fts USING fts5(name, body, kind UNINDEXED, record_id UNINDEXED,
  campaign_id UNINDEXED, tokenize="unicode61 remove_diacritics 2");""",
    ]),
    # 2: notes, session prep, recordings, and search that finds the spot inside long text
    "\n".join([
        "ALTER TABLE sessions ADD COLUMN prep TEXT NOT NULL DEFAULT '';",
        _record("notes", _t("body")),
        """CREATE TABLE recordings (id INTEGER PRIMARY KEY,
  campaign_id INTEGER NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
  session_id INTEGER REFERENCES sessions(id) ON DELETE SET NULL,
  filename TEXT NOT NULL, stored_name TEXT NOT NULL UNIQUE, duration REAL, position REAL NOT NULL DEFAULT 0,
  state TEXT NOT NULL DEFAULT 'waiting', message TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL);
CREATE INDEX recordings_campaign ON recordings(campaign_id);
CREATE TABLE transcript_lines (id INTEGER PRIMARY KEY,
  recording_id INTEGER NOT NULL REFERENCES recordings(id) ON DELETE CASCADE,
  start REAL NOT NULL, end REAL NOT NULL, text TEXT NOT NULL);
CREATE INDEX transcript_lines_recording ON transcript_lines(recording_id, start);
DROP TABLE canon_fts;
CREATE VIRTUAL TABLE canon_fts USING fts5(name, body, kind UNINDEXED, record_id UNINDEXED,
  campaign_id UNINDEXED, loc UNINDEXED, tokenize="unicode61 remove_diacritics 2");
CREATE TABLE reindex_needed (x);""",
    ]),
    # 3: who is speaking in a recording. `times` is when each word of the line starts (JSON);
    # `step` is what the job is doing: text, then speakers
    """ALTER TABLE recordings ADD COLUMN people INTEGER;
ALTER TABLE recordings ADD COLUMN step TEXT NOT NULL DEFAULT 'text';
ALTER TABLE transcript_lines ADD COLUMN speaker INTEGER;
ALTER TABLE transcript_lines ADD COLUMN times TEXT NOT NULL DEFAULT '';
CREATE TABLE transcript_speakers (recording_id INTEGER NOT NULL REFERENCES recordings(id) ON DELETE CASCADE,
  number INTEGER NOT NULL, name TEXT NOT NULL, PRIMARY KEY (recording_id, number)) WITHOUT ROWID;""",
]


def connect(path: Path) -> sqlite3.Connection:
    """Open (or create) a vault database, upgrading it if needed.
    Any other program's database, including the old Campaign Vault's, is left untouched."""
    path = Path(path)
    existed = path.exists() and path.stat().st_size > 0
    conn = sqlite3.connect(path, check_same_thread=False)
    try:
        conn.row_factory = sqlite3.Row
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            app_id = conn.execute("PRAGMA application_id").fetchone()[0]
        except sqlite3.DatabaseError as e:
            raise VaultError(f"{path} is not a readable database ({e}).") from e
        if existed and app_id != APPLICATION_ID:
            raise VaultError(f"{path} was made by a different program, so it was left untouched.")
        if version > len(MIGRATIONS):
            raise VaultError("This data was saved by a newer version of the app. Update the app to open it.")
        if existed and version < len(MIGRATIONS):
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            with sqlite3.connect(path.with_name(f"{path.stem}-before-upgrade-{stamp}.db")) as copy:
                conn.backup(copy)
            copy.close()
        for n in range(version, len(MIGRATIONS)):
            try:
                conn.executescript(f"BEGIN IMMEDIATE;\n{MIGRATIONS[n]}\nPRAGMA application_id={APPLICATION_ID};"
                                   f"\nPRAGMA user_version={n + 1};\nCOMMIT;")
            except BaseException:
                if conn.in_transaction:
                    conn.rollback()
                raise
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA synchronous = FULL")
        return conn
    except BaseException:
        conn.close()
        raise
