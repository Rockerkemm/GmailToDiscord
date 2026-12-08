"""Small helpers for reading and atomically writing JSON files in the data folder."""

import json
import logging
import os
import tempfile
from typing import Any

log = logging.getLogger(__name__)


def read_json(path: str, default: Any) -> Any:
    """Return the parsed contents of ``path``, or ``default`` if it is missing or unreadable."""
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except (OSError, ValueError) as e:
        log.warning("Could not read %s (%s); using defaults", path, e)
        return default


def write_json(path: str, data: Any) -> None:
    """Write ``data`` to ``path`` atomically.

    The data goes to a temporary file in the same folder, which then replaces the target,
    so a crash or kill mid-write never leaves a half-written file behind.
    """
    folder = os.path.dirname(path) or "."
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
