"""Loader and sanitizer for plain-text memory.txt business context."""

from __future__ import annotations

import re
from pathlib import Path

MAX_MEMORY_CHARS = 6000


def clean_memory_text(raw_text: str, max_chars: int = MAX_MEMORY_CHARS) -> str:
    """Normalize whitespace, reject empty content, and cap length at max_chars."""
    if max_chars <= 0:
        raise ValueError("max_chars must be positive")

    normalized = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in normalized.split("\n")]
    collapsed = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()

    if not collapsed:
        raise ValueError("memory.txt is empty or contains only whitespace")

    if len(collapsed) <= max_chars:
        return collapsed

    # Prefer cutting cleanly at a newline or space boundary near the limit.
    candidate = collapsed[:max_chars]
    min_acceptable = max_chars // 2
    for sep in ("\n", " "):
        idx = candidate.rfind(sep)
        if idx >= min_acceptable:
            trimmed = candidate[:idx].rstrip()
            if trimmed:
                return trimmed

    return candidate.rstrip()


def load_memory_text(path: str | Path, max_chars: int = MAX_MEMORY_CHARS) -> str:
    """Read memory.txt from disk and return validated, capped context."""
    file_path = Path(path)
    if not file_path.is_file():
        raise FileNotFoundError(f"Memory file not found: {file_path}")
    return clean_memory_text(file_path.read_text(encoding="utf-8"), max_chars=max_chars)
