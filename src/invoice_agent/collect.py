"""Collect invoice files: from a local folder, or from one Gmail label into that folder.

Gmail collection only downloads attachments. It never calls Claude: `run` processes the
inbox afterwards, as for any other file. Everything about an email is untrusted data: file
names are cleaned before use, and a file is kept only if its content really is a PDF or image.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

MEDIA_TYPES = {
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}


def list_inbox(folder: Path) -> tuple[list[Path], list[Path]]:
    """Return (supported files, skipped files), sorted by name for a repeatable order."""
    if not folder.is_dir():
        raise FileNotFoundError(f"Input folder not found: {folder}")
    files = sorted((p for p in folder.iterdir() if p.is_file()), key=lambda p: p.name.lower())
    supported = [p for p in files if p.suffix.lower() in MEDIA_TYPES]
    skipped = [p for p in files if p.suffix.lower() not in MEDIA_TYPES]
    return supported, skipped


def media_type(path: Path) -> str:
    try:
        return MEDIA_TYPES[path.suffix.lower()]
    except KeyError:
        raise ValueError(f"Unsupported file type: {path.name}") from None


def sha256_of(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# -- Gmail --------------------------------------------------------------------------------

MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024
DEFAULT_FETCH_LIMIT = 50  # new emails per fetch; older ones are picked up next time


def content_matches_type(suffix: str, data: bytes) -> bool:
    """True if the bytes really are the kind of file the name says."""
    suffix = suffix.lower()
    if suffix == ".pdf":
        return data.startswith(b"%PDF-")
    if suffix == ".png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if suffix in (".jpg", ".jpeg"):
        return data.startswith(b"\xff\xd8\xff")
    if suffix == ".gif":
        return data.startswith((b"GIF87a", b"GIF89a"))
    if suffix == ".webp":
        return data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    return False


@dataclass(frozen=True)
class Attachment:
    part_id: str
    filename: str
    mime_type: str
    size: int
    attachment_id: str | None
    inline_data: str | None  # small attachments come inside the email itself
    disposition: str


def find_attachments(payload: dict[str, Any]) -> list[Attachment]:
    """Every part of an email that carries a named file, at any depth."""
    found: list[Attachment] = []

    def walk(part: dict[str, Any]) -> None:
        if part.get("filename"):
            headers = {
                h.get("name", "").lower(): h.get("value", "") for h in part.get("headers", [])
            }
            body = part.get("body", {})
            found.append(
                Attachment(
                    part_id=str(part.get("partId", "")),
                    filename=part["filename"],
                    mime_type=part.get("mimeType", ""),
                    size=int(body.get("size", 0)),
                    attachment_id=body.get("attachmentId"),
                    inline_data=body.get("data"),
                    disposition=headers.get("content-disposition", "").strip().lower(),
                )
            )
        for child in part.get("parts", []) or []:
            walk(child)

    walk(payload)
    return found


_UNSAFE = re.compile(r"[^A-Za-z0-9._ -]+")


def safe_filename(message_id: str, part_id: str, filename: str) -> str:
    """A file name that can't escape the inbox, and is the same every time for this part."""
    base = re.split(r"[\\/]", filename)[-1]
    stem, dot, ext = base.rpartition(".")
    if not dot:
        stem, ext = base, ""
    stem = _UNSAFE.sub("_", stem).strip(" ._") or "attachment"
    ext = ("." + _UNSAFE.sub("", ext).lower()) if ext else ""
    ids = _UNSAFE.sub("_", f"{message_id}-{part_id}")
    return f"gmail-{ids}-{stem[:80]}{ext}"


def _skip_reason(att: Attachment) -> str | None:
    suffix = Path(att.filename).suffix.lower()
    if suffix not in MEDIA_TYPES:
        return "not a PDF or image"
    if att.mime_type.startswith("image/") and att.disposition.startswith("inline"):
        return "picture inside the email text (e.g. a logo)"
    if att.size > MAX_ATTACHMENT_BYTES:
        return f"larger than {MAX_ATTACHMENT_BYTES // (1024 * 1024)} MB"
    if att.attachment_id is None and att.inline_data is None:
        return "no file content"
    return None


class SeenEmails:
    """Ids of emails already fetched, so each is downloaded once. Stores ids only."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.ids: set[str] = set()
        if path.exists():
            self.ids = set(json.loads(path.read_text("utf-8")).get("message_ids", []))

    def __contains__(self, message_id: str) -> bool:
        return message_id in self.ids

    def add(self, message_id: str) -> None:
        self.ids.add(message_id)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        _write_atomic(
            self.path,
            json.dumps({"message_ids": sorted(self.ids)}, indent=1).encode("utf-8"),
        )


def _write_atomic(path: Path, data: bytes) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


class GmailReader(Protocol):
    def label_id(self, name: str) -> str: ...
    def message_ids(self, label_id: str) -> Any: ...
    def message(self, message_id: str) -> dict[str, Any]: ...
    def attachment(self, message_id: str, attachment_id: str) -> bytes: ...


@dataclass
class FetchReport:
    new_emails: int = 0
    saved: list[str] = field(default_factory=list)
    duplicates: list[str] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)  # (file name, reason)
    no_files: int = 0  # new emails with no PDF or image attached
    failed: list[tuple[str, str]] = field(default_factory=list)  # (email id, reason)
    more_waiting: bool = False


def fetch_from_gmail(
    gmail: GmailReader,
    label: str,
    inbox: Path,
    seen: SeenEmails,
    limit: int = DEFAULT_FETCH_LIMIT,
) -> FetchReport:
    """Save PDF and image attachments from new emails under `label` into `inbox`."""
    import httpx

    from invoice_agent.gmail import GmailError, decode_base64url

    inbox.mkdir(parents=True, exist_ok=True)
    known = {sha256_of(p.read_bytes()) for p in inbox.iterdir() if p.is_file()}
    report = FetchReport()
    label_id = gmail.label_id(label)

    for message_id in gmail.message_ids(label_id):
        if message_id in seen:
            continue
        if report.new_emails >= limit:
            report.more_waiting = True
            break
        report.new_emails += 1
        try:
            wanted = []
            for att in find_attachments(gmail.message(message_id).get("payload", {})):
                reason = _skip_reason(att)
                if reason:
                    report.skipped.append((att.filename, reason))
                else:
                    wanted.append(att)
            if not wanted:
                report.no_files += 1
            for att in wanted:
                data = (
                    decode_base64url(att.inline_data)
                    if att.inline_data is not None
                    else gmail.attachment(message_id, att.attachment_id or "")
                )
                suffix = Path(att.filename).suffix
                if len(data) > MAX_ATTACHMENT_BYTES:
                    report.skipped.append((att.filename, "larger than 20 MB"))
                    continue
                if not content_matches_type(suffix, data):
                    report.skipped.append((att.filename, f"content isn't really a {suffix} file"))
                    continue
                digest = sha256_of(data)
                if digest in known:
                    report.duplicates.append(att.filename)
                    continue
                name = safe_filename(message_id, att.part_id, att.filename)
                _write_atomic(inbox / name, data)
                known.add(digest)
                report.saved.append(name)
        except (GmailError, httpx.HTTPError) as e:
            report.failed.append((message_id, str(e)))
            continue  # not marked as seen, so it's tried again next time
        seen.add(message_id)
    return report
