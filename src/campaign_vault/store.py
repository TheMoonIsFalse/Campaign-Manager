"""The vault: one folder holding the database and every file that belongs to it."""
from __future__ import annotations

import re
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .db import VaultError, connect
from .entities import CAMPAIGN_FIELDS, KINDS

FILE_DIRS = ("references", "attachments", "exports", "recordings")
PASSAGE = 1500      # characters per search passage


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def fts_query(text: str) -> str:
    """Turn anything a person types into a safe search: every word must match,
    and the last one may be unfinished."""
    words = re.findall(r"\w+", text, re.UNICODE)
    return " ".join(f'"{w}"' for w in words[:-1]) + (f' "{words[-1]}"*' if words else "")


def passages(text: str, size=PASSAGE):
    """Cut long text into (start, end) pieces at paragraph, line, sentence or word ends."""
    start = 0
    while len(text) - start > size:
        cut = next((c + len(sep) for sep in ("\n\n", "\n", ". ", " ")
                    if (c := text.rfind(sep, start + size // 3, start + size)) > 0), start + size)
        yield start, cut
        start = cut
    if text[start:].strip():
        yield start, len(text)


class Vault:
    def __init__(self, folder: Path):
        self.folder = Path(folder)
        self.lock = threading.RLock()       # one request at a time touches the data
        self.folder.mkdir(parents=True, exist_ok=True)
        self.open()

    def open(self):
        for d in FILE_DIRS:
            (self.folder / d).mkdir(exist_ok=True)
        self.db = connect(self.folder / "vault.db")
        if self.one("SELECT 1 FROM sqlite_master WHERE name='reindex_needed'"):
            with self.db:       # finishing an upgrade; repeated safely if interrupted
                self.db.execute("DELETE FROM canon_fts")
                for c in self.all("SELECT id FROM campaigns"):
                    for kind in KINDS:
                        for r in self.records(c["id"], kind):
                            self._index(c["id"], kind, r["id"])
                self.db.execute("DROP TABLE reindex_needed")

    def close(self):
        self.db.close()

    def all(self, sql, *args):
        return [dict(r) for r in self.db.execute(sql, args)]

    def one(self, sql, *args):
        r = self.db.execute(sql, args).fetchone()
        return dict(r) if r else None

    # ------------------------------------------------------------- campaigns
    def campaigns(self, archived=False):
        return self.all("SELECT * FROM campaigns WHERE archived=? ORDER BY name COLLATE NOCASE", int(archived))

    def campaign(self, cid: int) -> dict:
        c = self.one("SELECT * FROM campaigns WHERE id=?", cid)
        if not c:
            raise LookupError("campaign")
        return c

    def save_campaign(self, values: dict, cid: int | None = None) -> int:
        row = _clean(values, CAMPAIGN_FIELDS, "campaign")
        with self.db:
            if cid is None:
                row["created_at"] = row["updated_at"] = now()
                return _insert(self.db, "campaigns", row)
            self.campaign(cid)
            _update(self.db, "campaigns", cid, {**row, "updated_at": now()})
            return cid

    def set_archived(self, cid: int, archived: bool):
        with self.db:
            self.db.execute("UPDATE campaigns SET archived=? WHERE id=?", (int(archived), cid))

    def delete_campaign(self, cid: int, typed_name: str):
        c = self.campaign(cid)
        if not c["archived"]:
            raise VaultError("Archive the campaign before deleting it.")
        if typed_name.strip() != c["name"]:
            raise VaultError("The name you typed does not match, so nothing was deleted.")
        files = [self.folder / "attachments" / a["stored_name"] for a in self.attachments(cid)]
        files += [self.folder / "exports" / f"{e['output_path']}{x}" for e in self.packets(cid) for x in (".pdf", ".md")]
        files += [self.folder / "recordings" / r["stored_name"]
                  for r in self.all("SELECT stored_name FROM recordings WHERE campaign_id=?", cid)]
        with self.db:
            self.db.execute("DELETE FROM canon_fts WHERE campaign_id=?", (cid,))
            self.db.execute("DELETE FROM campaigns WHERE id=?", (cid,))
        for f in files:
            f.unlink(missing_ok=True)

    # --------------------------------------------------------------- records
    def records(self, cid: int, kind: str):
        k = KINDS[kind]
        return self.all(f"SELECT * FROM {k.table} WHERE campaign_id=? ORDER BY {k.order}", cid)

    def record(self, cid: int, kind: str, rid: int) -> dict:
        r = self.one(f"SELECT * FROM {KINDS[kind].table} WHERE campaign_id=? AND id=?", cid, rid)
        if not r:
            raise LookupError(kind)
        return r

    def save_record(self, cid: int, kind: str, values: dict, rid: int | None = None) -> int:
        k = KINDS[kind]
        row = _clean(values, k.fields, k.label)
        for f in k.fields:
            if f.type in ("location", "faction") and row[f.name] is not None:
                try:
                    self.record(cid, f.type, row[f.name])
                except LookupError:
                    raise VaultError(f"That {f.label.lower()} is not in this campaign.") from None
        row["tags"] = ", ".join(t.strip() for t in str(values.get("tags") or "").split(",") if t.strip())
        row["player_text"] = str(values.get("player_text") or "").strip()
        row["source_note"] = str(values.get("source_note") or "").strip()
        row["player_visible"] = int(bool(values.get("player_visible")))
        with self.db:
            if rid is None:
                self.campaign(cid)
                row.update(campaign_id=cid, created_at=now(), updated_at=now())
                rid = _insert(self.db, k.table, row)
            else:
                self.record(cid, kind, rid)
                _update(self.db, k.table, rid, {**row, "updated_at": now()})
            self._index(cid, kind, rid)
        return rid

    def delete_record(self, cid: int, kind: str, rid: int):
        self.record(cid, kind, rid)
        with self.db:
            self.db.execute("DELETE FROM links WHERE campaign_id=? AND ((a_kind=? AND a_id=?) OR (b_kind=? AND b_id=?))",
                            (cid, kind, rid, kind, rid))
            self.db.execute("DELETE FROM canon_fts WHERE kind=? AND record_id=?", (kind, rid))
            self.db.execute(f"DELETE FROM {KINDS[kind].table} WHERE id=?", (rid,))

    def copy_record(self, cid: int, kind: str, rid: int, target: int) -> int:
        """The only way a record reaches another campaign: a deliberate copy."""
        r = self.record(cid, kind, rid)
        for f in KINDS[kind].fields:
            if f.type in ("location", "faction"):
                r[f.name] = None
        note = f"Copied from campaign: {self.campaign(cid)['name']}"
        r["source_note"] = "\n".join(filter(None, [r["source_note"], note]))
        return self.save_record(target, kind, r)

    def _index(self, cid, kind, rid):
        """Short fields share one search entry. Long ones get an entry per passage, so a
        search can point at the right spot in a very long note."""
        r = self.record(cid, kind, rid)
        names = [f.name for f in KINDS[kind].fields if f.type not in ("location", "faction", "number")]
        short, entries = [], []
        for name in [*names, "tags", "player_text", "source_note"]:
            text = str(r[name] or "")
            if len(text) <= PASSAGE:
                short.append(text)
            else:
                entries += [(text[a:b], f"{name}:{a}:{b}") for a, b in passages(text)]
        self._write_index(cid, kind, rid, r["name"], [("\n".join(filter(None, short)), ""), *entries])

    def _write_index(self, cid, kind, rid, name, entries):
        self.db.execute("DELETE FROM canon_fts WHERE kind=? AND record_id=?", (kind, rid))
        self.db.executemany("INSERT INTO canon_fts(name, body, kind, record_id, campaign_id, loc) VALUES (?,?,?,?,?,?)",
                            [(name, body, kind, rid, cid, loc) for body, loc in entries])

    # ----------------------------------------------------------------- links
    def links(self, cid: int, kind: str, rid: int):
        out = []
        for l in self.all("SELECT * FROM links WHERE campaign_id=? AND ((a_kind=? AND a_id=?) OR (b_kind=? AND b_id=?))",
                          cid, kind, rid, kind, rid):
            side = "b" if (l["a_kind"], l["a_id"]) == (kind, rid) else "a"
            other = l[side + "_kind"], l[side + "_id"]
            out.append({"link_id": l["id"], "kind": other[0], **self.record(cid, *other)})
        return sorted(out, key=lambda r: (list(KINDS).index(r["kind"]), r["name"].lower()))

    def link(self, cid: int, a: tuple[str, int], b: tuple[str, int]):
        if a == b:
            raise VaultError("A record cannot be related to itself.")
        for kind, rid in (a, b):
            self.record(cid, kind, rid)
        a, b = sorted((a, b))
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO links(campaign_id,a_kind,a_id,b_kind,b_id) VALUES (?,?,?,?,?)",
                            (cid, *a, *b))

    def unlink(self, cid: int, link_id: int):
        with self.db:
            self.db.execute("DELETE FROM links WHERE campaign_id=? AND id=?", (cid, link_id))

    # ---------------------------------------------------------------- search
    def search_canon(self, cid: int, text: str, limit=50, recordings=False):
        """Best passages first, at most three per record. With several words, records that hold
        them all in different places follow. Recordings are searched separately: talk is not canon."""
        q = fts_query(text)
        if not q:
            return []
        which = "kind='recording'" if recordings else "kind<>'recording'"
        base = ("SELECT kind, record_id, name, loc, snippet(canon_fts,1,'\x02','\x03',' … ',24) AS snippet FROM canon_fts "
                f"WHERE canon_fts MATCH ? AND campaign_id=? AND {which} ")
        rows = self.all(base + "ORDER BY bm25(canon_fts, 6.0, 1.0) LIMIT 1000", q, cid)
        words = q.split()
        if len(words) > 1:
            pick = " INTERSECT ".join([f"SELECT kind, record_id FROM canon_fts WHERE canon_fts MATCH ? AND campaign_id=? AND {which}"]
                                      * len(words))
            args = [x for w in words for x in (w, cid)]
            for r in self.all(pick + " LIMIT ?", *args, limit):
                if not any((x["kind"], x["record_id"]) == (r["kind"], r["record_id"]) for x in rows):
                    rows += self.all(base + "AND kind=? AND record_id=? ORDER BY rank LIMIT 1",
                                     " OR ".join(words), cid, r["kind"], r["record_id"])
        out, seen = [], {}
        for r in rows:
            key = r["kind"], r["record_id"]
            seen[key] = seen.get(key, 0) + 1
            if seen[key] <= 3 and len(out) < limit:
                out.append(r)
        for r in out:
            r["total"] = seen[r["kind"], r["record_id"]]
        return out

    # ----------------------------------------------------------- session planning
    def previous_session(self, cid: int, session: dict | None = None):
        """The session before this one, or the latest one when planning a new session."""
        if session is None:
            return next(iter(self.records(cid, "session")), None)
        date, sid = session["date"], session["id"]
        return self.one("SELECT * FROM sessions WHERE campaign_id=? AND id<>? AND "
                        "(CASE WHEN ? IS NOT NULL THEN date < ? OR (date = ? AND id < ?) ELSE id < ? END) "
                        "ORDER BY date DESC, id DESC LIMIT 1", cid, sid, date, date, date, sid, sid)

    def next_session_name(self, cid: int) -> str:
        names = [s["name"] for s in self.records(cid, "session")]
        numbers = [int(m.group(1)) for n in names if (m := re.search(r"session\s+(\d{1,5})", n, re.I))]
        return f"Session {max(numbers, default=len(names)) + 1}"

    def set_links(self, cid: int, a: tuple[str, int], kind: str, wanted: set[int]):
        """Make `wanted` the only records of one kind related to `a`."""
        have = {l["id"]: l["link_id"] for l in self.links(cid, *a) if l["kind"] == kind}
        for rid in wanted - set(have):
            self.link(cid, a, (kind, rid))
        for rid in set(have) - wanted:
            self.unlink(cid, have[rid])

    # ----------------------------------------------------------- attachments
    def attachments(self, cid: int):
        return self.all("SELECT * FROM attachments WHERE campaign_id=? ORDER BY filename COLLATE NOCASE", cid)

    def attachment(self, cid: int, aid: int):
        a = self.one("SELECT * FROM attachments WHERE campaign_id=? AND id=?", cid, aid)
        if not a:
            raise LookupError("attachment")
        return a

    def add_attachment(self, cid: int, filename: str, save, note="") -> int:
        """`save(path)` writes the file. The stored name never comes from the user."""
        self.campaign(cid)
        stored = uuid.uuid4().hex
        path = self.folder / "attachments" / stored
        try:
            save(path)
            with self.db:
                return _insert(self.db, "attachments", {
                    "campaign_id": cid, "filename": Path(filename.replace("\\", "/")).name or "file",
                    "stored_name": stored, "note": note.strip(), "created_at": now()})
        except BaseException:
            path.unlink(missing_ok=True)
            raise

    def delete_attachment(self, cid: int, aid: int):
        a = self.attachment(cid, aid)
        with self.db:
            self.db.execute("DELETE FROM attachments WHERE id=?", (aid,))
        (self.folder / "attachments" / a["stored_name"]).unlink(missing_ok=True)

    def packets(self, cid: int):
        return self.all("SELECT * FROM export_packets WHERE campaign_id=? ORDER BY id DESC", cid)


def _clean(values, fields, what) -> dict:
    name = str(values.get("name") or "").strip()
    if not name:
        raise VaultError(f"Give the {what.lower() if what != 'NPC' else what} a name first.")
    row = {"name": name}
    for f in fields:
        v = values.get(f.name)
        v = "" if v is None else str(v).replace("\r\n", "\n").strip()
        if f.type in ("location", "faction", "number"):
            if v and not re.fullmatch(r"-?\d{1,15}", v):
                raise VaultError(f"{f.label} must be a whole number.")
            v = int(v) if v else (0 if f.type == "number" else None)
        elif f.type == "date":
            try:
                v = datetime.strptime(v, "%Y-%m-%d").strftime("%Y-%m-%d") if v else None
            except ValueError:
                raise VaultError(f"{f.label} must look like 2026-01-31.") from None
        elif f.type == "choice" and v not in f.choices:
            v = f.choices[0]
        row[f.name] = v
    return row


def _insert(db: sqlite3.Connection, table: str, row: dict) -> int:
    cols = ",".join(row)
    return db.execute(f"INSERT INTO {table} ({cols}) VALUES ({','.join('?' * len(row))})", tuple(row.values())).lastrowid


def _update(db, table: str, rid: int, row: dict):
    db.execute(f"UPDATE {table} SET {','.join(c + '=?' for c in row)} WHERE id=?", (*row.values(), rid))
