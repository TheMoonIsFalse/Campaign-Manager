"""Extractor screens. Used on their own and inside Campaign Vault, so there is
one implementation. The Vault passes `library_endpoint` to show its Add button."""
from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

from flask import (Blueprint, Flask, abort, flash, jsonify, redirect, render_template, request,
                   send_file, url_for)

from refpkg import LICENSE_STATUSES, load

from .chunk import DEFAULT_OVERLAP, DEFAULT_SIZE
from .extract import ExtractError, ocr_available
from .jobs import JobQueue
from .package import PARTIAL, Options, rechunk, zip_package


def make_blueprint(jobs: JobQueue, base="extractor_base.html", library_endpoint=None) -> Blueprint:
    bp = Blueprint("extractor", __name__, template_folder="templates", static_folder="static",
                   url_prefix="/extractor")

    @bp.context_processor
    def common():
        return {"extractor_base": base, "library_endpoint": library_endpoint,
                "license_statuses": LICENSE_STATUSES}

    def package_dir(name: str) -> Path:
        p = jobs.packages / name
        if Path(name).name != name or name.startswith(".") or not p.is_dir() or p.is_symlink():
            abort(404)
        return p

    def packages():
        dirs = [p for p in jobs.packages.iterdir() if p.is_dir() and not p.name.startswith(PARTIAL)]
        return sorted(dirs, key=lambda p: p.stat().st_mtime, reverse=True)

    @bp.get("/")
    def home():
        return render_template("extractor_home.html", packages=[p.name for p in packages()],
                               ocr=ocr_available(), size=DEFAULT_SIZE, overlap=DEFAULT_OVERLAP,
                               out=jobs.packages)

    @bp.post("/add")
    def add():
        f = request.form
        try:
            opts = Options(title=f.get("title", ""), author=f.get("author", ""),
                           publisher=f.get("publisher", ""), tags=f.get("tags", ""),
                           source_status=f.get("source_status", "Unknown"),
                           license_notes=f.get("license_notes", ""), ocr="ocr" in f,
                           skip_unreadable="skip_unreadable" in f,
                           language=f.get("language", "eng").strip() or "eng",
                           chunk_size=int(f.get("chunk_size") or DEFAULT_SIZE),
                           overlap=int(f.get("overlap") or DEFAULT_OVERLAP))
            opts.check()
        except ValueError as e:
            flash(f"Please check the options: {e}", "error")
            return redirect(url_for(".home"))
        uploads = [u for u in request.files.getlist("pdfs") if u.filename]
        if not uploads:
            flash("Choose at least one PDF first.", "error")
        if len(uploads) > 1:
            opts.title = ""     # one title cannot fit several books
        for u in uploads:
            job_id, path = jobs.new_upload(u.filename)
            u.save(path)
            jobs.add(job_id, path, Path(u.filename.replace("\\", "/")).name, opts)
        return redirect(url_for(".home"))

    @bp.get("/status")
    def status():
        return jsonify(jobs.snapshot())

    @bp.post("/job/<job_id>/<action>")
    def job_action(job_id, action):
        if job_id not in jobs.jobs or action not in ("cancel", "retry"):
            abort(404)
        getattr(jobs, action)(job_id)
        return redirect(url_for(".home"))

    @bp.post("/clear")
    def clear():
        jobs.clear_finished()
        return redirect(url_for(".home"))

    @bp.post("/open-folder")
    def open_folder():
        try:
            subprocess.Popen(["xdg-open", str(jobs.packages)], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError:
            flash(f"Your file manager could not be opened. The folder is {jobs.packages}", "error")
        return redirect(url_for(".home"))

    @bp.get("/package/<name>")
    def preview(name):
        pkg = load(package_dir(name), name)
        report = pkg.files["report"].read_text("utf-8", errors="replace") if "report" in pkg.files else ""
        only = request.args.get("show") == "problems"
        chunks = [c for c in pkg.chunks if not only or c["quality"] in ("low", "ocr", "partial")]
        page = max(request.args.get("p", 1, int), 1)
        return render_template("extractor_package.html", name=name, pkg=pkg, report=report, only=only,
                               chunks=chunks[(page - 1) * 25:page * 25], page=page,
                               last=max(1, -(-len(chunks) // 25)),
                               size=DEFAULT_SIZE, overlap=DEFAULT_OVERLAP)

    @bp.post("/package/<name>/rechunk")
    def do_rechunk(name):
        try:
            r = rechunk(package_dir(name), int(request.form["chunk_size"]), int(request.form["overlap"]))
            flash(f"Chunks rebuilt: {r['chunks']}.", "ok")
        except (ExtractError, ValueError) as e:
            flash(f"The chunks were not rebuilt: {e}", "error")
        return redirect(url_for(".preview", name=name))

    @bp.get("/package/<name>/download")
    def download(name):
        tmp = tempfile.TemporaryFile()
        with tempfile.TemporaryDirectory() as d:
            with open(zip_package(package_dir(name), Path(d) / "p.zip"), "rb") as f:
                shutil.copyfileobj(f, tmp)
        tmp.seek(0)
        return send_file(tmp, "application/zip", as_attachment=True, download_name=f"{name}.zip")

    @bp.post("/package/<name>/delete")
    def delete(name):
        shutil.rmtree(package_dir(name))
        flash("The extracted package was deleted.", "ok")
        return redirect(url_for(".home"))

    return bp


def create_app(root: Path) -> Flask:
    from localweb import secure
    app = Flask("pdf-extractor", static_folder=None)
    secure(app)
    app.jobs = JobQueue(root)
    app.register_blueprint(make_blueprint(app.jobs))
    app.add_url_rule("/", "root", lambda: redirect(url_for("extractor.home")))
    return app


def run_standalone(root: Path | None, open_browser: bool) -> int:
    from localweb import AlreadyRunning, InstanceLock, data_home, reuse_running, serve, setup_logging
    root = root or data_home() / "extractor-standalone"
    try:
        lock = InstanceLock(root)
    except AlreadyRunning as e:
        return reuse_running(e, open_browser)
    setup_logging(root / "logs")
    app = create_app(root)
    return serve(app, lock, 8790, open_browser, app.jobs.shutdown)
