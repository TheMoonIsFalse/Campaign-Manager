import sqlite3
import zipfile

import pdfplumber
import pytest
from conftest import CHUNKS, make_package

from campaign_vault import backup, exports
from campaign_vault import references as ref
from campaign_vault.db import VaultError, connect
from campaign_vault.entities import CAMPAIGN_FIELDS, COMMON, KINDS
from campaign_vault.store import Vault
from refpkg import open_package

SECRET = "ZZSECRETZZ"


def test_schema_matches_entities(vault):
    for k in KINDS.values():
        cols = {r["name"] for r in vault.all(f"PRAGMA table_info({k.table})")}
        assert cols == {f.name for f in k.fields} | set(COMMON) | {"id", "campaign_id", "created_at", "updated_at"}
    assert {f.name for f in CAMPAIGN_FIELDS} < {r["name"] for r in vault.all("PRAGMA table_info(campaigns)")}


def test_five_campaigns_are_isolated(vault):
    ids = [vault.save_campaign({"name": f"Camp {i}"}) for i in range(5)]
    made = {c: {k: vault.save_record(c, k, {"name": f"Unique{c} {k}"}) for k in KINDS} for c in ids}
    for c in ids:
        for k in KINDS:
            assert [r["id"] for r in vault.records(c, k)] == [made[c][k]]
        assert len(vault.search_canon(c, f"Unique{c}")) == len(KINDS)
        for other in set(ids) - {c}:
            assert not vault.search_canon(c, f"Unique{other}")
            for k in KINDS:
                for call in (lambda: vault.record(c, k, made[other][k]),
                             lambda: vault.save_record(c, k, {"name": "x"}, made[other][k]),
                             lambda: vault.delete_record(c, k, made[other][k]),
                             lambda: vault.link(c, ("npc", made[c]["npc"]), (k, made[other][k]))):
                    with pytest.raises(LookupError):
                        call()
    a, b = ids[:2]
    with pytest.raises(VaultError, match="not in this campaign"):
        vault.save_record(a, "npc", {"name": "n", "location_id": made[b]["location"]})
    new = vault.copy_record(a, "npc", made[a]["npc"], b)
    assert "Copied from campaign: Camp 0" in vault.record(b, "npc", new)["source_note"]


def test_edit_delete_links_search(vault):
    c = vault.save_campaign({"name": "C"})
    loc = vault.save_record(c, "location", {"name": "Harbor"})
    npc = vault.save_record(c, "npc", {"name": "Mira", "location_id": str(loc), "secrets": "smuggler", "tags": " a,, b "})
    vault.link(c, ("npc", npc), ("location", loc))
    vault.link(c, ("location", loc), ("npc", npc))
    assert len(vault.links(c, "npc", npc)) == 1
    assert vault.search_canon(c, "smugg") and vault.record(c, "npc", npc)["tags"] == "a, b"
    vault.save_record(c, "npc", {"name": "Mira", "location_id": loc}, npc)
    assert not vault.search_canon(c, "smuggler")
    vault.delete_record(c, "location", loc)
    assert vault.record(c, "npc", npc)["location_id"] is None and not vault.links(c, "npc", npc)
    with pytest.raises(VaultError, match="name first"):
        vault.save_record(c, "npc", {"name": " "})
    with pytest.raises(VaultError, match="must look like"):
        vault.save_record(c, "session", {"name": "s", "date": "tomorrow"})


def test_delete_campaign_needs_archive_and_name(vault):
    c = vault.save_campaign({"name": "Gone"})
    vault.save_record(c, "npc", {"name": "Old"})
    vault.add_attachment(c, "m.png", lambda p: p.write_bytes(b"x"))
    with pytest.raises(VaultError, match="Archive"):
        vault.delete_campaign(c, "Gone")
    vault.set_archived(c, True)
    with pytest.raises(VaultError, match="does not match"):
        vault.delete_campaign(c, "nope")
    vault.delete_campaign(c, "Gone")
    assert not vault.campaigns(True) and not list((vault.folder / "attachments").iterdir())
    assert vault.one("SELECT count(*) n FROM canon_fts")["n"] == 0


def filled(vault, tmp_path):
    """Every DM field of every record holds the secret marker."""
    c = vault.save_campaign({"name": "Ashfall", "summary": SECRET, "party": SECRET})
    for k in KINDS.values():
        base = {f.name: f"{SECRET} {f.name}" for f in k.fields if f.type in ("long", "text")}
        vault.save_record(c, k.key, {**base, "name": f"Open {k.key}", "tags": SECRET, "source_note": SECRET,
                                     "player_text": f"Public {k.key} <b>&</b> žluť", "player_visible": 1})
        vault.save_record(c, k.key, {**base, "name": f"{SECRET} hidden {k.key}", "player_text": SECRET})
    s = vault.records(c, "session")
    sid = next(r["id"] for r in s if r["name"] == "Open session")
    for k in ("npc", "encounter"):
        for r in vault.records(c, k):
            vault.link(c, ("session", sid), (k, r["id"]))
    vault.add_attachment(c, "../map é.png", lambda p: p.write_bytes(b"\x89PNG"), "the map")
    with open_package(make_package(tmp_path / "bk", {"title": "Book"}, CHUNKS)) as pkg:
        ref.import_package(vault, pkg)
    return c, sid


def pdf_text(vault, c, pid):
    p = exports.packet(vault, c, pid)
    with pdfplumber.open(vault.folder / "exports" / (p["output_path"] + ".pdf")) as pdf:
        body = "\n".join(pg.extract_text() for pg in pdf.pages) + str(pdf.metadata)
    return body, (vault.folder / "exports" / (p["output_path"] + ".md")).read_text("utf-8"), p


def test_player_documents_never_leak(vault, tmp_path):
    c, sid = filled(vault, tmp_path)
    hid = next(r for r in vault.records(c, "handout") if r["player_visible"])["id"]
    for t, rid in (("player_recap", sid), ("handout", hid)):
        for text in pdf_text(vault, c, exports.export(vault, c, t, rid))[:2]:
            assert SECRET not in text and "Public" in text and "žluť" in text and "DM ONLY" not in text
    hidden = next(r for r in vault.records(c, "session") if not r["player_visible"])["id"]
    with pytest.raises(VaultError, match="not marked as visible"):
        exports.export(vault, c, "player_recap", hidden)


def test_dm_documents(vault, tmp_path):
    c, sid = filled(vault, tmp_path)
    enc = vault.records(c, "encounter")[0]["id"]
    for t, rid in (("dm_packet", sid), ("encounter", enc), ("status", None)):
        pdf, md, p = pdf_text(vault, c, exports.export(vault, c, t, rid))
        assert "DM ONLY" in pdf and "**DM ONLY**" in md and SECRET in md and not p["player_safe"]
    packet = exports.to_markdown(exports.build(vault, c, "dm_packet", sid))
    for heading in ("Opening scene", "Likely player choices", "Secrets", "Fallbacks", "Consequences", "Encounters", "NPCs"):
        assert f"## {heading}" in packet


def test_packet_uses_previous_session(vault):
    c = vault.save_campaign({"name": "C"})
    for n, d in ((1, "2026-01-01"), (2, "2026-01-08"), (3, "2026-01-15")):
        last = vault.save_record(c, "session", {"name": f"S{n}", "date": d, "recap": f"recap {n}"})
    md = exports.to_markdown(exports.build(vault, c, "dm_packet", last))
    assert "Last time: S2" in md and "recap 1" not in md


def snapshot(v):
    return {t: v.all(f"SELECT * FROM {t}") for t in backup.COUNTED}, \
        {f.relative_to(v.folder).as_posix(): f.read_bytes() for f in v.folder.rglob("*")
         if f.is_file() and not f.name.startswith("vault.db")}


def test_backup_restores_everything_elsewhere(vault, tmp_path):
    c, sid = filled(vault, tmp_path)
    exports.export(vault, c, "dm_packet", sid)
    z = backup.create_backup(vault, tmp_path / "b")
    backup.restore_to(z, tmp_path / "other computer" / "vault")
    v2 = Vault(tmp_path / "other computer" / "vault")
    assert snapshot(v2) == snapshot(vault)
    assert ref.search_reference(v2, "gelatinous") and v2.search_canon(c, "public")
    v2.close()
    with pytest.raises(VaultError, match="already exists"):
        backup.restore_to(z, tmp_path / "other computer" / "vault")
    names = zipfile.ZipFile(z).namelist()
    assert any(n.endswith("ashfall.md") for n in names) and any(n.endswith("ashfall.json") for n in names)


def test_restore_in_place_keeps_old_data(vault, tmp_path):
    c = vault.save_campaign({"name": "Before"})
    z = backup.create_backup(vault, tmp_path / "b")
    vault.save_campaign({"name": "After"})
    _, kept = backup.restore_in_place(vault, z)
    assert [x["name"] for x in vault.campaigns()] == ["Before"]
    old = Vault(kept)
    assert len(old.campaigns()) == 2
    old.close()
    vault.save_record(c, "npc", {"name": "still works"})


def test_damaged_backup_is_refused_and_changes_nothing(vault, tmp_path):
    c, _ = filled(vault, tmp_path)
    z = backup.create_backup(vault, tmp_path / "b")
    before = snapshot(vault)
    src = zipfile.ZipFile(z)
    victim = next(n for n in src.namelist() if n.startswith("vault/attachments/"))
    for how in ("change", "drop"):
        bad = tmp_path / f"{how}.zip"
        with zipfile.ZipFile(bad, "w") as out:
            for n in src.namelist():
                if n != victim:
                    out.writestr(n, src.read(n))
                elif how == "change":
                    out.writestr(n, b"tampered")
        with pytest.raises(VaultError):
            backup.restore_in_place(vault, bad)
    with pytest.raises(VaultError, match="not a Campaign Vault backup"):
        with zipfile.ZipFile(tmp_path / "x.zip", "w") as out:
            out.writestr("a.txt", "a")
        backup.restore_in_place(vault, tmp_path / "x.zip")
    assert snapshot(vault) == before
    assert [p.name for p in vault.folder.parent.iterdir()] == ["vault"]


def test_single_campaign_round_trip(vault, tmp_path):
    c, _ = filled(vault, tmp_path)
    loc = vault.records(c, "location")[0]["id"]
    npc = vault.records(c, "npc")[0]
    vault.save_record(c, "npc", {**npc, "location_id": loc}, npc["id"])
    z = tmp_path / "c.zip"
    backup.export_campaign(vault, c, z)
    new = backup.import_campaign(vault, z)
    assert vault.campaign(new)["name"] == "Ashfall (imported)"

    def shape(cid):
        out = []
        for k in KINDS:
            for r in vault.records(cid, k):
                links = [(l["kind"], l["name"]) for l in vault.links(cid, k, r["id"])]
                place = vault.record(cid, "location", r["location_id"])["name"] if r.get("location_id") else None
                skip = ("id", "campaign_id", "created_at", "updated_at", "location_id", "faction_id")
                out.append(({a: b for a, b in r.items() if a not in skip}, sorted(links), place))
        return sorted(map(str, out)), [(a["filename"], a["note"]) for a in vault.attachments(cid)]
    assert shape(new) == shape(c)
    assert vault.attachments(c)[0]["filename"] == "map é.png"
    src, count = zipfile.ZipFile(z), len(vault.campaigns())
    with zipfile.ZipFile(tmp_path / "bad.zip", "w") as out:
        out.writestr("campaign.json", src.read("campaign.json"))       # attachment file missing
    with pytest.raises(VaultError, match="nothing was imported"):
        backup.import_campaign(vault, tmp_path / "bad.zip")
    assert len(vault.campaigns()) == count and not vault.campaigns(True)


def test_foreign_database_is_left_alone(tmp_path):
    p = tmp_path / "vault.db"
    with sqlite3.connect(p) as db:
        db.execute("CREATE TABLE campaigns(id, old_stuff)")
    db.close()
    before = p.read_bytes()
    with pytest.raises(VaultError, match="different program"):
        connect(p)
    assert p.read_bytes() == before
