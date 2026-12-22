"""The reference library: imported book text, kept strictly apart from campaign canon."""
from __future__ import annotations

import json
import shutil
import uuid
from pathlib import Path

from refpkg import LICENSE_STATUSES, Package, looks_like_package

from .db import VaultError
from .store import Vault, _insert, _update, fts_query, now

POLICIES = {"skip": "Skip it", "update": "Replace the existing one", "duplicate": "Keep both"}


def find_existing(v: Vault, pkg: Package, cid: int | None):
    """(source, is_identical), looking only in the same shelf: this campaign or the shared library."""
    rows = v.all("SELECT * FROM reference_sources WHERE campaign_id IS ? ORDER BY id DESC", cid)
    for r in rows:
        if r["content_hash"] == pkg.content_hash:
            return r, True
    m = pkg.meta
    for r in rows:
        if m["source_sha256"] and r["source_sha256"]:
            if m["source_sha256"] == r["source_sha256"]:
                return r, False
        elif (r["source_title"], r["source_filename"]) == (m["source_title"], m["source_filename"]):
            return r, False
    return None, False


def import_package(v: Vault, pkg: Package, cid: int | None = None, policy="skip",
                   overrides: dict | None = None, source_pdf: Path | None = None) -> dict:
    """All or nothing: on any failure neither the database nor the files change."""
    if policy not in POLICIES:
        raise VaultError("Unknown choice for duplicates.")
    if pkg.errors:
        raise VaultError(" ".join(pkg.errors))
    if cid is not None:
        v.campaign(cid)
    existing, identical = find_existing(v, pkg, cid)
    if existing and policy == "skip":
        why = "is already in the library" if identical else \
            "is in the library in a different version. Choose 'Replace the existing one' to update it"
        return {"result": "skipped", "source_id": existing["id"], "message": f"'{existing['source_title']}' {why}."}

    warnings, chunks = list(pkg.warnings), pkg.chunks
    if not chunks:
        chunks = _chunks_from_text(pkg)
        warnings.append("Search entries were made from whole pages because the package had no chunks.")
    meta = {**pkg.meta, **(overrides or {})}
    if meta["source_status"] not in LICENSE_STATUSES:
        raise VaultError("Unknown rights status.")
    if not meta["source_title"].strip():
        raise VaultError("The source needs a title.")

    stored = uuid.uuid4().hex
    dest = v.folder / "references" / stored
    updating = existing if policy == "update" else None
    try:
        dest.mkdir(parents=True)
        for f in pkg.files.values():
            target = dest / f.relative_to(pkg.root)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(f, target)
        if source_pdf and source_pdf.is_file():
            shutil.copyfile(source_pdf, dest / "source.pdf")
        row = {
            "campaign_id": cid, "source_title": meta["source_title"].strip(), "source_author": meta["source_author"],
            "source_publisher": meta["source_publisher"], "source_filename": meta["source_filename"],
            "source_status": meta["source_status"], "license_notes": meta["license_notes"],
            "tags": ", ".join(meta["tags"]), "package_version": meta["package_version"],
            "created_at": meta["created_at"], "imported_at": now(), "page_count": meta["page_count"],
            "chunk_count": len(chunks), "ocr_used": int(meta["ocr_used"]), "warnings": json.dumps(warnings),
            "review_state": "needs_review" if pkg.needs_review else "ready", "content_hash": pkg.content_hash,
            "source_sha256": meta["source_sha256"], "original_manifest": pkg.raw_manifest, "stored_dir": stored,
        }
        with v.db:
            if updating:
                sid = updating["id"]
                v.db.execute("DELETE FROM reference_chunks WHERE source_id=?", (sid,))
                _update(v.db, "reference_sources", sid, row)
            else:
                sid = _insert(v.db, "reference_sources", row)
            v.db.executemany(
                "INSERT INTO reference_chunks(source_id,chunk_id,page_start,page_end,section,tags,text,quality) "
                "VALUES (?,?,?,?,?,?,?,?)",
                [(sid, c["chunk_id"], c["page_start"], c["page_end"], c["section"], ", ".join(c["tags"]),
                  c["text"], c["quality"]) for c in chunks])
    except BaseException:
        shutil.rmtree(dest, ignore_errors=True)
        raise
    if updating:
        shutil.rmtree(v.folder / "references" / updating["stored_dir"], ignore_errors=True)
    return {"result": "updated" if updating else "imported", "source_id": sid, "chunks": len(chunks),
            "warnings": warnings, "message": f"'{row['source_title']}' {'updated' if updating else 'added'}: "
            f"{len(chunks)} searchable chunks, {len(warnings)} warning(s)."}


def _chunks_from_text(pkg: Package):
    pages = [(p["page"], p["text"]) for p in pkg.pages if p["text"].strip()]
    if not pages:
        text, pages = pkg.full_text, []
        while text.strip():
            cut = text.rfind("\n", 2000, 4000) if len(text) > 4000 else len(text)
            cut = cut if cut > 0 else 4000
            pages.append((None, text[:cut]))
            text = text[cut:]
    return [{"chunk_id": f"page-{p}" if p else f"part-{n}", "page_start": p, "page_end": p, "section": None,
             "tags": [], "text": t, "quality": "derived"} for n, (p, t) in enumerate(pages, 1)]


def packages_in(path: Path) -> list[Path]:
    """One package, or every package directly inside a folder."""
    path = path.expanduser()
    if not path.exists():
        raise VaultError(f"Nothing was found at {path}.")
    if looks_like_package(path):
        return [path]
    found = sorted(p for p in path.iterdir() if not p.name.startswith(".") and looks_like_package(p)) \
        if path.is_dir() else []
    if not found:
        raise VaultError(f"No reference packages were found in {path}.")
    return found


def sources(v: Vault, cid: int | None = None):
    """What a campaign may see: its own shelf plus the shared library. None: shared only."""
    return v.all("SELECT * FROM reference_sources WHERE campaign_id IS NULL OR campaign_id=? "
                 "ORDER BY source_title COLLATE NOCASE", cid)


def source(v: Vault, sid: int) -> dict:
    s = v.one("SELECT * FROM reference_sources WHERE id=?", sid)
    if not s:
        raise LookupError("source")
    s["warning_list"] = json.loads(s["warnings"])
    return s


def update_source(v: Vault, sid: int, form: dict):
    source(v, sid)
    title = (form.get("source_title") or "").strip()
    if not title:
        raise VaultError("The source needs a title.")
    if form.get("source_status") not in LICENSE_STATUSES:
        raise VaultError("Unknown rights status.")
    row = {k: (form.get(k) or "").strip() or None for k in ("source_author", "source_publisher", "license_notes")}
    row.update(source_title=title, source_status=form["source_status"], tags=(form.get("tags") or "").strip(),
               review_state="ready" if form.get("reviewed") else "needs_review")
    with v.db:
        _update(v.db, "reference_sources", sid, row)


def remove_source(v: Vault, sid: int):
    s = source(v, sid)
    with v.db:
        v.db.execute("DELETE FROM reference_sources WHERE id=?", (sid,))
    shutil.rmtree(v.folder / "references" / s["stored_dir"], ignore_errors=True)


def chunk(v: Vault, chunk_id: int, cid: int | None):
    c = v.one("SELECT c.*, s.source_title, s.source_status, s.campaign_id FROM reference_chunks c "
              "JOIN reference_sources s ON s.id=c.source_id WHERE c.id=? AND (s.campaign_id IS NULL OR s.campaign_id=?)",
              chunk_id, cid)
    if not c:
        raise LookupError("chunk")
    return c


def cite(c: dict) -> str:
    pages = ""
    if c["page_start"]:
        pages = f", p. {c['page_start']}" if c["page_end"] in (None, c["page_start"]) \
            else f", pp. {c['page_start']}-{c['page_end']}"
    return f"{c['source_title']}{pages}{', ' + c['section'] if c['section'] else ''}"


def search_reference(v: Vault, text: str, cid: int | None = None, status: str = "", sid: int | None = None, limit=50):
    q = fts_query(text)
    if not q:
        return []
    sql = ("SELECT c.id, c.source_id, c.page_start, c.page_end, c.section, c.quality, s.source_title, s.source_status, "
           "snippet(reference_fts,1,'\x02','\x03',' … ',24) AS snippet FROM reference_fts "
           "JOIN reference_chunks c ON c.id=reference_fts.rowid JOIN reference_sources s ON s.id=c.source_id "
           "WHERE reference_fts MATCH ? AND (s.campaign_id IS NULL OR s.campaign_id=?)")
    args: list = [q, cid]
    if status:
        sql, args = sql + " AND s.source_status=?", [*args, status]
    if sid:
        sql, args = sql + " AND s.id=?", [*args, sid]
    # An entry named exactly what was typed comes first, then matches in headings, then in text.
    name = " ".join(text.split()).lower()
    return v.all(sql + " ORDER BY (lower(c.section) = ? OR substr(lower(c.section), -length(?) - 3) = ' > ' || ?) DESC, "
                 "bm25(reference_fts, 6.0, 1.0), c.id LIMIT ?", *args, name, name, name, limit)
