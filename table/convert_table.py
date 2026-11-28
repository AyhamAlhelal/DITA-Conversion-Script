import truststore

# Use Windows native certificate store to prevent SSL errors during OCR model downloads
truststore.inject_into_ssl()

import sys
import tempfile
from pathlib import Path
import xml.etree.ElementTree as ET

import cv2
import numpy as np
from PIL import Image, ImageOps

from docling.datamodel.base_models import InputFormat
from docling.datamodel.pipeline_options import PdfPipelineOptions, TableFormerMode
from docling.document_converter import DocumentConverter, ImageFormatOption


# Configuration constants
INPUT_IMAGE_NAME = "template.png"
OUTPUT_DITA_NAME = "template.dita"

# If no column header row is detected by the model:
# - True: treat the first row as <thead>
# - False: place all rows inside <tbody> (recommended when testing headerless tables)
FALLBACK_FIRST_ROW_AS_THEAD = False

ENABLE_OCR = True


def preprocess_image_for_detection(image_path: Path):
    """
    Flatten transparent PNG backgrounds onto pure white and add page margins.
    Returns the preprocessed PIL RGB Image and a temporary file path for Docling.
    """
    with Image.open(image_path) as raw_img:
        if raw_img.mode in ("RGBA", "LA") or (
            raw_img.mode == "P" and "transparency" in raw_img.info
        ):
            rgba = raw_img.convert("RGBA")
            white_bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            rgb_img = Image.alpha_composite(white_bg, rgba).convert("RGB")
        else:
            rgb_img = raw_img.convert("RGB")

    # Add generous white margins so layout detectors see a document-like page
    pad = max(80, int(min(rgb_img.width, rgb_img.height) * 0.08))
    padded_img = ImageOps.expand(rgb_img, border=pad, fill=(255, 255, 255))

    tmp = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
    tmp_path = Path(tmp.name)
    tmp.close()
    padded_img.save(tmp_path, format="PNG")

    return padded_img, tmp_path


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

        actual_c_span = 0
        for cc in range(c0, c0 + raw_c_span):
            if occupied[r0][cc]:
                break
            actual_c_span += 1

        if actual_c_span == 0:
            continue

        actual_r_span = 1
        for rr in range(r0 + 1, r0 + raw_r_span):
            if any(occupied[rr][cc] for cc in range(c0, c0 + actual_c_span)):
                break
            actual_r_span += 1

        for rr in range(r0, r0 + actual_r_span):
            for cc in range(c0, c0 + actual_c_span):
                occupied[rr][cc] = True

        raw_text = cell.text if cell.text is not None else ""
        cleaned_text = " ".join(raw_text.split())

        anchors[(r0, c0)] = {
            "text": cleaned_text,
            "row_span": actual_r_span,
            "col_span": actual_c_span,
            "is_header": bool(getattr(cell, "column_header", False)),
        }

    # Explicitly insert empty cells for any unoccupied coordinates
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

    for r in range(num_rows):
        row_anchors = [anchors[(r, c)] for c in range(num_cols) if (r, c) in anchors]
        if any(a["is_header"] for a in row_anchors):
            thead_end = max(thead_end, r + 1)
            for a in row_anchors:
                if a["is_header"]:
                    thead_end = max(thead_end, r + a["row_span"])
        elif r < thead_end:
            for a in row_anchors:
                thead_end = max(thead_end, r + a["row_span"])
        else:
            break

    if thead_end == 0 and FALLBACK_FIRST_ROW_AS_THEAD:
        thead_end = 1
        for c in range(num_cols):
            if (0, c) in anchors:
                thead_end = max(thead_end, anchors[(0, c)]["row_span"])

    if thead_end >= num_rows:
        thead_end = 1

    # Prevent morerows from crossing from <thead> into <tbody>
    for r in range(thead_end):
        for c in range(num_cols):
            if (r, c) not in anchors:
                continue
            cell = anchors[(r, c)]
            if r + cell["row_span"] > thead_end:
                original_end = r + cell["row_span"]
                cell["row_span"] = thead_end - r
                for rr in range(thead_end, original_end):
                    for cc in range(c, c + cell["col_span"]):
                        anchors[(rr, cc)] = {
                            "text": "",
                            "row_span": 1,
                            "col_span": 1,
                            "is_header": False,
                        }

    return thead_end


def build_cals_table_from_anchors(num_rows, num_cols, anchors):
    """Build a valid DITA CALS <table> element from normalized grid anchors."""
    if num_rows == 0 or num_cols == 0:
        return None

    thead_end = resolve_thead_boundary(num_rows, num_cols, anchors)

    table_el = ET.Element("table", {"frame": "all", "rowsep": "1", "colsep": "1"})
    tgroup_el = ET.SubElement(table_el, "tgroup", {"cols": str(num_cols)})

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
                    continue

                cell = anchors[(r, c)]
                attrs = {}

                if cell["col_span"] > 1:
                    attrs["namest"] = f"col{c + 1}"
                    attrs["nameend"] = f"col{c + cell['col_span']}"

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


def build_cals_table_element(table_data):
    """Convert a Docling TableData object into a DITA CALS <table> Element."""
    num_rows, num_cols, anchors = build_grid_structure(table_data)
    return build_cals_table_from_anchors(num_rows, num_cols, anchors)


def cluster_line_positions(indices, min_gap):
    """Merge adjacent or nearby line pixel positions into single center coordinates."""
    if len(indices) == 0:
        return []
    clusters = [[int(indices[0])]]
    for idx in indices[1:]:
        if int(idx) - clusters[-1][-1] <= min_gap:
            clusters[-1].append(int(idx))
        else:
            clusters.append([int(idx)])
    return [int(round(sum(c) / len(c))) for c in clusters]


def extract_ocr_items(ocr_result):
    """Normalize RapidOCR output across v2 tuple and v3 object return formats."""
    items = []
    if ocr_result is None:
        return items

    if hasattr(ocr_result, "boxes") and hasattr(ocr_result, "txts"):
        boxes = ocr_result.boxes
        txts = ocr_result.txts
        if boxes is not None and txts is not None:
            for box, txt in zip(boxes, txts):
                if txt and str(txt).strip():
                    items.append((np.asarray(box, dtype=float), str(txt).strip()))
        return items

    raw_list = ocr_result[0] if isinstance(ocr_result, tuple) else ocr_result
    if raw_list:
        for entry in raw_list:
            if len(entry) >= 2 and entry[1] and str(entry[1]).strip():
                items.append((np.asarray(entry[0], dtype=float), str(entry[1]).strip()))
    return items


def extract_bordered_grid_fallback(pil_rgb_img: Image.Image):
    """
    Fallback extractor for bordered grids/diagrams that Docling classifies as figures.
    Uses OpenCV line detection for exact horizontal/vertical merge detection
    and RapidOCR for cell text extraction.
    """
    from rapidocr import RapidOCR

    rgb_np = np.array(pil_rgb_img)
    gray = cv2.cvtColor(rgb_np, cv2.COLOR_RGB2GRAY)
    img_h, img_w = gray.shape

    # Adaptive threshold isolates dark grid borders even on shaded/colored cell fills
    binary = cv2.adaptiveThreshold(
        gray,
        255,
        cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
        cv2.THRESH_BINARY_INV,
        31,
        8,
    )

    h_kernel_len = max(40, img_w // 18)
    v_kernel_len = max(40, img_h // 25)

    h_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (h_kernel_len, 1))
    v_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (1, v_kernel_len))

    horiz = cv2.morphologyEx(binary, cv2.MORPH_OPEN, h_kernel, iterations=1)
    vert = cv2.morphologyEx(binary, cv2.MORPH_OPEN, v_kernel, iterations=1)

    grid_mask = cv2.bitwise_or(horiz, vert)
    grid_mask = cv2.dilate(grid_mask, cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3)))

    intersections = cv2.bitwise_and(
        cv2.dilate(horiz, np.ones((5, 5), np.uint8)),
        cv2.dilate(vert, np.ones((5, 5), np.uint8)),
    )

    num_labels, labels, stats, _ = cv2.connectedComponentsWithStats(grid_mask)
    best_label = None
    best_area = 0

    for label_id in range(1, num_labels):
        w = stats[label_id, cv2.CC_STAT_WIDTH]
        h = stats[label_id, cv2.CC_STAT_HEIGHT]
        area = w * h
        if w < 50 or h < 50:
            continue
        comp_mask = labels == label_id
        inter_pixels = np.count_nonzero(intersections[comp_mask])
        if inter_pixels >= 4 and area > best_area:
            best_area = area
            best_label = label_id

    if best_label is None:
        return None

    tx = int(stats[best_label, cv2.CC_STAT_LEFT])
    ty = int(stats[best_label, cv2.CC_STAT_TOP])
    tw = int(stats[best_label, cv2.CC_STAT_WIDTH])
    th = int(stats[best_label, cv2.CC_STAT_HEIGHT])

    comp_roi = (labels[ty : ty + th, tx : tx + tw] == best_label).astype(np.uint8)
    roi_h = cv2.bitwise_and(horiz[ty : ty + th, tx : tx + tw], comp_roi * 255)
    roi_v = cv2.bitwise_and(vert[ty : ty + th, tx : tx + tw], comp_roi * 255)

    # Detect unique horizontal and vertical grid line positions
    h_proj = np.count_nonzero(roi_h, axis=1)
    v_proj = np.count_nonzero(roi_v, axis=0)

    h_indices = np.where(h_proj >= max(20, int(tw * 0.08)))[0]
    v_indices = np.where(v_proj >= max(20, int(th * 0.08)))[0]

    row_ys = cluster_line_positions(h_indices, max(8, th // 100))
    col_xs = cluster_line_positions(v_indices, max(8, tw // 100))

    if len(row_ys) < 2 or len(col_xs) < 2:
        return None

    num_rows = len(row_ys) - 1
    num_cols = len(col_xs) - 1

    # Dilate line masks slightly to measure border presence reliably
    dilated_h = cv2.dilate(roi_h, np.ones((7, 3), np.uint8))
    dilated_v = cv2.dilate(roi_v, np.ones((3, 7), np.uint8))

    # Disjoint-set union to merge atomic cells separated by missing internal borders
    parent = {(r, c): (r, c) for r in range(num_rows) for c in range(num_cols)}

    def find(node):
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            # Keep the top-leftmost coordinate as root
            if ra < rb:
                parent[rb] = ra
            else:
                parent[ra] = rb

    band = 4
    wall_threshold = 0.55

    # Check vertical borders between horizontally adjacent cells
    for r in range(num_rows):
        y0, y1 = row_ys[r], row_ys[r + 1]
        margin_y = max(2, int((y1 - y0) * 0.12))
        if y1 - margin_y <= y0 + margin_y:
            continue
        for c in range(num_cols - 1):
            x_wall = col_xs[c + 1]
            x_a = max(0, x_wall - band)
            x_b = min(tw, x_wall + band + 1)
            slice_v = dilated_v[y0 + margin_y : y1 - margin_y, x_a:x_b]
            coverage = np.count_nonzero(np.any(slice_v > 0, axis=1)) / slice_v.shape[0]
            if coverage < wall_threshold:
                union((r, c), (r, c + 1))

    # Check horizontal borders between vertically adjacent cells
    for r in range(num_rows - 1):
        y_wall = row_ys[r + 1]
        y_a = max(0, y_wall - band)
        y_b = min(th, y_wall + band + 1)
        for c in range(num_cols):
            x0, x1 = col_xs[c], col_xs[c + 1]
            margin_x = max(2, int((x1 - x0) * 0.12))
            if x1 - margin_x <= x0 + margin_x:
                continue
            slice_h = dilated_h[y_a:y_b, x0 + margin_x : x1 - margin_x]
            coverage = np.count_nonzero(np.any(slice_h > 0, axis=0)) / slice_h.shape[1]
            if coverage < wall_threshold:
                union((r, c), (r + 1, c))

    # Group atomic cells into merged rectangular regions
    regions = {}
    for r in range(num_rows):
        for c in range(num_cols):
            root = find((r, c))
            regions.setdefault(root, []).append((r, c))

    # Run RapidOCR once on the cropped table region
    crop_pad = 10
    cx0 = max(0, tx - crop_pad)
    cy0 = max(0, ty - crop_pad)
    cx1 = min(img_w, tx + tw + crop_pad)
    cy1 = min(img_h, ty + th + crop_pad)
    table_crop_bgr = cv2.cvtColor(rgb_np[cy0:cy1, cx0:cx1], cv2.COLOR_RGB2BGR)

    ocr_engine = RapidOCR()
    ocr_items = extract_ocr_items(ocr_engine(table_crop_bgr))

    region_texts = {root: [] for root in regions}
    offset_x = tx - cx0
    offset_y = ty - cy0

    for box, txt in ocr_items:
        # Compute box center in table ROI coordinates
        center_x = float(np.mean(box[:, 0])) - offset_x
        center_y = float(np.mean(box[:, 1])) - offset_y
        box_h = max(1.0, float(np.max(box[:, 1]) - np.min(box[:, 1])))

        # Locate atomic row and column containing this OCR box
        r_idx = None
        for r in range(num_rows):
            if row_ys[r] <= center_y <= row_ys[r + 1]:
                r_idx = r
                break

        c_idx = None
        for c in range(num_cols):
            if col_xs[c] <= center_x <= col_xs[c + 1]:
                c_idx = c
                break

        if r_idx is not None and c_idx is not None:
            root = find((r_idx, c_idx))
            region_texts[root].append((center_y, center_x, box_h, txt))

    # Build anchors dictionary matching the CALS generator schema
    anchors = {}
    for root, cells in regions.items():
        r0 = min(r for r, _ in cells)
        r1 = max(r for r, _ in cells)
        c0 = min(c for _, c in cells)
        c1 = max(c for _, c in cells)

        fragments = region_texts[root]
        if fragments:
            avg_h = sum(f[2] for f in fragments) / len(fragments)
            line_tol = max(10.0, avg_h * 0.6)
            fragments.sort(key=lambda f: (round(f[0] / line_tol), f[1]))
            cell_text = " ".join(f[3] for f in fragments)
        else:
            cell_text = ""

        anchors[(r0, c0)] = {
            "text": cell_text,
            "row_span": r1 - r0 + 1,
            "col_span": c1 - c0 + 1,
            "is_header": False,
        }

    return build_cals_table_from_anchors(num_rows, num_cols, anchors)


def convert_image_to_dita(image_path: Path, output_path: Path):
    """Run Docling TableFormer with automatic OpenCV+RapidOCR grid fallback."""
    if not image_path.exists():
        print(f"[ERROR] Input image not found: {image_path}")
        sys.exit(1)

    print(f"[INFO] Preprocessing image (white background + margins): {image_path.name}")
    padded_img, temp_image_path = preprocess_image_for_detection(image_path)

    cals_tables = []

    try:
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

        result = converter.convert(str(temp_image_path))
        doc = result.document

        for table_item in doc.tables:
            cals_table = build_cals_table_element(table_item.data)
            if cals_table is not None:
                cals_tables.append(cals_table)

        if not cals_tables:
            print("[WARN] Docling detected no tables. Running bordered-grid fallback (OpenCV + RapidOCR)...")
            fallback_table = extract_bordered_grid_fallback(padded_img)
            if fallback_table is not None:
                cals_tables.append(fallback_table)
    finally:
        temp_image_path.unlink(missing_ok=True)

    if not cals_tables:
        print("[ERROR] No tables were detected in template.png by Docling or the grid fallback.")
        sys.exit(1)

    topic_el = ET.Element("topic", {"id": "extracted_table"})
    title_el = ET.SubElement(topic_el, "title")
    title_el.text = "Extracted Table"
    body_el = ET.SubElement(topic_el, "body")

    for cals_table in cals_tables:
        body_el.append(cals_table)

    ET.indent(topic_el, space="  ")
    xml_body = ET.tostring(topic_el, encoding="unicode")

    dita_content = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE topic PUBLIC "-//OASIS//DTD DITA Topic//EN" "topic.dtd">\n'
        f"{xml_body}\n"
    )

    output_path.write_text(dita_content, encoding="utf-8")
    print(f"[SUCCESS] Converted {len(cals_tables)} table(s) -> {output_path.name}")


if __name__ == "__main__":
    script_dir = Path(__file__).resolve().parent
    convert_image_to_dita(
        script_dir / INPUT_IMAGE_NAME,
        script_dir / OUTPUT_DITA_NAME,
    )