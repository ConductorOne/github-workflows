#!/usr/bin/env python3
"""Copy optional caller metadata as confined regular files, never following links."""
from pathlib import Path
import shutil
import stat
import sys

source, target = Path(sys.argv[1]), Path(sys.argv[2])
target.mkdir(exist_ok=False)
for name in ("docs/connector.mdx", "config_schema.json", "baton_capabilities.json"):
    current = source
    absent = False
    for component in Path(name).parts:
        current = current / component
        try:
            mode = current.lstat().st_mode
        except FileNotFoundError:
            absent = True
            break
        if stat.S_ISLNK(mode):
            raise ValueError("metadata links are forbidden")
        if current != source / name and not stat.S_ISDIR(mode):
            raise ValueError("metadata parent is not a directory")
    if absent:
        continue
    if not stat.S_ISREG(mode) or current.stat().st_size > 16 * 1024**2:
        raise ValueError("metadata must be a bounded regular file")
    destination = target / name
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(current, destination)
