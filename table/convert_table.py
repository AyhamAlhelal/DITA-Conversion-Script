import sys
from pathlib import Path
import xml.etree.ElementTree as ET

from docling.datamodel.base_models import InputFormat
from docling.datamodel.pipeline_options import PdfPipelineOptions, TableFormerMode
from docling.document_converter import DocumentConverter, ImageFormatOption


# Configuration constants
INPUT_IMAGE_NAME = "template.png"
OUTPUT_DITA_NAME = "template.dita"

# If TableFormer does not explicitly flag any column header row,
# set this to True to treat the first row (and its vertical spans) as <thead>.
FALLBACK_FIRST_ROW_AS_THEAD = True

# Set to True if tables may contain non-English text or mixed scripts;
# Docling's default OCR works best for English/Latin out of the box.
ENABLE_OCR = True


def build_grid_structure(table_data):
    """
    Build a collision-free occupancy grid and anchor map from Docling TableData.
    Ensures every cell is either an explicit anchor (including empty cells)
    or covered by a valid span, preventing malformed CALS column counts.
    """
    num_rows = table_data.num_rows
    num_cols = table_data.num_cols

    if num_rows == 0 or num_cols == 0:
        return 0, 0, {}

    occupied = [[False] * num_cols for _ in range(num_rows)]
    anchors = {}

    # Sort cells top-to-bottom, left-to-right for deterministic placement
    sorted_cells = sorted(
        table_data.table_cells,
        key=lambda c: (c.start_row_offset_idx, c.start_col_offset_idx),
    )

    for cell in sorted_cells:
        r0 = max(0, int(cell.start_row_offset_idx))
        c0 = max(0, int(cell.start_col_offset_idx))
        r_end = min(num_rows, int(cell.end_row_offset_idx))
        c_end = min(num_cols, int(cell.end_col_offset_idx))

        if r0 >= num_rows or c0 >= num_cols or occupied[r0][c0]:
            continue

        raw_r_span = max(1, r_end - r0)
        raw_c_span = max(1, c_end - c0)

        # Trim horizontal span if an upper vertical span already occupies a column
        actual_c_span = 0
        for cc in range(c0, c0 + raw_c_span):
            if occupied[r0][cc]:
                break
            actual_c_span += 1

        if actual_c_span == 0:
            continue

        # Trim vertical span if any target slot below is already occupied
        actual_r_span = 1
        for rr in range(r0 + 1, r0 + raw_r_span):
            if any(occupied[rr][cc] for cc in range(c0, c0 + actual_c_span)):
                break
            actual_r_span += 1

        # Mark all covered coordinates as occupied
        for rr in range(r0, r0 + actual_r_span):
            for cc in range(c0, c0 + actual_c_span):
                occupied[rr][cc] = True

        # Clean extracted text while preserving single spaces
        raw_text = cell.text if cell.text is not None else ""
        cleaned_text = " ".join(raw_text.split())

        anchors[(r0, c0)] = {
            "text": cleaned_text,
            "row_span": actual_r_span,
            "col_span": actual_c_span,
            "is_header": bool(getattr(cell, "column_header", False)),
        }

    # Explicitly insert empty cells for any unoccupied coordinates
    # so empty cells are preserved and never confused with merged cells
    for r in range(num_rows):
        for c in range(num_cols):
            if not occupied[r][c]:
                occupied[r][c] = True
                anchors[(r, c)] = {
                    "text": "",
                    "row_span": 1,
                    "col_span": 1,
                    "is_header": False,
                }

    return num_rows, num_cols, anchors


def resolve_thead_boundary(num_rows, num_cols, anchors):
    """
    Determine the exclusive row index separating <thead> from <tbody>.
    Guarantees that <tbody> is never empty (required by DITA CALS)
    and that no morerows span crosses the thead/tbody boundary.
    """
    if num_rows <= 1:
        return 0

    thead_end = 0

    # Collect contiguous header rows starting from row 0
    for r in range(num_rows):
        row_anchors = [anchors[(r, c)] for c in range(num_cols) if (r, c) in anchors]
        if any(a["is_header"] for a in row_anchors):
            thead_end = max(thead_end, r + 1)
            for a in row_anchors:
                if a["is_header"]:
                    thead_end = max(thead_end, r + a["row_span"])
        elif r < thead_end:
            # Extend if a non-flagged cell inside the header block spans further down
            for a in row_anchors:
                thead_end = max(thead_end, r + a["row_span"])
        else:
            break

    # Apply fallback to first row if no header was detected by the model
    if thead_end == 0 and FALLBACK_FIRST_ROW_AS_THEAD:
        thead_end = 1
        for c in range(num_cols):
            if (0, c) in anchors:
                thead_end = max(thead_end, anchors[(0, c)]["row_span"])

    # CALS requires at least one row inside <tbody>
    if thead_end >= num_rows:
        thead_end = 1

    # Enforce strict CALS rule: morerows cannot cross from <thead> into <tbody>
    for r in range(thead_end):
        for c in range(num_cols):
            if (r, c) not in anchors:
                continue
            cell = anchors[(r, c)]
            if r + cell["row_span"] > thead_end:
                original_end = r + cell["row_span"]
                cell["row_span"] = thead_end - r
                # Create explicit empty cells in <tbody> for the truncated portion
                for rr in range(thead_end, original_end):
                    for cc in range(c, c + cell["col_span"]):
                        anchors[(rr, cc)] = {
                            "text": "",
                            "row_span": 1,
                            "col_span": 1,
                            "is_header": False,
                        }

    return thead_end


def build_cals_table_element(table_data):
    """Convert a Docling TableData object into a DITA CALS <table> Element."""
    num_rows, num_cols, anchors = build_grid_structure(table_data)
    if num_rows == 0 or num_cols == 0:
        return None

    thead_end = resolve_thead_boundary(num_rows, num_cols, anchors)

    table_el = ET.Element("table", {"frame": "all", "rowsep": "1", "colsep": "1"})
    tgroup_el = ET.SubElement(table_el, "tgroup", {"cols": str(num_cols)})

    # Generate colspec definitions (col1..colN)
    for col_idx in range(1, num_cols + 1):
        ET.SubElement(
            tgroup_el,
            "colspec",
            {"colnum": str(col_idx), "colname": f"col{col_idx}"},
        )

    def populate_rows(container_el, start_row, end_row):
        for r in range(start_row, end_row):
            row_el = ET.SubElement(container_el, "row")
            for c in range(num_cols):
                if (r, c) not in anchors:
                    # Slot is covered by an earlier horizontal or vertical merge; omit <entry>
                    continue

                cell = anchors[(r, c)]
                attrs = {}

                # Horizontal merge: use namest and nameend
                if cell["col_span"] > 1:
                    attrs["namest"] = f"col{c + 1}"
                    attrs["nameend"] = f"col{c + cell['col_span']}"

                # Vertical merge: use morerows (additional rows beyond the anchor row)
                if cell["row_span"] > 1:
                    attrs["morerows"] = str(cell["row_span"] - 1)

                entry_el = ET.SubElement(row_el, "entry", attrs)
                if cell["text"]:
                    entry_el.text = cell["text"]

    if thead_end > 0:
        thead_el = ET.SubElement(tgroup_el, "thead")
        populate_rows(thead_el, 0, thead_end)

    tbody_el = ET.SubElement(tgroup_el, "tbody")
    populate_rows(tbody_el, thead_end, num_rows)

    return table_el


def convert_image_to_dita(image_path: Path, output_path: Path):
    """Run Docling TableFormer on the input image and write the DITA XML output."""
    if not image_path.exists():
        print(f"[ERROR] Input image not found: {image_path}")
        sys.exit(1)

    print(f"[INFO] Loading Docling (TableFormer ACCURATE mode) for: {image_path.name}")
    pipeline_options = PdfPipelineOptions()
    pipeline_options.do_ocr = ENABLE_OCR
    pipeline_options.do_table_structure = True
    pipeline_options.table_structure_options.mode = TableFormerMode.ACCURATE
    pipeline_options.table_structure_options.do_cell_matching = True

    converter = DocumentConverter(
        format_options={
            InputFormat.IMAGE: ImageFormatOption(pipeline_options=pipeline_options)
        }
    )

    result = converter.convert(str(image_path))
    doc = result.document

    if not doc.tables:
        print("[ERROR] No tables were detected in template.png.")
        print("[HINT] Ensure the image is cropped cleanly around the table and has clear resolution.")
        sys.exit(1)

    # Build valid DITA 1.3 topic wrapper
    topic_el = ET.Element("topic", {"id": "extracted_table"})
    title_el = ET.SubElement(topic_el, "title")
    title_el.text = "Extracted Table"
    body_el = ET.SubElement(topic_el, "body")

    converted_count = 0
    for table_item in doc.tables:
        cals_table = build_cals_table_element(table_item.data)
        if cals_table is not None:
            body_el.append(cals_table)
            converted_count += 1

    if converted_count == 0:
        print("[ERROR] Detected table(s) contained zero valid rows or columns.")
        sys.exit(1)

    # Format XML with clean indentation (requires Python 3.9+)
    ET.indent(topic_el, space="  ")
    xml_body = ET.tostring(topic_el, encoding="unicode")

    dita_content = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE topic PUBLIC "-//OASIS//DTD DITA Topic//EN" "topic.dtd">\n'
        f"{xml_body}\n"
    )

    output_path.write_text(dita_content, encoding="utf-8")
    print(f"[SUCCESS] Converted {converted_count} table(s) -> {output_path.name}")


if __name__ == "__main__":
    script_dir = Path(__file__).resolve().parent
    convert_image_to_dita(
        script_dir / INPUT_IMAGE_NAME,
        script_dir / OUTPUT_DITA_NAME,
    )