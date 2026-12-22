import stat
import zipfile

import pytest
from conftest import CHUNKS, make_package

from campaign_vault import references as ref
from campaign_vault.db import VaultError
from refpkg import open_package


def add(v, path, cid=None, policy="skip", **kw):
    with open_package(path) as pkg:
        return ref.import_package(v, pkg, cid, policy, **kw)


def rows(v):
    return [v.one(f"SELECT count(*) n FROM {t}")["n"] for t in ("reference_sources", "reference_chunks")] + \
        [len(list((v.folder / "references").iterdir()))]


def test_missing_optional_fields_import(vault, tmp_path):
    """The known bug: a manifest without an author was rejected."""
    p = make_package(tmp_path / "Dragon Hoard", {"page_count": 9}, CHUNKS)
    r = add(vault, p)
    s = ref.source(vault, r["source_id"])
    assert (s["source_title"], s["source_status"], s["source_author"]) == ("Dragon Hoard", "Unknown", None)
    assert s["warning_list"] and s["original_manifest"] == '{"page_count": 9}'
    hit = ref.search_reference(vault, "gelatin")[0]
    assert ref.cite(hit) == "Dragon Hoard, pp. 4-5, Gelatinous Cube"
    assert ref.cite(ref.search_reference(vault, "grappling")[0]) == "Dragon Hoard"      # no invented page
    assert "Café naïve “quotes”" in ref.chunk(vault, hit["id"], None)["text"]
    assert ref.search_reference(vault, "cafe")


@pytest.mark.parametrize("manifest", [None, {}, {"author": None, "tags": None}, {"author": {"x": 1}, "page_count": "many"},
                                      {"title": "T", "authors": ["A", "B"], "tags": "x, y"}])
def test_odd_manifests_are_tolerated(vault, tmp_path, manifest):
    assert add(vault, make_package(tmp_path / "p", manifest, CHUNKS))["result"] == "imported"


@pytest.mark.parametrize("kw,match", [
    (dict(manifest="{bad", chunks=CHUNKS), "manifest.json is not valid JSON .line 1"),
    (dict(manifest={}, chunks='{"text":"ok"}\n\n{"text": oops}'), "chunks.jsonl line 3"),
    (dict(manifest={"title": "Empty"}), "no readable text"),
    (dict(manifest={"package_format": "campaign-reference-package", "package_version": "9.0"}, chunks=CHUNKS), "version 9.0"),
])
def test_invalid_package_changes_nothing(vault, tmp_path, kw, match):
    with pytest.raises(VaultError, match=match):
        add(vault, make_package(tmp_path / "p", **kw))
    assert rows(vault) == [0, 0, 0]


def test_failure_midway_rolls_back(vault, tmp_path):
    vault.db.execute("CREATE TRIGGER boom BEFORE INSERT ON reference_chunks WHEN new.chunk_id='a2' "
                     "BEGIN SELECT RAISE(ABORT,'disk trouble'); END")
    with pytest.raises(Exception, match="disk trouble"):
        add(vault, make_package(tmp_path / "p", {}, CHUNKS))
    assert rows(vault) == [0, 0, 0] and not ref.search_reference(vault, "gelatinous")


def test_duplicate_policies(vault, tmp_path):
    p = make_package(tmp_path / "p", {"title": "Book", "source_filename": "b.pdf"}, CHUNKS)
    first = add(vault, p)["source_id"]
    assert add(vault, p)["result"] == "skipped"
    make_package(p, chunks=[{"text": "Entirely revised owlbear lore."}])
    assert "different version" in add(vault, p)["message"]
    assert rows(vault) == [1, 2, 1]
    r = add(vault, p, policy="update")
    assert r["source_id"] == first and rows(vault) == [1, 1, 1]
    assert ref.search_reference(vault, "owlbear") and not ref.search_reference(vault, "gelatinous")
    assert add(vault, p, policy="duplicate")["source_id"] != first
    ref.remove_source(vault, first)
    assert rows(vault) == [1, 1, 1] and len(ref.search_reference(vault, "owlbear")) == 1


def test_text_without_chunks_needs_review(vault, tmp_path):
    p = make_package(tmp_path / "p", {}, pages=[{"page": 7, "text": "Lonely lich page"}], full="Lonely lich page")
    s = ref.source(vault, add(vault, p)["source_id"])
    assert s["review_state"] == "needs_review" and any("no chunks" in w for w in s["warning_list"])
    hit = ref.search_reference(vault, "lich")[0]
    assert hit["page_start"] == 7 and hit["quality"] == "derived"
    long = make_package(tmp_path / "q", {}, full="word " * 3000 + "zebra")
    add(vault, long)
    assert ref.search_reference(vault, "zebra")[0]["page_start"] is None


def test_zip_import_and_unsafe_zips(vault, tmp_path):
    p = make_package(tmp_path / "wrapped" / "Book", {}, CHUNKS)
    good = tmp_path / "Book.zip"
    with zipfile.ZipFile(good, "w") as z:
        for f in p.rglob("*"):
            z.write(f, f.relative_to(tmp_path / "wrapped"))
    assert add(vault, good)["result"] == "imported"
    before = rows(vault)
    for n, name in enumerate(["../evil.txt", "/etc/evil", "..\\evil", "C:/evil"]):
        z = tmp_path / f"bad{n}.zip"
        with zipfile.ZipFile(z, "w") as zf:
            zf.writestr(name, "x")
        with pytest.raises(VaultError, match="unsafe"):
            add(vault, z)
    link = zipfile.ZipInfo("manifest.json")
    link.external_attr = (stat.S_IFLNK | 0o777) << 16
    with zipfile.ZipFile(tmp_path / "l.zip", "w") as zf:
        zf.writestr(link, "/etc/passwd")
    with pytest.raises(VaultError, match="link"):
        add(vault, tmp_path / "l.zip")
    (tmp_path / "n.zip").write_text("no")
    with pytest.raises(VaultError, match="not a readable zip"):
        add(vault, tmp_path / "n.zip")
    assert rows(vault) == before and not (tmp_path / "evil.txt").exists()


def test_exact_name_ranks_first(vault, tmp_path):
    add(vault, make_package(tmp_path / "p", {}, [
        {"section": "Necklace of Fireballs", "text": "fireball " * 9}, {"section": "Wizard", "text": "fireball list"},
        {"section": "Spells > Fireball", "text": "A bright streak and many other words " * 9 + "fireball"}]))
    assert [r["section"] for r in ref.search_reference(vault, " Fireball ")] == [
        "Spells > Fireball", "Necklace of Fireballs", "Wizard"]


def test_campaign_shelf_is_private(vault, tmp_path):
    a, b = (vault.save_campaign({"name": n}) for n in "AB")
    add(vault, make_package(tmp_path / "p", {}, CHUNKS), a)
    assert ref.search_reference(vault, "cube", a)
    assert not ref.search_reference(vault, "cube", b) and not ref.search_reference(vault, "cube")
    assert not ref.sources(vault, b)


@pytest.mark.parametrize("q", ['"', "a OR", "NEAR(", "x* -y", "'; DROP", "()", "", "col:val"])
def test_any_search_text_is_safe(vault, q):
    ref.search_reference(vault, q)
    vault.search_canon(1, q)
