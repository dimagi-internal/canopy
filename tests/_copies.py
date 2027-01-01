"""A copy of a folder of this checkout that a test may change, also where the checkout is read-only."""
import os
import shutil
from pathlib import Path


def writable_copy(source: Path, to: Path, *leave_out: str) -> Path:
    shutil.copytree(source, to, ignore=shutil.ignore_patterns(*leave_out))
    for folder, _, files in os.walk(to):
        for path in (folder, *(os.path.join(folder, name) for name in files)):
            os.chmod(path, os.stat(path).st_mode | 0o200)
    return to
