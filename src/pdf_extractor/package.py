"""Build a reference package from a PDF, or rebuild the chunks of one."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import time
import unicodedata
import zipfile
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from refpkg import LICENSE_STATUSES, PACKAGE_FORMAT, PACKAGE_VERSION, load

from . import __version__
from .chunk import DEFAULT_OVERLAP, DEFAULT_SIZE, make_chunks
from .extract import ExtractError, read_pdf

PARTIAL = ".partial-"


@dataclass
class Options:
    title: str = ""
    author: str = ""
    publisher: str = ""
    source_status: str = "Unknown"
    license_notes: str = ""
    tags: str = ""
    ocr: bool = True
    skip_unreadable: bool = True
    language: str = "eng"
    chunk_size: int = DEFAULT_SIZE
    overlap: int = DEFAULT_OVERLAP

    def check(self):
        if self.source_status not in LICENSE_STATUSES:
            raise ValueError(f"Unknown license status: {self.source_status}")
        if not re.fullmatch(r"[A-Za-z_]+(\+[A-Za-z_]+)*", self.language):
            raise ValueError("The OCR language must look like 'eng' or 'eng+deu'.")
        make_chunks([], self.chunk_size, self.overlap)


def slug(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)
    return re.sub(r"[^\w]+", "-", text).strip("-_").lower()[:60] or "document"


def _pdf_info(meta: dict, key: str) -> str:
    """PDF software often leaves placeholders behind; those are not real titles or authors."""
    v = (meta.get(key) or "").strip()
    junk = r"(untitled.*|anonymous|unknown|title|author|none|microsoft word - .*|.*\.(docx?|indd|pdf|qxd|tmp))"
    return "" if re.fullmatch(junk, v, re.IGNORECASE) else v


def build_package(pdf: Path, out_dir: Path, opts: Options, original_name: str | None = None,
                  progress=lambda done, total: None) -> dict:
    """Extract one PDF. The package only appears in out_dir once it is complete."""
    opts.check()
    started = time.monotonic()
    pdf, out_dir = Path(pdf), Path(out_dir)
    name = Path(original_name or pdf.name).name
    if not pdf.is_file():
        raise ExtractError(f"The file was not found: {pdf}")
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        work = out_dir / f"{PARTIAL}{os.getpid()}"
        shutil.rmtree(work, ignore_errors=True)
        for d in ("extracted-text", "chunks", "reports"):
            (work / d).mkdir(parents=True)
    except OSError as e:
        raise ExtractError(f"The output folder cannot be written to: {out_dir} ({e.strerror}).") from e

    try:
        with open(pdf, "rb") as f:
            digest = hashlib.file_digest(f, "sha256").hexdigest() if hasattr(hashlib, "file_digest") \
                else hashlib.sha256(f.read()).hexdigest()
        pages, pdf_meta, notes = read_pdf(pdf, opts.ocr, opts.language, progress, opts.skip_unreadable)
        if not any(p.text.strip() for p in pages):
            raise ExtractError(" ".join(["No readable text was found in this PDF.", *notes]))

        records = [{k: v for k, v in asdict(p).items() if k != "warnings"} for p in pages]
        warnings = [{"page": None, "message": n} for n in notes]
        warnings += [{"page": p.page, "message": w} for p in pages for w in p.warnings]
        try:
            chunks = make_chunks(records, opts.chunk_size, opts.overlap)
        except Exception as e:      # keep the text even if chunking breaks
            chunks = []
            warnings.append({"page": None, "message": f"Chunking failed ({e}). Use Rebuild chunks."})

        problem = [p.page for p in pages if p.quality == "low"]
        ocr_pages = [p.page for p in pages if p.method == "ocr"]
        status = "needs_review" if problem or not chunks else "complete"
        manifest = {
            "package_format": PACKAGE_FORMAT,
            "package_version": PACKAGE_VERSION,
            "generator": f"pdf-extractor {__version__}",
            "status": status,
            "source_title": opts.title.strip() or _pdf_info(pdf_meta, "Title") or Path(name).stem,
            "source_author": opts.author.strip() or _pdf_info(pdf_meta, "Author") or None,
            "source_publisher": opts.publisher.strip() or None,
            "source_filename": name,
            "source_sha256": digest,
            "source_status": opts.source_status,
            "license_notes": opts.license_notes.strip() or None,
            "tags": [t.strip() for t in opts.tags.split(",") if t.strip()],
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "page_count": len(pages),
            "chunk_count": len(chunks),
            "ocr_used": bool(ocr_pages),
            "ocr_pages": ocr_pages,
            "problem_pages": problem,
            "skipped_characters": sum(p.skipped_characters for p in pages),
            "skipped_lines": sum(p.skipped_lines for p in pages),
            "chunk_size": opts.chunk_size,
            "chunk_overlap": opts.overlap,
            "elapsed_seconds": round(time.monotonic() - started, 1),
        }
        full = "\n\n".join(f"<!-- page {p.page} -->\n{p.text}" for p in pages if p.text.strip())
        (work / "extracted-text/full-text.md").write_text(full + "\n", "utf-8")
        _write_jsonl(work / "extracted-text/pages.jsonl", records)
        _write_results(work, manifest, chunks, warnings, records)
        final = _place(work, out_dir, f"{slug(Path(name).stem)}-{digest[:8]}")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return {"status": status, "package": str(final), "pages": len(pages), "chunks": len(chunks),
            "ocr_pages": len(ocr_pages), "warnings": len(warnings), "title": manifest["source_title"]}


def rechunk(package: Path, size: int, overlap: int) -> dict:
    """Rebuild chunks from the saved pages, without reading the PDF again."""
    package = Path(package)
    pkg = load(package)
    if pkg.errors:
        raise ExtractError(" ".join(pkg.errors))
    if not pkg.pages:
        raise ExtractError("This package has no pages.jsonl to rebuild chunks from.")
    chunks = make_chunks(pkg.pages, size, overlap)
    manifest = json.loads(pkg.raw_manifest or "{}")
    low = [p["page"] for p in pkg.pages if p.get("quality") == "low"]
    manifest.update(chunk_count=len(chunks), chunk_size=size, chunk_overlap=overlap,
                    status="needs_review" if low or not chunks else "complete")
    warnings = []
    if "warnings" in pkg.files:
        data = json.loads(pkg.files["warnings"].read_text("utf-8"))
        warnings = [w for w in data if not (isinstance(w, dict) and str(w.get("message")).startswith("Chunking failed"))]
    for d in ("chunks", "reports"):
        (package / d).mkdir(exist_ok=True)
    _write_results(package, manifest, chunks, warnings, pkg.pages)
    return {"status": manifest["status"], "chunks": len(chunks)}


def zip_package(package: Path, dest: Path) -> Path:
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in sorted(package.rglob("*")):
            if f.is_file() and not f.is_symlink():
                zf.write(f, Path(package.name) / f.relative_to(package))
    return dest


def _place(work: Path, out_dir: Path, name: str) -> Path:
    """Never overwrite an earlier result: add -2, -3 ... instead."""
    n = 1
    while True:
        target = out_dir / (name if n == 1 else f"{name}-{n}")
        try:
            if target.exists():
                raise FileExistsError
            os.rename(work, target)
            return target
        except OSError:
            if not target.exists():
                raise
            n += 1


def _write(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, "utf-8")
    os.replace(tmp, path)


def _write_jsonl(path: Path, rows) -> None:
    _write(path, "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))


def _write_results(root: Path, manifest, chunks, warnings, pages) -> None:
    _write_jsonl(root / "chunks/chunks.jsonl", chunks)
    _write(root / "reports/warnings.json", json.dumps(warnings, ensure_ascii=False, indent=2))
    _write(root / "reports/extraction-report.md", _report(manifest, warnings, pages))
    _write(root / "manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))


def _report(m, warnings, pages) -> str:
    def listing(nums):
        return ", ".join(map(str, nums)) or "none"
    removed = sorted({r for p in pages for r in p.get("removed", [])})
    lines = [
        f"# Extraction report: {m.get('source_title')}", "",
        f"- Result: **{'Needs review' if m['status'] == 'needs_review' else 'Complete'}**",
        f"- Source file: {m.get('source_filename')}",
        f"- Pages: {len(pages)}",
        f"- Chunks: {m['chunk_count']}",
        f"- Pages read with OCR: {listing(m.get('ocr_pages') or [])}",
        f"- Pages with problems: {listing(m.get('problem_pages') or [])}",
        f"- Unreadable text skipped: {m.get('skipped_characters', 0)} characters, {m.get('skipped_lines', 0)} lines",
        f"- Pages with no text: {listing([p['page'] for p in pages if not p['text'].strip()])}",
        f"- Processing time: {m.get('elapsed_seconds')} seconds", "",
        "## Warnings", "",
    ]
    lines += [f"- {'Page %s: ' % w['page'] if w.get('page') else ''}{w['message']}" for w in warnings] or ["None."]
    if removed:
        lines += ["", "## Repeated headers and footers left out of the text", ""]
        lines += [f"- {r}" for r in removed[:50]]
    return "\n".join(lines) + "\n"
