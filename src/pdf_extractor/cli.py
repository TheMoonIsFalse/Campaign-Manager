"""Command line and standalone window for the PDF Extractor."""
from __future__ import annotations

import argparse
import json
import logging
import sys
import traceback
from pathlib import Path

from refpkg import LICENSE_STATUSES

from .chunk import DEFAULT_OVERLAP, DEFAULT_SIZE
from .extract import ExtractError
from .package import Options, build_package, rechunk


def worker(pdf: str, out: str) -> int:
    """Used by jobs.py: options arrive on stdin, JSON progress leaves on stdout."""
    def say(**msg):
        print(json.dumps(msg), flush=True)
    try:
        req = json.load(sys.stdin)
        result = build_package(Path(pdf), Path(out), Options(**req["options"]), req["name"],
                               lambda d, t: say(progress=[d, t]))
        say(result=result)
        return 0
    except (ExtractError, ValueError) as e:
        say(error=str(e))
    except MemoryError:
        say(error="The computer ran out of memory on this file.")
    except Exception as e:
        traceback.print_exc()
        say(error=f"Unexpected problem: {type(e).__name__}: {e}")
    return 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="pdf-extractor", description="Turn PDFs into reference packages.")
    sub = ap.add_subparsers(dest="cmd")
    gui = sub.add_parser("gui", help="open the extractor on its own (default)")
    gui.add_argument("--data", type=Path, default=None)
    gui.add_argument("--no-browser", action="store_true")
    ex = sub.add_parser("extract", help="extract PDFs from the command line")
    ex.add_argument("pdfs", nargs="+", type=Path)
    ex.add_argument("-o", "--out", type=Path, required=True)
    ex.add_argument("--no-ocr", action="store_true")
    ex.add_argument("--keep-unreadable", action="store_true", help="keep garbled text instead of skipping it")
    ex.add_argument("--language", default="eng")
    ex.add_argument("--license-status", choices=LICENSE_STATUSES, default="Unknown")
    ex.add_argument("--chunk-size", type=int, default=DEFAULT_SIZE)
    ex.add_argument("--overlap", type=int, default=DEFAULT_OVERLAP)
    rc = sub.add_parser("rechunk", help="rebuild the chunks of an existing package")
    rc.add_argument("package", type=Path)
    rc.add_argument("--chunk-size", type=int, default=DEFAULT_SIZE)
    rc.add_argument("--overlap", type=int, default=DEFAULT_OVERLAP)
    w = sub.add_parser("worker")
    w.add_argument("pdf")
    w.add_argument("out")
    args = ap.parse_args(argv)
    logging.getLogger("pdfminer").setLevel(logging.ERROR)

    if args.cmd == "worker":
        return worker(args.pdf, args.out)
    if args.cmd == "rechunk":
        try:
            print(rechunk(args.package, args.chunk_size, args.overlap))
            return 0
        except (ExtractError, ValueError) as e:
            print(e, file=sys.stderr)
            return 1
    if args.cmd == "extract":
        opts = Options(ocr=not args.no_ocr, skip_unreadable=not args.keep_unreadable, language=args.language, source_status=args.license_status,
                       chunk_size=args.chunk_size, overlap=args.overlap)
        failed = 0
        for pdf in args.pdfs:
            try:
                r = build_package(pdf, args.out, opts)
                print(f"{r['status']:<13}{pdf.name}: {r['pages']} pages, {r['chunks']} chunks -> {r['package']}")
            except Exception as e:
                failed += 1
                print(f"{'failed':<13}{pdf.name}: {e}")
        return 1 if failed else 0

    from .web import run_standalone
    return run_standalone(getattr(args, "data", None), not getattr(args, "no_browser", False))
