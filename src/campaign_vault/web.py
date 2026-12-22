"""The Campaign Vault screens. Campaign pages live under /c/<id>/, so two browser
tabs on two campaigns can never mix their data."""
from __future__ import annotations

import logging
import mimetypes
import re
import shutil
import tempfile
from pathlib import Path

from flask import Flask, abort, flash, g, redirect, render_template, request, send_file, url_for
from markupsafe import Markup, escape

from localweb import secure
from pdf_extractor.jobs import JobQueue
from pdf_extractor.web import make_blueprint
from refpkg import LICENSE_STATUSES, load, open_package

from . import __version__, backup, exports, recordings, references
from .db import VaultError
from .entities import CAMPAIGN_FIELDS, KINDS
from .store import Vault
from transcriber import install as speech

log = logging.getLogger(__name__)
UNLOCKED = ("static", "healthz", "add_recording")       # these take the lock themselves, or not at all
PREP_FIELDS = ("prep", "opening_scene", "choices", "secrets", "fallbacks")
PREP_KINDS = ("npc", "encounter", "location", "threat", "faction", "item", "handout", "note")
QUICK_KINDS = ("npc", "encounter", "location", "threat")


def create_app(home: Path) -> Flask:
    app = Flask("campaign-vault", root_path=str(Path(__file__).parent))
    secure(app)
    v = app.vault = Vault(home / "vault")
    jobs = app.jobs = JobQueue(home / "extractor")
    talk = app.transcriber = recordings.Transcriber(v, home / "speech", home / "logs")

    def shutdown():
        jobs.shutdown()
        talk.shutdown()
    app.shutdown = shutdown
    backups = home / "backups"
    backups.mkdir(parents=True, exist_ok=True)

    # The extractor has its own locking and must stay responsive during long jobs.
    @app.before_request
    def take_lock():
        if request.blueprint != "extractor" and request.endpoint not in UNLOCKED:
            v.lock.acquire()
            g.locked = True

    @app.teardown_request
    def release_lock(_exc):
        if g.pop("locked", False):
            v.lock.release()

    app.register_blueprint(make_blueprint(jobs, "base.html", "add_extracted"))

    @app.context_processor
    def common():
        cid = (request.view_args or {}).get("cid")
        with v.lock:
            camps = v.campaigns()
            camp = v.one("SELECT * FROM campaigns WHERE id=?", cid) if cid else None
        return {"kinds": KINDS, "campaigns": camps, "camp": camp, "license_statuses": LICENSE_STATUSES,
                "app_version": __version__, "cite": references.cite}

    @app.template_filter("marked")
    def marked(text):
        return Markup(str(escape(text)).replace("\x02", "<mark>").replace("\x03", "</mark>"))

    app.add_template_filter(recordings.clock, "clock")

    @app.template_filter("passage")
    def passage(text, at, q):
        """Escape a field, highlight the searched words and mark the passage to jump to."""
        words = re.findall(r"\w+", q or "")
        if not words:
            return escape(text)
        pattern = re.compile(r"\b(" + "|".join(map(re.escape, words)) + r")\w*", re.IGNORECASE)

        def lit(part):
            out, last = [], 0
            for m in pattern.finditer(part):
                out += [escape(part[last:m.start()]), Markup("<mark>%s</mark>") % m.group()]
                last = m.end()
            return Markup("").join([*out, escape(part[last:])])
        if at is None or not 0 <= at < len(text):
            return lit(text)
        return escape(text[:at]) + Markup('<span id="found"></span>') + lit(text[at:at + 1600]) + escape(text[at + 1600:])

    @app.errorhandler(LookupError)
    @app.errorhandler(404)
    def missing(e):
        if isinstance(e, (KeyError, IndexError)):   # those are bugs, not missing pages
            return broken(e)
        return render_template("message.html", title="Not found",
                               text="That page or record does not exist, or belongs to another campaign."), 404

    @app.errorhandler(VaultError)
    def problem(e):
        return render_template("message.html", title="That did not work", text=str(e)), 400

    @app.errorhandler(413)
    def too_big(_e):
        return render_template("message.html", title="File too large", text="Audio is limited to 20 GB, pasted text to 256 MB and other files to 2 GB."), 413

    @app.errorhandler(500)
    def broken(e):
        log.error("request failed", exc_info=getattr(e, "original_exception", None) or e)
        return render_template("message.html", title="Something went wrong",
                               text=f"The details were saved in {home / 'logs' / 'app.log'}."), 500

    def kind_or_404(kind):
        return KINDS[kind] if kind in KINDS else abort(404)

    def saved_upload(tmp, field="file") -> Path:
        f = request.files.get(field)
        if not f or not f.filename:
            raise VaultError("Choose a file first.")
        path = Path(tmp) / "upload"
        f.save(path)
        return path

    # ---------------------------------------------------------------- campaigns
    @app.get("/")
    def index():
        return render_template("index.html", archived=v.campaigns(True))

    @app.route("/campaigns/new", methods=["GET", "POST"])
    @app.route("/c/<int:cid>/edit", methods=["GET", "POST"])
    def campaign_form(cid=None):
        values = v.campaign(cid) if cid else {}
        if request.method == "POST":
            values = request.form
            try:
                return redirect(url_for("campaign", cid=v.save_campaign(request.form, cid)))
            except VaultError as e:
                flash(str(e), "error")
        return render_template("form.html", heading="Edit campaign" if cid else "New campaign", fields=CAMPAIGN_FIELDS,
                               values=values, choices={}, kind=None,
                               back=url_for("campaign", cid=cid) if cid else url_for("index"))

    @app.get("/c/<int:cid>/")
    def campaign(cid):
        v.campaign(cid)
        return render_template("campaign.html", counts={k: len(v.records(cid, k)) for k in KINDS},
                               sessions=v.records(cid, "session")[:5],
                               threads=[t for t in v.records(cid, "thread") if t["status"] != "Resolved"],
                               threats=[t for t in v.records(cid, "threat") if t["status"] != "Defeated"],
                               attachments=v.attachments(cid))

    @app.post("/c/<int:cid>/archive")
    def archive(cid):
        v.campaign(cid)
        v.set_archived(cid, request.form.get("archived") == "1")
        return redirect(url_for("campaign", cid=cid))

    @app.post("/c/<int:cid>/delete")
    def delete_campaign(cid):
        v.delete_campaign(cid, request.form.get("typed_name", ""))
        flash("The campaign was deleted.", "ok")
        return redirect(url_for("index"))

    # ------------------------------------------------------------------ records
    @app.get("/c/<int:cid>/<kind>/")
    def records(cid, kind):
        k = kind_or_404(kind)
        v.campaign(cid)
        rows, tag = v.records(cid, kind), request.args.get("tag", "")
        tags = sorted({t for r in rows for t in r["tags"].split(", ") if t}, key=str.lower)
        if tag:
            rows = [r for r in rows if tag in r["tags"].split(", ")]
        return render_template("records.html", kind=k, rows=rows, tags=tags, tag=tag)

    @app.route("/c/<int:cid>/<kind>/new", methods=["GET", "POST"])
    @app.route("/c/<int:cid>/<kind>/<int:rid>/edit", methods=["GET", "POST"])
    def record_form(cid, kind, rid=None):
        k = kind_or_404(kind)
        v.campaign(cid)
        values = v.record(cid, kind, rid) if rid else {}
        if request.method == "POST":
            values = request.form
            try:
                return redirect(url_for("record", cid=cid, kind=kind, rid=v.save_record(cid, kind, request.form, rid)))
            except VaultError as e:
                flash(str(e), "error")
        elif not rid and (chunk_id := request.args.get("from_chunk", type=int)):
            # Adopting reference text is explicit: the DM edits and saves this form.
            c = references.chunk(v, chunk_id, cid)
            target = next((f.name for f in k.fields if f.name in ("description", "monsters", "goals", "notes", "opening_scene")),
                          k.fields[0].name)
            values = {"name": c["section"] or "", target: c["text"],
                      "source_note": f"From {references.cite(c)} ({c['source_status']})"}
        choices = {t: v.records(cid, t) for t in {f.type for f in k.fields} & {"location", "faction"}}
        return render_template("form.html", heading=f"{'Edit' if rid else 'New'} {k.label if k.key == 'npc' else k.label.lower()}",
                               fields=k.fields, values=values, choices=choices, kind=k,
                               back=url_for("record", cid=cid, kind=kind, rid=rid) if rid else url_for("records", cid=cid, kind=kind))

    @app.get("/c/<int:cid>/<kind>/<int:rid>")
    def record(cid, kind, rid):
        k = kind_or_404(kind)
        r = v.record(cid, kind, rid)
        shown = [(f, exports.display(v, cid, f, r[f.name])) for f in k.fields if f.type != "number"]
        spot, _, start = request.args.get("at", "").partition(":")
        spot = (spot, int(start.split(":")[0])) if re.fullmatch(r"\d+(:\d+)?", start) else (None, None)
        talks = recordings.listing(v, cid, rid) if kind == "session" else []
        return render_template("record.html", kind=k, r=r, shown=shown, spot=spot, q=request.args.get("q", ""), talks=talks, links=v.links(cid, kind, rid),
                               options={o: v.records(cid, o) for o in KINDS},
                               exports=[(t, x[0]) for t, x in exports.TYPES.items() if x[1] == kind])

    @app.post("/c/<int:cid>/<kind>/<int:rid>/delete")
    def delete_record(cid, kind, rid):
        k = kind_or_404(kind)
        v.delete_record(cid, kind, rid)
        flash(f"{k.label} deleted.", "ok")
        return redirect(url_for("records", cid=cid, kind=kind))

    @app.post("/c/<int:cid>/<kind>/<int:rid>/copy")
    def copy_record(cid, kind, rid):
        kind_or_404(kind)
        target = request.form.get("target", type=int)
        new = v.copy_record(cid, kind, rid, target)
        flash("Copied. You are now looking at the copy in the other campaign.", "ok")
        return redirect(url_for("record", cid=target, kind=kind, rid=new))

    @app.post("/c/<int:cid>/<kind>/<int:rid>/link")
    def link(cid, kind, rid):
        kind_or_404(kind)
        other, _, oid = request.form.get("other", "").partition(":")
        if other not in KINDS or not oid.isdigit():
            raise VaultError("Choose a record to relate first.")
        v.link(cid, (kind, rid), (other, int(oid)))
        return redirect(url_for("record", cid=cid, kind=kind, rid=rid))

    @app.post("/c/<int:cid>/<kind>/<int:rid>/unlink/<int:link_id>")
    def unlink(cid, kind, rid, link_id):
        v.unlink(cid, link_id)
        return redirect(url_for("record", cid=cid, kind=kind_or_404(kind).key, rid=rid))

    # ------------------------------------------------- search, attachments, exports
    @app.get("/c/<int:cid>/search")
    def search(cid):
        v.campaign(cid)
        q = request.args.get("q", "")
        return render_template("search.html", q=q, canon=v.search_canon(cid, q),
                               talk=v.search_canon(cid, q, 20, recordings=True),
                               refs=references.search_reference(v, q, cid, limit=20))

    # ----------------------------------------------------------- session planning
    @app.route("/c/<int:cid>/prep", methods=["GET", "POST"])
    @app.route("/c/<int:cid>/session/<int:sid>/prep", methods=["GET", "POST"])
    def prep(cid, sid=None):
        v.campaign(cid)
        s = v.record(cid, "session", sid) if sid else None
        last = v.previous_session(cid, s)
        hooks = [h.strip(" -*\t") for h in (last["hooks"] if last else "").split("\n") if h.strip(" -*\t")]
        used = {(l["kind"], l["id"]) for l in v.links(cid, "session", last["id"])} if last else set()
        linked = {(l["kind"], l["id"]) for l in v.links(cid, "session", sid)} if sid else set()
        if request.method == "POST":
            f = request.form
            values = {**(s or {}), **{k: f.get(k, "") for k in ("name", "date", *PREP_FIELDS)}}
            carried = [h for h in f.getlist("carry") if h in hooks]
            have = [h.strip(" -*\t") for h in values.get("hooks", "").split("\n")]
            values["hooks"] = "\n".join(filter(None, [values.get("hooks", ""), *(f"- {h}" for h in carried if h not in have)]))
            try:
                sid = v.save_record(cid, "session", values, sid)
            except VaultError as e:
                flash(str(e), "error")
                s = {**(s or {}), **values}
                linked = {(k, int(i)) for k in PREP_KINDS for i in f.getlist(k) if i.isdigit()}
            else:
                for k in PREP_KINDS:
                    exist = {r["id"] for r in v.records(cid, k)}
                    wanted = {int(i) for i in f.getlist(k) if i.isdigit()} & exist
                    if k in QUICK_KINDS:
                        wanted |= {v.save_record(cid, k, {"name": n}) for n in f.get(f"new_{k}", "").split("\n") if n.strip()}
                    v.set_links(cid, ("session", sid), k, wanted)
                flash("Session plan saved.", "ok")
                return redirect(url_for("record", cid=cid, kind="session", rid=sid))
        picks = {k: sorted(v.records(cid, k), key=lambda r: ((k, r["id"]) not in linked, (k, r["id"]) not in used)) for k in PREP_KINDS}
        kept = {h.strip(" -*\t") for h in (s or {}).get("hooks", "").split("\n")}
        return render_template("prep.html", s=s or {"name": v.next_session_name(cid)}, sid=sid, last=last, hooks=hooks, kept=kept,
                               picks=picks, used=used, linked=linked, quick=QUICK_KINDS,
                               fields=[f for f in KINDS["session"].fields if f.name in PREP_FIELDS],
                               threads=[t for t in v.records(cid, "thread") if t["status"] in ("Open", "Active")])

    # ----------------------------------------------------------------- recordings
    @app.get("/c/<int:cid>/recordings")
    def recording_list(cid):
        v.campaign(cid)
        return render_template("recordings.html", rows=recordings.listing(v, cid), sessions=v.records(cid, "session"),
                               ready=talk.ready, installing=talk.install_status, install_error=talk.install_error,
                               download=speech.DOWNLOAD_MB, disk=speech.DISK_MB, chosen=request.args.get("session", type=int))

    @app.get("/c/<int:cid>/recordings/status")
    def recording_status(cid):
        rows = [{k: r[k] for k in ("id", "state", "message", "step")} |
                {"text": f"{recordings.clock(r['position'])} of {recordings.clock(r['duration'])}" if r["duration"]
                 else recordings.clock(r["position"])} for r in recordings.listing(v, cid)]
        return {"installing": talk.install_status, "ready": talk.ready, "rows": rows}

    def people_field():
        text = request.form.get("people", "").strip()
        if text and not text.isdecimal():
            raise VaultError("Type the number of people as a number, or leave it empty.")
        return recordings.check_people(int(text) if text else None)

    @app.post("/c/<int:cid>/recordings/<int:rid>/find-speakers")
    def recording_find_speakers(cid, rid):
        recordings.find_speakers(v, cid, rid, people_field())
        talk.wake.set()
        return redirect(url_for("recording_list", cid=cid))

    @app.post("/c/<int:cid>/recordings/<int:rid>/speakers")
    def recording_speakers(cid, rid):
        recordings.name_speakers(v, cid, rid, {int(k[5:]): t for k, t in request.form.items() if re.fullmatch(r"name_\d{1,3}", k)})
        flash("Names saved.", "ok")
        return redirect(url_for("recording_view", cid=cid, rid=rid))

    @app.post("/c/<int:cid>/recordings/<int:rid>/line")
    def recording_line(cid, rid):
        line = request.form.get("line", 0, int)
        recordings.set_line_speaker(v, cid, rid, line, request.form.get("speaker", 0, int))
        return redirect(url_for("recording_view", cid=cid, rid=rid, at=line) + "#found")

    @app.post("/c/<int:cid>/recordings")
    def add_recording(cid):
        request.max_content_length = 20 * 1024**3
        files = [f for f in request.files.getlist("files") if f.filename]
        typed = request.form.get("path", "").strip()
        sid = request.form.get("session", type=int)
        with v.lock:
            v.campaign(cid)
            recordings.check_session(v, cid, sid)
        people = people_field()
        sources = [(f.filename, f.save) for f in files]
        if typed:
            src = Path(typed).expanduser()
            if not src.is_file():
                raise VaultError(f"No file was found at {src}.")
            sources.append((src.name, lambda p: shutil.copyfile(src, p)))
        if not sources:
            raise VaultError("Choose an audio file first.")
        for name, save in sources:      # copying hours of audio happens outside the lock
            stored = recordings.new_name()
            path = v.folder / "recordings" / stored
            try:
                save(path)
                with v.lock:
                    recordings.add(v, cid, name, stored, sid, people=people)
            except BaseException:
                path.unlink(missing_ok=True)
                raise
        talk.wake.set()
        return redirect(url_for("recording_list", cid=cid))

    @app.post("/c/<int:cid>/recordings/install")
    def install_speech(cid):
        v.campaign(cid)
        talk.start_install()
        return redirect(url_for("recording_list", cid=cid))

    @app.get("/c/<int:cid>/recordings/<int:rid>")
    def recording_view(cid, rid):
        r = recordings.recording(v, cid, rid)
        rows, q, per = recordings.lines(v, rid), request.args.get("q", ""), 200
        page = max(request.args.get("p", 1, int), 1)
        if at := request.args.get("at", type=int):
            page = next((n for n, l in enumerate(rows) if l["id"] == at), 0) // per + 1
        who = recordings.speakers(v, rid)
        known = v.all("SELECT DISTINCT s.name FROM transcript_speakers s JOIN recordings r ON r.id=s.recording_id "
                      "WHERE r.campaign_id=? ORDER BY s.name", cid)
        return render_template("recording.html", people=who, labels={p["number"]: p["label"] for p in who}, known=known, r=r, lines=rows[(page - 1) * per:page * per], page=page, at=at, q=q,
                               last=max(1, -(-len(rows) // per)), sessions=v.records(cid, "session"),
                               has_audio=recordings.audio_path(v, r).is_file())

    @app.get("/c/<int:cid>/recordings/<int:rid>/audio")
    def recording_audio(cid, rid):
        r = recordings.recording(v, cid, rid)
        path = recordings.audio_path(v, r).resolve()
        if not path.is_file():
            abort(404)
        kind = mimetypes.guess_type(r["filename"])[0] or ""
        safe = kind if kind.startswith(("audio/", "video/")) else "application/octet-stream"
        return send_file(path, safe, conditional=True, download_name=r["filename"])

    @app.get("/c/<int:cid>/recordings/<int:rid>/text")
    def recording_text(cid, rid):
        r = recordings.recording(v, cid, rid)
        return app.response_class(recordings.as_text(v, rid), mimetype="text/plain", headers={
            "Content-Disposition": f'attachment; filename="transcript-{backup._slug(Path(r["filename"]).stem).encode("ascii", "ignore").decode()}.txt"'})

    @app.post("/c/<int:cid>/recordings/<int:rid>/<any(pause, resume, restart):action>")
    def recording_action(cid, rid, action):
        recordings.set_state(v, cid, rid, action)
        talk.wake.set()
        return redirect(url_for("recording_list", cid=cid))

    @app.post("/c/<int:cid>/recordings/<int:rid>/session")
    def recording_session(cid, rid):
        recordings.set_session(v, cid, rid, request.form.get("session", type=int))
        flash("Saved.", "ok")
        return redirect(url_for("recording_view", cid=cid, rid=rid))

    @app.post("/c/<int:cid>/recordings/<int:rid>/fix")
    def recording_fix(cid, rid):
        n = recordings.replace_word(v, cid, rid, request.form.get("heard", ""), request.form.get("correct", ""))
        flash(f"Changed in {n} place(s).", "ok" if n else "warn")
        return redirect(url_for("recording_view", cid=cid, rid=rid))

    @app.post("/c/<int:cid>/recordings/<int:rid>/note")
    def recording_note(cid, rid):
        r = recordings.recording(v, cid, rid)
        text = recordings.as_text(v, rid)
        if not text:
            raise VaultError("There is no transcript yet.")
        nid = v.save_record(cid, "note", {"name": f"Transcript: {r['filename']}", "body": text, "source_note": f"Recording {r['filename']}"})
        if r["session_id"]:
            v.link(cid, ("session", r["session_id"]), ("note", nid))
        flash("Saved as a note you can edit.", "ok")
        return redirect(url_for("record", cid=cid, kind="note", rid=nid))

    @app.post("/c/<int:cid>/recordings/<int:rid>/delete-audio")
    def recording_delete_audio(cid, rid):
        recordings.delete_audio(v, cid, rid)
        flash("The audio was deleted. The transcript is kept.", "ok")
        return redirect(url_for("recording_view", cid=cid, rid=rid))

    @app.post("/c/<int:cid>/recordings/<int:rid>/delete")
    def recording_delete(cid, rid):
        recordings.delete(v, cid, rid)
        flash("The recording and its transcript were deleted.", "ok")
        return redirect(url_for("recording_list", cid=cid))

    @app.post("/c/<int:cid>/attachments")
    def add_attachment(cid):
        files = [f for f in request.files.getlist("files") if f.filename]
        if not files:
            raise VaultError("Choose a file first.")
        for f in files:
            v.add_attachment(cid, f.filename, f.save, request.form.get("note", ""))
        return redirect(url_for("campaign", cid=cid) + "#files")

    @app.get("/c/<int:cid>/attachments/<int:aid>")
    def attachment(cid, aid):
        a = v.attachment(cid, aid)
        return send_file((v.folder / "attachments" / a["stored_name"]).resolve(), "application/octet-stream",
                         as_attachment=True, download_name=a["filename"])

    @app.post("/c/<int:cid>/attachments/<int:aid>/delete")
    def delete_attachment(cid, aid):
        v.delete_attachment(cid, aid)
        return redirect(url_for("campaign", cid=cid) + "#files")

    @app.get("/c/<int:cid>/exports")
    def export_list(cid):
        v.campaign(cid)
        return render_template("exports.html", packets=v.packets(cid), types=exports.TYPES,
                               choices={k: v.records(cid, k) for k in ("session", "handout", "encounter")})

    @app.post("/c/<int:cid>/exports")
    def make_export(cid):
        t = request.form.get("type")
        if t not in exports.TYPES:
            abort(404)
        return redirect(url_for("export_view", cid=cid, pid=exports.export(v, cid, t, request.form.get("rid", type=int))))

    @app.get("/c/<int:cid>/exports/<int:pid>")
    def export_view(cid, pid):
        p = exports.packet(v, cid, pid)
        text = (v.folder / "exports" / f"{p['output_path']}.md").read_text("utf-8")
        blocks = []
        for part in text.replace("\\<", "<").split("\n\n")[2:]:     # the page shows title and type itself
            level = next((n for n in (3, 2) if part.startswith("#" * n + " ")), 0)
            blocks.append((level, part[level + 1:] if level else part.replace("**DM ONLY**", "")))
        return render_template("export.html", p=p, blocks=blocks, types=exports.TYPES)

    @app.get("/c/<int:cid>/exports/<int:pid>/<any(pdf, md):ext>")
    def export_file(cid, pid, ext):
        p = exports.packet(v, cid, pid)
        label = "player" if p["player_safe"] else "DM-ONLY"
        return send_file((v.folder / "exports" / f"{p['output_path']}.{ext}").resolve(), as_attachment=True,
                         mimetype={"pdf": "application/pdf", "md": "text/markdown"}[ext],
                         download_name=f"{label} - {backup._slug(p['title'])}.{ext}")

    @app.post("/c/<int:cid>/exports/<int:pid>/delete")
    def delete_export(cid, pid):
        exports.delete_packet(v, cid, pid)
        return redirect(url_for("export_list", cid=cid))

    @app.get("/c/<int:cid>/download")
    def download_campaign(cid):
        tmp = tempfile.TemporaryFile()
        name = backup.export_campaign(v, cid, tmp)
        tmp.seek(0)
        return send_file(tmp, "application/zip", as_attachment=True, download_name=name)

    @app.post("/campaigns/import")
    def import_campaign():
        with tempfile.TemporaryDirectory() as tmp:
            cid = backup.import_campaign(v, saved_upload(tmp))
        flash("The campaign was imported as a new campaign.", "ok")
        return redirect(url_for("campaign", cid=cid))

    # --------------------------------------------------------- reference library
    def shelf() -> int | None:
        return request.values.get("campaign", type=int)

    @app.get("/library")
    def library():
        cid, q = shelf(), request.args.get("q", "")
        status, sid = request.args.get("status", ""), request.args.get("source", type=int)
        return render_template("library.html", sources=references.sources(v, cid), shelf=cid, q=q, status=status, sid=sid,
                               results=references.search_reference(v, q, cid, status, sid), policies=references.POLICIES)

    @app.post("/library/import")
    def import_packages():
        cid, policy, done = shelf(), request.form.get("policy", "skip"), 0
        uploads = [f for f in request.files.getlist("files") if f.filename]
        typed = request.form.get("path", "").strip()
        if not uploads and not typed:
            raise VaultError("Choose a package zip or type a folder first.")
        with tempfile.TemporaryDirectory() as tmp:
            todo = []
            for n, f in enumerate(uploads):
                f.save(Path(tmp) / str(n))
                todo.append((Path(tmp) / str(n), f.filename))
            if typed:
                todo += [(p, p.name) for p in references.packages_in(Path(typed))]
            for path, name in todo:         # one bad package must not stop the others
                try:
                    with open_package(path, name) as pkg:
                        r = references.import_package(v, pkg, cid, policy)
                    done += r["result"] != "skipped"
                    flash(r["message"], "ok" if r["result"] != "skipped" else "warn")
                except VaultError as e:
                    flash(f"{name} was not imported. {e}", "error")
                except Exception:
                    log.exception("import of %s", name)
                    flash(f"{name} was not imported because of an unexpected problem. See {home / 'logs' / 'app.log'}.", "error")
        return redirect(url_for("library", campaign=cid))

    @app.route("/library/add/<name>", methods=["GET", "POST"])
    def add_extracted(name):
        folder = jobs.packages / name
        if Path(name).name != name or name.startswith(".") or not folder.is_dir():
            abort(404)
        pkg = load(folder, name)
        if pkg.errors:
            raise VaultError(" ".join(pkg.errors))
        if request.method == "POST":
            f, cid = request.form, shelf()
            over = {k: (f.get(k) or "").strip() or None for k in ("source_author", "source_publisher", "license_notes")}
            over.update(source_title=f.get("source_title", ""), source_status=f.get("source_status"),
                        tags=[t.strip() for t in f.get("tags", "").split(",") if t.strip()])
            pdf = next((j.pdf for j in list(jobs.jobs.values()) if j.result.get("package") == str(folder)), None)
            r = references.import_package(v, pkg, cid, f.get("policy", "skip"), over, pdf)
            flash(r["message"], "ok" if r["result"] != "skipped" else "warn")
            return redirect(url_for("source", sid=r["source_id"]))
        return render_template("add_extracted.html", pkg=pkg, name=name, policies=references.POLICIES,
                               existing=references.find_existing(v, pkg, None))

    @app.route("/library/<int:sid>", methods=["GET", "POST"])
    def source(sid):
        if request.method == "POST":
            references.update_source(v, sid, request.form)
            flash("Saved.", "ok")
            return redirect(url_for("source", sid=sid))
        s, page = references.source(v, sid), max(request.args.get("p", 1, int), 1)
        rows = v.all("SELECT * FROM reference_chunks WHERE source_id=? ORDER BY id LIMIT 25 OFFSET ?", sid, (page - 1) * 25)
        owner = v.campaign(s["campaign_id"]) if s["campaign_id"] else None
        return render_template("source.html", s=s, chunks=rows, page=page, last=max(1, -(-s["chunk_count"] // 25)),
                               owner=owner, has_pdf=(v.folder / "references" / s["stored_dir"] / "source.pdf").is_file())

    @app.get("/library/<int:sid>/pdf")
    def source_pdf(sid):
        s = references.source(v, sid)
        path = (v.folder / "references" / s["stored_dir"] / "source.pdf").resolve()
        if not path.is_file():
            abort(404)
        return send_file(path, "application/pdf", as_attachment=True, download_name=s["source_filename"] or "source.pdf")

    @app.post("/library/<int:sid>/delete")
    def delete_source(sid):
        references.remove_source(v, sid)
        flash("The source and its search entries were removed.", "ok")
        return redirect(url_for("library"))

    @app.get("/library/chunk/<int:chunk_id>")
    def chunk(chunk_id):
        cid = shelf()
        return render_template("chunk.html", c=references.chunk(v, chunk_id, cid), shelf=cid)

    @app.get("/library/chunk/<int:chunk_id>/adopt")
    def adopt(chunk_id):
        cid, kind = shelf(), request.args.get("kind")
        if not cid or kind not in KINDS:
            raise VaultError("Choose a campaign and a record type first.")
        return redirect(url_for("record_form", cid=cid, kind=kind, from_chunk=chunk_id))

    # ------------------------------------------------------------------ backups
    def backup_path(name) -> Path:
        p = backups / name
        if Path(name).name != name or p.suffix != ".zip" or not p.is_file():
            abort(404)
        return p

    @app.route("/backups", methods=["GET", "POST"])
    def backup_page():
        if request.method == "POST":
            path = backup.create_backup(v, backups, "audio" in request.form)
            flash(f"Backup made and checked: {path.name}", "ok")
            return redirect(url_for("backup_page"))
        files = [(p.name, p.stat().st_size) for p in sorted(backups.glob("*.zip"), reverse=True)]
        audio = sum(p.stat().st_size for p in (v.folder / "recordings").iterdir())
        return render_template("backups.html", files=files, folder=backups, audio=audio)

    @app.get("/backups/<name>")
    def download_backup(name):
        return send_file(backup_path(name).resolve(), "application/zip", as_attachment=True)

    @app.post("/backups/restore")
    def restore():
        if v.one("SELECT 1 FROM recordings WHERE state='working'"):
            raise VaultError("A recording is being transcribed. Pause it first, then restore.")
        if name := request.form.get("name"):
            info, kept = backup.restore_in_place(v, backup_path(name))
        else:
            with tempfile.TemporaryDirectory(dir=home) as tmp:
                info, kept = backup.restore_in_place(v, saved_upload(tmp))
        recordings.recover(v)
        c = info["counts"]
        flash(f"Restored {c['campaigns']} campaign(s) and {c['reference_sources']} reference source(s). "
              f"Your previous data was kept in {kept}", "ok")
        return redirect(url_for("index"))

    return app
