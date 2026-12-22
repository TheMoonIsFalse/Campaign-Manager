"""Split page text into search-sized chunks that remember their pages."""
from __future__ import annotations

DEFAULT_SIZE = 1400
DEFAULT_OVERLAP = 150
QUALITY_RANK = {"good": 0, "partial": 1, "ocr": 2, "low": 3}


def make_chunks(pages: list[dict], size=DEFAULT_SIZE, overlap=DEFAULT_OVERLAP) -> list[dict]:
    if not 200 <= size <= 20_000:
        raise ValueError("Chunk size must be between 200 and 20000 characters.")
    if not 0 <= overlap <= size // 2:
        raise ValueError("Overlap must be between 0 and half the chunk size.")
    chunks: list[dict] = []
    buf: list[tuple[int | None, str, str]] = []     # (page, line, quality)
    section = None
    trail: list[tuple[float, str]] = []     # open headings, largest first
    after_heading = False
    fresh = False       # does buf hold anything beyond carried-over overlap?

    def length(items):
        return sum(len(t) + 1 for _, t, _ in items)

    def flush(carry: bool):
        nonlocal buf, fresh
        if fresh and buf:
            nums = [p for p, _, _ in buf if p is not None]
            chunks.append({
                "chunk_id": f"c{len(chunks) + 1:05d}",
                "page_start": min(nums) if nums else None,
                "page_end": max(nums) if nums else None,
                "section": section,
                "tags": [],
                "text": "\n".join(t for _, t, _ in buf),
                "quality": max((q for _, _, q in buf), key=lambda q: QUALITY_RANK.get(q, 3)),
            })
        tail: list = []
        if carry and overlap:
            for item in reversed(buf):
                if length(tail) + len(item[1]) + 1 > overlap:
                    break
                tail.insert(0, item)
        buf, fresh = tail, False

    for page in pages:
        names = page.get("headings") or []
        sizes = page.get("heading_sizes") or []
        headings = dict(zip(names, sizes if len(sizes) == len(names) else [0] * len(names)))
        quality = page.get("quality") or "good"
        for line in page["text"].split("\n"):
            line = line.rstrip()
            if not line.strip():
                continue
            if line in headings:
                # Consecutive heading lines (a wrapped title) stay together.
                if any(t not in headings for _, t, _ in buf):
                    flush(carry=False)
                name, size_ = " ".join(line.split()), headings[line]
                if after_heading and trail and abs(trail[-1][0] - size_) < 0.3:
                    above = trail.pop()[1]                  # a title that wrapped, or was printed twice
                    name = name if above == name else f"{above} {name}"
                while trail and trail[-1][0] < size_ + 0.3:
                    trail.pop()
                trail.append((size_, name))
                section = " > ".join(t for _, t in trail[-2:])      # 'Aboleth > Actions'
            after_heading = line in headings
            for piece in _pieces(line, size):
                if fresh and length(buf) + len(piece) > size:
                    flush(carry=True)
                buf.append((page["page"], piece, quality))
                fresh = True
    flush(carry=False)
    return chunks


def _pieces(line: str, size: int):
    while len(line) > size:
        cut = line.rfind(" ", size // 2, size)
        cut = cut if cut > 0 else size
        yield line[:cut]
        line = line[cut:].lstrip()
    if line:
        yield line
