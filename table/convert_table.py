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

# If neither Docling nor shaded-header detection identifies a header row:
# - False: keep all rows inside <tbody> (safe for headerless tables)
# - True: force the first row into <thead>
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

    pad = max(80, int(min(rgb_img.width, rgb_img.height) * 0.08))
    padded_img = ImageOps.expand(rgb_img, border=pad, fill=(255, 255, 255))

    tmp = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
    tmp_path = Path(tmp.name)
    tmp.close()
    padded_img.save(tmp_path, format="PNG")

    return padded_img, tmp_path


def split_text_into_lines(raw_text: str):
    """Clean raw text and preserve explicit line breaks as separate lines."""
    if not raw_text:
        return []
    lines = []
    for part in raw_text.splitlines():
        cleaned = " ".join(part.split())
        if cleaned:
            lines.append(cleaned)
    return lines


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

        anchors[(r0, c0)] = {
            "lines": split_text_into_lines(cell.text or ""),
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
                    "lines": [],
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

    # Prevent morerows from crossing from <thead> into <tbody> without overwriting valid cells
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
                        if (rr, cc) not in anchors:
                            anchors[(rr, cc)] = {
                                "lines": [],
                                "row_span": 1,
                                "col_span": 1,
                                "is_header": False,
                            }

    return thead_end


def build_cals_table_from_anchors(num_rows, num_cols, anchors):
    """
    Build a valid DITA CALS <table> element from normalized grid anchors.
    Cells with multiple lines emit separate <p> elements inside <entry>.
    """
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
                lines = cell["lines"]

                if len(lines) == 1:
                    entry_el.text = lines[0]
                elif len(lines) > 1:
                    for line in lines:
                        p_el = ET.SubElement(entry_el, "p")
                        p_el.text = line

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


def group_fragments_into_lines(fragments):
    """
    Cluster OCR text boxes inside a single cell into ordered visual lines.
    Each fragment starts with (center_y, center_x, box_h, text, ...).
    """
    if not fragments:
        return []

    sorted_by_y = sorted(fragments, key=lambda f: f[0])
    line_groups = []

    for frag in sorted_by_y:
        cy = frag[0]
        if not line_groups:
            line_groups.append([frag])
            continue

        current_line = line_groups[-1]
        mean_y = sum(item[0] for item in current_line) / len(current_line)
        mean_h = sum(item[2] for item in current_line) / len(current_line)
        y_threshold = max(8.0, mean_h * 0.55)

        if abs(cy - mean_y) <= y_threshold:
            current_line.append(frag)
        else:
            line_groups.append([frag])

    lines = []
    for group in line_groups:
        group.sort(key=lambda f: f[1])
        joined = " ".join(f[3] for f in group).strip()
        if joined:
            lines.append(joined)

    return lines


def detect_shaded_first_row(table_rgb, row_ys, col_xs):
    """
    Return True if row 0 has a distinctly different background fill color
    compared to subsequent rows (and is not uniform or zebra-striped).
    """
    num_rows = len(row_ys) - 1
    num_cols = len(col_xs) - 1
    if num_rows < 2 or num_cols < 1:
        return False

    row_bg_colors = []
    for r in range(min(num_rows, 3)):
        y0, y1 = row_ys[r], row_ys[r + 1]
        pad_y = max(3, int((y1 - y0) * 0.15))
        if y1 - pad_y <= y0 + pad_y:
            return False

        samples = []
        for c in range(num_cols):
            x0, x1 = col_xs[c], col_xs[c + 1]
            pad_x = max(3, int((x1 - x0) * 0.15))
            if x1 - pad_x <= x0 + pad_x:
                continue
            patch = table_rgb[y0 + pad_y : y1 - pad_y, x0 + pad_x : x1 - pad_x]
            if patch.size > 0:
                samples.append(np.median(patch.reshape(-1, 3), axis=0))

        if not samples:
            return False
        row_bg_colors.append(np.median(np.vstack(samples), axis=0))

    dist_0_1 = float(np.linalg.norm(row_bg_colors[0] - row_bg_colors[1]))
    if dist_0_1 < 18.0:
        return False

    if len(row_bg_colors) >= 3:
        dist_0_2 = float(np.linalg.norm(row_bg_colors[0] - row_bg_colors[2]))
        if dist_0_2 < 18.0:
            # Matches alternating zebra stripes rather than a unique header fill
            return False

    return True


def build_ocr_row_chunks(num_rows, row_ys, region_bounds, max_chunk_height=1400):
    """
    Partition tall tables into horizontal row chunks aligned to row boundaries
    without splitting vertically merged cells across chunks.
    """
    row_max_end = list(range(1, num_rows + 1))
    for r0, r1, _, _ in region_bounds.values():
        for rr in range(r0, r1 + 1):
            if r1 + 1 > row_max_end[rr]:
                row_max_end[rr] = r1 + 1

    def expand_boundary(start_row, end_row):
        while True:
            new_end = end_row
            for rr in range(start_row, end_row):
                if row_max_end[rr] > new_end:
                    new_end = row_max_end[rr]
            if new_end == end_row:
                return end_row
            end_row = new_end

    chunks = []
    r_start = 0
    while r_start < num_rows:
        r_end = expand_boundary(r_start, r_start + 1)
        while r_end < num_rows:
            candidate_end = expand_boundary(r_start, r_end + 1)
            if row_ys[candidate_end] - row_ys[r_start] > max_chunk_height:
                break
            r_end = candidate_end
        chunks.append((r_start, r_end))
        r_start = r_end

    return chunks


def extract_solid_bordered_grid(pil_rgb_img: Image.Image):
    """
    Detect tables with continuous solid internal borders using OpenCV + RapidOCR.
    Returns a CALS <table> element for genuine full-grid bordered tables,
    or None if the table is borderless, ASCII-dashed, or has an unbordered body
    (so execution safely delegates to Docling TableFormer).
    """
    from rapidocr import EngineType, RapidOCR

    rgb_np = np.array(pil_rgb_img)
    gray = cv2.cvtColor(rgb_np, cv2.COLOR_RGB2GRAY)
    img_h, img_w = gray.shape

    binary = cv2.adaptiveThreshold(
        gray,
        255,
        cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
        cv2.THRESH_BINARY_INV,
        31,
        7,
    )

    # Long kernels isolate the main table grid skeleton while rejecting text and ASCII dashes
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

    h_proj = np.count_nonzero(roi_h, axis=1)
    v_proj = np.count_nonzero(roi_v, axis=0)

    h_indices = np.where(h_proj >= max(20, int(tw * 0.08)))[0]
    v_indices = np.where(v_proj >= max(20, int(th * 0.08)))[0]

    row_ys = cluster_line_positions(h_indices, min(15, max(5, th // 150)))
    col_xs = cluster_line_positions(v_indices, min(15, max(5, tw // 150)))

    # Require at least 2 rows and 2 columns of solid borders
    if len(row_ys) < 3 or len(col_xs) < 3:
        return None

    num_rows = len(row_ys) - 1
    num_cols = len(col_xs) - 1

    # Use shorter directional kernels for cell-wall presence testing so thin or dashed
    # cell dividers are preserved while curved text glyphs are still filtered out
    row_heights = [row_ys[i + 1] - row_ys[i] for i in range(num_rows)]
    col_widths = [col_xs[i + 1] - col_xs[i] for i in range(num_cols)]
    med_row_h = int(np.median(row_heights))
    med_col_w = int(np.median(col_widths))

    wall_h_len = max(12, min(35, med_col_w // 4))
    wall_v_len = max(12, min(35, med_row_h // 4))

    roi_binary = binary[ty : ty + th, tx : tx + tw]
    short_h = cv2.morphologyEx(
        roi_binary,
        cv2.MORPH_OPEN,
        cv2.getStructuringElement(cv2.MORPH_RECT, (wall_h_len, 1)),
    )
    short_v = cv2.morphologyEx(
        roi_binary,
        cv2.MORPH_OPEN,
        cv2.getStructuringElement(cv2.MORPH_RECT, (1, wall_v_len)),
    )

    dilated_h = cv2.dilate(cv2.bitwise_or(roi_h, short_h), np.ones((7, 3), np.uint8))
    dilated_v = cv2.dilate(cv2.bitwise_or(roi_v, short_v), np.ones((3, 7), np.uint8))

    # Disjoint-set union merges atomic cells wherever internal borders are absent
    parent = {(r, c): (r, c) for r in range(num_rows) for c in range(num_cols)}

    def find(node):
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            if ra < rb:
                parent[rb] = ra
            else:
                parent[ra] = rb

    band = max(5, min(14, min(tw, th) // 180))
    wall_threshold = 0.45

    # Horizontal merge detection (missing vertical walls)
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

    # Vertical merge detection (missing horizontal walls)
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

    raw_regions = {}
    for r in range(num_rows):
        for c in range(num_cols):
            root = find((r, c))
            raw_regions.setdefault(root, []).append((r, c))

    # Enforce strict rectangular regions required by CALS:
    # Decompose non-rectangular components (e.g., L-shaped unbordered header/index strips)
    # into atomic 1x1 cells so they never swallow or overwrite inner table cells.
    cell_to_region = {}
    region_bounds = {}
    for root, cells in raw_regions.items():
        r0 = min(r for r, _ in cells)
        r1 = max(r for r, _ in cells)
        c0 = min(c for _, c in cells)
        c1 = max(c for _, c in cells)
        is_rectangle = len(cells) == (r1 - r0 + 1) * (c1 - c0 + 1)

        if is_rectangle:
            region_bounds[root] = (r0, r1, c0, c1)
            for cell_coord in cells:
                cell_to_region[cell_coord] = root
        else:
            for cell_coord in cells:
                rr, cc = cell_coord
                region_bounds[cell_coord] = (rr, rr, cc, cc)
                cell_to_region[cell_coord] = cell_coord

    # Use PyTorch backend (already installed and cached by Docling) instead of onnxruntime
    ocr_engine = RapidOCR(
        params={
            "Det.engine_type": EngineType.TORCH,
            "Cls.engine_type": EngineType.TORCH,
            "Rec.engine_type": EngineType.TORCH,
        }
    )

    # Chunk tall tables into high-resolution strips so small cell text is never downscaled away
    chunks = build_ocr_row_chunks(num_rows, row_ys, region_bounds, max_chunk_height=1400)
    region_texts = {reg_id: [] for reg_id in region_bounds}

    strip_x0 = max(0, tx - 10)
    strip_x1 = min(img_w, tx + tw + 10)

    for r_start, r_end in chunks:
        strip_y0 = max(0, ty + row_ys[r_start] - 6)
        strip_y1 = min(img_h, ty + row_ys[r_end] + 6)
        strip_bgr = cv2.cvtColor(rgb_np[strip_y0:strip_y1, strip_x0:strip_x1], cv2.COLOR_RGB2BGR)

        ocr_items = extract_ocr_items(ocr_engine(strip_bgr))
        for box, txt in ocr_items:
            x_min = float(np.min(box[:, 0])) + strip_x0 - tx
            x_max = float(np.max(box[:, 0])) + strip_x0 - tx
            center_x = float(np.mean(box[:, 0])) + strip_x0 - tx
            center_y = float(np.mean(box[:, 1])) + strip_y0 - ty
            box_h = max(1.0, float(np.max(box[:, 1]) - np.min(box[:, 1])))

            if not (row_ys[r_start] <= center_y <= row_ys[r_end]):
                continue

            r_idx = None
            for r in range(r_start, r_end):
                if row_ys[r] <= center_y <= row_ys[r + 1]:
                    r_idx = r
                    break

            c_idx = None
            for c in range(num_cols):
                if col_xs[c] <= center_x <= col_xs[c + 1]:
                    c_idx = c
                    break

            if r_idx is not None and c_idx is not None:
                reg_id = cell_to_region[(r_idx, c_idx)]
                region_texts[reg_id].append((center_y, center_x, box_h, txt, x_min, x_max))

    # Split unbordered single-row header strips (e.g., A B C D E F) when distinct OCR boxes
    # sit cleanly inside individual columns without crossing internal column boundaries
    final_region_bounds = {}
    final_region_texts = {}
    for reg_id, (r0, r1, c0, c1) in region_bounds.items():
        fragments = region_texts[reg_id]
        col_span = c1 - c0 + 1

        should_split = False
        if r0 == r1 and col_span >= 3 and len(fragments) >= 3:
            crosses_boundary = False
            occupied_cols = set()
            for frag in fragments:
                _, cx, _, _, x_min, x_max = frag
                for boundary_c in range(c0 + 1, c1 + 1):
                    bx = col_xs[boundary_c]
                    if x_min < bx - 4 and x_max > bx + 4:
                        crosses_boundary = True
                        break
                if crosses_boundary:
                    break
                for cc in range(c0, c1 + 1):
                    if col_xs[cc] <= cx <= col_xs[cc + 1]:
                        occupied_cols.add(cc)
                        break

            if not crosses_boundary and len(occupied_cols) >= max(3, col_span // 2):
                should_split = True

        if should_split:
            for cc in range(c0, c1 + 1):
                final_region_bounds[(r0, cc)] = (r0, r0, cc, cc)
                final_region_texts[(r0, cc)] = []
            for frag in fragments:
                cx = frag[1]
                for cc in range(c0, c1 + 1):
                    if col_xs[cc] <= cx <= col_xs[cc + 1]:
                        final_region_texts[(r0, cc)].append(frag)
                        break
        else:
            final_region_bounds[reg_id] = (r0, r1, c0, c1)
            final_region_texts[reg_id] = fragments

    table_rgb = rgb_np[ty : ty + th, tx : tx + tw]
    first_row_is_shaded = detect_shaded_first_row(table_rgb, row_ys, col_xs)

    anchors = {}
    row_multiline_counts = {r: 0 for r in range(num_rows)}

    for reg_id, (r0, r1, c0, c1) in final_region_bounds.items():
        cell_lines = group_fragments_into_lines(final_region_texts[reg_id])

        # Track unmerged cells with 5+ stacked text lines to detect borderless bodies
        if r0 == r1 and len(cell_lines) >= 5:
            row_multiline_counts[r0] += 1

        anchors[(r0, c0)] = {
            "lines": cell_lines,
            "row_span": r1 - r0 + 1,
            "col_span": c1 - c0 + 1,
            "is_header": (r0 == 0 and first_row_is_shaded),
        }

    # Safeguard: if multiple columns in the same single row contain 5+ stacked lines,
    # this is likely a frame-only table whose body rows have no horizontal borders.
    if any(count >= 2 for count in row_multiline_counts.values()):
        print("[INFO] Detected borderless multi-row body inside outer frame; delegating to Docling.")
        return None

    return build_cals_table_from_anchors(num_rows, num_cols, anchors)


def convert_image_to_dita(image_path: Path, output_path: Path):
    """
    Convert a table image to DITA CALS XML:
    1. Try exact solid-bordered grid detection (OpenCV + RapidOCR) first.
    2. Fall back automatically to Docling TableFormer (ACCURATE mode) for
       borderless, ASCII-dashed, or partial-border tables.
    """
    if not image_path.exists():
        print(f"[ERROR] Input image not found: {image_path}")
        sys.exit(1)

    print(f"[INFO] Preprocessing image (white background + margins): {image_path.name}")
    padded_img, temp_image_path = preprocess_image_for_detection(image_path)

    cals_tables = []

    try:
        print("[INFO] Checking for solid full-grid borders (OpenCV + RapidOCR)...")
        bordered_table = extract_solid_bordered_grid(padded_img)

        if bordered_table is not None:
            print("[INFO] Solid bordered grid detected. Preserving exact cell borders and multi-line <p> elements.")
            cals_tables.append(bordered_table)
        else:
            print(f"[INFO] No full solid grid detected. Running Docling (TableFormer ACCURATE mode) for: {image_path.name}")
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
    finally:
        temp_image_path.unlink(missing_ok=True)

    if not cals_tables:
        print("[ERROR] No tables were detected in template.png.")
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