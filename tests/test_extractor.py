import json
import shutil
import time
from pathlib import Path

import pytest
from conftest import mixed_pdf, text_pdf, two_column_pdf

import pdf_extractor.extract as extract
from pdf_extractor.chunk import make_chunks
from pdf_extractor.extract import ExtractError
from pdf_extractor.jobs import FINISHED, JobQueue
from pdf_extractor.package import Options, build_package, rechunk
from refpkg import load


def build(pdf, out, **kw):
    r = build_package(pdf, out, Options(**kw))
    return r, load(Path(r["package"]))


def test_text_pdf_full_package(tmp_path):
    r, pkg = build(text_pdf(tmp_path / "Ashen Välley.pdf", title="The Ashen Valley"), tmp_path / "out")
    assert r["status"] == "complete" and pkg.ok and not pkg.needs_review
    assert set(pkg.files) == {"manifest", "full_text", "pages", "chunks", "report", "warnings"}
    assert pkg.meta["source_title"] == "The Ashen Valley" and pkg.meta["source_status"] == "Unknown"
    assert pkg.meta["source_filename"] == "Ashen Välley.pdf"
    assert "The Ashen Valley" not in pkg.pages[0]["text"]           # running header removed...
    assert pkg.pages[0]["removed"] == ["The Ashen Valley", "1"]     # ...but recorded
    for c in pkg.chunks:        # provenance: every line really is on a page the chunk claims
        for line in c["text"].split("\n"):
            assert any(line in pkg.pages[p - 1]["text"] for p in range(c["page_start"], c["page_end"] + 1))
    assert pkg.chunks[0]["section"].startswith("Chapter")


def test_placeholder_metadata_is_not_used(tmp_path):
    for n, junk in enumerate(("untitled", "Microsoft Word - draft7.doc")):
        _, pkg = build(text_pdf(tmp_path / f"Real Name {n}.pdf", 1, title=junk), tmp_path / "out")
        assert pkg.meta["source_title"] == f"Real Name {n}" and pkg.meta["source_author"] is None


def test_columns_and_stat_block(tmp_path):
    _, pkg = build(two_column_pdf(tmp_path / "m.pdf"), tmp_path / "out")
    lines = pkg.pages[0]["text"].split("\n")
    assert lines[0].startswith("Monsters of the Deep")
    assert [l[:3] for l in lines[1:]] == [f"L{i:02d}" for i in range(30)] + [f"R{i:02d}" for i in range(30)]
    assert "STR   DEX   CON   INT   WIS   CHA" in pkg.pages[1]["text"]
    assert "10 (+0)   11 (+1)" in pkg.pages[1]["text"]


@pytest.mark.skipif(not shutil.which("tesseract"), reason="OCR not installed")
def test_ocr_only_where_needed(tmp_path):
    r, pkg = build(mixed_pdf(tmp_path / "x.pdf"), tmp_path / "out")
    assert [p["method"] for p in pkg.pages] == ["text", "ocr", "none"]
    assert "silver crowns" in pkg.pages[1]["text"]
    assert pkg.meta["ocr_used"] and r["status"] == "complete"       # a blank page is not a failure


def test_scan_without_ocr_is_flagged(tmp_path, monkeypatch):
    monkeypatch.setattr(extract, "ocr_available", lambda: False)
    r, pkg = build(mixed_pdf(tmp_path / "x.pdf"), tmp_path / "out")
    assert r["status"] == "needs_review"
    assert any("Page 2" in w and "OCR" in w for w in pkg.warnings)


def test_bad_files_give_plain_errors_and_leave_nothing(tmp_path):
    bad = tmp_path / "bad.pdf"
    bad.write_bytes(b"%PDF-1.4 nonsense")
    with pytest.raises(ExtractError, match="damaged"):
        build_package(bad, tmp_path / "out", Options())
    from reportlab.lib.pdfencrypt import StandardEncryption
    from reportlab.pdfgen import canvas
    c = canvas.Canvas(str(tmp_path / "locked.pdf"), encrypt=StandardEncryption("secret"))
    c.drawString(9, 9, "x")
    c.save()
    with pytest.raises(ExtractError, match="password"):
        build_package(tmp_path / "locked.pdf", tmp_path / "out", Options())
    assert not list((tmp_path / "out").iterdir())


def test_rerun_never_overwrites(tmp_path):
    pdf = text_pdf(tmp_path / "a.pdf", 1)
    one, two = (build_package(pdf, tmp_path / "out", Options())["package"] for _ in range(2))
    assert two == one + "-2"


def test_chunk_failure_is_reported_and_repairable(tmp_path, monkeypatch):
    import pdf_extractor.package as package
    real = package.make_chunks

    def broken(pages, *a):
        if pages:
            raise RuntimeError("boom")
        return []
    monkeypatch.setattr(package, "make_chunks", broken)
    r, pkg = build(text_pdf(tmp_path / "a.pdf", 2), tmp_path / "out")
    assert r["status"] == "needs_review" and pkg.needs_review and pkg.pages
    monkeypatch.setattr(package, "make_chunks", real)
    assert rechunk(Path(r["package"]), 500, 50)["status"] == "complete"
    pkg = load(Path(r["package"]))
    assert pkg.chunks and not pkg.needs_review and not any("Chunking" in w for w in pkg.warnings)


def test_chunker_size_overlap_and_long_lines():
    pages = [{"page": 1, "text": "x" * 950 + "\n" + "\n".join(f"line {i}" for i in range(100))}, {"page": 2, "text": "end"}]
    out = make_chunks(pages, 300, 40)
    assert all(len(c["text"]) <= 300 for c in out)
    assert out[-1]["page_end"] == 2
    joined = "\n".join(c["text"] for c in out)
    assert joined.count("x") >= 950 and all(f"line {i}" in joined for i in range(100))
    with pytest.raises(ValueError):
        make_chunks([], 300, 200)


def test_sections_name_their_parent():
    pages = [{"page": 1, "text": "Monsters\nAboleth\nAboleth\nLarge\nActions\nTentacle\nTraits\nMucus\nAncient Red\nDragon\nHuge",
              "headings": ["Monsters", "Aboleth", "Actions", "Traits", "Ancient Red", "Dragon"],
              "heading_sizes": [20, 16, 13, 13, 16, 16]}]
    assert [c["section"] for c in make_chunks(pages)] == [
        "Monsters > Aboleth", "Aboleth > Actions", "Aboleth > Traits", "Monsters > Ancient Red Dragon"]
    pages[0].pop("heading_sizes")       # packages made before sizes were recorded
    assert make_chunks(pages)[1]["section"] == "Actions"


def wait(q, seconds=60):
    end = time.time() + seconds
    while q.busy or any(j.process for j in q.jobs.values()):
        assert time.time() < end, q.snapshot()
        time.sleep(0.05)


def submit(q, name, data):
    job_id, path = q.new_upload(name)
    path.write_bytes(data)
    return q.add(job_id, path, name, Options())


def test_batch_survives_bad_file_and_crash_and_keeps_working(tmp_path):
    good = text_pdf(tmp_path / "g.pdf", 2).read_bytes()
    q = JobQueue(tmp_path / "q")
    jobs = [submit(q, "one.pdf", good), submit(q, "bad.pdf", b"junk"), submit(q, "two.pdf", good)]
    wait(q)
    assert [j.state for j in jobs] == ["complete", "failed", "complete"]
    assert "damaged" in jobs[1].message
    # The queue must still be alive after a batch ends (the old app crashed here).
    again = submit(q, "later.pdf", good)
    wait(q)
    assert again.state == "complete"


def test_killed_worker_and_cancel(tmp_path):
    big = text_pdf(tmp_path / "big.pdf", 150).read_bytes()
    q = JobQueue(tmp_path / "q")
    a, b, c = (submit(q, f"{n}.pdf", big) for n in "abc")
    while not a.done:
        time.sleep(0.02)
    a.process.kill()            # like a crash inside a PDF library
    q.cancel(b.id)
    while not c.done:
        time.sleep(0.02)
    q.cancel(c.id)
    wait(q)
    assert (a.state, b.state, c.state) == ("failed", "cancelled", "cancelled")
    assert "unexpectedly" in a.message
    assert not list(q.packages.iterdir())
    q.retry(a.id)
    wait(q)
    assert a.state == "complete" and all(j["state"] in FINISHED for j in q.snapshot())
    json.dumps(q.snapshot())
