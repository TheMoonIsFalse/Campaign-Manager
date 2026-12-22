"""Starts Campaign Vault, and offers backup and restore without the browser."""
from __future__ import annotations

import argparse
import shutil
import sys
import tempfile
from pathlib import Path

from localweb import AlreadyRunning, InstanceLock, data_home, reuse_running, serve, setup_logging

from .db import VaultError

PORT = 8765


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="campaign-vault", description="Local-first campaign manager.")
    ap.add_argument("--home", type=Path, default=None, help="data folder (default: ~/CampaignTools)")
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--no-browser", action="store_true")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("backup", help="make a backup zip (close the app first)")
    r = sub.add_parser("restore", help="restore a backup into a NEW data folder")
    r.add_argument("zip", type=Path)
    r.add_argument("new_home", type=Path)
    args = ap.parse_args(argv)
    home = (args.home or data_home()).expanduser().resolve()
    try:
        if args.cmd == "restore":
            from .backup import restore_to
            info = restore_to(args.zip, args.new_home / "vault")
            print(f"Restored {info['counts']['campaigns']} campaign(s). Start it with: "
                  f"campaign-vault --home {args.new_home}")
            return 0
        try:
            lock = InstanceLock(home)
        except AlreadyRunning as e:
            if args.cmd == "backup":
                print("The app is running. Use its Backups page, or close it first.", file=sys.stderr)
                return 1
            return reuse_running(e, not args.no_browser)
        setup_logging(home / "logs")
        if args.cmd == "backup":
            from .backup import create_backup
            from .store import Vault
            print(create_backup(Vault(home / "vault"), home / "backups"))
            return 0
        from .web import create_app
        # Large uploads pass through here, not /tmp, which is often small or kept in memory.
        scratch = home / "tmp"
        shutil.rmtree(scratch, ignore_errors=True)
        scratch.mkdir(parents=True)
        tempfile.tempdir = str(scratch)
        app = create_app(home)
        return serve(app, lock, args.port, not args.no_browser, app.shutdown)
    except VaultError as e:
        print(e, file=sys.stderr)
        return 1
