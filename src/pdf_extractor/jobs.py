"""Batch queue. Every PDF runs in its own process, so a crash inside a PDF or
OCR library can only fail that one file, never the app or the rest of the batch."""
from __future__ import annotations

import json
import logging
import queue
import shutil
import subprocess
import sys
import threading
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .package import PARTIAL, Options

log = logging.getLogger(__name__)
FINISHED = ("complete", "needs_review", "failed", "cancelled")


@dataclass
class Job:
    id: str
    name: str
    pdf: Path
    options: Options
    state: str = "waiting"      # waiting | working | one of FINISHED
    done: int = 0
    total: int = 0
    message: str = ""
    result: dict = field(default_factory=dict)
    process: subprocess.Popen | None = None

    def public(self) -> dict:
        return {"id": self.id, "name": self.name, "state": self.state, "done": self.done,
                "total": self.total, "message": self.message, "result": self.result,
                "package": Path(self.result["package"]).name if self.result.get("package") else None}


class JobQueue:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.packages = self.root / "packages"
        self.uploads = self.root / "uploads"
        self.logs = self.root / "logs"
        for d in (self.packages, self.uploads, self.logs):
            d.mkdir(parents=True, exist_ok=True)
        for leftover in self.packages.glob(PARTIAL + "*"):
            shutil.rmtree(leftover, ignore_errors=True)
        self.jobs: dict[str, Job] = {}
        self._queue: queue.Queue[Job] = queue.Queue()
        self._lock = threading.Lock()
        threading.Thread(target=self._run, daemon=True, name="extractor").start()

    def new_upload(self, filename: str) -> tuple[str, Path]:
        job_id = uuid.uuid4().hex[:12]
        return job_id, self.uploads / f"{job_id}.pdf"

    def add(self, job_id: str, pdf: Path, name: str, options: Options) -> Job:
        job = Job(job_id, name, pdf, options)
        with self._lock:
            self.jobs[job_id] = job
        self._queue.put(job)
        return job

    def cancel(self, job_id: str) -> None:
        with self._lock:
            job = self.jobs[job_id]
            if job.state in FINISHED:
                return
            job.state, job.message = "cancelled", "Cancelled."
            if job.process:
                job.process.terminate()

    def retry(self, job_id: str) -> None:
        with self._lock:
            job = self.jobs[job_id]
            if job.state not in ("failed", "cancelled") or job.process or not job.pdf.is_file():
                return
            job.state, job.message, job.done, job.total, job.result = "waiting", "", 0, 0, {}
        self._queue.put(job)

    def clear_finished(self) -> None:
        with self._lock:
            for j in [j for j in self.jobs.values() if j.state in FINISHED and not j.process]:
                j.pdf.unlink(missing_ok=True)
                del self.jobs[j.id]

    def snapshot(self) -> list[dict]:
        with self._lock:
            return [j.public() for j in self.jobs.values()]

    @property
    def busy(self) -> bool:
        with self._lock:
            return any(j.state not in FINISHED for j in self.jobs.values())

    def shutdown(self) -> None:
        with self._lock:
            procs = [j.process for j in self.jobs.values() if j.process]
        for p in procs:
            p.terminate()

    def _run(self) -> None:
        while True:
            job = self._queue.get()
            try:
                self._process(job)
            except Exception as e:
                log.exception("job %s", job.id)
                self._finish(job, "failed", f"Unexpected problem: {e}")

    def _finish(self, job, state, message, result=None):
        with self._lock:
            job.process = None
            if job.state != "cancelled":
                job.state, job.message, job.result = state, message, result or {}

    def _process(self, job: Job) -> None:
        logfile = self.logs / f"{job.id}.log"
        cmd = [sys.executable, "-m", "pdf_extractor", "worker", str(job.pdf), str(self.packages)]
        with open(logfile, "w", encoding="utf-8") as err:
            with self._lock:
                if job.state == "cancelled":
                    return
                job.state = "working"
                proc = job.process = subprocess.Popen(
                    cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err, text=True, encoding="utf-8")
            result = error = None
            try:
                proc.stdin.write(json.dumps({"name": job.name, "options": asdict(job.options)}))
                proc.stdin.close()
            except BrokenPipeError:
                pass
            for line in proc.stdout:
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if "progress" in msg:
                    job.done, job.total = msg["progress"]
                result = msg.get("result", result)
                error = msg.get("error", error)
            code = proc.wait()
            proc.stdout.close()
        shutil.rmtree(self.packages / f"{PARTIAL}{proc.pid}", ignore_errors=True)
        if result:
            text = f"{result['pages']} pages, {result['chunks']} chunks"
            if result["ocr_pages"]:
                text += f", {result['ocr_pages']} read with OCR"
            if result["warnings"]:
                text += f", {result['warnings']} warning(s)"
            self._finish(job, result["status"], text, result)
        else:
            self._finish(job, "failed", error or f"The extractor stopped unexpectedly (code {code}). Details: {logfile}")
