"""Personal settings from a gitignored ``.env`` file.

Anything that identifies the person running the digest (who the reader is,
the launchd label) lives in ``.env`` at the project root, never in a tracked
file. ``.env.example`` documents every key. Config files refer to a value as
``${NAME}`` or ``${NAME:-default}``.

The file is read by the program itself rather than by a shell, because the
launchd job runs ``.venv/bin/digest`` with almost no environment.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from pathlib import Path

_LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$")
_PLACEHOLDER_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def parse_env(text: str) -> dict[str, str]:
    """``KEY=value`` lines; ``#`` comments, blank lines and ``export`` allowed.
    Values may be single- or double-quoted; unquoted values end at `` #``."""
    values: dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = _LINE_RE.match(line)
        if not match:
            continue
        key, value = match.groups()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        else:
            value = value.split(" #", 1)[0].strip()
        values[key] = value
    return values


def load_env(path: Path) -> dict[str, str]:
    """The ``.env`` values, with real environment variables taking precedence."""
    values = parse_env(path.read_text()) if path.is_file() else {}
    return {**values, **{k: v for k, v in os.environ.items() if k in values}}


def expand(text: str, env: Mapping[str, str]) -> str:
    """Replace ``${NAME}`` / ``${NAME:-default}``; an unset name with no default
    is left as it is, so a missing value is visible rather than silently empty."""

    def replace(match: re.Match) -> str:
        name, default = match.group(1), match.group(2)
        value = env.get(name) or os.environ.get(name)
        if value:
            return value
        return default if default is not None else match.group(0)

    return _PLACEHOLDER_RE.sub(replace, text)
