"""Printable documents. Player-facing builders read only names and player text
of records the DM ticked as visible, so DM fields cannot leak into them."""
from __future__ import annotations

import json
import re
import uuid
from pathlib import Path
from xml.sax.saxutils import escape

from .db import VaultError
from .entities import KINDS
from .store import Vault, _insert, now

TYPES = {
    "dm_packet": ("DM session packet", "session", False),
    "player_recap": ("Player recap", "session", True),
    "handout": ("Handout", "handout", True),
    "encounter": ("Encounter sheet", "encounter", False),
    "status": ("Campaign status page", None, False),
}

EXCERPT = 3000      # longest text shown for a related record


class Doc:
    def __init__(self, title, subtitle, player_safe):
        self.title, self.subtitle, self.player_safe = title, subtitle, player_safe
        self.blocks: list[tuple[str, str]] = []

    def h(self, text, level=2):
        self.blocks.append((f"h{level}", text))

    def p(self, text):
        self.blocks.append(("p", text))

    def section(self, heading, text, level=2):
        if text and text.strip():
            self.h(heading, level)
            self.p(text.strip())


def visible(v: Vault, cid: int, kind: str):
    """The only query player documents may use."""
    k = KINDS[kind]
    return v.all(f"SELECT id, name, player_text FROM {k.table} WHERE campaign_id=? AND player_visible=1 "
                 f"ORDER BY {k.order}", cid)


def build(v: Vault, cid: int, type_: str, rid: int | None = None) -> Doc:
    label, kind, safe = TYPES[type_]
    camp = v.campaign(cid)["name"]
    if kind and rid is None:
        raise VaultError(f"Choose which {KINDS[kind].label.lower()} to use.")
    if safe:
        rec = next((r for r in visible(v, cid, kind) if r["id"] == rid), None)
        if rec is None:
            v.record(cid, kind, rid)
            raise VaultError(f"This {KINDS[kind].label.lower()} is not marked as visible to players. "
                             "Edit it, tick 'Players may see this', then try again.")
        if not rec["player_text"].strip():
            raise VaultError(f"The '{KINDS[kind].player_label}' box is empty, so there is nothing to export.")
        doc = Doc(rec["name"], camp, True)
        doc.p(rec["player_text"])
        if type_ == "player_recap":
            for key in ("npc", "location", "faction", "thread", "item"):
                known = visible(v, cid, key)
                if known:
                    doc.h(f"Known {KINDS[key].plural if key == 'npc' else KINDS[key].plural.lower()}")
                    for r in known:
                        doc.h(r["name"], 3)
                        if r["player_text"].strip():
                            doc.p(r["player_text"])
        return doc
    if type_ == "status":
        return _status(v, cid, camp)
    rec = v.record(cid, kind, rid)
    doc = Doc(rec["name"], f"{camp}: {label}", False)
    if type_ == "encounter":
        _fields(v, cid, doc, "encounter", rec, 2)
        for r in v.links(cid, kind, rid):
            _full(v, cid, doc, r["kind"], r)
        return doc
    return _packet(v, cid, doc, rec)


def _packet(v, cid, doc, s):
    if s["date"]:
        doc.p(f"Date: {s['date']}")
    earlier = v.previous_session(cid, s)
    if earlier:
        doc.section(f"Last time: {earlier['name']}", earlier["recap"])
    doc.section("Hooks to pick up", s["hooks"] or (earlier["hooks"] if earlier else ""))
    for key, heading in (("prep", "Prep notes"), ("opening_scene", "Opening scene"), ("choices", "Likely player choices"),
                         ("secrets", "Secrets and reveals"), ("consequences", "Consequences"),
                         ("fallbacks", "Fallbacks")):
        doc.section(heading, s[key])
    linked = v.links(cid, "session", s["id"])
    for key, k in KINDS.items():
        group = [r for r in linked if r["kind"] == key]
        if group:
            doc.h(k.plural)
            for r in group:
                _full(v, cid, doc, key, r)
    open_threads = [t for t in v.records(cid, "thread") if t["status"] in ("Open", "Active")]
    if open_threads:
        doc.h("Open plot hooks")
        for t in open_threads:
            doc.p(f"{t['name']}: {t['next_beat'] or t['description'] or 'no notes yet'}")
    return doc


def _status(v, cid, camp):
    c = v.campaign(cid)
    doc = Doc(camp, "Campaign status", False)
    doc.p(" | ".join(filter(None, [c["status"], c["rules_system"], c["tone"]])))
    doc.section("Summary", c["summary"])
    doc.section("Active party", c["party"])
    for key, fields, keep in (
        ("threat", ("status", "goal", "next_move"), lambda r: r["status"] != "Defeated"),
        ("thread", ("status", "next_beat"), lambda r: r["status"] != "Resolved"),
        ("faction", ("goals", "current_moves"), lambda r: True),
        ("npc", ("role", "status", "last_seen", "attitude"), lambda r: r["status"] != "Dead"),
    ):
        rows = [r for r in v.records(cid, key) if keep(r)]
        if rows:
            doc.h(KINDS[key].plural)
            for r in rows:
                doc.p(f"{r['name']}: " + ("; ".join(r[f] for f in fields if r[f]) or "no notes yet"))
    latest = next((s for s in v.records(cid, "session") if s["next_prep"]), None)
    if latest:
        doc.section(f"Prep noted in {latest['name']}", latest["next_prep"])
    return doc


def _full(v, cid, doc, kind, rec):
    doc.h(rec["name"], 3)
    _fields(v, cid, doc, kind, rec, None)


def _fields(v, cid, doc, kind, rec, level):
    for f in KINDS[kind].fields:
        val = display(v, cid, f, rec[f.name])
        if not val or f.type == "number":
            continue
        if level:
            doc.section(f.label, val, level)
        else:
            if len(val) > EXCERPT:      # a linked 200-page note must not swallow the packet
                val = val[:EXCERPT].rsplit(" ", 1)[0] + " ... (shortened; the full text is in the app)"
            doc.p(f"{f.label}: {val}")
    if rec["player_text"] and not level:
        doc.p(f"{KINDS[kind].player_label}: {rec['player_text']}")


def display(v, cid, field, value) -> str:
    if value in (None, ""):
        return ""
    if field.type in ("location", "faction"):
        return v.record(cid, field.type, value)["name"]
    return str(value)


# --------------------------------------------------------------------- output
def to_markdown(doc: Doc) -> str:
    def safe(t):    # keep typed text from turning into raw HTML in a viewer
        return t.replace("<", "\\<")
    out = [f"# {safe(doc.title)}", f"*{safe(doc.subtitle)}*"]
    if not doc.player_safe:
        out.append("**DM ONLY**")
    for kind, text in doc.blocks:
        out.append({"h2": "## ", "h3": "### ", "p": ""}[kind] + safe(text))
    return "\n\n".join(out) + "\n"


def _fonts():
    """Use a system font that covers accents and most alphabets when there is one."""
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    for folder, regular, bold in (
        ("/usr/share/fonts/truetype/dejavu", "DejaVuSans.ttf", "DejaVuSans-Bold.ttf"),
        ("/usr/share/fonts/TTF", "DejaVuSans.ttf", "DejaVuSans-Bold.ttf"),
        ("/usr/share/fonts/dejavu-sans-fonts", "DejaVuSans.ttf", "DejaVuSans-Bold.ttf"),
        ("/usr/share/fonts/truetype/liberation", "LiberationSans-Regular.ttf", "LiberationSans-Bold.ttf"),
    ):
        a, b = Path(folder, regular), Path(folder, bold)
        if a.is_file() and b.is_file():
            pdfmetrics.registerFont(TTFont("Body", str(a)))
            pdfmetrics.registerFont(TTFont("BodyBold", str(b)))
            return "Body", "BodyBold"
    return "Helvetica", "Helvetica-Bold"


def to_pdf(doc: Doc, path: Path) -> None:
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import Paragraph, SimpleDocTemplate
    regular, bold = _fonts()
    body = ParagraphStyle("p", fontName=regular, fontSize=10.5, leading=14.5, spaceAfter=6)
    styles = {
        "title": ParagraphStyle("t", fontName=bold, fontSize=20, leading=25, spaceAfter=2),
        "sub": ParagraphStyle("s", parent=body, textColor="#555555", spaceAfter=10),
        "h2": ParagraphStyle("h2", fontName=bold, fontSize=14, leading=18, spaceBefore=10, spaceAfter=4, keepWithNext=1),
        "h3": ParagraphStyle("h3", fontName=bold, fontSize=11, leading=15, spaceBefore=6, spaceAfter=2, keepWithNext=1),
        "p": body,
    }

    def footer(canvas, d):
        canvas.saveState()
        canvas.setFont(regular, 8)
        canvas.drawString(54, 30, "" if doc.player_safe else "DM ONLY")
        canvas.drawRightString(letter[0] - 54, 30, f"Page {d.page}")
        canvas.restoreState()

    def clean(t):
        t = re.sub(r"[\x00-\x08\x0b-\x1f]", "", t)
        return escape(t).replace("\n", "<br/>")
    story = [Paragraph(clean(doc.title), styles["title"]), Paragraph(clean(doc.subtitle), styles["sub"])]
    for kind, text in doc.blocks:
        for part in re.split(r"\n{2,}", text) if kind == "p" else [text]:
            if part.strip():
                story.append(Paragraph(clean(part), styles[kind]))
    SimpleDocTemplate(str(path), pagesize=letter, leftMargin=54, rightMargin=54, topMargin=54, bottomMargin=54,
                      title=doc.title, author="").build(story, onFirstPage=footer, onLaterPages=footer)


def export(v: Vault, cid: int, type_: str, rid: int | None = None) -> int:
    doc = build(v, cid, type_, rid)
    stem = uuid.uuid4().hex
    folder = v.folder / "exports"
    files = folder / f"{stem}.md", folder / f"{stem}.pdf"
    try:
        files[0].write_text(to_markdown(doc), "utf-8")
        to_pdf(doc, files[1])
        with v.db:
            return _insert(v.db, "export_packets", {
                "campaign_id": cid, "type": type_, "title": doc.title, "player_safe": int(doc.player_safe),
                "sections": json.dumps([t for k, t in doc.blocks if k == "h2"], ensure_ascii=False),
                "output_path": stem, "created_at": now()})
    except BaseException:
        for f in files:
            f.unlink(missing_ok=True)
        raise


def packet(v: Vault, cid: int, pid: int) -> dict:
    p = v.one("SELECT * FROM export_packets WHERE campaign_id=? AND id=?", cid, pid)
    if not p:
        raise LookupError("export")
    return p


def delete_packet(v: Vault, cid: int, pid: int):
    p = packet(v, cid, pid)
    with v.db:
        v.db.execute("DELETE FROM export_packets WHERE id=?", (pid,))
    for ext in (".md", ".pdf"):
        (v.folder / "exports" / (p["output_path"] + ext)).unlink(missing_ok=True)
