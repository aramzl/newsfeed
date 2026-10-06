"""Formatting the digest for a phone screen, and splitting it into messages."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date

from .models import DigestItem

SEPARATOR = "\n\n"


def format_header(when: date, count: int) -> str:
    day = when.strftime("%a %-d %b") if hasattr(when, "strftime") else str(when)
    noun = "article" if count == 1 else "articles"
    return f"📰 Digest — {day}\n{count} {noun}"


def format_item(item: DigestItem) -> str:
    """One article block: id, title, summary, link, source and score.

    Headline-only items carry no summary; the line is omitted rather than left
    blank, and the link still opens the story.
    """
    lines = [f"{item.position}. [{item.short_id}] {item.article.title}"]
    if item.summary:
        lines.append(item.summary)
    lines.append(item.article.url_original)
    lines.append(f"— {item.article.source_name} · {item.score.final_score:.2f}")
    return "\n".join(lines)


def format_footer(items: Sequence[DigestItem]) -> str:
    if not items:
        return ""
    return f"Rate: digest rate {items[0].short_id} good|bad  ·  digest rate --last"


def format_empty(when: date) -> str:
    return (
        f"📰 Digest — {when.strftime('%a %-d %b')}\n"
        "Nothing cleared the relevance threshold today."
    )


def format_digest(items: Sequence[DigestItem], when: date) -> str:
    """The whole digest as one string, for stdout and for ``digest show``."""
    if not items:
        return format_empty(when)
    blocks = [format_header(when, len(items))]
    blocks.extend(format_item(item) for item in items)
    blocks.append(format_footer(items))
    return SEPARATOR.join(block for block in blocks if block)


def pack_blocks(blocks: Sequence[str], max_chars: int) -> list[str]:
    """Group ``blocks`` into messages of at most ``max_chars``.

    Blocks are never split across messages unless a single block exceeds the
    limit on its own, in which case it is hard-wrapped at a line boundary.
    """
    messages: list[str] = []
    current: list[str] = []
    current_len = 0

    def flush() -> None:
        nonlocal current, current_len
        if current:
            messages.append(SEPARATOR.join(current))
            current = []
            current_len = 0

    for block in blocks:
        if not block:
            continue
        if len(block) > max_chars:
            flush()
            messages.extend(_hard_wrap(block, max_chars))
            continue

        addition = len(block) + (len(SEPARATOR) if current else 0)
        if current and current_len + addition > max_chars:
            flush()
            addition = len(block)
        current.append(block)
        current_len += addition

    flush()
    return messages


def _hard_wrap(block: str, max_chars: int) -> list[str]:
    """Split one oversized block at line, then word, then character boundaries."""
    pieces: list[str] = []
    remaining = block
    while len(remaining) > max_chars:
        window = remaining[:max_chars]
        cut = window.rfind("\n")
        if cut <= 0:
            cut = window.rfind(" ")
        if cut <= 0:
            cut = max_chars
        pieces.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    if remaining:
        pieces.append(remaining)
    return pieces


def add_part_labels(messages: list[str]) -> list[str]:
    """Append ``(n/m)`` to each message when there is more than one."""
    if len(messages) <= 1:
        return messages
    total = len(messages)
    return [f"{text}\n({index}/{total})" for index, text in enumerate(messages, start=1)]


def build_messages(
    items: Sequence[DigestItem], when: date, max_chars: int
) -> list[str]:
    """The digest as an ordered list of messages ready to send."""
    if not items:
        return [format_empty(when)]
    blocks = [format_header(when, len(items))]
    blocks.extend(format_item(item) for item in items)
    blocks.append(format_footer(items))
    return add_part_labels(pack_blocks(blocks, max_chars))


def format_alert(status: str, errors: Sequence[str], log_path: str) -> str:
    """Short failure alert naming what broke and where to look."""
    lines = [f"⚠️ News digest run {status}."]
    for error in list(errors)[:4]:
        lines.append(f"• {error}")
    if len(errors) > 4:
        lines.append(f"• …and {len(errors) - 4} more")
    lines.append(f"Log: {log_path}")
    lines.append("Run `digest status` for detail.")
    return "\n".join(lines)
