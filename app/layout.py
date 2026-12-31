"""The one place that decides how the bot's messages look.

- numbers go in a table (make_table)
- one saved item goes in a card: a label and a value per line (make_card)

Telegram has no real tables, so columns are lined up with spaces and shown in
a fixed-width block. A service puts a table in its message with block(), and
app/telegram/sending.py turns that into the HTML Telegram needs. Rows stay
narrow enough for a phone screen.
"""

from __future__ import annotations

import html
import re
from datetime import date
from decimal import Decimal

_LINE = "─"
_FENCE = "```"
_BLOCK_RE = re.compile(r"```\n(.*?)\n```", re.DOTALL)
_CARD_VALUE_WIDTH = 24


def money(amount: Decimal) -> str:
    return f"{amount:,.2f}"


def short(text: str, width: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= width else text[: width - 1] + "…"


def period_label(start: date, end: date) -> str:
    return f"{start:%d %b}" if start == end else f"{start:%d %b} to {end:%d %b}"


def make_table(
    headers: list[str], rows: list[list[str]], footer: list[str] | None = None, text_columns: int = 0
) -> str:
    """Line up the columns. Text columns are left-aligned, the number columns
    after them right-aligned (default: only the last column is a number)."""
    text_columns = text_columns or len(headers) - 1
    every_row = [headers, *rows] + ([footer] if footer else [])
    widths = [max(len(row[i]) for row in every_row) for i in range(len(headers))]

    def line(row: list[str]) -> str:
        cells = []
        for i, cell in enumerate(row):
            cells.append(cell.ljust(widths[i]) if i < text_columns else cell.rjust(widths[i]))
        return " ".join(cells)

    divider = _LINE * (sum(widths) + len(widths) - 1)
    lines = [line(headers), divider, *[line(row) for row in rows]]
    if footer:
        lines += [divider, line(footer)]
    return "\n".join(lines)


def make_card(rows: list[tuple[str, str]]) -> str:
    """One label and value per line, e.g. "Amount    Rs.90.00"."""
    width = max(len(label) for label, _ in rows)
    return "\n".join(f"{label.ljust(width)}  {short(value, _CARD_VALUE_WIDTH)}" for label, value in rows)


def block(table: str) -> str:
    """Mark a table inside a message, so it is sent fixed-width."""
    return f"{_FENCE}\n{table}\n{_FENCE}"


def has_block(text: str) -> bool:
    return _BLOCK_RE.search(text) is not None


def to_html(text: str) -> str:
    """A message with block() tables → Telegram HTML. Everything is escaped,
    so a shop name like "M&S" can't break the message."""
    parts = _BLOCK_RE.split(text)  # text, table, text, table, ..., text
    out = []
    for i, part in enumerate(parts):
        out.append(f"<pre>{html.escape(part)}</pre>" if i % 2 == 1 else html.escape(part))
    return "".join(out)
