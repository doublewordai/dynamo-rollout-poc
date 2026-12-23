#!/usr/bin/env python3
"""Emit path-free runtime provenance and compare its source binding."""

import argparse
import hashlib
import importlib.metadata
import json
import platform
import re
import subprocess
from pathlib import Path
from urllib.parse import unquote, urlparse


PACKAGES = ("ai-dynamo", "ai-dynamo-runtime", "vllm", "httpx", "PyYAML")
BOUND_PACKAGES = ("ai-dynamo", "ai-dynamo-runtime")


def distribution_record(name: str, expected_source: Path | None = None) -> dict:
    try:
        distribution = importlib.metadata.distribution(name)
    except importlib.metadata.PackageNotFoundError:
        return {"installed": False}

    try:
        direct_url = json.loads(distribution.read_text("direct_url.json") or "{}")
    except (json.JSONDecodeError, OSError):
        direct_url = {}
    editable = direct_url.get("dir_info", {}).get("editable") is True
    source_url = direct_url.get("url")
    parsed = urlparse(source_url) if isinstance(source_url, str) else None
    if parsed is None:
        install_origin = "index_or_image"
    elif parsed.scheme == "file":
        install_origin = "local"
    else:
        install_origin = "remote"

    source_tree_match = None
    if expected_source is not None and parsed is not None and parsed.scheme == "file":
        installed_from = Path(unquote(parsed.path)).resolve()
        expected = expected_source.resolve()
        source_tree_match = installed_from == expected or expected in installed_from.parents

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
        digest.update(hashlib.sha256(content).digest())
        file_count += 1

    return {
        "installed": True,
        "version": distribution.version,
        "editable": editable,
        "install_origin": install_origin,
        "source_tree_match": source_tree_match,
        "distribution_files_sha256": digest.hexdigest(),
        "hashed_files": file_count,
    }


def source_binding(
    packages: dict[str, dict],
    source_commit: str | None,
    build_manifest: Path | None,
) -> dict:
    missing = [name for name in BOUND_PACKAGES if not packages[name].get("installed")]
    if missing:
        return {"status": "mismatch", "method": "package_set", "missing": missing}

    matches = [packages[name].get("source_tree_match") for name in BOUND_PACKAGES]
    if all(match is True for match in matches):
        return {
            "status": "matched",
            "method": "local_source_tree",
            "trust": "local_install_reference",
        }
    if build_manifest is not None:
        try:
            value = json.loads(build_manifest.read_text())
        except (OSError, json.JSONDecodeError):
            return {"status": "mismatch", "method": "build_manifest"}
        expected_hashes = value.get("distribution_files_sha256", {})
        valid = (
            value.get("schema_version") == 1
            and value.get("manifest_kind") == "unsigned_build_manifest"
            and source_commit is not None
            and value.get("source_commit") == source_commit
            and all(
                expected_hashes.get(name)
                == packages[name].get("distribution_files_sha256")
                for name in BOUND_PACKAGES
            )
        )
        return {
            "status": "matched" if valid else "mismatch",
            "method": "build_manifest",
            "trust": "unsigned_build_manifest",
        }
    if any(match is False for match in matches):
        return {"status": "mismatch", "method": "local_source_tree"}
    return {"status": "unbound", "method": "none"}


def runtime_report(
    expected_source: Path | None = None,
    source_commit: str | None = None,
    build_manifest: Path | None = None,
) -> dict:
    packages = {
        name: distribution_record(name, expected_source) for name in PACKAGES
    }
    result = {
        "python_version": platform.python_version(),
        "packages": packages,
    }
    if expected_source is not None or build_manifest is not None:
        result["source_binding"] = source_binding(
            packages, source_commit, build_manifest
        )
    return result


def write_build_manifest(
    output: Path, source_commit: str, expected_source: Path
) -> dict:
    if not re.fullmatch(r"[0-9a-f]{40}", source_commit):
        raise ValueError("source commit must be a full lowercase SHA")
    actual_commit = subprocess.run(
        ["git", "-C", str(expected_source), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    if actual_commit != source_commit:
        raise ValueError("source commit does not match the manifest checkout")
    packages = {name: distribution_record(name) for name in BOUND_PACKAGES}
    missing = [name for name, value in packages.items() if not value.get("installed")]
    if missing:
        raise ValueError(
            f"cannot write manifest for missing distributions: {', '.join(missing)}"
        )
    value = {
        "schema_version": 1,
        "manifest_kind": "unsigned_build_manifest",
        "source_commit": source_commit,
        "distribution_files_sha256": {
            name: packages[name]["distribution_files_sha256"]
            for name in BOUND_PACKAGES
        },
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix(output.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")
    temporary.replace(output)
    return value


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--expected-source", type=Path)
    parser.add_argument("--source-commit")
    parser.add_argument("--build-manifest", type=Path)
    parser.add_argument("--write-build-manifest", type=Path)
    args = parser.parse_args()
    if args.write_build_manifest:
        if not args.source_commit or not args.expected_source:
            parser.error(
                "--write-build-manifest requires --source-commit and --expected-source"
            )
        result = write_build_manifest(
            args.write_build_manifest, args.source_commit, args.expected_source
        )
    else:
        result = runtime_report(
            expected_source=args.expected_source,
            source_commit=args.source_commit,
            build_manifest=args.build_manifest,
        )
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
