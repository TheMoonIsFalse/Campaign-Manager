"""Session recordings and their transcripts. The database is the queue: progress is saved
together with the text, so a closed app or a power cut continues where it stopped."""
from __future__ import annotations

import json
import logging
import re
import subprocess
import sys
import threading
import uuid
from pathlib import Path

from transcriber import install

from .db import VaultError
from .store import PASSAGE, Vault, _insert, now

log = logging.getLogger(__name__)
ACTIVE = ("waiting", "working")


def clock(seconds) -> str:
    s = int(seconds or 0)
    return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}"


def listing(v: Vault, cid: int, session_id: int | None = None):
    rows = v.all("SELECT r.*, s.name AS session_name FROM recordings r LEFT JOIN sessions s ON s.id=r.session_id "
                 "WHERE r.campaign_id=? ORDER BY r.id DESC", cid)
    return [{**r, "has_audio": audio_path(v, r).is_file()} for r in rows if session_id in (None, r["session_id"])]


def recording(v: Vault, cid: int, rid: int) -> dict:
    r = v.one("SELECT * FROM recordings WHERE campaign_id=? AND id=?", cid, rid)
    if not r:
        raise LookupError("recording")
    return r


def audio_path(v: Vault, r: dict) -> Path:
    return v.folder / "recordings" / r["stored_name"]


def check_session(v: Vault, cid: int, session_id: int | None):
    if session_id is not None:
        v.record(cid, "session", session_id)


def add(v: Vault, cid: int, filename: str, stored: str, session_id: int | None, state="waiting", duration=None) -> int:
    v.campaign(cid)
    check_session(v, cid, session_id)
    with v.db:
        return _insert(v.db, "recordings", {
            "campaign_id": cid, "session_id": session_id, "filename": Path(filename.replace("\\", "/")).name or "recording",
            "stored_name": stored, "state": state, "duration": duration, "created_at": now()})


def new_name() -> str:
    return uuid.uuid4().hex


def set_state(v: Vault, cid: int, rid: int, action: str):
    r = recording(v, cid, rid)
    if action == "pause" and r["state"] in ACTIVE:
        state, position = "paused", r["position"]
    elif action == "resume" and r["state"] in ("paused", "failed"):
        state, position = "waiting", r["position"]
    elif action == "restart" and r["state"] not in ACTIVE:
        state, position = "waiting", 0
    else:
        return
    if state == "waiting" and not audio_path(v, r).is_file():
        raise VaultError("The audio file is no longer here, so it cannot be transcribed.")
    with v.db:
        if action == "restart":
            v.db.execute("DELETE FROM transcript_lines WHERE recording_id=?", (rid,))
            v.db.execute("DELETE FROM canon_fts WHERE kind='recording' AND record_id=?", (rid,))
        v.db.execute("UPDATE recordings SET state=?, position=?, message='' WHERE id=?", (state, position, rid))


def set_session(v: Vault, cid: int, rid: int, session_id: int | None):
    recording(v, cid, rid)
    check_session(v, cid, session_id)
    with v.db:
        v.db.execute("UPDATE recordings SET session_id=? WHERE id=?", (session_id, rid))


def delete_audio(v: Vault, cid: int, rid: int):
    r = recording(v, cid, rid)
    if r["state"] != "done":
        raise VaultError("Finish the transcript first. Until then the audio is the only copy.")
    audio_path(v, r).unlink(missing_ok=True)


def delete(v: Vault, cid: int, rid: int):
    r = recording(v, cid, rid)
    with v.db:
        v.db.execute("DELETE FROM canon_fts WHERE kind='recording' AND record_id=?", (rid,))
        v.db.execute("DELETE FROM recordings WHERE id=?", (rid,))
    audio_path(v, r).unlink(missing_ok=True)


def lines(v: Vault, rid: int):
    return v.all("SELECT * FROM transcript_lines WHERE recording_id=? ORDER BY start, id", rid)


def as_text(v: Vault, rid: int) -> str:
    """Readable paragraphs with a time in front of each."""
    out, buf, first, last = [], [], 0, None
    for l in lines(v, rid):
        if buf and (l["start"] - last > 4 or sum(map(len, buf)) > 600):
            out.append(f"[{clock(first)}] {' '.join(buf)}")
            buf = []
        if not buf:
            first = l["start"]
        buf.append(l["text"])
        last = l["end"]
    if buf:
        out.append(f"[{clock(first)}] {' '.join(buf)}")
    return "\n\n".join(out)


def replace_word(v: Vault, cid: int, rid: int, heard: str, correct: str) -> int:
    """Fix a misheard name everywhere in one transcript."""
    recording(v, cid, rid)
    heard, correct = " ".join(heard.split()), " ".join(correct.split())
    if not heard or not correct:
        raise VaultError("Type both the wrong word and the right one.")
    pattern = re.compile(rf"(?<!\w){re.escape(heard)}(?!\w)", re.IGNORECASE)
    n = 0
    with v.db:
        for l in lines(v, rid):
            text, k = pattern.subn(lambda _: correct, l["text"])
            if k:
                n += k
                v.db.execute("UPDATE transcript_lines SET text=? WHERE id=?", (text, l["id"]))
        index(v, rid)
    return n


def index(v: Vault, rid: int):
    """Search entries of about a minute of talk, each pointing at its first line."""
    r = v.one("SELECT * FROM recordings WHERE id=?", rid)
    entries, buf, loc = [], [], None
    for l in lines(v, rid):
        if buf and sum(map(len, buf)) + len(l["text"]) > PASSAGE:
            entries.append((" ".join(buf), loc))
            buf = []
        if not buf:
            loc = str(l["id"])
        buf.append(l["text"])
    if buf:
        entries.append((" ".join(buf), loc))
    v._write_index(r["campaign_id"], "recording", rid, r["filename"], entries)


def recover(v: Vault):
    """After a start or a restore: continue interrupted jobs; flag those whose audio is gone."""
    with v.db:
        v.db.execute("UPDATE recordings SET state='waiting' WHERE state='working'")
        for r in v.all("SELECT * FROM recordings WHERE state<>'done'"):
            if not audio_path(v, r).is_file():
                v.db.execute("UPDATE recordings SET state='failed', message='The audio file is not here.' WHERE id=?", (r["id"],))


class Transcriber:
    """One background worker. Every step checks the database first, so pausing or deleting
    a recording only has to change its row."""

    def __init__(self, vault: Vault, model: Path, logs: Path):
        self.v, self.model, self.logs = vault, model, logs
        self.install_status, self.install_error = "", ""
        self.process = None
        self.stopping = False
        self.wake = threading.Event()
        logs.mkdir(parents=True, exist_ok=True)
        recover(vault)
        threading.Thread(target=self._run, daemon=True, name="transcriber").start()

    @property
    def ready(self) -> bool:
        return install.ready(self.model)

    @property
    def busy(self) -> bool:
        with self.v.lock:
            return bool(self.v.one("SELECT 1 FROM recordings WHERE state='working'")) or bool(self.install_status)

    def start_install(self):
        with self.v.lock:
            if self.install_status:
                return
            self.install_status, self.install_error = "Starting", ""
        threading.Thread(target=self._install, daemon=True).start()

    def shutdown(self):
        self.stopping = True
        if self.process:
            self.process.terminate()

    def _spawn(self, *args):
        with open(self.logs / "transcriber.log", "a", encoding="utf-8") as err:
            p = subprocess.Popen([sys.executable, "-m", "transcriber", *map(str, args)], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=err, text=True, encoding="utf-8")
        self.process = p
        return p

    @staticmethod
    def _messages(p):
        for line in p.stdout:
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue

    def _install(self):
        error = "The installation stopped unexpectedly."
        try:
            p = self._spawn("install", self.model)
            for m in self._messages(p):
                self.install_status = m.get("status", self.install_status)
                if m.get("finished"):
                    error = ""
                error = m.get("error", error)
            p.wait()
            p.stdout.close()
        except Exception as e:
            log.exception("install")
            error = str(e)
        self.install_error, self.install_status, self.process = error, "", None
        self.wake.set()

    def _run(self):
        while not self.stopping:
            r = None
            try:
                if self.ready:
                    with self.v.lock:
                        r = self.v.one("SELECT * FROM recordings WHERE state='waiting' ORDER BY id LIMIT 1")
                        if r:
                            with self.v.db:
                                self.v.db.execute("UPDATE recordings SET state='working', message='' WHERE id=?", (r["id"],))
                            path = audio_path(self.v, r)
                if r:
                    self._transcribe(r, path)
                    continue
            except Exception:
                log.exception("transcriber")
                if r:
                    self._finish(r["id"], "failed", "Unexpected problem. See the log.")
            self.wake.wait(2)
            self.wake.clear()

    def _transcribe(self, r, path):
        rid, error, finished = r["id"], None, False
        p = self._spawn("run", path, self.model, r["position"])
        for m in self._messages(p):
            error = m.get("error", error)
            finished = finished or bool(m.get("finished"))
            if ("position" in m or "duration" in m) and not self._save(rid, m):
                p.terminate()       # paused or deleted
                break
        for _ in p.stdout:
            pass
        code = p.wait()
        p.stdout.close()
        self.process = None
        if finished:
            self._finish(rid, "done", "")
        elif not self.stopping:
            self._finish(rid, "failed", error or f"The transcriber stopped unexpectedly (code {code}). "
                         "Continue picks up where it stopped.")

    def _save(self, rid, m) -> bool:
        with self.v.lock, self.v.db:
            row = self.v.one("SELECT state FROM recordings WHERE id=?", rid)
            if not row or row["state"] != "working" or self.stopping:
                return False
            if m.get("duration"):
                self.v.db.execute("UPDATE recordings SET duration=? WHERE id=?", (m["duration"], rid))
            if "position" in m:
                self.v.db.executemany("INSERT INTO transcript_lines(recording_id,start,end,text) VALUES (?,?,?,?)",
                                      [(rid, *l) for l in m["lines"]])
                self.v.db.execute("UPDATE recordings SET position=? WHERE id=?", (m["position"], rid))
        return True

    def _finish(self, rid, state, message):
        with self.v.lock, self.v.db:
            self.v.db.execute("UPDATE recordings SET state=?, message=? WHERE id=? AND state='working'", (state, message, rid))
            if self.v.one("SELECT 1 FROM recordings WHERE id=?", rid):
                index(self.v, rid)
