"""Read-only implementation of the home_service health snapshot v1 contract."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import stat
import unicodedata
import urllib.parse
from datetime import UTC, datetime, timedelta
from pathlib import Path

# Keep wire validation and text protection compatible with home_service PR #53.
TTL = timedelta(days=7)
MAX_FILE_BYTES = 64 * 1024
MAX_REPORT_CHARS = 12_000
MAX_SUMMARY_CHARS = 3_500
SNAPSHOT_ID = re.compile(r"[0-9a-f]{32}")


ADVISORIES = {
    "review_evidence": "점검 근거 확인",
    "check_soon": "빠른 확인 권장",
}
UNCERTAINTY = {"low": "낮음", "medium": "중간", "high": "높음"}
DETAIL_FIELDS = ("evidence", "causes", "recommendations", "caveats")
COMMANDS = frozenset(
    {
        "df -h /",
        "df -h /mnt/app_data",
        "systemctl is-active docker",
        "systemctl is-active tailscaled",
        "systemctl is-active ai-gateway",
    }
)
# Single-line prose without path, shell, link, markup, or control delimiters.
PROSE = re.compile(r"[\w .,!?():%+·–-]{1,240}")


OMITTED = "[OMITTED: unsafe or unstructured output]"
REDACTED = "[REDACTED]"
SENSITIVE = (
    r"(?:[\w.-]*(?:token|secret|password|passwd|key|chat[_-]?id|user[_-]?id)"
    r"[\w.-]*|key|authorization|credential)"
)


def _protect(text: str) -> str:
    # Strip complete URL spans while encoded delimiters are still part of them.
    # Repeat at every decoding layer so encoded URLs cannot bypass protection.
    for _ in range(8):
        text = re.sub(
            r'https?://[^\s<>\x00-\x20"\']+', "[URL OMITTED]", text, flags=re.IGNORECASE
        )
        # Outside a recognizable URL, decoding these bytes would destroy the
        # original span boundaries. Omit the block instead of guessing them.
        if re.search(
            r"%(?:0[0-9a-f]|1[0-9a-f]|20|22|27|3c|3e|7f)", text, re.IGNORECASE
        ):
            return OMITTED
        decoded = urllib.parse.unquote(text)
        if decoded == text:
            break
        text = decoded
    else:
        return OMITTED
    if re.search(
        r"-----\s*(?:BEGIN|END)\b|(?:^|\n)(?:export\s+)?[A-Z_][A-Z0-9_]*=", text
    ):
        return OMITTED  # PEM and environment dumps are never useful diagnostic prose.
    for name, value in os.environ.items():
        if value and re.fullmatch(SENSITIVE, name, re.IGNORECASE):
            text = text.replace(value, REDACTED)
    text = re.sub(r"\b\d{5,}:[A-Za-z0-9_-]{20,}\b", REDACTED, text)
    text = re.sub(
        r'\b(?:Bearer|Basic)\s+[^\s,"\'}]+', REDACTED, text, flags=re.IGNORECASE
    )
    if re.search(
        rf"(?i)[\"']?\b{SENSITIVE}\b[\"']?\s*[:=]\s*(?!\[REDACTED\])[{{\[]", text
    ):
        return OMITTED  # Nested/ambiguous credential structures.
    if re.search(rf"(?im)^\s*{SENSITIVE}\s*[:=][ \t]*$", text):
        return OMITTED
    if re.search(rf"(?i)\b{SENSITIVE}\b[\"']?\s*[:=]", text) and re.search(
        r"\n[ \t]+\S", text
    ):
        return OMITTED
    # Quoted strings (including multiline values), JSON, and unquoted assignments.
    pattern = (
        rf"""(?i)(["']?\b{SENSITIVE}\b["']?\s*[:=]\s*)"""
        r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\n]+)"""
    )
    text = re.sub(pattern, lambda m: m[1] + REDACTED, text)
    # Ambiguous multiline/header syntax: discard rather than guessing value extent.
    if re.search(rf"(?im)^\s*{SENSITIVE}\s*[:=]\s*$", text):
        return OMITTED
    text = re.sub(
        r"(?im)\bauthorization\s*:\s*[^\n]+", "Authorization: " + REDACTED, text
    )
    if any(ord(c) < 32 and c not in "\n\t\r" for c in text):
        return OMITTED
    return text


def load_json(text: str | bytes) -> object:
    def unique_object(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("Duplicate JSON member")
        return result

    return json.loads(text, object_pairs_hook=unique_object)


def validate_detail(value: object) -> dict:
    keys = {
        "schema_version",
        "advisory",
        "uncertainty",
        "verification_commands",
        *DETAIL_FIELDS,
    }
    if not isinstance(value, dict) or value.keys() != keys:
        raise ValueError("Invalid triage shape")
    version = value["schema_version"]
    if type(version) is not int or version != 1:
        raise ValueError("Unsupported triage version")
    for key, options in (("advisory", ADVISORIES), ("uncertainty", UNCERTAINTY)):
        if not isinstance(value[key], str) or value[key] not in options:
            raise ValueError("Invalid triage classification")
    for key in (*DETAIL_FIELDS, "verification_commands"):
        items = value[key]
        if not isinstance(items, list) or len(items) > 4:
            raise ValueError("Invalid triage list")
        for item in items:
            if not isinstance(item, str) or len(item) > 240 or _protect(item) != item:
                raise ValueError("Unsafe triage text")
            if key == "verification_commands":
                if item not in COMMANDS:
                    raise ValueError("Unapproved verification command")
            elif (
                not PROSE.fullmatch(item)
                or item != item.strip()
                or re.search(r"\d{6,}", item)
                or any(command in item for command in COMMANDS)
            ):
                raise ValueError("Unsupported triage prose")
    return value


def _contains_git_metadata(fd: int, search_flags: int) -> bool:
    try:
        marker = os.stat(".git", dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(marker.st_mode):
        return True
    git_fd = os.open(".git", search_flags, dir_fd=fd)
    try:
        os.stat("HEAD", dir_fd=git_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    finally:
        os.close(git_fd)
    return True


def _open_directory(path: str, writer_uid: int) -> int:
    directory = Path(path)
    if directory.anchor != "/" or len(directory.parts) < 3 or ".." in directory.parts:
        raise ValueError("Invalid snapshot directory")
    search_flags = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", search_flags)
    try:
        for component in directory.parts[1:]:
            next_fd = os.open(component, search_flags, dir_fd=fd)
            os.close(fd)
            fd = next_fd
            info = os.fstat(fd)
            root_sticky = info.st_uid == 0 and info.st_mode & stat.S_ISVTX
            if info.st_uid not in {0, writer_uid} or (
                info.st_mode & 0o022 and not root_sticky
            ):
                raise ValueError("Snapshot directory needs protected ancestors")
            if _contains_git_metadata(fd, search_flags):
                raise ValueError("Snapshot directory must be outside git")
        if info.st_uid != writer_uid or stat.S_IMODE(info.st_mode) != 0o2750:
            raise ValueError("Invalid snapshot directory permissions")
    except BaseException:
        os.close(fd)
        raise
    return fd


def valid_recipient_id(value: str) -> bool:
    return bool(re.fullmatch(r"[1-9][0-9]{0,15}", value) and int(value) < 2**52)


def _utc_value(value: object) -> datetime:
    timestamp = r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z"
    if not isinstance(value, str) or not re.fullmatch(timestamp, value):
        raise ValueError("Invalid snapshot timestamp")
    return datetime.fromisoformat(value)


def _protected_text(value: object, limit: int) -> None:
    if (
        not isinstance(value, str)
        or not 0 < len(value) <= limit
        or value == OMITTED
        or _protect(value) != value
        or any(
            unicodedata.category(c) in {"Cc", "Cf", "Cs"} and c != "\n" for c in value
        )
    ):
        raise ValueError("Invalid protected snapshot text")


def _validate_snapshot(
    value: object, snapshot_id: str, binding: str, now: datetime
) -> dict:
    keys = {
        "schema_version",
        "id",
        "created_at",
        "expires_at",
        "recipient_binding",
        "summary",
        "analysis",
        "report",
    }
    if not isinstance(value, dict) or value.keys() != keys:
        raise ValueError("Invalid snapshot shape")
    version = value["schema_version"]
    if type(version) is not int or version != 1 or value["id"] != snapshot_id:
        raise ValueError("Unknown snapshot version or ID")
    recipient = value["recipient_binding"]
    if (
        not isinstance(recipient, str)
        or not re.fullmatch(r"[0-9a-f]{64}", recipient)
        or not hmac.compare_digest(recipient, binding)
    ):
        raise ValueError("Unauthorized snapshot recipient")
    created, expires = _utc_value(value["created_at"]), _utc_value(value["expires_at"])
    if expires - created != TTL or not created <= now < expires:
        raise ValueError("Snapshot expired or timestamps invalid")
    _protected_text(value["summary"], MAX_SUMMARY_CHARS)
    _protected_text(value["report"], MAX_REPORT_CHARS)
    if value["analysis"] is not None:
        validate_detail(value["analysis"])
    return value


def _owned_file(info: os.stat_result, directory: os.stat_result) -> bool:
    return (
        stat.S_ISREG(info.st_mode)
        and info.st_uid == directory.st_uid
        and info.st_gid == directory.st_gid
        and info.st_nlink == 1
        and stat.S_IMODE(info.st_mode) == 0o640
    )


def read_snapshot(
    path: str, snapshot_id: str, *, writer_uid: int, recipient_id: int
) -> dict:
    """Read the exact snapshot after the callback's private recipient is verified."""
    if not isinstance(snapshot_id, str) or not SNAPSHOT_ID.fullmatch(snapshot_id):
        raise ValueError("Invalid snapshot ID")
    binding = hashlib.sha256(
        f"health:v1:{snapshot_id}:{recipient_id}:{recipient_id}".encode("ascii")
    ).hexdigest()
    fd = _open_directory(path, writer_uid)
    try:
        name = f"{snapshot_id}.json"
        directory = os.fstat(fd)
        if not _owned_file(os.stat(name, dir_fd=fd, follow_symlinks=False), directory):
            raise ValueError("Invalid snapshot file")
        read_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        file_fd = os.open(name, read_flags, dir_fd=fd)
        try:
            info = os.fstat(file_fd)
            if (
                not _owned_file(info, directory)
                or not 0 < info.st_size <= MAX_FILE_BYTES
            ):
                raise ValueError("Invalid snapshot file")
            with os.fdopen(file_fd, "rb", closefd=False) as stream:
                data = stream.read(MAX_FILE_BYTES + 1)
        finally:
            os.close(file_fd)
    finally:
        os.close(fd)
    if len(data) != info.st_size:
        raise ValueError("Incomplete snapshot")
    try:
        value = load_json(data.decode("utf-8"))
    except RecursionError as exc:
        raise ValueError("Invalid snapshot JSON nesting") from exc
    return _validate_snapshot(value, snapshot_id, binding, datetime.now(UTC))
