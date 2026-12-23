"""Canonical, path-free values for publishable harness evidence."""

import hashlib
import ipaddress
import re
from pathlib import Path, PureWindowsPath
from urllib.parse import urlparse

SAFE_MODEL_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9][A-Za-z0-9._-]*)?$")
SAFE_LABEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._ +(),\[\]/:-]*$")
POSIX_ABSOLUTE = re.compile(r"(?<![A-Za-z0-9._/:-])/(?!/)")
WINDOWS_ABSOLUTE = re.compile(r"(?<![A-Za-z0-9._-])(?:[A-Za-z]:[\\/]|\\\\)")
FQDN = re.compile(
    r"(?<![A-Za-z0-9-])(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+"
    r"[A-Za-z]{2,63}(?![A-Za-z0-9-])"
)
CANONICAL_LOCAL_REFERENCE = re.compile(
    r"^<(?:model|weights)>/[A-Za-z0-9][A-Za-z0-9._-]*$"
)
CANONICAL_LOCAL_PREFIXES = ("<model>", "<weights>")


def _safe_basename(value: str) -> str:
    parsed = urlparse(value)
    if "\\" in value or re.match(r"^[A-Za-z]:", value):
        name = PureWindowsPath(re.sub(r"\\+", r"\\", value)).name
    elif parsed.scheme and parsed.path:
        name = Path(parsed.path).name
    else:
        name = Path(value).name
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-.")
    return cleaned or "redacted"


def canonical_model(value: object) -> str:
    text = str(value or "unknown")
    parts = text.split("/")
    if (
        SAFE_MODEL_ID.fullmatch(text)
        and not FQDN.fullmatch(text)
        and not _contains_ip(text)
        and all(part not in {".", ".."} for part in parts)
    ):
        return text
    if FQDN.fullmatch(text) or _contains_ip(text):
        return "<model>/redacted"
    return f"<model>/{_safe_basename(text)}"


def canonical_weights(value: object) -> str | None:
    if not value:
        return None
    return f"<weights>/{_safe_basename(str(value))}"


def _contains_ip(text: str) -> bool:
    for token in re.split(r"[\s,;(){}]+", text):
        candidate = token.strip("[]<>'\"")
        if not candidate:
            continue
        if candidate.count(":") == 1 and candidate.rsplit(":", 1)[1].isdigit():
            candidate = candidate.rsplit(":", 1)[0]
        try:
            ipaddress.ip_address(candidate)
            return True
        except ValueError:
            try:
                hostname = urlparse(f"//{token}").hostname
                if hostname is not None:
                    ipaddress.ip_address(hostname)
                    return True
            except ValueError:
                pass
    return False


def assert_no_host_detail(value: object, field: str) -> str:
    text = str(value)
    parsed = urlparse(text)
    if (
        POSIX_ABSOLUTE.search(text)
        or WINDOWS_ABSOLUTE.search(text)
        or _contains_ip(text)
        or FQDN.search(text)
        or (parsed.scheme and parsed.hostname)
    ):
        raise ValueError(f"{field} contains disallowed host detail")
    if not SAFE_LABEL.fullmatch(text):
        raise ValueError(f"{field} contains unsupported characters")
    return text


def canonical_command(
    *,
    mode: object,
    case: object,
    model: object,
    candidate_parser: object,
    hardware: object,
    candidate_weights: object = None,
    candidate_hf_overrides: object = None,
) -> list[str]:
    command = [
        "python3",
        "harness/run_case.py",
        "--mode",
        assert_no_host_detail(mode, "mode"),
        "--case",
        assert_no_host_detail(case, "case"),
        "--model",
        canonical_model(model),
        "--candidate-parser",
        assert_no_host_detail(candidate_parser, "candidate_parser"),
        "--hardware",
        assert_no_host_detail(hardware, "hardware"),
    ]
    weights = canonical_weights(candidate_weights)
    if weights:
        command.extend(["--candidate-weights", weights])
    if candidate_hf_overrides:
        digest = hashlib.sha256(str(candidate_hf_overrides).encode()).hexdigest()
        command.extend(["--candidate-hf-overrides-sha256", digest])
    return command


def assert_document_sanitized(value: object) -> None:
    """Defense-in-depth after canonical field construction."""
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            pending.extend(item.values())
        elif isinstance(item, (list, tuple)):
            pending.extend(item)
        elif isinstance(item, str):
            if CANONICAL_LOCAL_REFERENCE.fullmatch(item):
                continue
            if item.startswith(CANONICAL_LOCAL_PREFIXES) or (
                POSIX_ABSOLUTE.search(item)
                or WINDOWS_ABSOLUTE.search(item)
                or _contains_ip(item)
                or FQDN.fullmatch(item)
                or (urlparse(item).scheme and urlparse(item).hostname)
            ):
                raise ValueError("evidence contains disallowed host detail")
