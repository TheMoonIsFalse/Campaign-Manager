"""Download the speech engine and model, only when the user asks for it."""
from __future__ import annotations

import hashlib
import http.client
import importlib.util
import os
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.request
from pathlib import Path

PACKAGES = ["sherpa-onnx>=2.0.4,<3", "av>=15", "numpy>=2,<3"]
BASE = "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/"
MODEL = "sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8"
DOWNLOADS = {   # name: (sha256, size)
    "silero_vad.onnx": ("9e2449e1087496d8d4caba907f23e0bd3f78d91fa552479bb9c23ac09cbb1fd6", 643854),
    f"{MODEL}.tar.bz2": ("a2bc508667e1016024d4a335627c1f3d866a0b9e70a2279fed299b18e756e3d1", 488251891),
}
MODEL_FILES = ["encoder.int8.onnx", "decoder.int8.onnx", "joiner.int8.onnx", "tokens.txt", "README.md"]
DOWNLOAD_MB = 540
DISK_MB = 1500


class InstallError(Exception):
    pass


def ready(folder: Path) -> bool:
    importlib.invalidate_caches()       # it may have been installed a moment ago
    return (folder / "ready").is_file() and all(importlib.util.find_spec(m) for m in ("sherpa_onnx", "av", "numpy"))


def _hash(path: Path) -> str:
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest() if hasattr(hashlib, "file_digest") else \
            hashlib.sha256(f.read()).hexdigest()


def fetch(url: str, dest: Path, digest: str, size: int, progress, pause=3) -> None:
    """Download with retries. A dropped connection continues where it stopped, also in a later try."""
    done = dest.stat().st_size if dest.exists() else 0
    failures, problem = 0, None
    while done < size:
        before = done
        try:
            req = urllib.request.Request(url, headers={"Range": f"bytes={done}-"} if done else {})
            with urllib.request.urlopen(req, timeout=60) as r:
                if done and getattr(r, "status", None) != 206:      # the server started again from the top
                    done = 0
                with open(dest, "ab" if done else "wb") as out:
                    while done < size and (block := r.read(1 << 20)):
                        out.write(block)
                        done += len(block)
                        progress(min(done, size))
        except (OSError, http.client.HTTPException) as e:
            problem = e
        failures = 0 if done > before else failures + 1
        if failures >= 5:
            raise InstallError(f"The download failed ({problem or 'the connection closed early'}). "
                               "Check your internet connection and try again. It continues where it stopped.")
        if done < size:
            time.sleep(pause)
    if done != size or _hash(dest) != digest:
        dest.unlink()
        raise InstallError("The downloaded file was not the expected one, so it was thrown away.")


def install(folder: Path, say=lambda text: None) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(folder).free < DISK_MB * 1024**2:
        raise InstallError(f"About {DISK_MB / 1000:.1f} GB of free disk space is needed.")
    say("Installing the speech engine")
    r = subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check",
                        "--only-binary", ":all:", *PACKAGES], capture_output=True, text=True)
    if r.returncode:
        raise InstallError("The speech engine could not be installed: " + (r.stderr.strip().splitlines() or ["unknown error"])[-1])
    total, before = sum(s for _, s in DOWNLOADS.values()), 0
    work = folder / "download"
    work.mkdir(exist_ok=True)
    try:
        for name, (digest, size) in DOWNLOADS.items():
            fetch(BASE + name, work / name, digest, size,
                  lambda d, b=before: say(f"Downloading the speech model: {100 * (b + d) // total}%"))
            before += size
        say("Unpacking")
        with tarfile.open(work / f"{MODEL}.tar.bz2") as tar:
            for name in MODEL_FILES:        # only the named files, never whatever the archive says
                with tar.extractfile(f"{MODEL}/{name}") as src, open(work / name, "wb") as out:
                    shutil.copyfileobj(src, out)
        for name in ["silero_vad.onnx", *MODEL_FILES]:
            os.replace(work / name, folder / name)
        (folder / "ready").write_text(MODEL + "\n")
    except (OSError, tarfile.TarError, KeyError) as e:
        raise InstallError(f"The speech model could not be unpacked ({e}).") from e
    shutil.rmtree(work, ignore_errors=True)
