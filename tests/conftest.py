import io
import json

import pytest
from reportlab.lib.pagesizes import letter
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

from campaign_vault.store import Vault

W, H = letter
LOREM = ("The caravan crossed the ashen valley before dawn while the watchers on the ridge "
         "counted every lantern and whispered old names into the cold wind ").split()


def column(c, x, top, tag, lines=30):
    for i in range(lines):
        c.drawString(x, top - i * 14, f"{tag}{i:02d} " + " ".join(LOREM[(i + j) % len(LOREM)] for j in range(5)))


def text_pdf(path, pages=6, title=None):
    c = canvas.Canvas(str(path), pagesize=letter)
    if title:
        c.setTitle(title)
    for n in range(1, pages + 1):
        c.setFont("Helvetica", 9)
        c.drawString(250, H - 30, "The Ashen Valley")
        c.drawString(300, 25, str(n))
        c.setFont("Helvetica-Bold", 18)
        c.drawString(72, H - 100, f"Chapter {'ABCDEFGHIJ'[n % 10]} Goblins")
        c.setFont("Helvetica", 10)
        for i in range(20):
            c.drawString(72, H - 130 - i * 14, f"p{n} line {i} " + " ".join(LOREM[i % 10:i % 10 + 8]))
        c.showPage()
    c.save()
    return path


def two_column_pdf(path):
    c = canvas.Canvas(str(path), pagesize=letter)
    c.setFont("Helvetica-Bold", 20)
    c.drawString(60, H - 80, "Monsters of the Deep and the Far Away Shallow Places")
    c.setFont("Helvetica", 10)
    column(c, 60, H - 120, "L")
    column(c, 330, H - 123, "R")        # baselines slightly out of step, as in real books
    c.showPage()
    c.setFont("Helvetica", 10)          # stat block: a table must not be read as two columns
    c.drawString(60, H - 80, "Armor Class 15 (natural armor) and a line of prose that runs right across the page here")
    for i, name in enumerate(["STR", "DEX", "CON", "INT", "WIS", "CHA"]):
        c.drawString(60 + i * 80, H - 100, name)
        c.drawString(60 + i * 80, H - 114, f"{10 + i} (+{i})")
    c.save()
    return path


def picture(text):
    from PIL import Image, ImageDraw, ImageFont
    img = Image.new("RGB", (1700, 2200), "white")
    if text:
        ImageDraw.Draw(img).text((150, 300), text, fill="black", font=ImageFont.load_default(60))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    buf.seek(0)
    return ImageReader(buf)


def mixed_pdf(path):
    """page 1 text, page 2 scan, page 3 blank"""
    c = canvas.Canvas(str(path), pagesize=letter)
    c.drawString(72, 700, "A normal page with a readable text layer about dragons.")
    c.showPage()
    c.drawImage(picture("The scanned dragon hoard\nholds nine silver crowns"), 0, 0, W, H)
    c.showPage()
    c.showPage()
    c.save()
    return path


def make_package(folder, manifest=None, chunks=None, pages=None, full=None):
    folder.mkdir(parents=True, exist_ok=True)
    if manifest is not None:
        (folder / "manifest.json").write_text(manifest if isinstance(manifest, str) else json.dumps(manifest), "utf-8")
    for rel, rows in (("chunks/chunks.jsonl", chunks), ("extracted-text/pages.jsonl", pages)):
        if rows is not None:
            p = folder / rel
            p.parent.mkdir(exist_ok=True)
            p.write_text(rows if isinstance(rows, str) else
                         "\n".join(json.dumps(r, ensure_ascii=False) for r in rows), "utf-8")
    if full is not None:
        (folder / "extracted-text").mkdir(exist_ok=True)
        (folder / "extracted-text/full-text.md").write_text(full, "utf-8")
    return folder


CHUNKS = [{"chunk_id": "a1", "page_start": 4, "page_end": 5, "section": "Gelatinous Cube", "tags": ["ooze"],
           "text": "The gelatinous cube engulfs creatures. Café naïve “quotes”.", "quality": "good"},
          {"chunk_id": "a2", "text": "Grappling rules for unwary heroes."}]


@pytest.fixture
def vault(tmp_path):
    v = Vault(tmp_path / "home" / "vault")
    yield v
    v.close()
