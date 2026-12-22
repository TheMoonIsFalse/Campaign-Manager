import io
import re
import subprocess
import sys
import time
import urllib.request
import zipfile

import pytest
from conftest import CHUNKS, make_package, text_pdf

from campaign_vault.entities import KINDS
from campaign_vault.web import create_app


@pytest.fixture
def app(tmp_path):
    app = create_app(tmp_path / "home")
    yield app
    app.jobs.shutdown()
    app.vault.close()


@pytest.fixture
def web(app):
    return app.test_client()


def ok(r, code=200):
    assert r.status_code == code, r.get_data(as_text=True)
    return r.get_data(as_text=True)


def test_every_page_loads_and_escapes(web, app):
    evil = "<script>alert(1)</script>"
    r = web.post("/campaigns/new", data={"name": evil, "summary": evil})
    assert r.location == "/c/1/"
    web.post("/campaigns/new", data={"name": "Second"})
    for k in KINDS:
        r = web.post(f"/c/1/{k}/new", data={"name": evil, "player_text": evil, "player_visible": "1", "tags": "t"})
        assert r.status_code == 302, k
        for url in (f"/c/1/{k}/", f"/c/1/{k}/?tag=t", f"/c/1/{k}/1", f"/c/1/{k}/1/edit", f"/c/1/{k}/new"):
            assert evil not in ok(web.get(url)), url
        ok(web.get(f"/c/2/{k}/1"), 404)
        ok(web.get(f"/c/2/{k}/1/edit"), 404)
    ok(web.post("/c/1/npc/1/link", data={"other": "location:1"}, follow_redirects=True))
    for t in ("dm_packet", "player_recap", "handout", "encounter", "status"):
        r = web.post("/c/1/exports", data={"type": t, "rid": "1"})
        assert evil not in ok(web.get(r.location)).replace("\\", "")
        assert web.get(r.location + "/pdf").data.startswith(b"%PDF")
    for url in ("/", "/library", "/library?q=x", "/backups", "/extractor/", "/c/1/", "/c/1/exports", "/c/1/search?q=alert",
                "/c/1/edit", "/campaigns/new", "/extractor/status"):
        assert evil not in ok(web.get(url)), url
    for url in ("/c/99/", "/c/1/nonsense/", "/library/9", "/extractor/package/..", "/nope", "/c/99/npc/new"):
        ok(web.get(url), 404)
    assert "<mark>" in ok(web.get("/c/1/search?q=alert"))


def test_form_error_keeps_typing(web):
    web.post("/campaigns/new", data={"name": "A"})
    page = ok(web.post("/c/1/session/new", data={"name": "S", "date": "bad", "recap": "long typed recap"}))
    assert "must look like" in page and "long typed recap" in page


def test_other_sites_are_refused(web):
    for kw in ({"headers": {"Host": "evil.example"}}, {"headers": {"Origin": "http://evil.example"}},
               {"headers": {"Sec-Fetch-Site": "cross-site"}}):
        assert web.post("/campaigns/new", data={"name": "x"}, **kw).status_code == 403
    assert web.get("/", headers={"Host": "evil.example:8765"}).status_code == 403


def test_pdf_to_library_to_canon(web, app, tmp_path):
    web.post("/campaigns/new", data={"name": "A"})
    pdf = text_pdf(tmp_path / "Guide.pdf", 5).read_bytes()
    web.post("/extractor/add", data={"ocr": "on", "source_status": "SRD/Open License",
                                     "pdfs": [(io.BytesIO(pdf), "Guide.pdf"), (io.BytesIO(b"no"), "Broken.pdf")]})
    end = time.time() + 60
    while app.jobs.busy:
        assert time.time() < end
        time.sleep(0.05)
    good, bad = web.get("/extractor/status").json
    assert (good["state"], bad["state"]) == ("complete", "failed")
    assert "Review and add to library" in ok(web.get(f"/extractor/package/{good['package']}"))
    assert web.get(f"/extractor/package/{good['package']}/download").data[:2] == b"PK"
    add = f"/library/add/{good['package']}"
    ok(web.get(add))
    page = ok(web.post(add, data={"source_title": "My Guide", "source_status": "SRD/Open License"}, follow_redirects=True))
    assert "My Guide" in page and "Download original PDF" in page
    assert web.get("/library/1/pdf").data == pdf
    page = ok(web.get("/library?q=goblins"))
    assert "My Guide, p. 1" in page
    chunk = re.search(r"/library/chunk/(\d+)", page).group(1)
    ok(web.get(f"/library/chunk/{chunk}?campaign=1"))
    r = web.get(f"/library/chunk/{chunk}/adopt?campaign=1&kind=npc")
    assert "From My Guide, p. 1" in ok(web.get(r.location))
    assert app.vault.records(1, "npc") == []        # nothing is canon until saved
    ok(web.post("/library/1", data={"source_title": "New", "source_status": "Unknown", "reviewed": "on"}, follow_redirects=True))
    ok(web.post("/library/1/delete", follow_redirects=True))
    assert "Nothing found" in ok(web.get("/library?q=goblins"))


def test_batch_package_import_reports_each(web, app, tmp_path):
    make_package(tmp_path / "many" / "Good", {}, CHUNKS)
    make_package(tmp_path / "many" / "Bad", "{", CHUNKS)
    page = ok(web.post("/library/import", data={"path": str(tmp_path / "many")}, follow_redirects=True))
    assert "Bad was not imported" in page and "Good" in page and "2 searchable chunks" in page
    assert "Nothing was found" in ok(web.post("/library/import", data={"path": "/no/such"}), 400)


def test_backup_restore_and_attachments(web, app):
    web.post("/campaigns/new", data={"name": "Keep"})
    web.post("/c/1/attachments", data={"files": (io.BytesIO(b"<html>"), "map.html"), "note": "n"})
    r = web.get("/c/1/attachments/1")
    assert r.data == b"<html>" and r.mimetype == "application/octet-stream" and "attachment" in r.headers["Content-Disposition"]
    assert "checked" in ok(web.post("/backups", follow_redirects=True))
    name = next((app.vault.folder.parent / "backups").glob("*.zip")).name
    data = web.get(f"/backups/{name}").data
    web.post("/campaigns/new", data={"name": "Extra"})
    page = ok(web.post("/backups/restore", data={"name": name}, follow_redirects=True))
    assert "Restored 1 campaign" in page and "Extra" not in page
    ok(web.post("/backups/restore", data={"file": (io.BytesIO(data), "b.zip")}, follow_redirects=True))
    ok(web.post("/backups/restore", data={"file": (io.BytesIO(b"junk"), "b.zip")}), 400)
    z = web.get("/c/1/download").data
    assert "campaign.md" in zipfile.ZipFile(io.BytesIO(z)).namelist()
    assert "Keep (imported)" in ok(web.post("/campaigns/import", data={"file": (io.BytesIO(z), "c.zip")}, follow_redirects=True))


def test_only_the_speech_download_can_reach_the_internet():
    from pathlib import Path
    import campaign_vault
    src = Path(campaign_vault.__file__).parent.parent
    text = "\n".join(p.read_text("utf-8") for p in src.rglob("*.py")
                     if p != src / "transcriber" / "install.py") + \
        "\n".join(p.read_text("utf-8") for p in src.rglob("*.html"))
    assert not re.search(r"^\s*(import|from) (openai|anthropic|requests|httpx|llama_cpp|ollama)", text, re.M)
    assert not re.search(r"https?://(?!127\.0\.0\.1)[a-z]", text)
    speech = (src / "transcriber" / "install.py").read_text("utf-8")
    assert re.findall(r"https?://[^/\"]+/[^/\"]+", speech) == ["https://github.com/k2-fsa"]


def test_second_launch_reuses_running_copy(tmp_path):
    cmd = [sys.executable, "-m", "campaign_vault", "--home", str(tmp_path / "h"), "--no-browser", "--port", "18765"]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True)
    try:
        url = re.search(r"http://\S+", p.stdout.readline()).group()
        assert urllib.request.build_opener(urllib.request.ProxyHandler({})).open(url, timeout=10).status == 200
        again = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        assert again.returncode == 0 and f"Already running at {url}" in again.stdout
        other = [*cmd[:4], str(tmp_path / "h2"), *cmd[5:]]
        q = subprocess.Popen(other, stdout=subprocess.PIPE, text=True)
        try:
            assert url not in q.stdout.readline()       # port taken: moves to the next one
        finally:
            q.terminate()
            q.wait()
    finally:
        p.terminate()
        p.wait()
