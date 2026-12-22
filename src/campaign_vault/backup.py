"""Full backups, safe restore, and moving a single campaign between computers."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import zipfile
from contextlib import closing
from datetime import datetime
from pathlib import Path

from refpkg import PackageError, safe_extract

from . import __version__, recordings
from .db import VaultError, connect
from .entities import CAMPAIGN_FIELDS, KINDS
from .exports import display
from .store import FILE_DIRS, Vault, now

FORMAT = "campaign-vault-backup"
CAMPAIGN_FORMAT = "campaign-vault-campaign"
COUNTED = ["campaigns", *[k.table for k in KINDS.values()], "links", "attachments", "export_packets",
           "reference_sources", "reference_chunks", "recordings", "transcript_lines", "transcript_speakers"]


def counts(db) -> dict:
    return {t: db.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in COUNTED}


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while b := f.read(1 << 20):
            h.update(b)
    return h.hexdigest()


def create_backup(v: Vault, dest_dir: Path, audio=True) -> Path:
    """Transcripts are in the database and always included; the audio files are optional."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d-%H%M%S")
    final = dest_dir / f"campaign-backup-{stamp}.zip"
    n = 2
    while final.exists():
        final, n = dest_dir / f"campaign-backup-{stamp}-{n}.zip", n + 1
    partial = final.with_suffix(".partial")
    with tempfile.TemporaryDirectory(dir=dest_dir, prefix=".tmp-") as tmp:
        snap = Path(tmp) / "vault.db"
        with closing(sqlite3.connect(snap)) as copy:
            v.db.backup(copy)
        files = {"vault/vault.db": snap}
        for d in FILE_DIRS:
            if d == "recordings" and not audio:
                continue
            for f in sorted((v.folder / d).rglob("*")):
                if f.is_file() and not f.is_symlink():
                    files[f"vault/{f.relative_to(v.folder).as_posix()}"] = f
        try:
            with zipfile.ZipFile(partial, "w", zipfile.ZIP_DEFLATED) as zf:
                for name, f in files.items():
                    # Audio is compressed already; trying again only costs time.
                    zf.write(f, name, zipfile.ZIP_STORED if name.startswith("vault/recordings/") else zipfile.ZIP_DEFLATED)
                for c in v.all("SELECT id FROM campaigns"):     # readable without this app
                    data = campaign_data(v, c["id"])
                    base = f"readable/{c['id']}-{_slug(data['campaign']['name'])}"
                    zf.writestr(base + ".json", json.dumps(data, ensure_ascii=False, indent=2))
                    zf.writestr(base + ".md", campaign_markdown(v, c["id"]))
                zf.writestr("backup.json", json.dumps({
                    "format": FORMAT, "version": 1, "app_version": __version__, "created_at": now(),
                    "counts": counts(v.db), "files": {n: _sha(f) for n, f in files.items()}}, indent=2))
            with tempfile.TemporaryDirectory(dir=dest_dir, prefix=".tmp-") as check:
                _unpack(partial, Path(check))       # a backup that cannot be restored is not a backup
            os.replace(partial, final)
        finally:
            partial.unlink(missing_ok=True)
    return final


def _unpack(path: Path, dest: Path) -> dict:
    """Unpack and fully verify a backup. Raises VaultError if anything is off."""
    try:
        safe_extract(path, dest, max_entries=500_000, max_file=100 * 1024**3, max_total=200 * 1024**3)
    except PackageError as e:
        raise VaultError(str(e)) from e
    try:
        info = json.loads((dest / "backup.json").read_text("utf-8"))
        assert info["format"] == FORMAT
        files, expected = info["files"], info["counts"]
    except (OSError, ValueError, KeyError, TypeError, AssertionError):
        raise VaultError("This zip is not a Campaign Vault backup.") from None
    if info.get("version") != 1:
        raise VaultError("This backup was made by a newer version of the app. Update the app first.")
    present = {p.relative_to(dest).as_posix() for p in (dest / "vault").rglob("*") if p.is_file()}
    if present != set(files) or "vault/vault.db" not in present:
        raise VaultError("The backup is incomplete: some files are missing or unexpected.")
    for name, digest in files.items():
        if _sha(dest / name) != digest:
            raise VaultError(f"The backup is damaged: {name} does not match its checksum.")
    with closing(connect(dest / "vault" / "vault.db")) as db:
        if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or db.execute("PRAGMA foreign_key_check").fetchone():
            raise VaultError("The database inside the backup is damaged.")
        if {t: n for t, n in counts(db).items() if t in expected} != expected:     # older backups list fewer tables
            raise VaultError("The backup's record counts do not match its contents.")
        for table, col in (("attachments", "stored_name"), ("export_packets", "output_path"),
                           ("reference_sources", "stored_dir"), ("recordings", "stored_name")):
            for (val,) in db.execute(f"SELECT {col} FROM {table}"):
                if not re.fullmatch(r"[0-9a-f]{32}", str(val)):
                    raise VaultError("The backup contains an unsafe file name.")
    return info


def restore_to(path: Path, target: Path) -> dict:
    """Restore into a folder that does not exist yet. Existing data is never overwritten."""
    if target.exists():
        raise VaultError(f"{target} already exists. Choose a new folder.")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".restore-") as tmp:
        info = _unpack(path, Path(tmp))
        for d in FILE_DIRS:
            (Path(tmp) / "vault" / d).mkdir(exist_ok=True)
        os.rename(Path(tmp) / "vault", target)
    return info


def restore_in_place(v: Vault, path: Path) -> tuple[dict, Path]:
    """Verify first, then swap folders. The old data is kept next to the new."""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    staged = v.folder.with_name(f"{v.folder.name}-restoring-{stamp}")
    kept = v.folder.with_name(f"{v.folder.name}-before-restore-{stamp}")
    info = restore_to(path, staged)
    v.close()
    try:
        os.rename(v.folder, kept)
        try:
            os.rename(staged, v.folder)
        except BaseException:
            os.rename(kept, v.folder)
            raise
        for f in (kept / "recordings").glob("*"):       # audio left out of the backup is still wanted
            target = v.folder / "recordings" / f.name
            if not target.exists():
                try:
                    os.link(f, target)
                except OSError:
                    shutil.copyfile(f, target)
    finally:
        v.open()
        shutil.rmtree(staged, ignore_errors=True)
    return info, kept


# ------------------------------------------------------------- single campaign
def _slug(name: str) -> str:
    return re.sub(r"[^\w]+", "-", name).strip("-").lower()[:50] or "campaign"


def campaign_data(v: Vault, cid: int) -> dict:
    """One campaign's canon. Reference book text is deliberately not included."""
    c = v.campaign(cid)
    c.pop("id")
    drop = ("campaign_id",)
    return {
        "format": CAMPAIGN_FORMAT, "version": 1, "campaign": c,
        "records": {k: [{a: b for a, b in r.items() if a not in drop} for r in v.records(cid, k)] for k in KINDS},
        "links": [{a: l[a] for a in ("a_kind", "a_id", "b_kind", "b_id")}
                  for l in v.all("SELECT * FROM links WHERE campaign_id=?", cid)],
        "attachments": [{a: x[a] for a in ("filename", "stored_name", "note")} for x in v.attachments(cid)],
        "recordings": [{**{a: r[a] for a in ("filename", "session_id", "duration", "created_at")},
                        "lines": [[l["start"], l["end"], l["text"], l["speaker"]] for l in recordings.lines(v, r["id"])],
                        "speakers": {str(s["number"]): s["name"] for s in recordings.speakers(v, r["id"]) if s["name"]}}
                       for r in recordings.listing(v, cid)],
    }


def campaign_markdown(v: Vault, cid: int) -> str:
    c = v.campaign(cid)
    out = [f"# {c['name']}", "**DM ONLY: contains secrets**"]
    out += [f"**{f.label}:** {c[f.name]}" for f in CAMPAIGN_FIELDS if c[f.name]]
    for k in KINDS.values():
        rows = v.records(cid, k.key)
        if rows:
            out.append(f"## {k.plural}")
        for r in rows:
            out.append(f"### {r['name']}")
            for f in k.fields:
                if val := display(v, cid, f, r[f.name]):
                    out.append(f"**{f.label}:** {val}")
            for name, label in (("player_text", k.player_label), ("tags", "Tags"), ("source_note", "Source")):
                if r[name]:
                    out.append(f"**{label}:** {r[name]}")
    for r in recordings.listing(v, cid):
        out += [f"## Recording: {r['filename']}", recordings.as_text(v, r["id"]) or "No transcript."]
    return "\n\n".join(out) + "\n"


def export_campaign(v: Vault, cid: int, dest: Path) -> str:
    data = campaign_data(v, cid)
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("campaign.json", json.dumps(data, ensure_ascii=False, indent=2))
        zf.writestr("campaign.md", campaign_markdown(v, cid))
        for a in data["attachments"]:
            zf.write(v.folder / "attachments" / a["stored_name"], f"attachments/{a['stored_name']}")
    return f"campaign-{_slug(data['campaign']['name'])}.zip"


def import_campaign(v: Vault, path: Path) -> int:
    """Always creates a new campaign; removes it again if anything fails part-way."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        try:
            safe_extract(path, root)
            data = json.loads((root / "campaign.json").read_text("utf-8"))
            assert data["format"] == CAMPAIGN_FORMAT and data["version"] == 1
        except PackageError as e:
            raise VaultError(str(e)) from e
        except (OSError, ValueError, KeyError, TypeError, AssertionError):
            raise VaultError("This zip is not an exported campaign.") from None
        names = {c["name"] for c in v.campaigns() + v.campaigns(True)}
        cid = None
        try:
            c = dict(data["campaign"])
            if c["name"] in names:
                c["name"] += " (imported)"
            cid = v.save_campaign(c)
            ids: dict = {}
            # Places and factions first, because NPCs point at them.
            for kind in sorted(KINDS, key=lambda k: k not in ("location", "faction")):
                for r in data["records"].get(kind, []):
                    r = dict(r)
                    for f in KINDS[kind].fields:
                        if f.type in ("location", "faction") and r.get(f.name) is not None:
                            r[f.name] = ids[f.type, r[f.name]]
                    ids[kind, r["id"]] = v.save_record(cid, kind, r)
            for l in data["links"]:
                v.link(cid, (l["a_kind"], ids[l["a_kind"], l["a_id"]]), (l["b_kind"], ids[l["b_kind"], l["b_id"]]))
            for a in data["attachments"]:
                if not re.fullmatch(r"[0-9a-f]{32}", str(a["stored_name"])):
                    raise VaultError("The export contains an unsafe file name.")
                src = root / "attachments" / a["stored_name"]
                v.add_attachment(cid, a["filename"], lambda p, src=src: shutil.copyfile(src, p), a.get("note", ""))
            for r in data.get("recordings", []):
                rid = recordings.add(v, cid, r["filename"], recordings.new_name(),
                                     ids["session", r["session_id"]] if r["session_id"] is not None else None, "done", r["duration"])
                with v.db:
                    v.db.executemany("INSERT INTO transcript_lines(recording_id,start,end,text,speaker) VALUES (?,?,?,?,?)",
                                     [(rid, a, b, str(t), who[0] if who else None) for a, b, t, *who in r["lines"]])
                    v.db.executemany("INSERT INTO transcript_speakers VALUES (?,?,?)",
                                     [(rid, int(n), str(name)) for n, name in r.get("speakers", {}).items()])
                    recordings.index(v, rid)
            return cid
        except BaseException as e:
            if cid is not None:
                v.set_archived(cid, True)
                v.delete_campaign(cid, v.campaign(cid)["name"])
            if isinstance(e, (KeyError, TypeError, ValueError, AttributeError, OSError, LookupError)):
                raise VaultError("The exported campaign is damaged, so nothing was imported.") from e
            raise
