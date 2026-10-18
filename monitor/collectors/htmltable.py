"""Read HTML tables by their headers, not by cell position.

Positional parsing is how the Together collector silently read the wrong
market for six weeks: the page gained a "Preemptible Compute" column in front
of the on-demand price, every cell slid one place, and each price was stored
under the term to its left. Nothing failed, because every number was still a
plausible price.

This module resolves `colspan`/`rowspan` in the header rows so every body cell
can be addressed by the label printed above it. A parser that asks for
"91-180 days" either gets that column or gets nothing.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from html.parser import HTMLParser


@dataclass
class Cell:
    text: str
    colspan: int = 1
    rowspan: int = 1
    header: bool = False


@dataclass
class Table:
    rows: list[list[Cell]] = field(default_factory=list)

    @property
    def header_rows(self) -> list[list[Cell]]:
        out = []
        for row in self.rows:
            if row and all(c.header for c in row):
                out.append(row)
            else:
                break
        return out

    @property
    def body_rows(self) -> list[list[Cell]]:
        return self.rows[len(self.header_rows):]

    def column_labels(self) -> list[tuple[str, ...]]:
        """One tuple per column: the header texts stacked above it, top first.

        A group header spanning four columns ("Reserved") contributes to each of
        them, so the third reserved column reads ("Reserved", "31-90 days").
        """
        grid: dict[tuple[int, int], str] = {}
        for r, row in enumerate(self.header_rows):
            col = 0
            for cell in row:
                while (r, col) in grid:
                    col += 1
                for dr in range(cell.rowspan):
                    for dc in range(cell.colspan):
                        grid[(r + dr, col + dc)] = cell.text
                col += cell.colspan
        if not grid:
            return []
        width = max(c for _r, c in grid) + 1
        height = len(self.header_rows)
        labels = []
        for c in range(width):
            stack: list[str] = []
            for r in range(height):
                text = grid.get((r, c), "")
                if text and (not stack or stack[-1] != text):
                    stack.append(text)
            labels.append(tuple(stack))
        return labels

    def signature(self) -> str:
        """The header as one string -- what a layout fingerprint is taken over."""
        return " | ".join(" / ".join(lab) for lab in self.column_labels())


class _Collector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: list[Table] = []
        self._stack: list[Table] = []
        self._row: list[Cell] | None = None
        self._cell: Cell | None = None
        self._buf: list[str] = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "table":
            self._stack.append(Table())
        elif not self._stack:
            return
        elif tag == "tr":
            self._row = []
        elif tag in ("td", "th"):
            if self._row is None:
                self._row = []

            def span(name: str) -> int:
                try:
                    return max(1, int(a.get(name) or 1))
                except ValueError:
                    return 1

            self._cell = Cell("", span("colspan"), span("rowspan"), header=(tag == "th"))
            self._buf = []
        elif tag == "br" and self._cell is not None:
            self._buf.append(" ")

    def handle_endtag(self, tag):
        if not self._stack:
            return
        if tag in ("td", "th") and self._cell is not None:
            self._cell.text = _clean("".join(self._buf))
            if self._row is not None:
                self._row.append(self._cell)
            self._cell = None
        elif tag == "tr" and self._row is not None:
            if self._row:
                self._stack[-1].rows.append(self._row)
            self._row = None
        elif tag == "table":
            table = self._stack.pop()
            if table.rows:
                self.tables.append(table)

    def handle_data(self, data):
        if self._cell is not None:
            self._buf.append(data)


def _clean(text: str) -> str:
    text = text.replace("\xa0", " ").replace("�", " ")
    return re.sub(r"\s+", " ", text).strip()


def extract_tables(html: str) -> list[Table]:
    parser = _Collector()
    parser.feed(html)
    parser.close()
    return parser.tables
