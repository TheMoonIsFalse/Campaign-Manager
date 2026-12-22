"""Session recordings and their transcripts. The database is the queue: progress is saved
together with the text, so a closed app or a power cut continues where it stopped."""
from __future__ import annotations

import bisect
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


def add(v: Vault, cid: int, filename: str, stored: str, session_id: int | None, state="waiting", duration=None, people=None) -> int:
    v.campaign(cid)
    check_session(v, cid, session_id)
    with v.db:
        return _insert(v.db, "recordings", {
            "campaign_id": cid, "session_id": session_id, "filename": Path(filename.replace("\\", "/")).name or "recording",
            "stored_name": stored, "state": state, "duration": duration, "people": check_people(people), "created_at": now()})


def check_people(people: int | None) -> int | None:
    if people is not None and not 1 <= people <= 20:
        raise VaultError("The number of people must be between 1 and 20, or left empty.")
    return people


def voices_path(v: Vault, r: dict) -> Path:
    """Voice descriptions, kept outside the vault so they never end up in a backup."""
    return v.folder.parent / "voices" / f"{r['stored_name']}.npz"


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
            v.db.execute("DELETE FROM transcript_speakers WHERE recording_id=?", (rid,))
            v.db.execute("UPDATE recordings SET step='text' WHERE id=?", (rid,))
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
    voices_path(v, r).unlink(missing_ok=True)


def delete(v: Vault, cid: int, rid: int):
    r = recording(v, cid, rid)
    with v.db:
        v.db.execute("DELETE FROM canon_fts WHERE kind='recording' AND record_id=?", (rid,))
        v.db.execute("DELETE FROM recordings WHERE id=?", (rid,))
    audio_path(v, r).unlink(missing_ok=True)
    voices_path(v, r).unlink(missing_ok=True)


def lines(v: Vault, rid: int):
    return v.all("SELECT * FROM transcript_lines WHERE recording_id=? ORDER BY start, id", rid)


def speakers(v: Vault, rid: int) -> list[dict]:
    """Everyone heard in a recording, with the start of their longest line as a sample."""
    names = {r["number"]: r["name"] for r in v.all("SELECT * FROM transcript_speakers WHERE recording_id=?", rid)}
    rows = v.all("SELECT speaker AS number, SUM(end-start) AS seconds, MAX(end-start), start AS sample FROM transcript_lines "
                 "WHERE recording_id=? AND speaker IS NOT NULL GROUP BY speaker ORDER BY speaker", rid)
    return [{**r, "name": names.get(r["number"], ""), "label": names.get(r["number"]) or f"Speaker {r['number']}"} for r in rows]


def name_speakers(v: Vault, cid: int, rid: int, names: dict[int, str]):
    recording(v, cid, rid)
    with v.db:
        for n in {s["number"] for s in speakers(v, rid)} & set(names):
            name = " ".join(names[n].split())[:80]
            v.db.execute("DELETE FROM transcript_speakers WHERE recording_id=? AND number=?", (rid, n))
            if name:
                v.db.execute("INSERT INTO transcript_speakers VALUES (?,?,?)", (rid, n, name))
        index(v, rid)


def set_line_speaker(v: Vault, cid: int, rid: int, line: int, number: int):
    recording(v, cid, rid)
    if number not in {s["number"] for s in speakers(v, rid)}:
        raise VaultError("Choose one of the people in this recording.")
    with v.db:
        v.db.execute("UPDATE transcript_lines SET speaker=? WHERE id=? AND recording_id=?", (number, line, rid))
        index(v, rid)


def find_speakers(v: Vault, cid: int, rid: int, people: int | None):
    """Queue the search for speakers, for the first time or again with another number of people."""
    r = recording(v, cid, rid)
    check_people(people)
    if r["state"] in ACTIVE or (r["step"] == "text" and r["state"] != "done"):
        raise VaultError("Let the transcript finish first.")
    if not audio_path(v, r).is_file():
        raise VaultError("The audio file is no longer here, so the voices cannot be compared.")
    with v.db:
        v.db.execute("UPDATE recordings SET people=?, step='speakers', state='waiting', position=0, message='' WHERE id=?",
                     (people, rid))


def _who(turns, starts, a, b):
    """The speaker heard most between a and b, or else the nearest one."""
    heard, i = {}, bisect.bisect_right(starts, b)
    best = None
    for s, e, n in turns[max(0, i - 12):i + 1]:
        overlap = min(b, e) - max(a, s)
        if overlap > 0:
            heard[n] = heard.get(n, 0) + overlap
        if best is None or overlap > best[0]:
            best = overlap, n
    return max(heard, key=heard.get) if heard else best[1]


def apply_speakers(v: Vault, rid: int, turns):
    """Label every line, cutting lines where the speaker changes. Names already given move
    to whichever new number covers most of the same talk. Call inside a transaction."""
    old = lines(v, rid)
    names = {r["number"]: r["name"] for r in v.all("SELECT * FROM transcript_speakers WHERE recording_id=?", rid)}
    turns = sorted(turns)
    starts = [t[0] for t in turns]
    rows, shared = [], {}
    for l in old if turns else []:
        words, times = l["text"].split(), json.loads(l["times"] or "[]")
        if len(words) != len(times):        # corrected text, or made by an older version: keep it whole
            parts = [[_who(turns, starts, l["start"], l["end"]), l["start"], words, times]]
        else:
            ends = [*times[1:], l["end"]]
            who = [_who(turns, starts, a, max(b, a + 0.05)) for a, b in zip(times, ends)]
            parts = []
            for n, t, w in zip(who, times, words):
                if parts and parts[-1][0] == n:
                    parts[-1][2].append(w)
                    parts[-1][3].append(t)
                else:
                    parts.append([n, t if parts else l["start"], [w], [t]])
            i = 0
            while len(parts) > 1 and i < len(parts):        # one stray word is a timing error, not a turn
                until = parts[i + 1][1] if i + 1 < len(parts) else l["end"]
                if len(parts[i][2]) == 1 and until - parts[i][1] < 0.6:
                    j = i - 1 if i else 1
                    first, second = sorted((i, j))
                    parts[first] = [parts[j][0], parts[first][1], parts[first][2] + parts[second][2],
                                    parts[first][3] + parts[second][3]]
                    del parts[second]
                    i = 0
                else:
                    i += 1
        for k, (n, start, w, t) in enumerate(parts):
            end = parts[k + 1][1] if k + 1 < len(parts) else l["end"]
            rows.append((rid, start, end, " ".join(w), n, json.dumps(t) if t else ""))
            if l["speaker"] in names:
                shared[n, l["speaker"]] = shared.get((n, l["speaker"]), 0) + end - start
    if not turns:
        return
    v.db.execute("DELETE FROM transcript_lines WHERE recording_id=?", (rid,))
    v.db.executemany("INSERT INTO transcript_lines(recording_id,start,end,text,speaker,times) VALUES (?,?,?,?,?,?)", rows)
    v.db.execute("DELETE FROM transcript_speakers WHERE recording_id=?", (rid,))
    used_new, used_old = set(), set()
    for new, was in sorted(shared, key=shared.get, reverse=True):
        if new not in used_new and was not in used_old:
            used_new.add(new)
            used_old.add(was)
            v.db.execute("INSERT INTO transcript_speakers VALUES (?,?,?)", (rid, new, names[was]))


def as_text(v: Vault, rid: int) -> str:
    """Readable paragraphs with a time, and the speaker if known, in front of each."""
    label = {s["number"]: s["label"] for s in speakers(v, rid)}
    out, buf, first, last, who = [], [], 0, None, None

    def flush():
        if buf:
            out.append(f"[{clock(first)}] {who + ': ' if who else ''}{' '.join(buf)}")
    for l in lines(v, rid):
        name = label.get(l["speaker"])
        if buf and (name != who or l["start"] - last > 4 or sum(map(len, buf)) > 600):
            flush()
            buf = []
        if not buf:
            first, who = l["start"], name
        buf.append(l["text"])
        last = l["end"]
    flush()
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
    names = {s["number"]: s["name"] for s in speakers(v, rid)}      # so "Mira bell" finds Mira talking about it
    entries, buf, loc, who = [], [], None, None
    for l in lines(v, rid):
        if buf and sum(map(len, buf)) + len(l["text"]) > PASSAGE:
            entries.append((" ".join(buf), loc))
            buf = []
        if not buf:
            loc, who = str(l["id"]), None
        name = names.get(l["speaker"])
        buf.append(f"{name}: {l['text']}" if name and name != who else l["text"])
        who = name
    if buf:
        entries.append((" ".join(buf), loc))
    v._write_index(r["campaign_id"], "recording", rid, r["filename"], entries)


def recover(v: Vault):
    """After a start or a restore: continue interrupted jobs; flag those whose audio is gone."""
    for f in (v.folder.parent / "voices").glob("*"):        # voice data never outlives its audio
        if f.suffix != ".npz" or not (v.folder / "recordings" / f.stem).is_file():
            f.unlink(missing_ok=True)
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
        if r["step"] == "speakers":
            p = self._spawn("speakers", path, self.model, voices_path(self.v, r), r["people"] or 0)
        else:
            p = self._spawn("run", path, self.model, r["position"])
        for m in self._messages(p):
            error = m.get("error", error)
            finished = finished or bool(m.get("finished"))
            if m.keys() & {"position", "duration", "turns"} and not self._save(rid, m):
                p.terminate()       # paused or deleted
                break
        for _ in p.stdout:
            pass
        code = p.wait()
        p.stdout.close()
        self.process = None
        if not path.is_file():      # deleted while its voices were being compared
            voices_path(self.v, r).unlink(missing_ok=True)
        if finished and r["step"] == "text" and r["people"] != 1:
            self._finish(rid, "waiting", "", "speakers")
        elif finished:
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
                self.v.db.executemany("INSERT INTO transcript_lines(recording_id,start,end,text,times) VALUES (?,?,?,?,?)",
                                      [(rid, *l[:3], json.dumps(l[3])) for l in m.get("lines", [])])
                self.v.db.execute("UPDATE recordings SET position=? WHERE id=?", (m["position"], rid))
            if "turns" in m:
                apply_speakers(self.v, rid, m["turns"])
        return True

    def _finish(self, rid, state, message, step=None):
        with self.v.lock, self.v.db:
            if step:
                self.v.db.execute("UPDATE recordings SET step=?, position=0 WHERE id=? AND state='working'", (step, rid))
            self.v.db.execute("UPDATE recordings SET state=?, message=? WHERE id=? AND state='working'", (state, message, rid))
            if self.v.one("SELECT 1 FROM recordings WHERE id=?", rid):
                index(self.v, rid)
