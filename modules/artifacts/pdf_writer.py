"""Minimal, dependency-free PDF 1.4 writer.

No PDF library is installed on this host (``reportlab``/``fpdf`` are absent),
so this module emits the file directly: a catalog, a page tree, one content
stream per page, two base-14 Helvetica fonts and a byte-accurate xref table.
The output is a real PDF that ``pypdf`` can parse and extract text from.
"""

from __future__ import annotations

from typing import Iterable, Mapping, Sequence

PAGE_WIDTH = 595.28
PAGE_HEIGHT = 841.89
MARGIN = 56.0
BODY_SIZE = 10.5
BODY_LEADING = 14.2
H1_SIZE = 19.0
H1_LEADING = 24.0
H2_SIZE = 12.5
H2_LEADING = 17.0
BULLET_INDENT = 14.0

# Helvetica advance widths (1/1000 em) for printable ASCII 32..126.
_HELVETICA_WIDTHS = [
    278, 278, 355, 556, 556, 889, 667, 191, 333, 333, 389, 584, 278, 333, 278, 278,
    556, 556, 556, 556, 556, 556, 556, 556, 556, 556, 278, 278, 584, 584, 584, 556,
    1015, 667, 667, 722, 722, 667, 611, 778, 722, 278, 500, 667, 556, 833, 722, 778,
    667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 278, 278, 278, 469, 556,
    333, 556, 556, 500, 556, 556, 278, 556, 556, 222, 222, 500, 222, 833, 556, 556,
    556, 556, 333, 500, 278, 556, 500, 722, 500, 500, 500, 334, 260, 334, 584,
]


class PDFError(ValueError):
    pass


def _width(text: str, size: float) -> float:
    total = 0
    for char in text:
        code = ord(char)
        total += _HELVETICA_WIDTHS[code - 32] if 32 <= code <= 126 else 556
    return total / 1000.0 * size


def _escape(text: str) -> str:
    # WinAnsi covers most Latin-1; anything else is shown as a question mark
    # rather than emitting a broken glyph reference.
    safe = text.encode("cp1252", errors="replace").decode("cp1252")
    return safe.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)")


def _wrap(text: str, size: float, width: float) -> list[str]:
    words = text.split()
    if not words:
        return [""]
    lines: list[str] = []
    current = words[0]
    for word in words[1:]:
        candidate = f"{current} {word}"
        if _width(candidate, size) <= width:
            current = candidate
        else:
            lines.append(current)
            current = word
    lines.append(current)
    return lines


def render_pdf(blocks: Iterable[Mapping[str, object]]) -> bytes:
    """Render ordered blocks (h1/h2/body/bullet/space) into PDF bytes."""
    pages: list[list[tuple[str, float, float, str]]] = [[]]
    y = PAGE_HEIGHT - MARGIN

    def new_page() -> None:
        nonlocal y
        pages.append([])
        y = PAGE_HEIGHT - MARGIN

    def place(font: str, size: float, leading: float, x: float, text: str) -> None:
        nonlocal y
        if y - leading < MARGIN:
            new_page()
        pages[-1].append((font, size, x, text))
        y -= leading

    for block in blocks:
        kind = str(block.get("kind") or "body")
        text = str(block.get("text") or "")
        if kind == "space":
            y -= BODY_LEADING * 0.6
            continue
        if kind == "h1":
            for i, line in enumerate(_wrap(text, H1_SIZE, PAGE_WIDTH - 2 * MARGIN)):
                place("F2", H1_SIZE, H1_LEADING, MARGIN, line)
            y -= 4
            continue
        if kind == "h2":
            y -= 2
            for line in _wrap(text, H2_SIZE, PAGE_WIDTH - 2 * MARGIN):
                place("F2", H2_SIZE, H2_LEADING, MARGIN, line)
            y -= 2
            continue
        if kind == "bullet":
            wrapped = _wrap(text, BODY_SIZE, PAGE_WIDTH - 2 * MARGIN - BULLET_INDENT)
            for index, line in enumerate(wrapped):
                prefix = "\u2022  " if index == 0 else ""
                place("F1", BODY_SIZE, BODY_LEADING, MARGIN, prefix + line)
            continue
        for line in _wrap(text, BODY_SIZE, PAGE_WIDTH - 2 * MARGIN):
            place("F1", BODY_SIZE, BODY_LEADING, MARGIN, line)

    # Build the byte stream. The content-stream helper needs the running cursor
    # per page, so each page is emitted with its own absolute Tm positions.
    return _assemble(pages)


def _assemble(pages: Sequence[Sequence[tuple[str, float, float, str]]]) -> bytes:
    page_count = len(pages)
    font_regular = 3 + 2 * page_count
    font_bold = font_regular + 1
    objects: dict[int, bytes] = {}

    objects[1] = b"<< /Type /Catalog /Pages 2 0 R >>"
    kids = " ".join(f"{3 + 2 * index} 0 R" for index in range(page_count))
    objects[2] = f"<< /Type /Pages /Kids [{kids}] /Count {page_count} >>".encode("ascii")

    for index, lines in enumerate(pages):
        page_obj = 3 + 2 * index
        content_obj = page_obj + 1
        y = PAGE_HEIGHT - MARGIN
        ops: list[str] = ["BT"]
        last_font = ""
        last_size = 0.0
        for font, size, x, text in lines:
            if font != last_font or size != last_size:
                ops.append(f"/{font} {size:g} Tf")
                last_font, last_size = font, size
            leading = H1_LEADING if size == H1_SIZE else H2_LEADING if size == H2_SIZE else BODY_LEADING
            ops.append("1 0 0 1 {:.2f} {:.2f} Tm".format(x, y))
            ops.append(f"({_escape(text)}) Tj")
            y -= leading
        ops.append("ET")
        stream = "\n".join(ops).encode("latin-1", errors="replace")
        objects[content_obj] = (
            f"<< /Length {len(stream)} >>\nstream\n".encode("ascii") + stream + b"\nendstream"
        )
        objects[page_obj] = (
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {:.2f} {:.2f}] "
            "/Resources << /Font << /F1 {} 0 R /F2 {} 0 R >> >> /Contents {} 0 R >>".format(
                PAGE_WIDTH, PAGE_HEIGHT, font_regular, font_bold, content_obj
            )
        ).encode("ascii")

    objects[font_regular] = (
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>"
    )
    objects[font_bold] = (
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>"
    )

    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets: dict[int, int] = {}
    for number in sorted(objects):
        offsets[number] = len(out)
        out += f"{number} 0 obj\n".encode("ascii")
        out += objects[number]
        out += b"\nendobj\n"

    xref_at = len(out)
    size = max(objects) + 1
    out += f"xref\n0 {size}\n".encode("ascii")
    out += b"0000000000 65535 f \n"
    for number in range(1, size):
        if number in offsets:
            out += f"{offsets[number]:010d} 00000 n \n".encode("ascii")
        else:
            out += b"0000000000 65535 f \n"
    out += (
        f"trailer\n<< /Size {size} /Root 1 0 R >>\nstartxref\n{xref_at}\n%%EOF\n".encode("ascii")
    )
    return bytes(out)
