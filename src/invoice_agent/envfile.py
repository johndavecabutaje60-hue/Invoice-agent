"""Save QuickBooks and Gmail connection values into .env (user decisions 2026-12-19).

Only the keys in WRITABLE_KEYS can be written; every other line of .env is left exactly as
it was. The file is replaced atomically so a crash can't leave it half-written.
"""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path

WRITABLE_KEYS = frozenset({"QBO_REFRESH_TOKEN", "QBO_REALM_ID", "GMAIL_REFRESH_TOKEN"})


def set_env_value(path: Path, key: str, value: str) -> None:
    if key not in WRITABLE_KEYS:
        raise ValueError(f"The agent may not write {key} to .env")
    if "\n" in value or "\r" in value:
        raise ValueError("Value must be a single line")
    lines = path.read_text("utf-8").splitlines() if path.exists() else []
    pattern = re.compile(rf"^\s*{re.escape(key)}\s*=")
    new_line = f"{key}={value}"
    for i, line in enumerate(lines):
        if pattern.match(line):
            lines[i] = new_line
            break
    else:
        lines.append(new_line)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".env.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(lines) + "\n")
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    os.environ[key] = value  # keep this process in step with the file
