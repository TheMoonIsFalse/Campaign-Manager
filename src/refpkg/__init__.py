"""The reference-package contract shared by the PDF Extractor and Campaign Vault.

See docs/PACKAGE_FORMAT.md. This module only reads and validates packages; it
never changes them and knows nothing about either application's internals.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import re
import shutil
import stat
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

PACKAGE_FORMAT = "campaign-reference-package"
PACKAGE_VERSION = "1.0"

LICENSE_STATUSES = [
    "Unknown",
    "Personal Campaign Canon",
    "SRD/Open License",
    "Third-Party Licensed",
]

MAX_ENTRIES = 20_000
MAX_FILE_BYTES = 500 * 1024**2
MAX_TOTAL_BYTES = 2 * 1024**3

# First match wins. The flat names cover older or hand-made packages.
LAYOUT = {
    "manifest": ["manifest.json"],
    "full_text": ["extracted-text/full-text.md", "full-text.md", "full-text.txt"],
    "pages": ["extracted-text/pages.jsonl", "pages.jsonl"],
    "chunks": ["chunks/chunks.jsonl", "chunks.jsonl"],
    "report": ["reports/extraction-report.md", "extraction-report.md"],
    "warnings": ["reports/warnings.json", "warnings.json"],
}


class PackageError(Exception):
    """The package cannot be used. The message is written for the end user."""


@dataclass
class Package:
    root: Path
    files: dict[str, Path] = field(default_factory=dict)
    raw_manifest: str | None = None
    meta: dict = field(default_factory=dict)
    chunks: list[dict] = field(default_factory=list)
    pages: list[dict] = field(default_factory=list)
    full_text: str = ""
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    needs_review: bool = False

    @property
    def ok(self) -> bool:
        return not self.errors

    @property
    def content_hash(self) -> str:
        """Identity of the *text*, so re-zipping the same package still matches."""
        h = hashlib.sha256()
        if self.chunks:
            for c in self.chunks:
                h.update(json.dumps([c["page_start"], c["text"]], ensure_ascii=False).encode())
        else:
            h.update(self.full_text.encode())
        return h.hexdigest()


# --------------------------------------------------------------- safe unzipping
def safe_extract(zip_path: Path, dest: Path, max_entries=MAX_ENTRIES, max_file=MAX_FILE_BYTES,
                 max_total=MAX_TOTAL_BYTES) -> None:
    """Unpack a zip, refusing path escapes, links and oversized content."""
    try:
        zf = zipfile.ZipFile(zip_path)
    except (zipfile.BadZipFile, OSError) as e:
        raise PackageError(f"This is not a readable zip file ({e}).") from e
    with zf:
        infos = zf.infolist()
        if len(infos) > max_entries:
            raise PackageError(f"The zip holds too many files ({len(infos)}).")
        total = 0
        for info in infos:
            name = info.filename.replace("\\", "/")
            p = PurePosixPath(name)
            if p.is_absolute() or ".." in p.parts or re.match(r"^[A-Za-z]:", name) or "\0" in name:
                raise PackageError(f"The zip contains an unsafe file path: {info.filename!r}.")
            if stat.S_ISLNK(info.external_attr >> 16):
                raise PackageError(f"The zip contains a link, which is not allowed: {info.filename!r}.")
            if info.flag_bits & 0x1:
                raise PackageError("The zip is password protected.")
            if info.is_dir():
                continue
            target = dest / p
            written = 0
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, open(target, "wb") as out:
                    # Count real bytes: the size recorded in a zip can lie.
                    while block := src.read(1024 * 1024):
                        written += len(block)
                        total += len(block)
                        if written > max_file or total > max_total:
                            raise PackageError("The zip is too large once unpacked.")
                        out.write(block)
            except (zipfile.BadZipFile, NotImplementedError, EOFError, OSError) as e:
                raise PackageError(f"The zip is damaged at {info.filename!r} ({e}).") from e
            except Exception as e:
                if isinstance(e, PackageError):
                    raise
                raise PackageError(f"The zip is damaged at {info.filename!r} ({e}).") from e


@contextlib.contextmanager
def open_package(path: str | Path, name: str | None = None):
    """Yield a validated Package from a folder or a .zip. Never raises for bad
    package content: look at .errors. `name` is the original upload filename."""
    path = Path(path).expanduser()
    fallback = Path(name).stem if name else (path.name if path.is_dir() else path.stem)
    tmp = None
    try:
        if path.is_dir():
            root = path
        elif path.is_file():
            tmp = Path(tempfile.mkdtemp(prefix="refpkg-"))
            try:
                safe_extract(path, tmp)
            except PackageError as e:
                yield Package(root=tmp, errors=[str(e)])
                return
            root = _find_root(tmp)
        else:
            yield Package(root=path, errors=[f"Nothing was found at {path}."])
            return
        yield load(root, fallback)
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)


def _find_root(d: Path) -> Path:
    """Zips often wrap everything in one folder. Step into it if so."""
    for _ in range(3):
        if _find_files(d):
            return d
        subs = [p for p in d.iterdir() if p.is_dir() and p.name != "__MACOSX"]
        if len(subs) != 1:
            return d
        d = subs[0]
    return d


def _find_files(root: Path) -> dict[str, Path]:
    found = {}
    for key, names in LAYOUT.items():
        for n in names:
            p = root / n
            # A folder package could contain links pointing elsewhere on disk.
            if p.is_file() and p.resolve().is_relative_to(root.resolve()):
                found[key] = p
                break
    return found


def looks_like_package(path: Path) -> bool:
    if path.is_dir():
        files = _find_files(path)
        return "manifest" in files or "chunks" in files or "pages" in files
    return path.is_file() and path.suffix.lower() == ".zip"


# ------------------------------------------------------------------- validation
def load(root: Path, fallback_title: str = "Untitled") -> Package:
    pkg = Package(root=root, files=_find_files(root))
    if not pkg.files:
        pkg.errors.append(
            "This is not a reference package: no manifest.json, chunks.jsonl, pages.jsonl "
            "or full-text.md was found."
        )
        return pkg

    manifest = _load_manifest(pkg)
    if pkg.errors:
        return pkg

    if "full_text" in pkg.files:
        pkg.full_text = _read_text(pkg, pkg.files["full_text"])
    if "pages" in pkg.files:
        for line, rec in _read_jsonl(pkg, pkg.files["pages"]):
            text = _text_of(rec)
            page = _page(pkg, _first(rec, "page", "page_number", "page_num"), "pages.jsonl", line)
            pkg.pages.append({**rec, "page": page, "text": text})
    if "chunks" in pkg.files:
        for line, rec in _read_jsonl(pkg, pkg.files["chunks"]):
            _add_chunk(pkg, rec, line)
    if pkg.errors:
        return pkg

    _normalise_meta(pkg, manifest, fallback_title)

    if not (pkg.chunks or pkg.full_text.strip() or any(p["text"].strip() for p in pkg.pages)):
        pkg.errors.append(
            "The package contains no readable text. Expected chunks/chunks.jsonl, "
            "extracted-text/pages.jsonl or extracted-text/full-text.md with content."
        )
    elif not pkg.chunks:
        pkg.needs_review = True
        pkg.warnings.append("The package has text but no chunks (chunks/chunks.jsonl is missing or empty).")
    if manifest.get("status") in ("needs_review", "failed"):
        pkg.needs_review = True
    _load_warnings(pkg)
    return pkg


def _load_manifest(pkg: Package) -> dict:
    if "manifest" not in pkg.files:
        pkg.warnings.append("manifest.json is missing, so the details were taken from the file name.")
        pkg.needs_review = True
        return {}
    pkg.raw_manifest = _read_text(pkg, pkg.files["manifest"])
    try:
        data = json.loads(pkg.raw_manifest)
    except json.JSONDecodeError as e:
        pkg.errors.append(f"manifest.json is not valid JSON (line {e.lineno}, column {e.colno}: {e.msg}).")
        return {}
    if not isinstance(data, dict):
        pkg.errors.append("manifest.json must contain a JSON object ({ ... }).")
        return {}
    version = str(data.get("package_version") or "")
    if data.get("package_format") == PACKAGE_FORMAT:
        if version.split(".")[0] != PACKAGE_VERSION.split(".")[0]:
            pkg.errors.append(
                f"This package uses format version {version or '(none)'}, but this app "
                f"understands version {PACKAGE_VERSION}. Update the app or extract the PDF again."
            )
    else:
        pkg.warnings.append("Older package format: read in compatibility mode.")
    return data


def _normalise_meta(pkg: Package, m: dict, fallback: str) -> None:
    def text(*keys):
        v = _first(m, *keys)
        if v is None:
            return None
        if isinstance(v, list) and all(isinstance(x, (str, int, float)) for x in v):
            v = ", ".join(map(str, v))
        if isinstance(v, (str, int, float)) and not isinstance(v, bool):
            return str(v).strip() or None
        pkg.warnings.append(f"manifest.json: '{keys[0]}' was not text and was ignored.")
        return None

    def count(*keys):
        v = _first(m, *keys)
        if v is None:
            return None
        if isinstance(v, bool) or not str(v).isdigit():
            pkg.warnings.append(f"manifest.json: '{keys[0]}' was not a whole number and was ignored.")
            return None
        return int(v)

    filename = text("source_filename", "original_filename", "filename")
    title = text("source_title", "title", "name")
    if not title:
        title = Path(filename).stem if filename else fallback
        pkg.warnings.append(f"No title was given, so '{title}' was taken from the file name.")

    tags = _first(m, "tags")
    if isinstance(tags, str):
        tags = tags.split(",")
    tags = [str(t).strip() for t in tags if str(t).strip()] if isinstance(tags, list) else []

    given = text("source_status", "license_status")
    status = next((s for s in LICENSE_STATUSES if given and s.lower() == given.lower()), "Unknown")
    if given and status == "Unknown" and given.lower() != "unknown":
        pkg.warnings.append(f"License status '{given}' is not one this app knows, so it is recorded as Unknown.")

    ocr = _first(m, "ocr_used", "ocr")
    pkg.meta = {
        "source_title": title,
        "source_author": text("source_author", "author", "authors"),
        "source_publisher": text("source_publisher", "publisher"),
        "source_filename": filename,
        "source_sha256": text("source_sha256"),
        "source_status": status,
        "license_notes": text("license_notes", "license"),
        "tags": tags,
        "package_version": text("package_version", "schema_version", "version"),
        "created_at": text("created_at", "extracted_at"),
        "page_count": count("page_count", "pages") if not isinstance(m.get("pages"), list) else count("page_count"),
        "chunk_count": len(pkg.chunks),
        "ocr_used": ocr is True or str(ocr).lower() in ("true", "yes", "1"),
    }
    if pkg.meta["page_count"] is None and pkg.pages:
        pkg.meta["page_count"] = len(pkg.pages)
    claimed = count("chunk_count")
    if claimed is not None and claimed != len(pkg.chunks):
        pkg.needs_review = True
        pkg.warnings.append(f"manifest.json promises {claimed} chunks but {len(pkg.chunks)} were found.")


def _add_chunk(pkg: Package, rec: dict, line: int) -> None:
    text = _text_of(rec)
    if not text.strip():
        pkg.warnings.append(f"chunks.jsonl line {line}: empty chunk skipped.")
        return
    start = _page(pkg, _first(rec, "page_start", "page", "page_number"), "chunks.jsonl", line)
    end = _page(pkg, _first(rec, "page_end"), "chunks.jsonl", line)
    tags = rec.get("tags")
    section = _first(rec, "section", "heading", "section_title")
    pkg.chunks.append({
        "chunk_id": str(_first(rec, "chunk_id", "id") or f"line-{line}"),
        "page_start": start,
        "page_end": end if end is not None else start,
        "section": str(section) if section is not None else None,
        "tags": [str(t) for t in tags] if isinstance(tags, list) else [],
        "text": text,
        "quality": str(rec["quality"]) if rec.get("quality") is not None else None,
    })


def _load_warnings(pkg: Package) -> None:
    if "warnings" not in pkg.files:
        return
    try:
        data = json.loads(_read_text(pkg, pkg.files["warnings"]))
    except json.JSONDecodeError:
        pkg.warnings.append("reports/warnings.json could not be read.")
        return
    if isinstance(data, dict):
        data = data.get("warnings", [])
    for w in data if isinstance(data, list) else []:
        if isinstance(w, dict):
            msg = str(w.get("message") or w)
            page = w.get("page")
            w = f"Page {page}: {msg}" if page else msg
        pkg.warnings.append(str(w))


def _read_text(pkg: Package, path: Path) -> str:
    rel = path.relative_to(pkg.root)
    if path.stat().st_size > MAX_FILE_BYTES:
        pkg.errors.append(f"{rel} is too large to import.")
        return ""
    data = path.read_bytes()
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        pkg.warnings.append(f"{rel} is not clean UTF-8; unreadable characters were replaced.")
        pkg.needs_review = True
        return data.decode("utf-8", errors="replace")


def _read_jsonl(pkg: Package, path: Path):
    # split("\n"), not splitlines(): JSON may legally contain U+2028 and friends.
    for n, line in enumerate(_read_text(pkg, path).split("\n"), 1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError as e:
            pkg.errors.append(f"{path.name} line {n} is not valid JSON ({e.msg}).")
        else:
            if isinstance(rec, dict):
                yield n, rec
            else:
                pkg.errors.append(f"{path.name} line {n} must be a JSON object ({{ ... }}).")
        if len(pkg.errors) >= 10:
            pkg.errors.append("More problems may follow; only the first ones are listed.")
            return


def _first(d: dict, *keys):
    return next((d[k] for k in keys if d.get(k) is not None), None)


def _text_of(rec: dict) -> str:
    v = _first(rec, "text", "content")
    return v if isinstance(v, str) else ""


def _page(pkg: Package, v, name: str, line: int) -> int | None:
    if v is None:
        return None
    if not isinstance(v, bool) and str(v).isdigit() and int(v) > 0:
        return int(v)
    pkg.warnings.append(f"{name} line {line}: page number {v!r} was ignored.")
    return None
