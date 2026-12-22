"""Shared plumbing for the two local web apps: this-computer-only access,
one running copy per data folder, and automatic choice of a free port."""
from __future__ import annotations

import fcntl
import json
import logging
import os
import secrets
import socket
import threading
import urllib.request
import webbrowser
from pathlib import Path
from urllib.parse import urlsplit

from flask import Flask, abort, request

LOCAL = {"127.0.0.1", "localhost"}


def data_home() -> Path:
    return Path(os.environ.get("CAMPAIGN_TOOLS_HOME") or Path.home() / "CampaignTools")


def secure(app: Flask) -> None:
    app.config.update(MAX_CONTENT_LENGTH=2 * 1024**3, MAX_FORM_MEMORY_SIZE=256 * 1024**2,
                      SESSION_COOKIE_SAMESITE="Strict", SESSION_COOKIE_HTTPONLY=True)
    app.secret_key = secrets.token_bytes(32)

    @app.before_request
    def only_this_computer():
        # Host check stops DNS rebinding; Origin check stops other websites posting here.
        if urlsplit(f"//{request.host}").hostname not in LOCAL:
            abort(403)
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("Origin")
            if origin and urlsplit(origin).netloc != request.host:
                abort(403)
            if request.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
                abort(403)

    @app.after_request
    def headers(r):
        r.headers["Content-Security-Policy"] = (
            "default-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'")
        r.headers["X-Content-Type-Options"] = "nosniff"
        r.headers["Referrer-Policy"] = "same-origin"
        return r

    @app.get("/healthz")
    def healthz():
        return {"app": app.name}


class AlreadyRunning(Exception):
    def __init__(self, url):
        self.url = url


class InstanceLock:
    """Held while the app runs. The system releases it even after a crash."""
    def __init__(self, folder: Path):
        folder.mkdir(parents=True, exist_ok=True)
        self.file = open(folder / "running.lock", "a+", encoding="utf-8")
        try:
            fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.file.seek(0)
            try:
                url = json.loads(self.file.read())["url"]
            except (ValueError, KeyError):
                url = None
            self.file.close()
            raise AlreadyRunning(url) from None

    def publish(self, url: str):
        self.file.seek(0)
        self.file.truncate()
        self.file.write(json.dumps({"url": url, "pid": os.getpid()}))
        self.file.flush()

    def release(self):
        self.file.close()


def bind(preferred: int) -> socket.socket:
    """Take the preferred port, or the next free one if another program has it."""
    for port in [*range(preferred, preferred + 20), 0]:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
            return s
        except OSError:
            s.close()
    raise OSError("No free network port was found.")


def serve(app: Flask, lock: InstanceLock, port: int, open_browser: bool, on_stop=lambda: None) -> int:
    from waitress import create_server
    sock = bind(port)
    url = f"http://127.0.0.1:{sock.getsockname()[1]}/"
    server = create_server(app, sockets=[sock], threads=8, max_request_body_size=20 * 1024**3)
    lock.publish(url)
    print(f"{app.name} is running at {url}\nPress Ctrl+C in this window to stop it.", flush=True)
    if open_browser:
        threading.Timer(0.5, webbrowser.open, [url]).start()
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    finally:
        on_stop()
        server.close()
        lock.release()
    return 0


def reuse_running(e: AlreadyRunning, open_browser: bool) -> int:
    """A second launch just shows the copy that is already running."""
    try:
        urllib.request.build_opener(urllib.request.ProxyHandler({})).open(e.url + "healthz", timeout=5).close()
    except Exception:
        print("Another copy seems to be running but is not answering. Close it, then try again.")
        return 1
    print(f"Already running at {e.url}")
    if open_browser:
        webbrowser.open(e.url)
    return 0


def setup_logging(folder: Path) -> None:
    from logging.handlers import RotatingFileHandler
    folder.mkdir(parents=True, exist_ok=True)
    h = RotatingFileHandler(folder / "app.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    logging.basicConfig(level=logging.INFO, handlers=[h],
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("pdfminer").setLevel(logging.ERROR)
