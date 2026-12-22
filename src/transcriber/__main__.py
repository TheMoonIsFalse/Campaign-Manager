"""Worker process: JSON lines on stdout. Run by campaign_vault.recordings."""
from __future__ import annotations

import json
import os
import sys
import traceback
from pathlib import Path


def say(**msg):
    print(json.dumps(msg), flush=True)


def main() -> int:
    from .install import InstallError, install
    try:
        if sys.argv[1] == "install":
            last = None

            def progress(text):
                nonlocal last
                if text != last:
                    say(status=text)
                    last = text
            install(Path(sys.argv[2]), progress)
        else:
            os.nice(10)         # stay out of the way of whatever else the computer is doing
            from .engine import AudioError, transcribe
            try:
                if sys.argv[1] == "speakers":
                    from .speakers import find
                    find(Path(sys.argv[2]), Path(sys.argv[3]), Path(sys.argv[4]), int(sys.argv[5]) or None, say)
                else:
                    transcribe(Path(sys.argv[2]), Path(sys.argv[3]), float(sys.argv[4]), say)
            except AudioError as e:
                say(error=str(e))
                return 1
        say(finished=True)
        return 0
    except InstallError as e:
        say(error=str(e))
    except BrokenPipeError:
        pass
    except Exception as e:
        traceback.print_exc()
        say(error=f"Unexpected problem: {type(e).__name__}: {e}")
    return 1


raise SystemExit(main())
