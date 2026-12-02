#!/usr/bin/env python3
"""Assemble the Virginia watcher Discloud package (zip) from the
repo tree: the service's own files at the root plus the bot's src/
tree the watcher modules import. Run from anywhere:

    python3 services/virginia-watcher/build_package.py

Writes virginia-watcher.zip beside this script. The zip is what
gets uploaded (new app) or committed (updates) — to the watcher
app's own ID only, never the bot's.
"""

from __future__ import annotations

import zipfile
from pathlib import Path

SERVICE = Path(__file__).resolve().parent
REPO = SERVICE.parent.parent
OUT = SERVICE / "virginia-watcher.zip"
ROOT_FILES = ("main.py", "watcher_main.py", "requirements.txt",
              "discloud.config")


def main() -> None:
    with zipfile.ZipFile(OUT, "w", zipfile.ZIP_DEFLATED) as z:
        for name in ROOT_FILES:
            z.write(SERVICE / name, name)
        for path in sorted((REPO / "src").rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts:
                z.write(path, str(path.relative_to(REPO)))
    print(f"wrote {OUT} ({OUT.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
