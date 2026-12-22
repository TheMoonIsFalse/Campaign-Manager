"""Long notes, session planning and recordings."""
import io
import json
import os
import sqlite3
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import pytest

from campaign_vault import backup, exports, recordings
from campaign_vault.db import APPLICATION_ID, MIGRATIONS, VaultError
from campaign_vault.store import Vault, passages
from transcriber import install

FAKE = r'''
import json, sys, time
say = lambda **m: print(json.dumps(m), flush=True)
if sys.argv[4] == "speakers":
    from pathlib import Path
    Path(sys.argv[5]).parent.mkdir(exist_ok=True); Path(sys.argv[5]).write_bytes(b"voices")
    n = int(sys.argv[1]) or 2
    say(position=20.0); say(turns=[[i * 5.0, i * 5 + 5.0, i % n + 1] for i in range(8)]); say(finished=True); sys.exit()
start = float(sys.argv[1])
say(duration=40.0)
for i in range(int(start) // 10, 4):
    say(position=(i + 1) * 10.0, lines=[[i * 10.0, i * 10 + 9.0, f"Line {i} about Mirra the ferrywoman.", [i * 10.0 + k for k in (0, 1, 2, 6, 7, 8)]]])
    time.sleep(float(sys.argv[2]))
    if sys.argv[3] == "crash" and i == 1: sys.exit(3)
say(finished=True)
'''


@pytest.fixture
def app(tmp_path, monkeypatch):
    """The real app with a stand-in for the speech program; `app.fake` sets its behaviour."""
    from campaign_vault.web import create_app
    monkeypatch.setattr(install, "ready", lambda folder: True)
    fake = {"delay": 0, "mode": "ok"}

    def spawn(self, kind, path, model, position, people=None):
        cache, position = (str(position), people) if kind == "speakers" else ("", position)
        self.process = subprocess.Popen([sys.executable, "-c", FAKE, str(position), str(fake["delay"]), fake["mode"], kind, cache],
                                        stdout=subprocess.PIPE, text=True)
        return self.process
    monkeypatch.setattr(recordings.Transcriber, "_spawn", spawn)
    app = create_app(tmp_path / "home")
    app.fake = fake
    yield app
    app.shutdown()


@pytest.fixture
def web(app):
    c = app.test_client()
    c.environ_base["HTTP_HOST"] = "127.0.0.1:8765"
    c.post("/campaigns/new", data={"name": "Ashen"})
    return c


def wait(web, rid, *states):
    for _ in range(200):
        row = next(r for r in web.get("/c/1/recordings/status").json["rows"] if r["id"] == rid)
        if row["state"] in states:
            return row
        time.sleep(0.05)
    raise AssertionError(row)


def upload(web, name="night.m4a", **data):
    r = web.post("/c/1/recordings", data={"files": (io.BytesIO(b"sound"), name), **data})
    assert r.status_code == 302, r.text


# ------------------------------------------------------------------- long notes
def test_passages_cover_everything():
    for text in ("", "x" * 5000, "word " * 3000, "para one.\n\n" * 900):
        cuts = list(passages(text))
        assert "".join(text[a:b] for a, b in cuts).strip() == text.strip()
        assert all(b - a <= 1500 for a, b in cuts)


def test_huge_note_is_kept_whole_and_searchable(web, app):
    filler = "The caravan crossed the ashen valley before dawn.\n" * 100_000      # 5 MB
    middle = len(filler) // 2
    text = filler[:middle] + "\nThe zircon key hangs behind the altar.\n" + filler[middle:]
    start = time.time()
    assert web.post("/c/1/note/new", data={"name": "Huge", "body": text}).status_code == 302
    page = web.get("/c/1/search?q=zircon+altar").text
    assert time.time() - start < 20
    v = app.vault
    assert v.record(1, "note", 1)["body"].strip() == text.strip()
    hit = v.search_canon(1, "zircon altar")[0]
    field, a, b = hit["loc"].split(":")
    assert field == "body" and "zircon key" in v.record(1, "note", 1)["body"][int(a):int(b)]
    assert "#found" in page and "zircon" in page
    shown = web.get(f"/c/1/note/1?q=zircon&at={hit['loc']}").text
    assert 'id="found"' in shown and "<mark>zircon</mark>" in shown
    assert web.get("/c/1/note/1?at=body:999999999:2&q=x").status_code == 200
    assert web.get("/c/1/note/1?at=body:abc&q=(").status_code == 200


def test_words_far_apart_still_find_the_record(vault):
    cid = vault.save_campaign({"name": "A"})
    other = vault.save_campaign({"name": "B"})
    body = "zircon " + "filler text. " * 1000 + " obelisk"
    vault.save_record(cid, "note", {"name": "Far", "body": body})
    vault.save_record(other, "note", {"name": "Other", "body": body})
    hits = vault.search_canon(cid, "zircon obelisk")
    assert [h["name"] for h in hits] == ["Far"]
    assert not vault.search_canon(cid, "zircon missing")
    assert len(vault.search_canon(cid, "filler")) == 3      # one long note cannot fill the page


def test_long_related_note_is_shortened_in_packet(vault):
    cid = vault.save_campaign({"name": "A"})
    sid = vault.save_record(cid, "session", {"name": "S"})
    nid = vault.save_record(cid, "note", {"name": "N", "body": "word " * 50_000})
    vault.link(cid, ("session", sid), ("note", nid))
    doc = exports.to_markdown(exports.build(vault, cid, "dm_packet", sid))
    assert "the full text is in the app" in doc and len(doc) < 10_000


# --------------------------------------------------------------------- upgrade
def test_upgrade_keeps_data_and_search(tmp_path):
    folder = tmp_path / "vault"
    folder.mkdir()
    db = sqlite3.connect(folder / "vault.db")
    db.executescript(MIGRATIONS[0] + f"\nPRAGMA application_id={APPLICATION_ID}; PRAGMA user_version=1;")

    def add(table, **row):
        for _, name, _, notnull, default, pk in db.execute(f"PRAGMA table_info({table})").fetchall():
            if notnull and default is None and not pk:
                row.setdefault(name, "2025-01-01")
        db.execute(f"INSERT INTO {table}({','.join(row)}) VALUES ({','.join('?' * len(row))})", tuple(row.values()))
    add("campaigns", id=1, name="Old")
    add("sessions", id=1, campaign_id=1, name="Session 4", hooks="Who rang the bell?", recap="long " * 2000 + "zircon")
    db.commit()
    db.close()
    v = Vault(folder)
    assert v.record(1, "session", 1)["hooks"] == "Who rang the bell?" and v.record(1, "session", 1)["prep"] == ""
    assert v.search_canon(1, "zircon")[0]["loc"].startswith("recap:")
    assert v.search_canon(1, "rang bell")[0]["name"] == "Session 4"
    assert not v.one("SELECT 1 FROM sqlite_master WHERE name='reindex_needed'")
    assert len(list(folder.glob("vault-before-upgrade-*.db"))) == 1
    v.close()


# ------------------------------------------------------------- session planning
def test_plan_next_session(web, app):
    v = app.vault
    npc = v.save_record(1, "npc", {"name": "Mira"})
    old = v.save_record(1, "session", {"name": "Session 4", "date": "2026-01-02", "recap": "They crossed.",
                                       "hooks": "- Who rang the bell?\n- Where is the key?"})
    v.link(1, ("session", old), ("npc", npc))
    page = web.get("/c/1/prep").text
    assert "Session 5" in page and "Who rang the bell?" in page and "last session" in page
    r = web.post("/c/1/prep", data={"name": "Session 5", "date": "2026-01-09", "prep": "Maps", "npc": [str(npc), "999"],
                                    "carry": ["Who rang the bell?", "Forged"], "new_encounter": "Bridge ambush\n\n Rats "})
    sid = int(r.location.rsplit("/", 1)[1])
    s = v.record(1, "session", sid)
    assert s["hooks"] == "- Who rang the bell?" and s["prep"] == "Maps"
    assert {(l["kind"], l["name"]) for l in v.links(1, "session", sid)} == {
        ("npc", "Mira"), ("encounter", "Bridge ambush"), ("encounter", "Rats")}
    v.save_record(1, "session", {**s, "recap": "Do not lose me"}, sid)
    ok = web.post(f"/c/1/session/{sid}/prep", data={"name": "Session 5", "date": "2026-01-09", "prep": "More maps"})
    assert ok.status_code == 302
    s = v.record(1, "session", sid)
    assert s["recap"] == "Do not lose me" and s["hooks"] == "- Who rang the bell?" and s["prep"] == "More maps"
    assert not v.links(1, "session", sid)
    packet = exports.to_markdown(exports.build(v, 1, "dm_packet", sid))
    assert "Who rang the bell?" in packet and "More maps" in packet
    count = len(v.records(1, "session"))
    assert "Kept text" in web.post("/c/1/prep", data={"name": "", "prep": "Kept text"}).text
    assert len(v.records(1, "session")) == count


# ------------------------------------------------------------------- recordings
def test_recording_to_searchable_transcript(web, app):
    v = app.vault
    sid = v.save_record(1, "session", {"name": "Session 1"})
    upload(web, "../../night <b>.m4a", session=str(sid))
    wait(web, 1, "done")
    page = web.get("/c/1/recordings/1").text
    assert "Line 3 about" in page and "Mirra the ferrywoman." in page and "<b>" not in page
    assert "night" in web.get(f"/c/1/session/{sid}").text
    assert web.post("/c/1/recordings/1/fix", data={"heard": "mirra", "correct": r"Mira \1"}).status_code == 302
    assert r"Mira \1 the ferrywoman" in recordings.as_text(v, 1)
    assert not v.search_canon(1, "ferrywoman")                      # talk is not canon
    hit = v.search_canon(1, "ferrywoman", recordings=True)[0]
    assert 'id=found' in web.get(f"/c/1/recordings/1?q=ferrywoman&at={hit['loc']}").text
    assert "Session recordings" in web.get("/c/1/search?q=ferrywoman").text
    assert web.get("/c/1/recordings/1/text").text.startswith("[0:00:00] Speaker 1: Line 0")
    part = web.get("/c/1/recordings/1/audio", headers={"Range": "bytes=1-2"})
    assert part.status_code == 206 and part.data == b"ou" and part.mimetype.startswith(("audio/", "video/"))
    web.post("/c/1/recordings/1/note")
    assert [l["kind"] for l in v.links(1, "session", sid)] == ["note"]
    web.post("/c/1/recordings/1/delete-audio")
    assert not list((v.folder / "recordings").iterdir()) and "Line 3" in web.get("/c/1/recordings/1").text
    web.post("/c/1/recordings/1/delete")
    assert not v.search_canon(1, "ferrywoman", recordings=True)
    assert not v.all("SELECT * FROM transcript_lines")


def test_speakers_named_corrected_and_found_again(web, app):
    v = app.vault
    upload(web, people="2")
    wait(web, 1, "done")
    assert [(l["speaker"], l["text"]) for l in recordings.lines(v, 1)][:3] == [
        (1, "Line 0 about"), (2, "Mirra the ferrywoman."), (1, "Line 1 about")]
    voices = v.folder.parent / "voices"
    assert len(list(voices.iterdir())) == 1
    web.post("/c/1/recordings/1/speakers", data={"name_1": " Dana  <b>", "name_2": "Sam", "name_9": "Nobody"})
    assert [s["name"] for s in recordings.speakers(v, 1)] == ["Dana <b>", "Sam"]
    assert "Dana &lt;b&gt;" in web.get("/c/1/recordings/1").text
    assert "Sam: Mirra the ferrywoman." in web.get("/c/1/recordings/1/text").text
    assert v.search_canon(1, "Sam ferrywoman", recordings=True)
    line = recordings.lines(v, 1)[0]["id"]
    assert web.post("/c/1/recordings/1/line", data={"line": line, "speaker": "2"}).status_code == 302
    assert recordings.lines(v, 1)[0]["speaker"] == 2
    assert web.post("/c/1/recordings/1/line", data={"line": line, "speaker": "7"}).status_code == 400
    before = " ".join(l["text"] for l in recordings.lines(v, 1))
    web.post("/c/1/recordings/1/find-speakers", data={"people": "3"})
    wait(web, 1, "done")
    names = [s["name"] for s in recordings.speakers(v, 1)]
    assert len(names) == 3 and sorted(names) == ["", "Dana <b>", "Sam"]     # names follow their talk
    assert " ".join(l["text"] for l in recordings.lines(v, 1)) == before
    for bad in ("0", "21", "x", "-1"):
        assert web.post("/c/1/recordings/1/find-speakers", data={"people": bad}).status_code == 400
    z = io.BytesIO(web.get("/c/1/download").data)
    assert b"voices" not in b"".join(n.encode() for n in zipfile.ZipFile(z).namelist())
    z.seek(0)
    web.post("/campaigns/import", data={"file": (z, "c.zip")})
    assert recordings.as_text(v, 2) == recordings.as_text(v, 1)
    web.post("/c/1/recordings/1/delete-audio")
    assert not list(voices.iterdir())
    assert web.post("/c/1/recordings/1/find-speakers", data={}).status_code == 400


def test_one_person_needs_no_labels(web, app):
    upload(web, people="1")
    wait(web, 1, "done")
    assert all(l["speaker"] is None for l in recordings.lines(app.vault, 1))


def test_old_or_corrected_lines_are_labelled_whole(vault):
    cid = vault.save_campaign({"name": "A"})
    rid = finished_recording(vault, cid)
    with vault.db:
        recordings.apply_speakers(vault, rid, [[0, 2, 1], [2, 8, 2], [50, 60, 3]])
        assert [(l["speaker"], l["text"]) for l in recordings.lines(vault, rid)] == [(2, "the zircon key")]
        recordings.apply_speakers(vault, rid, [])
    assert len(recordings.lines(vault, rid)) == 1


def test_voices_are_grouped(monkeypatch):
    np = pytest.importorskip("numpy")
    pytest.importorskip("sherpa_onnx")
    pytest.importorskip("av")
    from transcriber.speakers import group
    rng = np.random.default_rng(0)
    centres = rng.normal(size=(5, 192))
    truth = rng.choice(5, 4000, p=[.4, .25, .15, .12, .08])
    voices = centres[truth] + rng.normal(size=(4000, 192)) * 1.2
    for people in (5, None):
        label = group(voices, rng.uniform(.5, 8, 4000), people)
        best = sum(np.bincount(truth[label == k]).max() for k in np.unique(label))
        assert len(np.unique(label)) == 5 and best / 4000 > 0.98
    assert set(group(voices[:3], [1, 1, 1], 8)) <= {0, 1, 2}
    assert list(group(voices[:1], [1], None)) == [0]


def test_html_disguised_as_audio_is_not_served_as_a_page(web):
    upload(web, "x.html")
    assert web.get("/c/1/recordings/1/audio").mimetype == "application/octet-stream"


def test_pause_continue_and_crash_lose_nothing(web, app):
    app.fake["delay"] = 0.4
    upload(web)
    wait(web, 1, "working")
    time.sleep(0.6)
    web.post("/c/1/recordings/1/pause")
    assert web.post("/c/1/recordings/1/delete-audio").status_code == 400
    wait(web, 1, "paused")
    time.sleep(0.6)
    app.fake.update(delay=0, mode="crash")
    web.post("/c/1/recordings/1/resume")
    row = wait(web, 1, "failed", "done")
    app.fake["mode"] = "ok"
    if row["state"] == "failed":
        assert "code 3" in row["message"]
        web.post("/c/1/recordings/1/resume")
        wait(web, 1, "done")
    assert recordings.as_text(app.vault, 1).count("Line ") == 4
    said = " ".join(l["text"] for l in recordings.lines(app.vault, 1))
    assert said == " ".join(f"Line {i} about Mirra the ferrywoman." for i in range(4))
    web.post("/c/1/recordings/1/restart")
    wait(web, 1, "done")
    assert len(recordings.lines(app.vault, 1)) == 8


def test_recordings_stay_in_their_campaign(web, app):
    upload(web)
    web.post("/campaigns/new", data={"name": "Second"})
    sid = app.vault.save_record(2, "session", {"name": "Other"})
    for path in ("", "/audio", "/text"):
        assert web.get(f"/c/2/recordings/1{path}").status_code == 404
    for path in ("pause", "delete", "note", "fix"):
        assert web.post(f"/c/2/recordings/1/{path}").status_code == 404
    r = web.post("/c/1/recordings", data={"files": (io.BytesIO(b"x"), "a.mp3"), "session": str(sid)})
    assert r.status_code == 404 and len(list((app.vault.folder / "recordings").iterdir())) == 1
    assert web.post("/c/1/recordings", data={"path": "/no/such/file"}).status_code == 400


def finished_recording(v, cid, session=None):
    name = recordings.new_name()
    (v.folder / "recordings" / name).write_bytes(b"sound")
    rid = recordings.add(v, cid, "a.mp3", name, session, "done", 9.0)
    with v.db:
        v.db.execute("INSERT INTO transcript_lines(recording_id,start,end,text) VALUES (?,0,9,'the zircon key')", (rid,))
        recordings.index(v, rid)
    return rid


@pytest.mark.parametrize("audio", [True, False])
def test_backup_with_and_without_audio(vault, tmp_path, audio):
    cid = vault.save_campaign({"name": "A"})
    finished_recording(vault, cid)
    z = backup.create_backup(vault, tmp_path / "b", audio)
    assert any("recordings/" in n for n in zipfile.ZipFile(z).namelist()) == audio
    backup.restore_to(z, tmp_path / "new")
    other = Vault(tmp_path / "new")
    assert other.search_canon(cid, "zircon", recordings=True)
    assert recordings.listing(other, cid)[0]["has_audio"] == audio
    other.close()
    backup.restore_in_place(vault, z)
    assert recordings.listing(vault, cid)[0]["has_audio"]       # audio already here is never lost


def test_campaign_copy_carries_transcripts(vault, tmp_path):
    cid = vault.save_campaign({"name": "A"})
    sid = vault.save_record(cid, "session", {"name": "S"})
    finished_recording(vault, cid, sid)
    z = tmp_path / "c.zip"
    backup.export_campaign(vault, cid, z)
    new = backup.import_campaign(vault, z)
    r = recordings.listing(vault, new)[0]
    assert r["session_name"] == "S" and r["session_id"] != sid and not r["has_audio"]
    assert vault.search_canon(new, "zircon", recordings=True)


def test_nothing_is_downloaded_without_asking(tmp_path, monkeypatch):
    from campaign_vault.web import create_app
    calls = []
    monkeypatch.setattr(recordings.Transcriber, "_spawn", lambda self, *a: calls.append(a))
    app = create_app(tmp_path / "home")
    c = app.test_client()
    c.environ_base["HTTP_HOST"] = "127.0.0.1:8765"
    c.post("/campaigns/new", data={"name": "A"})
    upload(c)
    assert "Set up transcription first" in c.get("/c/1/recordings").text
    time.sleep(0.3)
    assert not calls
    app.shutdown()


def test_download_must_match_checksum(tmp_path):
    src = tmp_path / "src"
    src.write_bytes(b"abc")
    with pytest.raises(install.InstallError):
        install.fetch(src.as_uri(), tmp_path / "out", "0" * 64, 3, lambda n: None)


def test_dropped_download_continues(tmp_path):
    import hashlib
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    data, asked = os.urandom(3_000_000), []

    class Flaky(BaseHTTPRequestHandler):
        def do_GET(self):
            asked.append(self.headers.get("Range"))
            start = int((asked[-1] or "bytes=0-")[6:-1])
            self.send_response(206 if start else 200)
            self.send_header("Content-Length", str(len(data) - start))
            self.end_headers()
            self.wfile.write(data[start:start + 1_200_000])     # then hang up early

        def log_message(self, *a):
            pass
    server = HTTPServer(("127.0.0.1", 0), Flaky)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    out = tmp_path / "out"
    install.fetch(f"http://127.0.0.1:{server.server_port}/", out, hashlib.sha256(data).hexdigest(), len(data), lambda n: None, 0)
    server.shutdown()
    server.server_close()
    assert out.read_bytes() == data and asked[0] is None and len(asked) >= 3 and all(asked[1:])


@pytest.mark.skipif(not os.environ.get("SPEECH_MODEL"), reason="set SPEECH_MODEL to an installed speech folder")
def test_real_speech():
    folder = Path(os.environ["SPEECH_MODEL"])
    r = subprocess.run([sys.executable, "-m", "transcriber", "run", os.environ["SPEECH_FILE"], str(folder), "0"],
                       capture_output=True, text=True)
    msgs = [json.loads(l) for l in r.stdout.splitlines()]
    assert msgs[-1] == {"finished": True} and "initiative" in r.stdout
