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

FILE_DIRS = ("references", "attachments", "exports")


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def fts_query(text: str) -> str:
    """Turn anything a person types into a safe search: every word must match,
    and the last one may be unfinished."""
    words = re.findall(r"\w+", text, re.UNICODE)
    return " ".join(f'"{w}"' for w in words[:-1]) + (f' "{words[-1]}"*' if words else "")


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
        r = self.record(cid, kind, rid)
        body = [r["tags"], r["player_text"], r["source_note"]]
        body += [str(r[f.name] or "") for f in KINDS[kind].fields if f.type not in ("location", "faction", "number")]
        self.db.execute("DELETE FROM canon_fts WHERE kind=? AND record_id=?", (kind, rid))
        self.db.execute("INSERT INTO canon_fts(name, body, kind, record_id, campaign_id) VALUES (?,?,?,?,?)",
                        (r["name"], "\n".join(filter(None, body)), kind, rid, cid))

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
    def search_canon(self, cid: int, text: str, limit=50):
        q = fts_query(text)
        if not q:
            return []
        return self.all("SELECT kind, record_id, name, snippet(canon_fts,1,'\x02','\x03',' … ',24) AS snippet "
                        "FROM canon_fts WHERE canon_fts MATCH ? AND campaign_id=? ORDER BY rank LIMIT ?", q, cid, limit)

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
