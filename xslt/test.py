import fitz  # pip install PyMuPDF
import re
from html import escape

def slugify(text):
    return re.sub(r'[^a-z0-9]+', '_', text.lower()).strip('_')

def pdf_to_monolithic_book_html(pdf_path, output_html_path, book_title="HAPS Reference Manual", start_page=1, end_page=None):
    doc = fitz.open(pdf_path)
    if end_page is None or end_page > len(doc):
        end_page = len(doc)

    # 1. قراءة شجرة الـ Bookmarks لبناء خريطة العناوين (الأب -> الابن)
    # ملاحظة: h1 محجوز لعنوان الكتاب، لذلك المستوى 1 في الـ PDF يصبح h2، والمستوى 2 يصبح h3...
    toc = doc.get_toc()
    toc_map = {}  # (page_num, normalized_title) -> heading_level (2..6)
    page_primary_id = {}  # لحفظ أول معرّف (id) في كل صفحة لاستخدامه في الروابط الداخلية

    for level, title, page in toc:
        clean_t = re.sub(r'\s+', ' ', title).strip()
        h_level = min(level + 1, 6)  # المستوى 1 -> h2 ، الحد الأقصى h6
        toc_map[(page, clean_t.lower())] = h_level
        if page not in page_primary_id:
            page_primary_id[page] = slugify(clean_t)

    html_lines = [
        '<!DOCTYPE html>',
        '<html lang="en">',
        '<head>',
        f'  <title>{escape(book_title)}</title>',
        '  <meta http-equiv="Content-Type" content="text/html; charset=UTF-8"/>',
        '</head>',
        '<body>',
        f'  <h1>{escape(book_title)}</h1>'
    ]

    # متغيرات تتبع الحالة (State Machine) لضمان إغلاق القوائم والحاويات بشكل سليم
    in_ul = False
    in_ol = False
    in_dl = False
    in_note_div = False
    current_h_level = 2  # لتجنب القفز غير القانوني في مستويات العناوين
    fig_counter = 1

    def close_open_structures(close_note=False):
        nonlocal in_ul, in_ol, in_dl, in_note_div
        if in_ul: html_lines.append('  </ul>'); in_ul = False
        if in_ol: html_lines.append('  </ol>'); in_ol = False
        if in_dl: html_lines.append('  </dl>'); in_dl = False
        if close_note and in_note_div:
            html_lines.append('  </div>')
            in_note_div = False

    # دالة مساعدة لإدراج الروابط (<a>) داخل النص بناءً على إحداثيات الروابط في الـ PDF
    def inject_links_into_line(line_spans, page_links):
        result_parts = []
        for span in line_spans:
            s_text = escape(span["text"])
            if not s_text.strip():
                result_parts.append(s_text)
                continue
            s_rect = fitz.Rect(span["bbox"])
            matched_href = None
            for lnk in page_links:
                if s_rect.intersects(lnk["rect"]):
                    matched_href = lnk["href"]
                    break
            if matched_href:
                result_parts.append(f'<a href="{escape(matched_href)}">{s_text}</a>')
            else:
                result_parts.append(s_text)
        return "".join(result_parts).strip()

    # 2. المرور على صفحات المستند بالترتيب
    for page_idx in range(start_page - 1, end_page):
        page_num = page_idx + 1
        page = doc[page_idx]
        p_rect = page.rect

        # استبعاد الترويسة العلوية (12%) والتذييل السفلي (10%)
        clip_rect = fitz.Rect(0, p_rect.height * 0.12, p_rect.width, p_rect.height * 0.90)

        # أ) استخراج الروابط (الخارجية والداخلية) في هذه الصفحة
        page_links = []
        for lnk in page.get_links():
            l_rect = fitz.Rect(lnk["from"])
            if lnk.get("uri"):
                page_links.append({"rect": l_rect, "href": lnk["uri"]})
            elif lnk.get("page") is not None:
                target_p = lnk["page"] + 1
                target_id = page_primary_id.get(target_p, f"page_{target_p}")
                page_links.append({"rect": l_rect, "href": f"#{target_id}"})

        elements = []

        # ب) استخراج الجداول بدون CSS
        tables = page.find_tables(clip=clip_rect)
        table_bboxes = [fitz.Rect(t.bbox) for t in tables]
        for t in tables:
            elements.append(("table", t.bbox[1], t.extract()))

        # ج) استخراج الكتل النصية والصور
        blocks = page.get_text("dict", clip=clip_rect)["blocks"]
        for b in blocks:
            b_rect = fitz.Rect(b["bbox"])
            if any(b_rect.intersects(tb) for tb in table_bboxes):
                continue

            if b["type"] == 1:  # صورة
                elements.append(("image", b["bbox"][1], None))
                continue

            if b["type"] == 0:  # نص
                raw_lines = []
                html_lines_in_block = []
                max_font = 0
                is_bold = False

                for line in b["lines"]:
                    plain_l = "".join(sp["text"] for sp in line["spans"]).strip()
                    if not plain_l:
                        continue
                    raw_lines.append(plain_l)
                    html_l = inject_links_into_line(line["spans"], page_links)
                    html_lines_in_block.append(html_l)

                    for sp in line["spans"]:
                        if sp["size"] > max_font:
                            max_font = sp["size"]
                        if "bold" in sp["font"].lower() or (sp["flags"] & 16):
                            is_bold = True

                raw_text = re.sub(r'\s+', ' ', " ".join(raw_lines)).strip()
                html_text = re.sub(r'\s+', ' ', " ".join(html_lines_in_block)).strip()

                if not raw_text:
                    continue
                # تجاهل الحروف المفردة الطائرة داخل الرسوم الهندسية
                if len(raw_text) < 3 and max_font < 9.5:
                    continue
                # تجاهل كلمة Appendix A المنفردة
                if re.match(r'^Appendix\s+[A-Z]$', raw_text, re.IGNORECASE):
                    continue

                elements.append(("text", b["bbox"][1], (raw_text, html_text, max_font, is_bold)))

        # ترتيب جميع عناصر الصفحة عمودياً حسب إحداثي Y
        elements.sort(key=lambda x: x[1])

        # 3. تحويل العناصر إلى HTML متسلسل
        for el_type, y_pos, content in elements:
            if el_type == "image":
                close_open_structures(close_note=False)
                html_lines.append(f'  <figure id="fig_{fig_counter}">')
                html_lines.append(f'    <img src="images/placeholder_{fig_counter}.png" alt="Figure {fig_counter}"/>')
                html_lines.append(f'    <figcaption>Figure {fig_counter}: Replace with caption</figcaption>')
                html_lines.append('  </figure>')
                fig_counter += 1

            elif el_type == "table":
                close_open_structures(close_note=True)
                html_lines.append('  <table>')
                for r_idx, row in enumerate(content):
                    if r_idx == 0:
                        html_lines.append('    <thead><tr>')
                        for cell in row:
                            html_lines.append(f'      <th>{escape((cell or "").strip())}</th>')
                        html_lines.append('    </tr></thead>')
                        html_lines.append('    <tbody>')
                    else:
                        html_lines.append('    <tr>')
                        for cell in row:
                            html_lines.append(f'      <td>{escape((cell or "").strip())}</td>')
                        html_lines.append('    </tr>')
                html_lines.append('    </tbody>')
                html_lines.append('  </table>')

            elif el_type == "text":
                raw_text, html_text, font_size, is_bold = content
                norm_key = (page_num, raw_text.lower())

                # 1) فحص ما إذا كان النص عنواناً في شجرة الـ Bookmarks أو عنواناً فرعياً بالخط العريض
                detected_h = None
                if norm_key in toc_map:
                    detected_h = toc_map[norm_key]
                elif is_bold and len(raw_text) < 90 and not raw_text.endswith('.'):
                    if font_size >= 16: detected_h = 2
                    elif font_size >= 13.5: detected_h = 3
                    elif font_size >= 11.5: detected_h = 4
                    elif font_size >= 10.5: detected_h = 5

                if detected_h is not None:
                    close_open_structures(close_note=True)
                    # منع القفز غير المتسلسل (مثلاً من h2 إلى h4 مباشرة)
                    if detected_h > current_h_level + 1:
                        detected_h = current_h_level + 1
                    current_h_level = detected_h
                    h_id = slugify(raw_text)
                    html_lines.append(f'  <h{detected_h} id="{h_id}">{escape(raw_text)}</h{detected_h}>')
                    continue

                # 2) فحص صناديق التنبيهات (IMPORTANT / WARNING / CAUTION) كما في book.html
                note_match = re.match(r'^(IMPORTANT!?|WARNING!?|CAUTION!?|NOTE:?)\s*(.*)$', raw_text, re.IGNORECASE)
                if note_match:
                    close_open_structures(close_note=True)
                    n_type = note_match.group(1).lower().rstrip('!:')
                    rem_text = note_match.group(2).strip()
                    css_class = "note important" if "important" in n_type else f"note {n_type}"
                    html_lines.append(f'  <div class="{css_class}">')
                    in_note_div = True
                    if rem_text:
                        html_lines.append(f'    <p>{escape(rem_text)}</p>')
                    continue

                # 3) فحص القوائم النقطية (<ul>)
                if raw_text.startswith(("•", "▪", "▫")):
                    if in_ol: html_lines.append('  </ol>'); in_ol = False
                    if in_dl: html_lines.append('  </dl>'); in_dl = False
                    if not in_ul: html_lines.append('  <ul>'); in_ul = True
                    clean_li = re.sub(r'^[•▪▫]\s*', '', html_text)
                    html_lines.append(f'    <li>{clean_li}</li>')
                    continue

                # 4) فحص القوائم الرقمية (<ol>)
                if re.match(r'^\d+\.\s+', raw_text):
                    if in_ul: html_lines.append('  </ul>'); in_ul = False
                    if in_dl: html_lines.append('  </dl>'); in_dl = False
                    if not in_ol: html_lines.append('  <ol>'); in_ol = True
                    clean_li = re.sub(r'^\d+\.\s+', '', html_text)
                    html_lines.append(f'    <li>{clean_li}</li>')
                    continue

                # 5) فحص قوائم التعريفات (<dl><dt><dd>) مثل: "12V - This is..."
                dl_match = re.match(r'^([A-Z0-9_/]+(?:\s+Pins)?)\s+-\s+(.*)$', html_text)
                if dl_match:
                    if in_ul: html_lines.append('  </ul>'); in_ul = False
                    if in_ol: html_lines.append('  </ol>'); in_ol = False
                    if not in_dl: html_lines.append('  <dl>'); in_dl = True
                    dt_term, dd_desc = dl_match.groups()
                    html_lines.append(f'    <dt>{dt_term}</dt>')
                    html_lines.append(f'    <dd>{dd_desc}</dd>')
                    continue

                # 6) فقرة عادية (<p>)
                close_open_structures(close_note=False)
                html_lines.append(f'  <p>{html_text}</p>')

    close_open_structures(close_note=True)
    html_lines.extend(['</body>', '</html>'])

    with open(output_html_path, 'w', encoding='utf-8') as f:
        f.write('\n'.join(html_lines))

if __name__ == "__main__":
    pdf_to_monolithic_book_html(
        pdf_path="template.pdf",
        output_html_path="book.html",
        book_title="HAPS-200 6F Reference Manual"
    )