"""Read a PDF page by page: text in reading order, with OCR only where needed."""
from __future__ import annotations

import contextlib
import io
import logging
import os
import re
import shutil
import signal
import statistics
import subprocess
import threading
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import pdfplumber
import pypdfium2
from pdfminer.pdfdocument import PDFPasswordIncorrect

log = logging.getLogger(__name__)
MIN_TEXT = 20           # fewer characters than this counts as "no text layer"
GUTTER = 4              # half-width in points of an empty column gap
OCR_DPI = 300
OCR_TIMEOUT = 180
PAGE_TIMEOUT = 60       # seconds for the layout reader on one page
MAX_OCR_PIXELS = 50_000_000


class ExtractError(Exception):
    """The PDF cannot be processed. The message is written for the end user."""


@dataclass
class Page:
    page: int
    text: str = ""
    method: str = "text"    # text | basic | ocr | none
    quality: str = "good"   # good | partial | ocr | low | empty
    headings: list[str] = field(default_factory=list)
    heading_sizes: list[float] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    skipped_characters: int = 0
    skipped_lines: int = 0
    warnings: list[str] = field(default_factory=list)


@dataclass
class Line:
    text: str
    top: float
    bottom: float
    size: float


def ocr_available() -> bool:
    return shutil.which("tesseract") is not None


def read_pdf(path: Path, use_ocr=True, language="eng", progress=lambda done, total: None, skip_unreadable=True):
    """Return (pages, pdf_metadata, document_warnings).

    Each page takes the first of these that gives readable text: the layout reader,
    a more forgiving basic reader, OCR. What still cannot be read is skipped."""
    notes, pdf, basic = [], None, None
    try:
        pdf = pdfplumber.open(path)
        total = len(pdf.pages)
        meta = {k: v for k, v in (pdf.metadata or {}).items() if isinstance(v, str)}
    except Exception as e:
        _close(pdf)
        if "PDFPasswordIncorrect" in repr(e) or isinstance(e.__cause__ or e.__context__, PDFPasswordIncorrect):
            raise ExtractError("This PDF is password protected. Save an unlocked copy and try again.") from e
        pdf, total, meta = None, 0, {}
    try:
        basic = pypdfium2.PdfDocument(path)
    except Exception as e:
        if "password" in str(e).lower() and not total:
            raise ExtractError("This PDF is password protected. Save an unlocked copy and try again.") from e
    if not total:
        total = len(basic) if basic else 0
        if not total:
            raise ExtractError("This file is damaged or is not really a PDF.")
        notes.append("This PDF is damaged, so it was read in basic mode. Columns may be out of order.")
        _close(pdf)
        pdf = None

    can_ocr = use_ocr and ocr_available()
    pages, page_lines = [], []
    try:
        for i in range(total):
            page = Page(i + 1)
            lines, height = _read_page(pdf, basic, path, page, can_ocr, use_ocr, language, skip_unreadable)
            pages.append(page)
            page_lines.append((lines, height))
            progress(i + 1, total)
    finally:
        _close(pdf)
        _close(basic)

    _finish_text(pages, page_lines)
    if use_ocr and not can_ocr:
        notes.append("OCR is not installed, so scanned pages could not be read.")
    chars, dropped = sum(p.skipped_characters for p in pages), sum(p.skipped_lines for p in pages)
    if chars or dropped:
        where = [str(p.page) for p in pages if p.skipped_characters or p.skipped_lines]
        shown = ", ".join(where[:30]) + (f" and {len(where) - 30} more" if len(where) > 30 else "")
        notes.append(f"Skipped {chars} unreadable character(s), shown as {MARK} inside words, "
                     f"and {dropped} unreadable line(s). Pages: {shown}.")
    return pages, meta, notes


def _close(doc) -> None:
    if doc:
        with contextlib.suppress(Exception):    # closing a damaged PDF can fail too
            doc.close()


@contextlib.contextmanager
def _time_limit(seconds):
    """Give up on a page that would otherwise hang. Only possible in a main thread,
    which is where the worker process runs."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def stop(*_):
        raise TimeoutError("it took too long")
    old = signal.signal(signal.SIGALRM, stop)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


def _read_page(pdf, basic, path, page, can_ocr, wants_ocr, language, skip) -> tuple[list[Line], float]:
    lines, height, has_art, trouble = [], 0.0, True, None
    if pdf:
        src = pdf.pages[page.page - 1]
        try:
            with _time_limit(PAGE_TIMEOUT):
                height = float(src.height)
                lines, has_art = _page_lines(src)
        except Exception as e:      # one bad page must not lose the rest of the book
            log.warning("page %s: layout reader failed: %r", page.page, e)
            lines, trouble = [], e
        finally:
            src.close()
    text = "\n".join(l.text for l in lines)
    if len(text.strip()) >= MIN_TEXT and not is_unreadable(text):
        return _tidy(page, lines, skip), height

    # Another reader often copes with fonts or damage that defeat the first one.
    other = _basic_text(basic, page.page)
    if _readable(other) > max(MIN_TEXT, _readable(text) // 2) and not is_unreadable(other):
        page.method = "basic"
        page.text = "\n".join(l.text for l in _tidy(page, [Line(t, 0, 0, 0) for t in other.split("\n")], skip))
        page.warnings.append("Read in basic mode, so columns may be out of order.")
        return [], height

    garbled = is_unreadable(text)
    if not text.strip() and not has_art and not trouble:
        page.method, page.quality = "none", "empty"         # a truly blank page is fine
        return [], height
    if can_ocr:
        try:
            found = _ocr(path, page.page - 1, language)
        except Exception as e:
            log.warning("page %s: OCR failed: %r", page.page, e)
            found, trouble = "", trouble or e
        if len(found.strip()) >= MIN_TEXT and not is_unreadable(found):
            page.text, page.method, page.quality = found, "ocr", "ocr"
            return [], height
    if text.strip() and not garbled:
        return _tidy(page, lines, skip), height             # just a short page, such as a chapter title
    if garbled:
        kept = _tidy(page, lines, skip)
        page.quality = "low"
        if skip and is_scrambled("\n".join(l.text for l in kept)):
            page.skipped_lines += len(kept)
            kept = []
        page.warnings.append("The PDF's fonts scramble the text on this page. " +
                             ("What could not be read was skipped." if skip else "It was kept as it is."))
        if not kept:
            page.method = "none"
        return kept, height
    page.method = "none"
    if trouble:
        page.quality = "low"
        page.warnings.append(f"This page could not be read and was skipped ({type(trouble).__name__}).")
    elif can_ocr:
        page.quality = "empty"
        page.warnings.append("Picture only: OCR found no readable text.")
    else:
        page.quality = "low"
        page.warnings.append("No text found: the page is a picture or scan and "
                             f"{'OCR is not installed' if wants_ocr else 'OCR was turned off'}.")
    return [], height


def _basic_text(doc, number: int) -> str:
    if not doc:
        return ""
    try:
        pg = doc[number - 1]
        tp = pg.get_textpage()
        try:
            return tp.get_text_bounded().replace("\r\n", "\n").replace("\r", "\n")
        finally:
            tp.close()
            pg.close()
    except Exception as e:
        log.warning("page %s: basic reader failed: %r", number, e)
        return ""


# ------------------------------------------------------------- unreadable characters
BAD = r"(?:\(cid:\d+\)|[\x00-\x08\x0b-\x1f\x7f-\x9f\ufffd\ufffe\uffff\ue000-\uf8ff\U000f0000-\U0010ffff])"
MARK = "[?]"
INVISIBLE = re.compile("[\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff]")


def _readable(text: str) -> int:
    return len(re.sub(rf"{BAD}|\s", "", text))


def is_unreadable(text: str) -> bool:
    return _is_garbled(text) or is_scrambled(text)


def _is_garbled(text: str) -> bool:
    """Many characters the PDF gives no meaning for. Lone ones are usually bullets or icons."""
    tokens = text.split()
    bad = good = 0
    for t in tokens:
        n = len(re.findall(BAD, t))
        rest = len(re.sub(BAD, "", t))
        if n and not (n == 1 and rest <= 1):
            bad += n
        good += rest
    return bad >= 5 and bad / (bad + good) > 0.10


def is_scrambled(text: str) -> bool:
    """Real letters in a meaningless order ('Wkh gudjrq'): a wrong font table.
    Ordinary words in Latin-script languages nearly always contain a vowel."""
    words = re.findall(r"[^\W\d_]{3,}", text)
    latin = [w for w in words if all(c < "\u0250" for c in w)]
    if len(latin) < 40 or len(latin) < len(words) * 0.8:
        return False
    plain = [unicodedata.normalize("NFD", w.lower()) for w in latin]
    vowel = "[aeiouy\u00e6\u00f8\u0131\u0153]"
    if sum(1 for w in plain if not re.search(vowel, w)) / len(plain) > 0.35:
        return True
    distinct = set(plain)       # repeated words and link lists say little about the language
    letters = "".join(re.findall(r"[^\W\d_]", "".join(sorted(distinct))))
    return len(distinct) >= 15 and len(re.findall(vowel, letters)) / len(letters) < 0.25    # normally about 0.4


def clean_line(text: str) -> tuple[str | None, int]:
    """Return (text, number of characters skipped); the text is None if the line is hopeless.
    A gap inside a word is marked, because 'AC 1[?]' is honest and 'AC 1' would be wrong."""
    text = re.sub("\u00ad\\s*$", "-", text)                    # a soft hyphen that split a word
    text = re.sub("[-\u00ad]*[\u2010\u2011][-\u00ad\u2010\u2011]*|-\u00ad[-\u00ad]*", "-", text)    # stacked hyphens
    text = INVISIBLE.sub("", text.replace("\u00a0", " "))
    text = re.sub("[\ufb00-\ufb06]", lambda m: unicodedata.normalize("NFKC", m.group()), text)
    bad = re.findall(BAD, text)
    if not bad:
        return text, 0
    solid = len(re.sub(r"\s", "", re.sub(BAD, "", text)))
    if len(bad) >= 3 and len(bad) > solid * 0.7:
        return None, 0
    icon = re.compile(rf"(?<!\S){BAD}(?!\S)[ ]?")     # stands alone: a bullet or dice symbol
    icons = len(icon.findall(text))
    text = re.sub(rf"{BAD}+", MARK, icon.sub("", text)).strip()
    return text, len(bad) - icons


def _restore_spaces(lines: list[Line]) -> None:
    """Some fonts lose only the space, giving 'Overview?of?the?rules'. If the readable
    lines have almost no real spaces, the most common unreadable code is the space."""
    mixed = [l for l in lines if re.search(BAD, l.text) and clean_line(l.text)[0]]
    text = "\n".join(l.text for l in mixed)
    good = _readable(text)
    if good < 40 or len(re.findall(" +", text)) > good * 0.06:
        return
    codes = Counter(re.findall(rf"(?<=\w){BAD}|(?<=[.,:;!?)]){BAD}", text))
    if codes:
        code, n = codes.most_common(1)[0]
        if n >= good * 0.06:
            for l in mixed:
                l.text = l.text.replace(code, " ").rstrip()


def _tidy(page: Page, lines: list[Line], skip: bool) -> list[Line]:
    if not skip:
        return lines
    _restore_spaces(lines)
    kept = []
    for l in lines:
        text, lost = clean_line(l.text)
        page.skipped_characters += lost
        if text is None:
            page.skipped_lines += 1
        elif text.strip():
            l.text = text
            kept.append(l)
    if page.skipped_characters or page.skipped_lines:
        page.quality = "partial"
    return kept


# ------------------------------------------------------------------------------ OCR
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
                       input=buf.getvalue(), capture_output=True, timeout=OCR_TIMEOUT,
                       env={**os.environ, "OMP_THREAD_LIMIT": "1"})     # its threads slow each other down
    if r.returncode:
        raise RuntimeError("OCR failed: " + r.stderr.decode(errors="replace").strip()[:200])
    return r.stdout.decode("utf-8", errors="replace").replace("\f", "").strip()


# ------------------------------------------------------------------ reading order
def _page_lines(src) -> tuple[list[Line], bool]:
    chars = src.chars
    _use_baselines(chars)
    sideways = sum(1 for c in chars if not c["upright"])
    if sideways and sideways < len(chars) / 2:      # chapter tabs and credits printed up the page edge
        src = src.filter(lambda o: o["object_type"] != "char" or o["upright"])
    doubles = _doubled(src.chars)
    if doubles:
        src = src.filter(lambda o: id(o) not in doubles)
    words = [w for w in src.extract_words(x_tolerance_ratio=0.15, keep_blank_chars=False)
             if w["x1"] > src.bbox[0] and w["x0"] < src.bbox[2] and w["bottom"] > src.bbox[1] and w["top"] < src.bbox[3]
             and w["bottom"] > w["top"]]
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


def _use_baselines(chars) -> None:
    """Place letters by the line they sit on, not by the font's stated height. Some fonts
    state it wrongly (the official SRD 5.2.1 is one), which would put body text two lines
    below the bold words beside it and shuffle their letters together."""
    for c in chars:
        m = c["matrix"]
        if c["upright"] and m[3] > 0 and abs(m[1]) < 1e-3 and abs(m[2]) < 1e-3:
            bottom = c["bottom"] + (c["y0"] - m[5]) + 0.22 * c["size"]
            shift = bottom - c["bottom"]
            for k in ("top", "bottom", "doctop"):
                c[k] += shift


def _doubled(chars) -> set[int]:
    """Letters printed twice in almost the same spot to look bold. (pdfplumber's own
    dedupe_chars takes seconds per page on dense books; this looks only at neighbours.)"""
    seen, extra = {}, set()
    for c in chars:
        x, y = c["x0"], c["top"]
        col, row = int(x), int(y)
        near = (o for i in (-1, 0, 1) for j in (-1, 0, 1)
                for o in seen.get((c["text"], col + i, row + j), ()))
        if any(abs(o[0] - x) <= 1 and abs(o[1] - y) <= 1 and abs(o[2] - c["size"]) < 0.5 for o in near):
            extra.add(id(c))
        else:
            seen.setdefault((c["text"], col, row), []).append((x, y, c["size"]))
    return extra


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
    words = _join_spaced(words, size)
    parts = [words[0]["text"]]
    for a, b in zip(words, words[1:]):
        # Keep table cells and stat-block columns visibly apart.
        parts.append(("   " if b["x0"] - a["x1"] > 1.5 * size else " ") + b["text"])
    return Line("".join(parts), min(w["top"] for w in words), max(w["bottom"] for w in words), size)


def _join_spaced(words, size):
    """Rejoin decorative headings set as separate letters: 'D R A G O N'."""
    out, i = [], 0
    while i < len(words):
        j = i + 1
        while j < len(words) and all(len(w["text"]) == 1 and w["text"].isalpha() for w in words[j - 1:j + 1]) \
                and words[j]["x0"] - words[j - 1]["x1"] < size:
            j += 1
        run = words[i:j]
        if len(run) >= 4:
            typical = statistics.median(b["x0"] - a["x1"] for a, b in zip(run, run[1:]))
            current = dict(run[0])
            for a, b in zip(run, run[1:]):
                if b["x0"] - a["x1"] > 1.6 * typical:
                    out.append(current)
                    current = dict(b)
                else:
                    current.update(text=current["text"] + b["text"], x1=b["x1"])
            out.append(current)
        else:
            out += run
        i = j
    return out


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
                page.heading_sizes.append(round(l.size, 1))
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
