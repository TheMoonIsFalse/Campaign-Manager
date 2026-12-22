"""Read a PDF page by page: text in reading order, with OCR only where needed."""
from __future__ import annotations

import io
import re
import shutil
import statistics
import subprocess
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import pdfplumber
import pypdfium2
from pdfminer.pdfdocument import PDFPasswordIncorrect

MIN_TEXT = 20           # fewer characters than this counts as "no text layer"
GUTTER = 4              # half-width in points of an empty column gap
OCR_DPI = 300
OCR_TIMEOUT = 180
MAX_OCR_PIXELS = 50_000_000


class ExtractError(Exception):
    """The PDF cannot be processed. The message is written for the end user."""


@dataclass
class Page:
    page: int
    text: str = ""
    method: str = "text"    # text | ocr | none
    quality: str = "good"   # good | ocr | low | empty
    headings: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class Line:
    text: str
    top: float
    bottom: float
    size: float


def ocr_available() -> bool:
    return shutil.which("tesseract") is not None


def read_pdf(path: Path, use_ocr=True, language="eng", progress=lambda done, total: None):
    """Return (pages, pdf_metadata, document_warnings)."""
    try:
        pdf = pdfplumber.open(path)
        total = len(pdf.pages)
    except Exception as e:
        if isinstance(e, PDFPasswordIncorrect) or isinstance(e.__cause__ or e.__context__, PDFPasswordIncorrect) \
                or "PDFPasswordIncorrect" in repr(e):
            raise ExtractError("This PDF is password protected. Save an unlocked copy and try again.") from e
        raise ExtractError("This file is damaged or is not really a PDF.") from e
    if not total:
        pdf.close()
        raise ExtractError("This PDF has no pages, or it is damaged.")

    can_ocr = use_ocr and ocr_available()
    pages, page_lines, notes = [], [], []
    with pdf:
        meta = {k: v for k, v in (pdf.metadata or {}).items() if isinstance(v, str)}
        for i, src in enumerate(pdf.pages):
            page, lines = Page(i + 1), []
            try:
                lines, has_art = _page_lines(src)
                text = "\n".join(l.text for l in lines)
                garbled = _is_garbled(text)
                if len(text.strip()) < MIN_TEXT or garbled:
                    _fallback(path, page, lines, has_art, garbled, can_ocr, use_ocr, language)
                    if page.method != "text":
                        lines = []
            except Exception as e:  # one bad page must not lose the rest of the book
                page.quality, page.method, lines = "low", "none", []
                page.warnings.append(f"This page could not be read ({type(e).__name__}: {e}).")
            finally:
                src.close()
            pages.append(page)
            page_lines.append((lines, float(src.height)))
            progress(i + 1, total)

    _finish_text(pages, page_lines)
    if use_ocr and not ocr_available():
        notes.append("OCR is not installed, so scanned pages could not be read.")
    return pages, meta, notes


# --------------------------------------------------------------- pages needing OCR
def _fallback(path, page, lines, has_art, garbled, can_ocr, wanted, language):
    text = "\n".join(l.text for l in lines).strip()
    if not text and not has_art:
        page.method, page.quality = "none", "empty"     # a truly blank page is fine
        return
    if can_ocr:
        found = _ocr(path, page.page - 1, language)
        if len(found.strip()) >= MIN_TEXT:
            page.text, page.method, page.quality = found, "ocr", "ocr"
            return
        if not garbled:
            # Short text such as a chapter title over full-page art is not a failure.
            if not text:
                page.method, page.quality = "none", "empty"
                page.warnings.append("Picture only: OCR found no readable text.")
            return
    if garbled:
        page.quality = "low"
        page.warnings.append("The text on this page is garbled by the PDF's fonts.")
    elif not text:
        page.method, page.quality = "none", "low"
        why = "OCR is not installed" if wanted else "OCR was turned off"
        page.warnings.append(f"No text found: the page is a picture or scan and {why}.")


def _ocr(path: Path, index: int, language: str) -> str:
    doc = pypdfium2.PdfDocument(path)
    try:
        pg = doc[index]
        w, h = pg.get_size()
        scale = OCR_DPI / 72
        if w * h * scale * scale > MAX_OCR_PIXELS:
            scale = (MAX_OCR_PIXELS / (w * h)) ** 0.5
        buf = io.BytesIO()
        pg.render(scale=scale, grayscale=True).to_pil().save(buf, "PNG")
    finally:
        doc.close()
    r = subprocess.run(["tesseract", "stdin", "stdout", "-l", language],
                       input=buf.getvalue(), capture_output=True, timeout=OCR_TIMEOUT)
    if r.returncode:
        raise RuntimeError("OCR failed: " + r.stderr.decode(errors="replace").strip()[:200])
    return r.stdout.decode("utf-8", errors="replace").replace("\f", "").strip()


def _is_garbled(text: str) -> bool:
    if len(text) < MIN_TEXT:
        return False
    bad = sum(len(m) for m in re.findall(r"\(cid:\d+\)", text))
    bad += sum(1 for c in text if c == "\ufffd" or "\ue000" <= c <= "\uf8ff" or (c < " " and c not in "\n\t"))
    return bad / len(text) > 0.10


# ------------------------------------------------------------------ reading order
def _page_lines(src) -> tuple[list[Line], bool]:
    words = src.dedupe_chars().extract_words(x_tolerance_ratio=0.15, keep_blank_chars=False)
    has_art = bool(src.images) or len(src.curves) + len(src.rects) > 20
    if not words:
        return [], has_art
    rows = _rows(words)
    gutter = _find_gutter(words, rows, float(src.width))
    if gutter is None:
        return [_line(r) for r in rows], has_art

    out, left, right = [], [], []
    for row in rows:
        l = [w for w in row if w["x1"] <= gutter]
        r = [w for w in row if w["x0"] >= gutter]
        crossing = len(l) + len(r) < len(row)
        if crossing or (l and r and r[0]["x0"] - l[-1]["x1"] < GUTTER * 2):
            out += left + right + [_line(row)]      # full-width line ends the columns above it
            left, right = [], []
        else:
            if l:
                left.append(_line(l))
            if r:
                right.append(_line(r))
    return out + left + right, has_art


def _rows(words):
    rows = []
    for w in sorted(words, key=lambda w: ((w["top"] + w["bottom"]) / 2, w["x0"])):
        mid = (w["top"] + w["bottom"]) / 2
        if rows:
            last = rows[-1]
            ref = last[0]
            if abs(mid - (ref["top"] + ref["bottom"]) / 2) < 0.4 * min(w["bottom"] - w["top"], ref["bottom"] - ref["top"]):
                last.append(w)
                continue
        rows.append([w])
    for r in rows:
        r.sort(key=lambda w: w["x0"])
    return rows


def _find_gutter(words, rows, width) -> float | None:
    """Find a vertical strip near the middle that most rows leave empty."""
    if len(words) < 40:
        return None
    best, best_hits = None, None
    for step in range(35, 66):
        x = width * step / 100
        hits = sum(1 for w in words if w["x0"] < x + GUTTER and w["x1"] > x - GUTTER)
        if best_hits is None or (hits, abs(step - 50)) < (best_hits, abs(best / width * 100 - 50)):
            best, best_hits = x, hits
    left = sum(1 for w in words if w["x1"] <= best)
    right = sum(1 for w in words if w["x0"] >= best)
    if min(left, right) < 0.15 * len(words) or best_hits > 0.2 * len(rows):
        return None
    # Real columns hold running text. A table also has empty strips, but few words per side.
    def per_row(side):
        counts = [n for n in (sum(1 for w in r if side(w)) for r in rows) if n]
        return statistics.mean(counts) if counts else 0
    if min(per_row(lambda w: w["x1"] <= best), per_row(lambda w: w["x0"] >= best)) < 2.5:
        return None
    return best


def _line(words) -> Line:
    size = statistics.median(w["bottom"] - w["top"] for w in words)
    parts = [words[0]["text"]]
    for a, b in zip(words, words[1:]):
        # Keep table cells and stat-block columns visibly apart.
        parts.append(("   " if b["x0"] - a["x1"] > 1.5 * size else " ") + b["text"])
    return Line("".join(parts), min(w["top"] for w in words), max(w["bottom"] for w in words), size)


# ------------------------------------------------------- headers, headings, hyphens
def _key(text: str) -> str:
    return re.sub(r"\d+", "#", text).strip().lower()


def _finish_text(pages, page_lines):
    text_pages = [(ls, h) for ls, h in page_lines if ls]
    seen = Counter()
    for lines, height in text_pages:
        seen.update({_key(l.text) for l in lines if _in_margin(l, height)})
    # Books often alternate left/right headers, so a third of the pages is enough.
    limit = max(4, len(text_pages) * 0.3)
    repeated = {k for k, n in seen.items() if n >= limit}

    weights = Counter()
    for lines, _ in text_pages:
        for l in lines:
            weights[round(l.size * 2) / 2] += len(l.text)
    body = weights.most_common(1)[0][0] if weights else 0

    for page, (lines, height) in zip(pages, page_lines):
        if not lines:
            continue
        kept = []
        for l in lines:
            if _in_margin(l, height) and _key(l.text) in repeated:
                page.removed.append(l.text)
            else:
                kept.append(l)
        texts = []
        for l in kept:
            heading = l.size >= body * 1.18 and len(l.text) <= 90 and re.search(r"[^\W\d_]{2}", l.text)
            if heading:
                page.headings.append(l.text)
            if texts and re.search(r"[^\W\d_]-$", texts[-1]) and re.match(r"[a-z]", l.text):
                first, _, rest = l.text.partition(" ")
                texts[-1] = texts[-1][:-1] + first
                if rest.strip():
                    texts.append(rest.strip())
            else:
                texts.append(l.text)
        page.text = "\n".join(texts)


def _in_margin(l: Line, height: float) -> bool:
    return l.bottom < height * 0.09 or l.top > height * 0.91
