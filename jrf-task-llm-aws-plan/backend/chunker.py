"""Create page-local searchable chunks from OCR text, layout blocks and Textract tables.

Version 3 keeps the geometry of every block inside a chunk (`blocks`), so an answer
can point at the exact paragraph, heading or table it used instead of a box around
the whole chunk. Each block records its kind, normalised bounding box and the
character span it occupies in the chunk text.

Source preference per page:
  * `layout` blocks (paragraphs, titles, section headers, lists, figures' text), when
    the OCR has them. Page headers, footers and page numbers are skipped: they repeat
    on every page and only add noise to search.
  * otherwise `elements` (one OCR line each).
  * `tables` always: one unit per row, `cell | cell`, with the table's bounding box.
"""

import hashlib
import os
import re

MAX_CHUNK_CHARS = int(os.environ.get("MAX_CHUNK_CHARS", "2800"))
CHUNKER_VERSION = 3

SKIP_LAYOUT = {"header", "footer", "page_number", "table"}
HEADING_KINDS = {"title", "section_header"}


def _valid_bbox(bbox):
    if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
        return None
    try:
        values = [round(float(value), 4) for value in bbox]
    except (TypeError, ValueError):
        return None
    if not all(0 <= value <= 1 for value in values):
        return None
    if values[2] <= values[0] or values[3] <= values[1]:
        return None
    return values


def _merge_bboxes(items):
    boxes = [box for item in items if (box := _valid_bbox(item.get("bbox"))) is not None]
    if not boxes:
        return None
    return [
        min(box[0] for box in boxes),
        min(box[1] for box in boxes),
        max(box[2] for box in boxes),
        max(box[3] for box in boxes),
    ]


def _page_number(item):
    try:
        return max(1, int(item.get("page", 1)))
    except (TypeError, ValueError):
        return 1


def _clean(text):
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _reading_order(unit):
    box = unit["bbox"]
    return (box[1] if box else 1.0, box[0] if box else 0.0)


def _content_units(ocr):
    """Return {page: [unit]} where a unit is {text, bbox, kind, table?}."""
    units_by_page = {}

    layout = ocr.get("layout")
    layout_pages = set()
    for block in layout if isinstance(layout, list) else []:
        if not isinstance(block, dict):
            continue
        kind = str(block.get("type") or "text").lower()
        text = _clean(block.get("text"))
        if kind in SKIP_LAYOUT or not text:
            continue
        page = _page_number(block)
        layout_pages.add(page)
        units_by_page.setdefault(page, []).append({
            "text": text, "bbox": _valid_bbox(block.get("bbox")), "kind": kind,
        })

    elements = ocr.get("elements")
    for element in elements if isinstance(elements, list) else []:
        if not isinstance(element, dict):
            continue
        page = _page_number(element)
        if page in layout_pages:
            continue  # layout already covers this page at paragraph level
        text = _clean(element.get("text"))
        if text:
            units_by_page.setdefault(page, []).append({
                "text": text, "bbox": _valid_bbox(element.get("bbox")), "kind": "line",
            })

    for units in units_by_page.values():
        units.sort(key=_reading_order)

    tables = ocr.get("tables")
    table_counts = {}
    for table in tables if isinstance(tables, list) else []:
        if not isinstance(table, dict) or not isinstance(table.get("rows"), list):
            continue
        page = _page_number(table)
        table_counts[page] = table_counts.get(page, 0) + 1
        ref = f"p{page}-t{table_counts[page]}"
        bbox = _valid_bbox(table.get("bbox"))
        rows = [[_clean(cell) for cell in row] for row in table["rows"] if isinstance(row, list)]
        rows = [row for row in rows if any(row)]
        if not rows:
            continue
        header = " | ".join(rows[0])
        table_units = []
        for index, cells in enumerate(rows):
            label = f"Table {ref}" + (" header" if index == 0 else f" row {index}")
            text = f"{label}: " + " | ".join(cells)
            if index and header and len(rows) > 2 and index % 15 == 0:
                text = f"(columns: {header}) " + text  # keep long tables readable after a split
            table_units.append({"text": text, "bbox": bbox, "kind": "table", "table": ref})
        # Place the table where it sits on the page, keeping its rows together.
        page_units = units_by_page.setdefault(page, [])
        at = len(page_units)
        if bbox:
            at = next((i for i, u in enumerate(page_units) if u["bbox"] and u["bbox"][1] > bbox[1]), len(page_units))
        page_units[at:at] = table_units
    return units_by_page


def _split_unit(unit, max_chars):
    text = unit["text"]
    if len(text) <= max_chars:
        return [unit]
    parts = []
    current = ""
    for word in text.split():
        if len(word) > max_chars:
            if current:
                parts.append(current)
                current = ""
            parts.extend(word[index:index + max_chars] for index in range(0, len(word), max_chars))
            continue
        candidate = f"{current} {word}".strip()
        if len(candidate) > max_chars and current:
            parts.append(current)
            current = word
        else:
            current = candidate
    if current:
        parts.append(current)
    return [{**unit, "text": part} for part in parts]


def _chunk_id(document_id, page, index, text):
    digest = hashlib.sha256(f"{page}\0{index}\0{text}".encode()).hexdigest()[:16]
    return f"{document_id}-p{page:04d}-c{index:03d}-{digest}"


def _blocks(units):
    """Geometry of each unit with its character span in the joined chunk text."""
    blocks, offset = [], 0
    for unit in units:
        start, end = offset, offset + len(unit["text"])
        offset = end + 1  # units are joined with "\n"
        if not unit["bbox"]:
            continue
        block = {"k": unit["kind"], "b": unit["bbox"], "s": start, "e": end}
        if unit.get("table"):
            block["t"] = unit["table"]
        # Merge consecutive rows of one table: one box per table is what the UI needs.
        prev = blocks[-1] if blocks else None
        if prev and block.get("t") and prev.get("t") == block["t"]:
            prev["e"] = end
            continue
        blocks.append(block)
    return blocks


def chunk_document(ocr, source_hash="", max_chars=None):
    """Return bounded chunks that never cross a PDF page boundary."""
    document_id = str(ocr.get("document_id") or "")
    if not document_id:
        raise ValueError("OCR JSON must contain a document_id.")
    if max_chars is None:
        max_chars = MAX_CHUNK_CHARS
    try:
        max_chars = int(max_chars)
    except (TypeError, ValueError) as error:
        raise ValueError("max_chars must be a positive integer.") from error
    if max_chars < 1:
        raise ValueError("max_chars must be a positive integer.")

    filename = str(ocr.get("doc_name") or ocr.get("filename") or document_id)
    doc_tag = str(ocr.get("doc_tag") or "")
    units_by_page = _content_units(ocr)
    chunks = []
    section = ""
    for page in sorted(units_by_page):
        page_chunks = []
        current_units = []
        current_text = ""
        current_section = section
        for original_unit in units_by_page[page]:
            for unit in _split_unit(original_unit, max_chars):
                candidate = f"{current_text}\n{unit['text']}".strip()
                # Start a new chunk at a heading too, so a chunk is about one section.
                starts_section = unit["kind"] in HEADING_KINDS and current_units and len(current_text) > max_chars // 3
                if current_units and (len(candidate) > max_chars or starts_section):
                    page_chunks.append((current_units, current_text, current_section))
                    current_units = []
                    current_text = ""
                    candidate = unit["text"]
                    current_section = section
                if unit["kind"] in HEADING_KINDS:
                    section = unit["text"][:160]
                    if not current_units:
                        current_section = section
                current_units.append(unit)
                current_text = candidate
        if current_units:
            page_chunks.append((current_units, current_text, current_section))

        for index, (items, text, chunk_section) in enumerate(page_chunks, start=1):
            kinds = {"table" if item["kind"] == "table" else "text" for item in items}
            content_type = next(iter(kinds)) if len(kinds) == 1 else "mixed"
            chunk = {
                "chunk_id": _chunk_id(document_id, page, index, text),
                "document_id": document_id,
                "filename": filename,
                "doc_tag": doc_tag,
                "page": page,
                "page_start": page,
                "page_end": page,
                "text": text,
                "content_type": content_type,
                "element_count": len(items),
                "chunker_version": CHUNKER_VERSION,
            }
            if chunk_section:
                chunk["section"] = chunk_section
            tables = sorted({item["table"] for item in items if item.get("table")})
            if tables:
                chunk["tables"] = tables
            if source_hash:
                chunk["source_hash"] = source_hash
            bbox = _merge_bboxes(items)
            if bbox:
                chunk["bbox"] = bbox
            blocks = _blocks(items)
            if blocks:
                chunk["blocks"] = blocks
            chunks.append(chunk)
    return chunks
