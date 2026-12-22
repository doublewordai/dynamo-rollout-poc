#!/usr/bin/env python3
"""Emit path-free runtime package provenance for the selected interpreter."""

import hashlib
import importlib.metadata
import json
import platform
from pathlib import Path


PACKAGES = ("ai-dynamo", "vllm", "httpx", "PyYAML")


def distribution_record(name: str) -> dict:
    try:
        distribution = importlib.metadata.distribution(name)
    except importlib.metadata.PackageNotFoundError:
        return {"installed": False}

    digest = hashlib.sha256()
    file_count = 0
    for item in sorted(distribution.files or [], key=str):
        path = Path(distribution.locate_file(item))
        if not path.is_file() or path.suffix in {".pyc", ".pyo"}:
            continue
        try:
            content = path.read_bytes()
        except OSError:
            continue
        digest.update(str(item).encode())
        digest.update(b"\0")
        digest.update(content)
        file_count += 1

    return {
        "installed": True,
        "version": distribution.version,
        "content_sha256": digest.hexdigest(),
        "hashed_files": file_count,
    }


def main() -> None:
    result = {
        "python_version": platform.python_version(),
        "packages": {name: distribution_record(name) for name in PACKAGES},
    }
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
