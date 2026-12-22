"""Badly made PDFs: read what can be read, skip the rest, and say what was skipped."""
import shutil
import time
from pathlib import Path

import pytest
from conftest import H, text_pdf
from reportlab.lib.pagesizes import letter
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

import pdf_extractor.extract as extract
from pdf_extractor.extract import Line, Page, clean_line, is_unreadable, read_pdf
from pdf_extractor.package import Options, build_package
from refpkg import load

FONT = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
STORY = ("The ancient dragon sleeps beneath the mountain while adventurers gather their courage and "
         "sharpen every blade before the long descent into darkness below").split()


@pytest.mark.parametrize("raw,clean,lost", [
    ("Armor Class 15", "Armor Class 15", 0),
    ("\uf0b7 Darkvision 60 ft.", "Darkvision 60 ft.", 0),           # a bullet is not lost text
    ("dra(cid:3)on hoard", "dra[?]on hoard", 1),                    # a lost letter leaves a mark
    ("Hit Points 1(cid:5)(cid:6)", "Hit Points 1[?]", 2),           # so a wrong number is never shown as right
    ("\ufb01re\u00ad ball\u200b of\u00a0\ufb02ame", "fire ball of flame", 0),
    ("a 1st-\u00ad\u2010level spell", "a 1st-level spell", 0),        # how the real SRD 5.1 stores it
    ("a 3rd-\u00ad\u2010-level 20\u2010foot", "a 3rd-level 20-foot", 0),
    ("the drag\u00ad", "the drag-", 0),
    ("(cid:1)(cid:2)(cid:3)(cid:4) a", None, 0),
    ("Café žluť Ærøskøbing 龍", "Café žluť Ærøskøbing 龍", 0),
])
def test_clean_line(raw, clean, lost):
    assert clean_line(raw) == (clean, lost)


def test_normal_text_is_never_called_unreadable():
    stat = "STR DEX CON INT WIS CHA 18 (+4) 14 (+2) AC HP CR XP DC ft lb\n" * 3
    for text in (" ".join(STORY) * 5, stat + " ".join(STORY) * 3, "龍は山の下で眠る" * 40, "", "Drak spí pod horou a hlídá svůj starý poklad ze stříbra " * 6,
                 "\uf0b7 Bite. Melee attack\n" * 30, "Test test test test\n" * 20,
                 " ".join(f"u{i}@x.org https://x.org/{i}" for i in range(60))):
        assert not is_unreadable(text), text[:40]
    shifted = "".join(chr((ord(c) - 97 + 3) % 26 + 97) if c.isalpha() else c for c in " ".join(STORY).lower())
    assert is_unreadable(" ".join([shifted] * 3))


def test_lost_spaces_are_restored():
    lines = [Line(t, 0, 0, 0) for t in ("Overview(cid:2)of(cid:2)the(cid:2)ancient(cid:2)rules(cid:2)",
                                       "Origins,(cid:2)magic   and(cid:2)monsters(cid:2)")]
    page = Page(1)
    assert [l.text for l in extract._tidy(page, lines, True)] == ["Overview of the ancient rules", "Origins, magic   and monsters"]
    assert page.skipped_characters == 0


def broken_font_pdf(path):
    """Page 2 looks perfect on screen but its font has lost the table saying which letter is which."""
    pdfmetrics.registerFont(TTFont("Scrambled", str(FONT), asciiReadable=0))
    c = canvas.Canvas(str(path), pagesize=letter)
    c.drawString(72, 700, "A perfectly ordinary page about friendly goblins.")
    c.showPage()
    c.setFont("Scrambled", 13)
    for i in range(24):
        c.drawString(60, H - 80 - i * 22, " ".join(STORY[(i + j) % len(STORY)] for j in range(9)))
    c.save()
    data = path.read_bytes()
    assert b"/ToUnicode" in data
    path.write_bytes(data.replace(b"/ToUnicode", b"/XoUnicode"))
    return path


@pytest.mark.skipif(not FONT.exists(), reason="needs DejaVu")
def test_scrambled_page_is_skipped_but_book_survives(tmp_path):
    pdf = broken_font_pdf(tmp_path / "b.pdf")
    pkg = load(Path(build_package(pdf, tmp_path / "out", Options(ocr=False))["package"]))
    assert "friendly goblins" in pkg.chunks[0]["text"] and pkg.needs_review
    assert not pkg.pages[1]["text"].strip()
    assert any(w.startswith("Page 2") and "skipped" in w for w in pkg.warnings)
    kept = load(Path(build_package(pdf, tmp_path / "out", Options(ocr=False, skip_unreadable=False))["package"]))
    assert kept.pages[1]["text"].strip()


@pytest.mark.skipif(not (FONT.exists() and shutil.which("tesseract")), reason="needs DejaVu and OCR")
def test_scrambled_page_is_rescued_by_ocr(tmp_path):
    pages, _, _ = read_pdf(broken_font_pdf(tmp_path / "b.pdf"))
    assert pages[1].method == "ocr" and "ancient dragon sleeps beneath" in pages[1].text


def test_page_that_breaks_or_hangs_the_layout_reader(tmp_path, monkeypatch):
    real = extract._page_lines

    def awkward(src):
        if src.page_number == 2:
            raise ValueError("odd font")
        if src.page_number == 3:
            time.sleep(30)
        return real(src)
    monkeypatch.setattr(extract, "_page_lines", awkward)
    monkeypatch.setattr(extract, "PAGE_TIMEOUT", 1)
    pages, _, _ = read_pdf(text_pdf(tmp_path / "a.pdf", 4))
    assert [p.method for p in pages] == ["text", "basic", "basic", "text"]
    assert "p2 line 5" in pages[1].text and "p3 line 5" in pages[2].text
    assert "basic mode" in pages[1].warnings[0]


def test_file_the_layout_reader_cannot_open(tmp_path, monkeypatch):
    def refuse(_):
        raise ValueError("damaged")
    monkeypatch.setattr(extract.pdfplumber, "open", refuse)
    pages, _, notes = read_pdf(text_pdf(tmp_path / "a.pdf", 2))
    assert len(pages) == 2 and "p1 line 3" in pages[0].text and "damaged" in notes[0]


def test_spaced_headings_and_sideways_tabs(tmp_path):
    c = canvas.Canvas(str(tmp_path / "s.pdf"), pagesize=letter)
    c.setFont("Helvetica-Bold", 18)
    x = 72
    for word in ("DRAGON", "HOARD"):
        for ch in word:
            c.drawString(x, 700, ch)
            x += c.stringWidth(ch) + 6
        x += 9
    c.setFont("Helvetica", 11)
    for i in range(6):
        c.drawString(72, 660 - i * 15, " ".join(STORY[i:i + 8]))
    c.rotate(90)
    c.drawString(300, -600, "CHAPTER TAB")
    c.save()
    text = read_pdf(tmp_path / "s.pdf", use_ocr=False)[0][0].text
    assert text.split("\n")[0] == "DRAGON HOARD" and "TAB" not in text


def test_fake_bold_is_read_once(tmp_path):
    c = canvas.Canvas(str(tmp_path / "b.pdf"), pagesize=letter)
    c.setFont("Helvetica", 11)
    for dx in (0, 0.4):
        c.drawString(72 + dx, 700, "Balloon Goblins attack all travellers")
    c.save()
    assert read_pdf(tmp_path / "b.pdf", use_ocr=False)[0][0].text == "Balloon Goblins attack all travellers"


def test_font_that_lies_about_its_height(tmp_path):
    """As in the official SRD 5.2.1, where bold words were shuffled into the lines around them."""
    c = canvas.Canvas(str(tmp_path / "f.pdf"), pagesize=letter)
    want = []
    for i in range(12):
        y = 700 - i * 12
        c.setFont("Helvetica-Bold", 10)
        c.drawString(72, y, f"Effect {i}.")
        c.setFont("Times-Roman", 10)
        c.drawString(130, y, "You have the Incapacitated condition")
        want.append(f"Effect {i}. You have the Incapacitated condition")
    c.save()
    import pdfplumber
    with pdfplumber.open(tmp_path / "f.pdf") as pdf:
        page = pdf.pages[0]
        for ch in page.chars:       # what the library reports for such a font
            if "Times" in ch["fontname"]:
                for k in ("top", "bottom", "doctop"):
                    ch[k] += 22
                ch["y0"] -= 22
                ch["y1"] -= 22
        lines, _ = extract._page_lines(page)
    assert [" ".join(l.text.split()) for l in lines] == want
