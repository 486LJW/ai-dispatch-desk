"""Directory-name protection shared by individual jobs and waves."""

import os
from pathlib import Path


def is_protected(directory):
    names = {"protected"}
    for name in os.environ.get("DISPATCH_PROTECTED", "").split(os.pathsep):
        name = name.strip()
        if not name:
            continue
        if name in {".", ".."} or Path(name).name != name:
            raise ValueError("DISPATCH_PROTECTED expects directory names, not paths")
        names.add(os.path.normcase(name))
    return any(os.path.normcase(part) in names for part in Path(directory).resolve().parts)
