from __future__ import annotations

import argparse
import contextlib
from dataclasses import dataclass
import html
import io
import json
import math
import os
import re
import sys
from pathlib import Path
from datetime import datetime
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

import fitz

from app.logs.syslog import SysLog
from config.pipeline import pipeline_conf


ROOT_DIR = pipeline_conf.root_dir
ORIGIN_PDF_DIR = pipeline_conf.origin_pdf_dir
ORIGIN_SVG_DIR = pipeline_conf.origin_svg_dir
ORIGIN_BBOX_SVG_DIR = pipeline_conf.origin_bbox_svg_dir
RESULTS_DIR = pipeline_conf.result_dir
PRE_BOX_DIR = ORIGIN_BBOX_SVG_DIR
SVG_DIR = ORIGIN_SVG_DIR
LOGGER = SysLog(mark="pdf_pipeline")
TABLE_JSON_NAME = "tables.json"


@dataclass(frozen=True)
class Box:
    x0: float
    y0: float
    x1: float
    y1: float

    @property
    def width(self) -> float:
        return self.x1 - self.x0

    @property
    def height(self) -> float:
        return self.y1 - self.y0

    @property
    def area(self) -> float:
        return self.width * self.height

    def pad(self, amount: float, max_width: float, max_height: float) -> "Box":
        return Box(
            max(0.0, self.x0 - amount),
            max(0.0, self.y0 - amount),
            min(max_width, self.x1 + amount),
            min(max_height, self.y1 + amount),
        )

    def intersects(self, other: "Box") -> bool:
        return not (
            self.x1 < other.x0
            or other.x1 < self.x0
            or self.y1 < other.y0
            or other.y1 < self.y0
        )

    def union(self, other: "Box") -> "Box":
        return Box(
            min(self.x0, other.x0),
            min(self.y0, other.y0),
            max(self.x1, other.x1),
            max(self.y1, other.y1),
        )

    def contains(self, other: "Box", tolerance: float = 0.0) -> bool:
        return (
            self.x0 - tolerance <= other.x0
            and self.y0 - tolerance <= other.y0
            and self.x1 + tolerance >= other.x1
            and self.y1 + tolerance >= other.y1
        )


@dataclass
class SelectionCandidate:
    element: ET.Element
    element_type: str
    stroke: str
    fill: str
    raw_box: Box
    final_box: Box
    transform_chain: list[str]
    is_selection: bool
    reason: str


SVG_NS = {"svg": "http://www.w3.org/2000/svg"}
PRE_BOX_COLORS = [
    "#d97706",
    "#059669",
    "#2563eb",
    "#dc2626",
    "#7c3aed",
    "#0891b2",
    "#65a30d",
    "#ea580c",
]
AI_REGION_SCHEMA = {
    "content_type": [
        "structure_diagram",
        "table_data",
        "title_block",
        "stamp_or_mark",
        "unknown",
    ],
    "subtype_examples": [
        "top_view_structure",
        "front_side_view_structure",
        "side_view_structure",
        "torque_speed_curve",
        "power_wire_connector_table",
        "feedback_wire_connector_table",
        "product_nameplate",
        "performance_parameter_table",
        "brake_performance_table",
        "reducer_performance_table",
        "revision_and_title_block",
        "product_title_block",
        "controlled_stamp",
        "manual_selection",
    ],
}


def _log_info(message: str) -> None:
    LOGGER.log(message)


def _log_warn(message: str) -> None:
    LOGGER.warn(message)


def _log_error(message: str) -> None:
    LOGGER.error(message)


def _prefix_svg_ids(svg: str, prefix: str) -> str:
    """Avoid duplicate ids when multiple PDF pages are embedded in one SVG."""
    ids = set(re.findall(r'\bid="([^"]+)"', svg))
    if not ids:
        return svg

    def prefixed(identifier: str) -> str:
        return f"{prefix}{identifier}"

    for identifier in sorted(ids, key=len, reverse=True):
        escaped = re.escape(identifier)
        svg = re.sub(rf'\bid="{escaped}"', f'id="{prefixed(identifier)}"', svg)
        svg = re.sub(rf'="#{escaped}"', f'="#{prefixed(identifier)}"', svg)
        svg = re.sub(rf'url\(\s*#{escaped}\s*\)', f"url(#{prefixed(identifier)})", svg)
    return svg


def _svg_inner(svg: str) -> str:
    root_match = re.search(r"<(?:[\w.-]+:)?svg\b[^>]*>", svg, flags=re.S)
    end_match = re.search(r"</(?:[\w.-]+:)?svg>\s*$", svg, flags=re.S)
    end = end_match.start() if end_match else -1
    if root_match is None or end == -1:
        raise ValueError("Unexpected SVG output from PyMuPDF.")
    return svg[root_match.end() : end].strip()


def _svg_root_namespace_attrs(svg: str) -> str:
    match = re.search(r"<(?:[\w.-]+:)?svg\b([^>]*)>", svg, flags=re.S)
    if not match:
        raise ValueError("SVG root element not found.")
    attrs = match.group(1)
    namespace_attrs = re.findall(r'\s+xmlns(?::[\w.-]+)?="[^"]+"', attrs)
    return "".join(namespace_attrs)


def _parse_svg_attrs(tag: str) -> dict[str, str]:
    return dict(re.findall(r'\b([\w:.-]+)="([^"]*)"', tag))


def _parse_svg_number(value: str | None) -> float | None:
    if value is None:
        return None
    match = re.match(r"^\s*([-+]?\d*\.?\d+(?:[eE][-+]?\d+)?)", value)
    if not match:
        return None
    try:
        return float(match.group(1))
    except ValueError:
        return None


def _svg_local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _parse_style_attr(style: str) -> dict[str, str]:
    data: dict[str, str] = {}
    for item in style.split(";"):
        if ":" not in item:
            continue
        key, value = item.split(":", 1)
        data[key.strip()] = value.strip()
    return data


def _element_paint_value(element: ET.Element, name: str, default: str = "") -> str:
    value = element.attrib.get(name)
    if value:
        return value.strip()
    style = element.attrib.get("style", "")
    style_map = _parse_style_attr(style)
    return style_map.get(name, default).strip()


def _normalize_color(value: str) -> str:
    color = value.strip().lower()
    if not color:
        return ""
    named = {
        "black": "#000000",
        "none": "none",
        "transparent": "none",
    }
    if color in named:
        return named[color]
    if re.fullmatch(r"#[0-9a-f]{3}", color):
        return "#" + "".join(ch * 2 for ch in color[1:])
    rgb_match = re.fullmatch(
        r"rgb\(\s*(\d{1,3})\s*[, ]\s*(\d{1,3})\s*[, ]\s*(\d{1,3})\s*\)",
        color,
    )
    if rgb_match:
        try:
            r, g, b = [max(0, min(255, int(part))) for part in rgb_match.groups()]
            return f"#{r:02x}{g:02x}{b:02x}"
        except ValueError:
            return color
    return color


def _is_black_stroke(value: str) -> bool:
    color = _normalize_color(value)
    return color in {"#000000", "#000"}


def _affine_identity() -> tuple[float, float, float, float, float, float]:
    return (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)


def _affine_multiply(
    left: tuple[float, float, float, float, float, float],
    right: tuple[float, float, float, float, float, float],
) -> tuple[float, float, float, float, float, float]:
    a1, b1, c1, d1, e1, f1 = left
    a2, b2, c2, d2, e2, f2 = right
    return (
        a1 * a2 + c1 * b2,
        b1 * a2 + d1 * b2,
        a1 * c2 + c1 * d2,
        b1 * c2 + d1 * d2,
        a1 * e2 + c1 * f2 + e1,
        b1 * e2 + d1 * f2 + f1,
    )


def _apply_affine(
    matrix: tuple[float, float, float, float, float, float], x: float, y: float
) -> tuple[float, float]:
    a, b, c, d, e, f = matrix
    return (a * x + c * y + e, b * x + d * y + f)


def _parse_transform(transform: str) -> tuple[float, float, float, float, float, float]:
    matrix = _affine_identity()
    for name, raw_values in re.findall(r"([a-zA-Z]+)\s*\(([^)]*)\)", transform):
        parts = [part for part in re.split(r"[\s,]+", raw_values.strip()) if part]
        try:
            values = [float(part) for part in parts]
        except ValueError:
            continue
        name = name.lower()
        step = _affine_identity()
        if name == "matrix" and len(values) == 6:
            step = tuple(values)  # type: ignore[assignment]
        elif name == "translate" and values:
            tx = values[0]
            ty = values[1] if len(values) > 1 else 0.0
            step = (1.0, 0.0, 0.0, 1.0, tx, ty)
        elif name == "scale" and values:
            sx = values[0]
            sy = values[1] if len(values) > 1 else sx
            step = (sx, 0.0, 0.0, sy, 0.0, 0.0)
        elif name == "rotate" and values:
            angle = math.radians(values[0])
            cos_v = math.cos(angle)
            sin_v = math.sin(angle)
            rotate_only = (cos_v, sin_v, -sin_v, cos_v, 0.0, 0.0)
            if len(values) >= 3:
                cx, cy = values[1], values[2]
                step = _affine_multiply(
                    _affine_multiply((1.0, 0.0, 0.0, 1.0, cx, cy), rotate_only),
                    (1.0, 0.0, 0.0, 1.0, -cx, -cy),
                )
            else:
                step = rotate_only
        elif name == "skewx" and values:
            step = (1.0, 0.0, math.tan(math.radians(values[0])), 1.0, 0.0, 0.0)
        elif name == "skewy" and values:
            step = (1.0, math.tan(math.radians(values[0])), 0.0, 1.0, 0.0, 0.0)
        matrix = _affine_multiply(matrix, step)
    return matrix


def _transform_chain(
    element: ET.Element, parent_map: dict[ET.Element, ET.Element]
) -> tuple[list[str], tuple[float, float, float, float, float, float]]:
    chain: list[str] = []
    cursor: ET.Element | None = element
    while cursor is not None:
        transform = cursor.attrib.get("transform", "").strip()
        if transform:
            chain.append(transform)
        cursor = parent_map.get(cursor)
    chain.reverse()
    matrix = _affine_identity()
    for transform in chain:
        matrix = _affine_multiply(matrix, _parse_transform(transform))
    return chain, matrix


def _transform_box(
    box: Box, matrix: tuple[float, float, float, float, float, float]
) -> Box:
    corners = [
        _apply_affine(matrix, box.x0, box.y0),
        _apply_affine(matrix, box.x1, box.y0),
        _apply_affine(matrix, box.x1, box.y1),
        _apply_affine(matrix, box.x0, box.y1),
    ]
    xs = [point[0] for point in corners]
    ys = [point[1] for point in corners]
    return Box(min(xs), min(ys), max(xs), max(ys))


def _rect_candidate_from_element(
    element: ET.Element, parent_map: dict[ET.Element, ET.Element]
) -> SelectionCandidate | None:
    if _svg_local_name(element.tag) != "rect":
        return None
    try:
        x = float(element.attrib.get("x", "0"))
        y = float(element.attrib.get("y", "0"))
        width = float(element.attrib["width"])
        height = float(element.attrib["height"])
    except (KeyError, ValueError):
        return None
    raw_box = Box(x, y, x + width, y + height)
    stroke = _element_paint_value(element, "stroke")
    fill = _element_paint_value(element, "fill", "none")
    chain, matrix = _transform_chain(element, parent_map)
    final_box = _transform_box(raw_box, matrix)

    if width <= 0 or height <= 0:
        return SelectionCandidate(element, "rect", stroke, fill, raw_box, final_box, chain, False, "non_positive_size")
    if final_box.width < 3 or final_box.height < 3:
        return SelectionCandidate(element, "rect", stroke, fill, raw_box, final_box, chain, False, "too_small")
    if not stroke:
        return SelectionCandidate(element, "rect", stroke, fill, raw_box, final_box, chain, False, "missing_stroke")
    if _is_black_stroke(stroke):
        return SelectionCandidate(element, "rect", stroke, fill, raw_box, final_box, chain, False, "black_stroke_excluded")
    normalized_fill = _normalize_color(fill)
    if normalized_fill not in {"", "none"}:
        return SelectionCandidate(element, "rect", stroke, fill, raw_box, final_box, chain, False, "filled_rect_excluded")
    return SelectionCandidate(element, "rect", stroke, fill, raw_box, final_box, chain, True, "non_black_outline_rect")


def _selection_rects(svg: str) -> tuple[list[SelectionCandidate], ET.ElementTree]:
    tree = ET.ElementTree(ET.fromstring(svg))
    root = tree.getroot()
    parent_map = {child: parent for parent in tree.iter() for child in parent}
    candidates: list[SelectionCandidate] = []
    for element in root.iter():
        candidate = _rect_candidate_from_element(element, parent_map)
        if candidate:
            candidates.append(candidate)
    selections = [candidate for candidate in candidates if candidate.is_selection]
    return selections, tree


def _svg_without_selection_boxes(svg: str) -> str:
    selections, tree = _selection_rects(svg)
    parent_map = {child: parent for parent in tree.iter() for child in parent}
    for selection in selections:
        parent = parent_map.get(selection.element)
        if parent is not None:
            parent.remove(selection.element)
    return ET.tostring(tree.getroot(), encoding="unicode")


def _svg_background_rect(box: Box) -> str:
    return (
        f'<rect x="{box.x0:g}" y="{box.y0:g}" width="{box.width:g}" '
        f'height="{box.height:g}" fill="#ffffff" stroke="none"/>\n'
    )


def _svg_docname(svg: str) -> str | None:
    match = re.search(r'sodipodi:docname="([^"]+)"', svg)
    if match:
        return match.group(1)
    return None


def _svg_canvas_size(svg: str) -> tuple[float, float]:
    match = re.search(r"<(?:[\w.-]+:)?svg\b[^>]*>", svg, flags=re.S)
    if not match:
        return 0.0, 0.0
    attrs = _parse_svg_attrs(match.group(0))
    width = _parse_svg_number(attrs.get("width"))
    height = _parse_svg_number(attrs.get("height"))
    if width and height:
        return width, height
    view_box = attrs.get("viewBox")
    if view_box:
        try:
            parts = [float(part) for part in view_box.replace(",", " ").split()]
            return parts[2], parts[3]
        except (IndexError, ValueError):
            pass
    return 0.0, 0.0


def _page_layout(svg: str) -> list[tuple[int, float, float, float, float]]:
    pages = []
    for match in re.finditer(r"<(?:[\w.-]+:)?svg\b[^>]*>", svg, flags=re.S):
        attrs = _parse_svg_attrs(match.group(0))
        if "y" not in attrs or "height" not in attrs:
            continue
        try:
            page_width = _parse_svg_number(attrs.get("width"))
            page_height = _parse_svg_number(attrs.get("height"))
            page_y = _parse_svg_number(attrs.get("y"))
            if page_width is None or page_height is None or page_y is None:
                continue
            pages.append(
                (
                    len(pages) + 1,
                    _parse_svg_number(attrs.get("x")) or 0.0,
                    page_y,
                    page_width,
                    page_height,
                )
            )
        except ValueError:
            continue
    return pages


def _box_page_info(box: Box, pages: list[tuple[int, float, float, float, float]]) -> tuple[int | None, Box, dict]:
    center_y = (box.y0 + box.y1) / 2
    for page_number, page_x, page_y, page_width, page_height in pages:
        if page_y <= center_y <= page_y + page_height:
            page_box = Box(box.x0 - page_x, box.y0 - page_y, box.x1 - page_x, box.y1 - page_y)
            page_info = {
                "page_number": page_number,
                "x": page_x,
                "y": page_y,
                "width": page_width,
                "height": page_height,
                "unit": "svg_user_unit",
            }
            return page_number, page_box, page_info
    return None, box, {}


def _find_source_pdf(svg: str) -> Path | None:
    docname = _svg_docname(svg)
    if not docname:
        return None
    candidate = ORIGIN_PDF_DIR / f"{Path(docname).stem}.pdf"
    if candidate.exists():
        return candidate
    matches = sorted(ORIGIN_PDF_DIR.glob(f"{Path(docname).stem}*.pdf"))
    return matches[0] if matches else None


def _extract_region_text(pdf_path: Path | None, page_number: int | None, page_box: Box) -> str:
    if pdf_path is None or page_number is None:
        return ""
    try:
        with fitz.open(pdf_path) as doc:
            if page_number < 1 or page_number > doc.page_count:
                return ""
            clip = fitz.Rect(page_box.x0, page_box.y0, page_box.x1, page_box.y1)
            return doc[page_number - 1].get_text("text", clip=clip).strip()
    except Exception:
        return ""


def _has_chinese(text: str) -> bool:
    return bool(re.search(r"[\u4e00-\u9fff]", text))


def _extract_json_object(text: str) -> dict:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end == -1 or end <= start:
            raise
        return json.loads(text[start : end + 1])


def _keyword_hint_region_type(text: str) -> tuple[str, str]:
    table_keywords = [
        "parameter",
        "values",
        "unit",
        "connector",
        "remarks",
        "引线",
        "参数",
        "单位",
        "性能",
        "型号",
        "备注",
    ]
    diagram_keywords = ["curve", "workspace", "视图", "曲线", "结构", "转矩", "转速"]
    lower_text = text.lower()
    if any(keyword in lower_text or keyword in text for keyword in table_keywords):
        return "table_data", "detected_table_or_specification"
    if any(keyword in lower_text or keyword in text for keyword in diagram_keywords):
        return "structure_diagram", "detected_diagram_or_curve"
    return "unknown", "manual_selection"


def _normalize_ai_content_type(value: str | None) -> str:
    if not value:
        return "unknown"
    normalized = value.strip().lower()
    return normalized if normalized in AI_REGION_SCHEMA["content_type"] else "unknown"


def _normalize_ai_subtype(value: str | None, content_type: str) -> str:
    if not value:
        return content_type or "manual_selection"
    cleaned = re.sub(r"[^a-z0-9_]+", "_", value.strip().lower()).strip("_")
    return cleaned or (content_type or "manual_selection")


def _deepseek_classify_regions(region_inputs: list[dict]) -> dict[str, dict]:
    api_key = _load_dotenv_key("DEEPSEEK_API_KEY")
    if not api_key:
        raise RuntimeError("DEEPSEEK_API_KEY is not configured.")

    prompt = (
        "You are classifying cropped regions from engineering drawing SVG files. "
        "Return JSON only. Classify each region using the allowed content_type values and a concise subtype. "
        "If a region is not confidently classifiable, use content_type='unknown'. "
        "Preserve each input id. Schema: "
        "{regions:[{id:string,content_type:string,subtype:string,semantic_role:string,display_title:string}]}. "
        f"Allowed content_type values: {json.dumps(AI_REGION_SCHEMA['content_type'])}. "
        f"Subtype examples: {json.dumps(AI_REGION_SCHEMA['subtype_examples'])}. "
        "Use engineering-document semantics such as structure views, connector tables, parameter tables, title blocks, "
        "controlled stamps, and nameplates when appropriate.\n"
        f"Input JSON:\n{json.dumps({'regions': region_inputs}, ensure_ascii=False)}"
    )
    payload = {
        "model": "deepseek-chat",
        "messages": [
            {"role": "system", "content": "Return valid JSON only."},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.1,
        "stream": False,
    }
    request = urllib.request.Request(
        "https://api.deepseek.com/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=120) as response:
        body = json.loads(response.read().decode("utf-8"))
    content = body["choices"][0]["message"]["content"]
    response_data = _extract_json_object(content)
    classified_regions = response_data.get("regions")
    if not isinstance(classified_regions, list):
        raise RuntimeError("AI region classification response is invalid.")

    results: dict[str, dict] = {}
    for item in classified_regions:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        content_type = _normalize_ai_content_type(item.get("content_type"))
        subtype = _normalize_ai_subtype(item.get("subtype"), content_type)
        semantic_role = _normalize_ai_subtype(item.get("semantic_role"), subtype)
        display_title = str(item.get("display_title") or "").strip()
        results[str(item["id"])] = {
            "content_type": content_type,
            "subtype": subtype,
            "semantic_role": semantic_role,
            "display_title": display_title,
        }
    return results


def _html_prompt_template() -> str:
    return (
        "你将收到一个 JSON，里面的 regions 数组描述了从工程图 SVG 中裁切出的区域。"
        "请根据每个 region 的 source_svg、bbox、page_number、has_chinese、content_type、subtype 和 reading_order "
        "重新排版生成一个可打印 HTML 页面。要求：1. 使用语义化 HTML 和独立 CSS；"
        "2. 页面尺寸使用 A4 或按 JSON canvas.aspect_ratio 自适应，CSS 中加入 @page 和 print 样式，确保可转 PDF；"
        "3. table_data 区域优先排成表格/参数区，structure_diagram 区域优先保留为图示卡片，stamp_or_mark/title_block 可作为页脚或附注；"
        "4. 每个 SVG 使用 <img> 引用，不要栅格化；5. 保持中文字体可读，建议 CSS 字体包含 SimSun、Microsoft YaHei、Noto Sans CJK SC；"
        "6. 输出完整 HTML，不要输出解释。"
    )


def _clean_cell_text(text: str | None) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _nearest_index(values: list[float], value: float, tolerance: float = 1.0) -> int:
    distances = [abs(item - value) for item in values]
    index = distances.index(min(distances))
    if distances[index] > tolerance:
        values.append(value)
        values.sort()
        return values.index(value)
    return index


def _table_cell_grid(table) -> list[list[dict]]:
    extracted = table.extract()
    row_edges = sorted({float(table.bbox[1]), float(table.bbox[3])})
    col_edges = sorted({float(table.bbox[0]), float(table.bbox[2])})
    for row in table.rows:
        if row.bbox:
            row_edges.extend([float(row.bbox[1]), float(row.bbox[3])])
        for cell_bbox in row.cells:
            if cell_bbox:
                col_edges.extend([float(cell_bbox[0]), float(cell_bbox[2])])
                row_edges.extend([float(cell_bbox[1]), float(cell_bbox[3])])
    row_edges = sorted({round(value, 3) for value in row_edges})
    col_edges = sorted({round(value, 3) for value in col_edges})

    cells_by_bbox: dict[tuple[float, float, float, float], dict] = {}
    for row_index, row in enumerate(table.rows):
        for col_index in range(table.col_count):
            cell_bbox = row.cells[col_index] if col_index < len(row.cells) else None
            if cell_bbox is None:
                continue
            bbox_key = tuple(round(float(value), 3) for value in cell_bbox)
            if bbox_key in cells_by_bbox:
                continue
            raw_text = ""
            if row_index < len(extracted) and col_index < len(extracted[row_index]):
                raw_text = _clean_cell_text(extracted[row_index][col_index])
            start_row = _nearest_index(row_edges, float(cell_bbox[1]))
            end_row = _nearest_index(row_edges, float(cell_bbox[3]))
            start_col = _nearest_index(col_edges, float(cell_bbox[0]))
            end_col = _nearest_index(col_edges, float(cell_bbox[2]))
            cells_by_bbox[bbox_key] = {
                "row": start_row,
                "col": start_col,
                "text": raw_text,
                "translated_text": raw_text,
                "bbox": [float(value) for value in cell_bbox],
                "rowspan": max(1, end_row - start_row),
                "colspan": max(1, end_col - start_col),
                "image_assets": [],
            }

    rows: list[list[dict]] = [[] for _ in range(max(1, len(row_edges) - 1))]
    for cell in sorted(cells_by_bbox.values(), key=lambda item: (item["row"], item["col"])):
        rows[cell["row"]].append(cell)
    return [row for row in rows if row]


def _restore_missing_table_columns(rows: list[list[dict]], table_bbox: tuple[float, float, float, float], col_count: int) -> None:
    if not rows:
        return
    header = rows[0]
    if len(header) < col_count:
        return
    header_by_col = {cell["col"]: cell for cell in header}
    for col in range(col_count):
        if col not in header_by_col:
            return

    max_row_index = max((cell["row"] + cell["rowspan"] for row in rows for cell in row), default=1)
    while len(rows) <= 1:
        rows.append([])
    for col in range(col_count):
        body_has_col = any(cell["col"] == col and cell["row"] > 0 for row in rows for cell in row)
        if body_has_col:
            continue
        header_cell = header_by_col[col]
        x0, _, x1, _ = header_cell["bbox"]
        y0 = header_cell["bbox"][3]
        y1 = table_bbox[3]
        rows[1].append(
            {
                "row": 1,
                "col": col,
                "text": "",
                "translated_text": "",
                "bbox": [x0, y0, x1, y1],
                "rowspan": max(1, max_row_index - 1),
                "colspan": 1,
                "image_assets": [],
                "restored_from_missing_column": True,
            }
        )
    for row in rows:
        row.sort(key=lambda cell: cell["col"])


def _detect_table_inner_images(
    svg_path: Path,
    output_dir: Path,
    region: dict,
    table_bbox: tuple[float, float, float, float],
    nested_tables: list,
    rows: list[list[dict]],
) -> list[dict]:
    assets = []
    page_offset_y = (region.get("bbox", {}).get("y", 0.0) - region.get("page_bbox", {}).get("y", 0.0))
    source_svg_text = svg_path.read_text(encoding="utf-8")
    cleaned_svg = _svg_without_selection_boxes(source_svg_text)
    namespace_attrs = _svg_root_namespace_attrs(cleaned_svg)
    inner = _svg_inner(cleaned_svg)
    cropped_cell_keys = set()
    for image_index, nested in enumerate(nested_tables, start=1):
        nested_bbox = tuple(float(v) for v in nested.bbox)
        nested_area = (nested_bbox[2] - nested_bbox[0]) * (nested_bbox[3] - nested_bbox[1])
        table_area = (table_bbox[2] - table_bbox[0]) * (table_bbox[3] - table_bbox[1])
        if nested_area <= 0 or nested_area > table_area * 0.4:
            continue
        best_cell = None
        best_overlap = 0.0
        for row in rows:
            for cell in row:
                if not cell.get("bbox"):
                    continue
                overlap = _rect_overlap_area(tuple(cell["bbox"]), nested_bbox)
                if overlap > best_overlap:
                    best_overlap = overlap
                    best_cell = cell
        if best_cell is None or best_overlap <= 0:
            continue
        cell_key = tuple(round(float(value), 3) for value in best_cell["bbox"])
        if cell_key in cropped_cell_keys:
            continue
        cropped_cell_keys.add(cell_key)

        # Crop by the full table-cell inner box, not the smallest graphic inside it.
        border_inset = 0.8
        x0, y0, x1, y1 = best_cell["bbox"]
        cell_box = Box(x0 + border_inset, y0 + border_inset, x1 - border_inset, y1 - border_inset)
        global_box = Box(
            cell_box.x0,
            cell_box.y0 + page_offset_y,
            cell_box.x1,
            cell_box.y1 + page_offset_y,
        )
        image_dir = output_dir / "table_assets"
        image_dir.mkdir(parents=True, exist_ok=True)
        image_path = image_dir / f"{region['id']}_image_{image_index:02d}.svg"

        cropped_svg = (
            '<?xml version="1.0" encoding="UTF-8" standalone="no"?>\n'
            f'<svg{namespace_attrs} width="{global_box.width:g}" height="{global_box.height:g}" '
            f'viewBox="{global_box.x0:g} {global_box.y0:g} {global_box.width:g} {global_box.height:g}" '
            'version="1.1" overflow="hidden">\n'
            f"{_svg_background_rect(global_box)}"
            f"{inner}\n"
            "</svg>\n"
        )
        image_path.write_text(cropped_svg, encoding="utf-8")
        nested_text = best_cell.get("text", "")
        assets.append(
            {
                "id": image_path.stem,
                "source_svg": str(image_path.relative_to(ROOT_DIR)).replace("\\", "/"),
                "bbox": {"x": cell_box.x0, "y": cell_box.y0, "width": cell_box.width, "height": cell_box.height, "unit": "svg_user_unit"},
                "cell": {"row": best_cell["row"], "col": best_cell["col"], "rowspan": best_cell["rowspan"], "colspan": best_cell["colspan"]},
                "has_chinese": _has_chinese(nested_text),
            }
        )
    return assets


def _crop_restored_image_cells(
    svg_path: Path,
    output_dir: Path,
    region: dict,
    rows: list[list[dict]],
    start_index: int = 1,
) -> list[dict]:
    assets = []
    page_offset_y = (region.get("bbox", {}).get("y", 0.0) - region.get("page_bbox", {}).get("y", 0.0))
    source_svg_text = svg_path.read_text(encoding="utf-8")
    cleaned_svg = _svg_without_selection_boxes(source_svg_text)
    namespace_attrs = _svg_root_namespace_attrs(cleaned_svg)
    inner = _svg_inner(cleaned_svg)

    image_index = start_index
    for row in rows:
        for cell in row:
            if not cell.get("restored_from_missing_column") or not cell.get("bbox"):
                continue
            header_cell = next((header for header in rows[0] if header["col"] == cell["col"]), None)
            header_text = (header_cell or {}).get("text", "").lower()
            # Only the Connector Models restored column is expected to carry a drawing asset.
            if "connector" not in header_text and "型号" not in header_text:
                continue
            x0, y0, x1, y1 = cell["bbox"]
            border_inset = 0.8
            global_box = Box(
                x0 + border_inset,
                y0 + border_inset + page_offset_y,
                x1 - border_inset,
                y1 - border_inset + page_offset_y,
            )
            image_dir = output_dir / "table_assets"
            image_dir.mkdir(parents=True, exist_ok=True)
            image_path = image_dir / f"{region['id']}_image_{image_index:02d}.svg"
            cropped_svg = (
                '<?xml version="1.0" encoding="UTF-8" standalone="no"?>\n'
                f'<svg{namespace_attrs} width="{global_box.width:g}" height="{global_box.height:g}" '
                f'viewBox="{global_box.x0:g} {global_box.y0:g} {global_box.width:g} {global_box.height:g}" '
                'version="1.1" overflow="hidden">\n'
                f"{_svg_background_rect(global_box)}"
                f"{inner}\n"
                "</svg>\n"
            )
            image_path.write_text(cropped_svg, encoding="utf-8")
            asset = {
                "id": image_path.stem,
                "source_svg": str(image_path.relative_to(ROOT_DIR)).replace("\\", "/"),
                "bbox": {"x": x0 + border_inset, "y": y0 + border_inset, "width": x1 - x0 - 2 * border_inset, "height": y1 - y0 - 2 * border_inset, "unit": "svg_user_unit"},
                "cell": {"row": cell["row"], "col": cell["col"], "rowspan": cell["rowspan"], "colspan": cell["colspan"]},
                "has_chinese": True,
            }
            assets.append(asset)
            cell["text"] = ""
            cell["translated_text"] = ""
            cell.setdefault("image_assets", []).append(asset)
            image_index += 1
            break
    return assets


def _assign_images_to_cells(table_data: dict) -> None:
    for image_asset in table_data.get("embedded_images", []):
        image_bbox = image_asset["bbox"]
        image_rect = (
            image_bbox["x"],
            image_bbox["y"],
            image_bbox["x"] + image_bbox["width"],
            image_bbox["y"] + image_bbox["height"],
        )
        best_cell = None
        best_area = 0.0
        for row in table_data["rows"]:
            for cell in row:
                if not cell.get("bbox"):
                    continue
                overlap = _rect_overlap_area(tuple(cell["bbox"]), image_rect)
                if overlap > best_area:
                    best_area = overlap
                    best_cell = cell
        if best_cell is not None:
            existing_ids = {item.get("id") for item in best_cell.setdefault("image_assets", [])}
            if image_asset.get("id") not in existing_ids:
                best_cell["image_assets"].append(image_asset)


def _table_from_region(result_dir: Path, metadata: dict, region: dict) -> dict | None:
    source_pdf = region.get("source_pdf")
    if not source_pdf or not region.get("page_number"):
        return None
    pdf_path = ROOT_DIR / source_pdf
    if not pdf_path.exists():
        return None
    page_bbox = region.get("page_bbox") or {}
    clip = fitz.Rect(
        page_bbox.get("x", 0.0),
        page_bbox.get("y", 0.0),
        page_bbox.get("x", 0.0) + page_bbox.get("width", 0.0),
        page_bbox.get("y", 0.0) + page_bbox.get("height", 0.0),
    )
    with fitz.open(pdf_path) as doc:
        page = doc[int(region["page_number"]) - 1]
        with contextlib.redirect_stdout(io.StringIO()):
            finder = page.find_tables(clip=clip)
        tables = list(finder.tables)
    if not tables:
        return None

    main_table = max(
        tables,
        key=lambda table: _rect_overlap_area(tuple(table.bbox), (clip.x0, clip.y0, clip.x1, clip.y1)),
    )
    main_bbox = tuple(float(v) for v in main_table.bbox)
    nested_tables = [table for table in tables if table is not main_table]
    rows = _table_cell_grid(main_table)
    _restore_missing_table_columns(rows, main_bbox, main_table.col_count)
    if region.get("subtype") == "feedback_wire_connector_table":
        for row in rows:
            for cell in row:
                if cell.get("restored_from_missing_column") and cell.get("col") == 0:
                    cell["text"] = "反馈线 Feedback Wire"
                    cell["translated_text"] = "Feedback Wire"
    source_svg = ROOT_DIR / metadata["source_svg"]
    embedded_images = _detect_table_inner_images(source_svg, result_dir, region, main_bbox, nested_tables, rows)
    restored_images = _crop_restored_image_cells(source_svg, result_dir, region, rows, start_index=len(embedded_images) + 1)
    embedded_images.extend(restored_images)
    table_data = {
        "region_id": region["id"],
        "source_svg": region["source_svg"],
        "type": region.get("type"),
        "subtype": region.get("subtype"),
        "display_title": region.get("display_title"),
        "page_number": region.get("page_number"),
        "bbox": {"x": main_bbox[0], "y": main_bbox[1], "width": main_bbox[2] - main_bbox[0], "height": main_bbox[3] - main_bbox[1], "unit": "svg_user_unit"},
        "page_size": {
            "width": float((region.get("original_page") or {}).get("width") or 0.0),
            "height": float((region.get("original_page") or {}).get("height") or 0.0),
            "unit": "svg_user_unit",
        },
        "row_count": main_table.row_count,
        "col_count": main_table.col_count,
        "rows": rows,
        "embedded_images": embedded_images,
        "translation_required": any(_has_chinese(cell["text"]) for row in rows for cell in row),
    }
    _assign_images_to_cells(table_data)
    return table_data


def _module_type_from_content(content_type: str, subtype: str) -> str:
    if content_type == "title_block":
        return "title_block"
    if content_type == "table_data":
        return "table"
    if content_type == "stamp_or_mark":
        return "stamp_or_mark"
    if content_type != "structure_diagram":
        return "unknown"
    if subtype in {"top_view_structure", "front_side_view_structure", "side_view_structure"}:
        return "main_view" if subtype == "top_view_structure" else "sub_view"
    if "curve" in subtype:
        return "dimension_group"
    return "sub_view"


def _semantic_role_from_region(content_type: str, subtype: str) -> str:
    if subtype:
        return subtype
    if content_type == "structure_diagram":
        return "mechanical_view"
    if content_type == "table_data":
        return "technical_table"
    return content_type or "unknown"


def cut_selected_svg_regions(svg_path: Path, output_dir: Path) -> tuple[list[Path], dict]:
    svg = svg_path.read_text(encoding="utf-8")
    selections, tree = _selection_rects(svg)
    if not selections:
        raise ValueError(f"No colored selection rectangles found in {svg_path}.")

    output_dir.mkdir(parents=True, exist_ok=True)
    source_pdf = _find_source_pdf(svg)
    pages = _page_layout(svg)
    canvas_width, canvas_height = _svg_canvas_size(svg)
    if not pages:
        min_x = min(item.final_box.x0 for item in selections)
        min_y = min(item.final_box.y0 for item in selections)
        max_x = max(item.final_box.x1 for item in selections)
        max_y = max(item.final_box.y1 for item in selections)
        pages = [(1, min_x, min_y, max_x - min_x, max_y - min_y)]
        if canvas_width <= 0:
            canvas_width = max_x - min_x
        if canvas_height <= 0:
            canvas_height = max_y - min_y
    if canvas_width <= 0:
        canvas_width = max((page_x + page_width for _, page_x, _, page_width, _ in pages), default=0.0)
    if canvas_height <= 0:
        canvas_height = max((page_y + page_height for _, _, page_y, _, page_height in pages), default=0.0)
    parent_map = {child: parent for parent in tree.iter() for child in parent}
    for selection in selections:
        parent = parent_map.get(selection.element)
        if parent is not None:
            parent.remove(selection.element)
    cleaned_svg = ET.tostring(tree.getroot(), encoding="unicode")
    debug_payload = {
        "source_svg": str(svg_path.relative_to(ROOT_DIR)).replace("\\", "/"),
        "selection_count": len(selections),
        "selections": [
            {
                "id": selection.element.attrib.get("id", f"selection_{index:02d}"),
                "element_type": selection.element_type,
                "stroke": selection.stroke,
                "fill": selection.fill,
                "raw_bbox": {
                    "x": selection.raw_box.x0,
                    "y": selection.raw_box.y0,
                    "width": selection.raw_box.width,
                    "height": selection.raw_box.height,
                    "unit": "svg_user_unit",
                },
                "final_bbox": {
                    "x": selection.final_box.x0,
                    "y": selection.final_box.y0,
                    "width": selection.final_box.width,
                    "height": selection.final_box.height,
                    "unit": "svg_user_unit",
                },
                "transform_chain": selection.transform_chain,
                "reason": selection.reason,
            }
            for index, selection in enumerate(selections, start=1)
        ],
    }
    (output_dir / "selection_debug.json").write_text(
        json.dumps(debug_payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    namespace_attrs = _svg_root_namespace_attrs(cleaned_svg)
    inner = _svg_inner(cleaned_svg)
    outputs = []
    regions = []
    region_inputs = []
    ordered_selections = sorted(
        selections,
        key=lambda item: (
            _box_page_info(item.final_box, pages)[0] or 1,
            round(item.final_box.y0, 3),
            round(item.final_box.x0, 3),
        ),
    )
    for index, selection in enumerate(ordered_selections, start=1):
        box = selection.final_box
        output_path = output_dir / f"region_{index:02d}.svg"
        cropped_svg = (
            '<?xml version="1.0" encoding="UTF-8" standalone="no"?>\n'
            f'<svg{namespace_attrs} width="{box.width:g}" height="{box.height:g}" '
            f'viewBox="{box.x0:g} {box.y0:g} {box.width:g} {box.height:g}" '
            'version="1.1" overflow="hidden">\n'
            f"{_svg_background_rect(box)}"
            f"{inner}\n"
            "</svg>\n"
        )
        output_path.write_text(cropped_svg, encoding="utf-8")
        outputs.append(output_path)

        page_number, page_box, page_info = _box_page_info(box, pages)
        text = _extract_region_text(source_pdf, page_number, page_box)
        keyword_content_type, keyword_subtype = _keyword_hint_region_type(text)
        has_chinese = _has_chinese(text)
        region_inputs.append(
            {
                "id": f"region_{index:02d}",
                "source_name": svg_path.name,
                "page_number": page_number,
                "bbox": {
                    "x": round(box.x0, 3),
                    "y": round(box.y0, 3),
                    "width": round(box.width, 3),
                    "height": round(box.height, 3),
                },
                "page_bbox": {
                    "x": round(page_box.x0, 3),
                    "y": round(page_box.y0, 3),
                    "width": round(page_box.width, 3),
                    "height": round(page_box.height, 3),
                },
                "text_preview": re.sub(r"\s+", " ", text)[:800],
                "has_chinese": has_chinese,
                "keyword_hint": {
                    "content_type": keyword_content_type,
                    "subtype": keyword_subtype,
                },
            }
        )
        regions.append(
            {
                "id": f"region_{index:02d}",
                "reading_order": index,
                "z_index": index,
                "group_id": f"G{page_number or 1}",
                "anchor_to": None,
                "source_svg": str(output_path.relative_to(ROOT_DIR)).replace("\\", "/"),
                "source_pdf": str(source_pdf.relative_to(ROOT_DIR)).replace("\\", "/") if source_pdf else None,
                "page_number": page_number,
                "asset_size": {
                    "width": box.width,
                    "height": box.height,
                    "unit": "svg_user_unit",
                },
                "original_page": page_info,
                "bbox": {
                    "x": box.x0,
                    "y": box.y0,
                    "width": box.width,
                    "height": box.height,
                    "unit": "svg_user_unit",
                },
                "page_bbox": {
                    "x": page_box.x0,
                    "y": page_box.y0,
                    "width": page_box.width,
                    "height": page_box.height,
                    "unit": "svg_user_unit",
                },
                "layout_position": {
                    "x": page_box.x0 / page_info["width"] if page_info else 0.0,
                    "y": page_box.y0 / page_info["height"] if page_info else 0.0,
                    "width": page_box.width / page_info["width"] if page_info else 0.0,
                    "height": page_box.height / page_info["height"] if page_info else 0.0,
                    "unit": "ratio_of_page",
                },
                "has_chinese": has_chinese,
                "type": "unknown",
                "content_type": "unknown",
                "subtype": "manual_selection",
                "semantic_role": "manual_selection",
                "display_title": "",
                "preferred_layout": {},
                "is_structure_diagram": False,
                "is_table_data": False,
                "text_preview": re.sub(r"\s+", " ", text)[:240],
                "selection_source": {
                    "element_id": selection.element.attrib.get("id"),
                    "stroke": selection.stroke,
                    "fill": selection.fill,
                    "raw_bbox": {
                        "x": selection.raw_box.x0,
                        "y": selection.raw_box.y0,
                        "width": selection.raw_box.width,
                        "height": selection.raw_box.height,
                        "unit": "svg_user_unit",
                    },
                    "transform_chain": selection.transform_chain,
                },
            }
        )

    classifications = _deepseek_classify_regions(region_inputs)
    missing_ids = [region["id"] for region in regions if region["id"] not in classifications]
    if missing_ids:
        raise RuntimeError(f"AI region classification missing ids: {', '.join(missing_ids)}")

    for region in regions:
        classification = classifications[region["id"]]
        content_type = classification["content_type"]
        subtype = classification["subtype"]
        region["content_type"] = content_type
        region["subtype"] = subtype
        region["semantic_role"] = classification["semantic_role"] or _semantic_role_from_region(content_type, subtype)
        region["display_title"] = classification["display_title"]
        region["type"] = _module_type_from_content(content_type, subtype)
        region["is_structure_diagram"] = content_type == "structure_diagram"
        region["is_table_data"] = content_type == "table_data"

    metadata = {
        "source_svg": str(svg_path.relative_to(ROOT_DIR)).replace("\\", "/"),
        "source_pdf": str(source_pdf.relative_to(ROOT_DIR)).replace("\\", "/") if source_pdf else None,
        "document_type": "mechanical mounting drawing",
        "style_guide": {
            "target_region": "EU/US engineering clients",
            "font_family": "Arial, Helvetica, Microsoft YaHei, SimSun, sans-serif",
            "title_style": "compact technical",
            "table_style": "thin border, high contrast, merged cells preserved when reconstructed",
            "note_style": "numbered engineering notes",
            "spacing": "moderate",
            "alignment": "grid-based",
        },
        "layout_rules": [
            "main_view should remain visually dominant",
            "table related to a view should stay adjacent to it",
            "notes should be placed near the relevant table or view",
            "projection symbols and scale should stay near the title block or drawing zone",
            "do not separate semantically related modules across pages unless necessary",
            "preserve reading flow from top-left to bottom-right",
        ],
        "canvas": {
            "width": canvas_width,
            "height": canvas_height,
            "unit": "svg_user_unit",
            "aspect_ratio": canvas_width / canvas_height,
        },
        "pages": [
            {
                "page_number": page_number,
                "x": page_x,
                "y": page_y,
                "width": page_width,
                "height": page_height,
                "unit": "svg_user_unit",
            }
            for page_number, page_x, page_y, page_width, page_height in pages
        ],
        "regions": regions,
        "html_prompt_template": _html_prompt_template(),
    }
    return outputs, metadata


def convert_pdf_to_svg(pdf_path: Path, output_dir: Path) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    output_path = output_dir / f"{pdf_path.stem}.svg"

    with fitz.open(pdf_path) as doc:
        if doc.page_count == 0:
            raise ValueError(f"{pdf_path.name} has no pages.")

        pages = []
        max_width = 0.0
        total_height = 0.0

        for page_index, page in enumerate(doc):
            rect = page.rect
            width = float(rect.width)
            height = float(rect.height)
            max_width = max(max_width, width)

            page_svg = page.get_svg_image(text_as_path=1)
            page_svg = _prefix_svg_ids(page_svg, f"page{page_index + 1}_")
            inner = _svg_inner(page_svg)

            pages.append(
                (
                    total_height,
                    width,
                    height,
                    inner,
                )
            )
            total_height += height

    body = "\n".join(
        (
            f'<svg x="0" y="{y:g}" width="{width:g}" height="{height:g}" '
            f'viewBox="0 0 {width:g} {height:g}">\n{inner}\n</svg>'
        )
        for y, width, height, inner in pages
    )

    combined_svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" '
        'xmlns:xlink="http://www.w3.org/1999/xlink" '
        'xmlns:inkscape="http://www.inkscape.org/namespaces/inkscape" '
        f'width="{max_width:g}" height="{total_height:g}" '
        f'viewBox="0 0 {max_width:g} {total_height:g}">\n'
        f"{body}\n"
        "</svg>\n"
    )
    output_path.write_text(combined_svg, encoding="utf-8")
    return output_path


def _page_black_mask(page: fitz.Page, scale: float = 3.0):
    try:
        import cv2
        import numpy as np
    except ImportError as exc:
        raise RuntimeError("pre_box requires opencv-python and numpy.") from exc

    pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
    image = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)
    if pix.n > 3:
        image = image[:, :, :3]

    # Use near-neutral dark pixels only. This ignores red/blue temporary marks
    # and keeps the original black drawing geometry as the detection source.
    channel_max = image.max(axis=2)
    channel_min = image.min(axis=2)
    mask = ((channel_max < 210) & ((channel_max - channel_min) < 45)).astype("uint8") * 255

    height, width = mask.shape
    row_counts = (mask > 0).sum(axis=1)
    col_counts = (mask > 0).sum(axis=0)

    # Remove long sheet-frame / coordinate-grid lines from the detection mask.
    mask[row_counts > width * 0.35, :] = 0
    mask[:, col_counts > height * 0.25] = 0

    return cv2, mask, scale


def _find_sparse_gap(counts, span: int, min_gap: int):
    import numpy as np

    low = counts <= max(1, span * 0.004)
    best = None
    start = None
    for index, is_low in enumerate(np.append(low, False)):
        if is_low and start is None:
            start = index
        elif not is_low and start is not None:
            if index - start >= min_gap:
                mid = (start + index) // 2
                if mid > min_gap and len(counts) - mid > min_gap:
                    if best is None or index - start > best[1] - best[0]:
                        best = (start, index)
            start = None
    return best


def _split_by_whitespace(mask, box, depth: int = 0):
    x, y, width, height = box
    if depth >= 4 or width < 90 or height < 70:
        return [box]

    roi = mask[y : y + height, x : x + width]
    row_counts = (roi > 0).sum(axis=1)
    col_counts = (roi > 0).sum(axis=0)
    y_gap = _find_sparse_gap(row_counts, width, max(24, mask.shape[0] // 90))
    x_gap = _find_sparse_gap(col_counts, height, max(24, mask.shape[1] // 90))

    split = None
    if y_gap and height > 170:
        split = ("y", y_gap)
    if x_gap and width > 170:
        if split is None or x_gap[1] - x_gap[0] > (y_gap[1] - y_gap[0]) * 1.2:
            split = ("x", x_gap)
    if split is None:
        return [box]

    axis, gap = split
    mid = (gap[0] + gap[1]) // 2
    if axis == "y":
        return _split_by_whitespace(mask, (x, y, width, mid), depth + 1) + _split_by_whitespace(
            mask, (x, y + mid, width, height - mid), depth + 1
        )
    return _split_by_whitespace(mask, (x, y, mid, height), depth + 1) + _split_by_whitespace(
        mask, (x + mid, y, width - mid, height), depth + 1
    )


def _merge_close_boxes(boxes: list[Box], max_gap: float) -> list[Box]:
    merged = boxes[:]
    changed = True
    while changed:
        changed = False
        result = []
        while merged:
            current = merged.pop(0)
            expanded = current.pad(max_gap, 10_000_000, 10_000_000)
            match_index = next((i for i, box in enumerate(merged) if expanded.intersects(box)), None)
            if match_index is None:
                result.append(current)
                continue
            current = current.union(merged.pop(match_index))
            merged.insert(0, current)
            changed = True
        merged = result
    return merged


def _overlap_ratio(a0: float, a1: float, b0: float, b1: float) -> float:
    overlap = max(0.0, min(a1, b1) - max(a0, b0))
    smaller = max(0.0001, min(a1 - a0, b1 - b0))
    return overlap / smaller


def _rect_overlap_area(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    x0 = max(a[0], b[0])
    y0 = max(a[1], b[1])
    x1 = min(a[2], b[2])
    y1 = min(a[3], b[3])
    return max(0.0, x1 - x0) * max(0.0, y1 - y0)


def _merge_table_fragments(boxes: list[Box], gap: float = 28.0) -> list[Box]:
    merged = boxes[:]
    changed = True
    while changed:
        changed = False
        result = []
        while merged:
            current = merged.pop(0)
            match_index = None
            for index, other in enumerate(merged):
                vertical_gap = max(0.0, max(other.y0 - current.y1, current.y0 - other.y1))
                horizontal_gap = max(0.0, max(other.x0 - current.x1, current.x0 - other.x1))
                same_columns = _overlap_ratio(current.x0, current.x1, other.x0, other.x1) > 0.45
                same_rows = _overlap_ratio(current.y0, current.y1, other.y0, other.y1) > 0.45
                if (same_columns and vertical_gap <= gap) or (same_rows and horizontal_gap <= gap):
                    match_index = index
                    break
            if match_index is None:
                result.append(current)
                continue
            current = current.union(merged.pop(match_index))
            merged.insert(0, current)
            changed = True
        merged = result
    return merged


def _dedupe_boxes(boxes: list[Box]) -> list[Box]:
    ordered = sorted(boxes, key=lambda box: box.area, reverse=True)
    kept: list[Box] = []
    for box in ordered:
        if any(existing.contains(box, tolerance=1.5) and box.area < existing.area * 0.9 for existing in kept):
            continue
        kept.append(box)
    return sorted(kept, key=lambda box: (box.y0, box.x0))


def _refine_to_mask_bbox(box: Box, mask, scale: float, page_width: float, page_height: float) -> Box:
    import numpy as np

    x0 = max(0, int(box.x0 * scale))
    y0 = max(0, int(box.y0 * scale))
    x1 = min(mask.shape[1], int(box.x1 * scale))
    y1 = min(mask.shape[0], int(box.y1 * scale))
    roi = mask[y0:y1, x0:x1]
    ys, xs = np.where(roi > 0)
    if len(xs) == 0 or len(ys) == 0:
        return box
    return Box(
        (x0 + float(xs.min())) / scale,
        (y0 + float(ys.min())) / scale,
        (x0 + float(xs.max()) + 1.0) / scale,
        (y0 + float(ys.max()) + 1.0) / scale,
    ).pad(2.5, page_width, page_height)


def _detect_table_boxes(page: fitz.Page, base_mask, scale: float) -> list[Box]:
    import cv2

    page_width = float(page.rect.width)
    page_height = float(page.rect.height)
    page_area = page_width * page_height
    boxes: list[Box] = []

    try:
        with contextlib.redirect_stdout(io.StringIO()):
            tables = page.find_tables().tables
    except Exception:
        tables = []

    for table in tables:
        x0, y0, x1, y1 = table.bbox
        candidate = Box(float(x0), float(y0), float(x1), float(y1))
        if candidate.area > page_area * 0.65:
            continue
        if candidate.height < 22 or candidate.width < 28:
            continue
        if candidate.y0 < 30 and candidate.height < 35:
            continue
        if candidate.x0 < 12 or candidate.y0 < 12 or candidate.x1 > page_width - 12 or candidate.y1 > page_height - 12:
            candidate = _refine_to_mask_bbox(candidate, base_mask, scale, page_width, page_height)
        if candidate.x0 < 8 or candidate.y0 < 8 or candidate.x1 > page_width - 8 or candidate.y1 > page_height - 8:
            continue
        boxes.append(candidate.pad(2.5, page_width, page_height))

    height, width = base_mask.shape
    horizontal_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (max(20, width // 80), 1))
    vertical_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (1, max(20, height // 80)))
    horizontal = cv2.dilate(cv2.erode(base_mask, horizontal_kernel), horizontal_kernel)
    vertical = cv2.dilate(cv2.erode(base_mask, vertical_kernel), vertical_kernel)
    table_mask = cv2.bitwise_or(horizontal, vertical)
    table_mask = cv2.dilate(table_mask, cv2.getStructuringElement(cv2.MORPH_RECT, (7, 7)))
    contours, _ = cv2.findContours(table_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

    fragments: list[Box] = []
    for contour in contours:
        x, y, box_width, box_height = cv2.boundingRect(contour)
        candidate = Box(x / scale, y / scale, (x + box_width) / scale, (y + box_height) / scale)
        if candidate.area < page_area * 0.0006:
            continue
        if candidate.width > page_width * 0.9 or candidate.height > page_height * 0.45:
            continue
        touches_edge = (
            candidate.x0 < 6
            or candidate.y0 < 6
            or candidate.x1 > page_width - 6
            or candidate.y1 > page_height - 6
        )
        if touches_edge and (candidate.width > page_width * 0.5 or candidate.height > page_height * 0.1):
            continue
        fragments.append(candidate)

    for candidate in _merge_table_fragments(fragments):
        if candidate.area < page_area * 0.006:
            continue
        if candidate.width < 35 or candidate.height < 18:
            continue
        if candidate.x0 < 8 or candidate.y0 < 8 or candidate.x1 > page_width - 8 or candidate.y1 > page_height - 8:
            continue
        boxes.append(candidate.pad(2.5, page_width, page_height))

    return _dedupe_boxes(boxes)


def detect_content_boxes(page: fitz.Page) -> list[Box]:
    cv2, base_mask, scale = _page_black_mask(page)
    height, width = base_mask.shape

    kernel = max(5, round(width / 250))
    mask = cv2.dilate(base_mask, cv2.getStructuringElement(cv2.MORPH_RECT, (kernel, kernel)))
    mask = cv2.morphologyEx(
        mask,
        cv2.MORPH_CLOSE,
        cv2.getStructuringElement(cv2.MORPH_RECT, (kernel, kernel)),
    )
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

    raw_boxes = []
    page_area = width * height
    for contour in contours:
        x, y, box_width, box_height = cv2.boundingRect(contour)
        area = box_width * box_height
        touches_edge = x < 12 or y < 12 or x + box_width > width - 12 or y + box_height > height - 12
        if area < page_area * 0.004:
            continue
        if box_width > width * 0.9 or box_height > height * 0.45:
            continue
        if touches_edge and (box_width > width * 0.55 or box_height > height * 0.12):
            continue
        raw_boxes.extend(_split_by_whitespace(base_mask, (x, y, box_width, box_height)))

    boxes = []
    page_width = float(page.rect.width)
    page_height = float(page.rect.height)
    for x, y, box_width, box_height in raw_boxes:
        candidate = Box(x / scale, y / scale, (x + box_width) / scale, (y + box_height) / scale)
        if candidate.width < 10 or candidate.height < 8:
            continue
        if candidate.area < page_width * page_height * 0.004:
            continue
        if candidate.x0 < 5 or candidate.y0 < 5 or candidate.x1 > page_width - 5 or candidate.y1 > page_height - 5:
            continue
        boxes.append(candidate.pad(3.0, page_width, page_height))

    boxes.extend(_detect_table_boxes(page, base_mask, scale))
    return _dedupe_boxes(boxes)


def _pre_box_overlay(boxes_by_page: list[tuple[float, list[Box]]]) -> str:
    parts = ['<g id="pre_box_overlay">']
    index = 1
    for page_offset_y, boxes in boxes_by_page:
        for box in boxes:
            color = PRE_BOX_COLORS[(index - 1) % len(PRE_BOX_COLORS)]
            parts.append(
                f'<rect id="pre_box_{index:02d}" '
                f'x="{box.x0:g}" y="{box.y0 + page_offset_y:g}" '
                f'width="{box.width:g}" height="{box.height:g}" '
                f'style="fill:none;stroke:{color};stroke-width:1.2"/>'
            )
            index += 1
    parts.append("</g>")
    return "\n".join(parts), index - 1


def convert_pdf_to_pre_box_svg(pdf_path: Path, output_dir: Path) -> tuple[Path, int]:
    output_dir.mkdir(parents=True, exist_ok=True)
    output_path = output_dir / f"{pdf_path.stem}.svg"

    with fitz.open(pdf_path) as doc:
        if doc.page_count == 0:
            raise ValueError(f"{pdf_path.name} has no pages.")

        pages = []
        page_boxes: list[tuple[float, list[Box]]] = []
        max_width = 0.0
        total_height = 0.0

        for page_index, page in enumerate(doc):
            rect = page.rect
            width = float(rect.width)
            height = float(rect.height)
            max_width = max(max_width, width)

            page_svg = page.get_svg_image(text_as_path=1)
            page_svg = _prefix_svg_ids(page_svg, f"page{page_index + 1}_")
            inner = _svg_inner(page_svg)
            pages.append((total_height, width, height, inner))
            page_boxes.append((total_height, detect_content_boxes(page)))

            total_height += height

    body = "\n".join(
        (
            f'<svg x="0" y="{y:g}" width="{width:g}" height="{height:g}" '
            f'viewBox="0 0 {width:g} {height:g}">\n{inner}\n</svg>'
        )
        for y, width, height, inner in pages
    )
    overlay, box_count = _pre_box_overlay(page_boxes)
    combined_svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" '
        'xmlns:xlink="http://www.w3.org/1999/xlink" '
        'xmlns:inkscape="http://www.inkscape.org/namespaces/inkscape" '
        f'width="{max_width:g}" height="{total_height:g}" '
        f'viewBox="0 0 {max_width:g} {total_height:g}">\n'
        f"{body}\n"
        f"{overlay}\n"
        "</svg>\n"
    )
    output_path.write_text(combined_svg, encoding="utf-8")
    return output_path, box_count


def _should_skip(path: Path, force: bool) -> bool:
    return path.exists() and not force


def _list_result_json_files() -> list[Path]:
    return sorted(RESULTS_DIR.glob("*/result.json"))


def to_svg(force: bool = False) -> int:
    pdf_files = sorted(ORIGIN_PDF_DIR.glob("*.pdf"))
    if not pdf_files:
        _log_info(f"No PDF files found in {ORIGIN_PDF_DIR.relative_to(ROOT_DIR)}.")
        return 0

    _log_info(f"Found {len(pdf_files)} PDF file(s). Output: {SVG_DIR.relative_to(ROOT_DIR)}")
    converted = 0
    for pdf_path in pdf_files:
        try:
            output_path = SVG_DIR / f"{pdf_path.stem}.svg"
            if _should_skip(output_path, force):
                _log_info(f"[skip] {pdf_path.name} -> {output_path.relative_to(ROOT_DIR)}")
                converted += 1
                continue
            output_path = convert_pdf_to_svg(pdf_path, SVG_DIR)
        except Exception as exc:
            _log_error(f"[failed] {pdf_path.name}: {exc}")
            continue

        converted += 1
        _log_info(f"[ok] {pdf_path.name} -> {output_path.relative_to(ROOT_DIR)}")

    _log_info(f"Converted {converted}/{len(pdf_files)} PDF file(s).")
    return 0 if converted == len(pdf_files) else 1


def pre_box(force: bool = False) -> int:
    pdf_files = sorted(ORIGIN_PDF_DIR.glob("*.pdf"))
    if not pdf_files:
        _log_info(f"No PDF files found in {ORIGIN_PDF_DIR.relative_to(ROOT_DIR)}.")
        return 0

    _log_info(f"Found {len(pdf_files)} PDF file(s). Output: {PRE_BOX_DIR.relative_to(ROOT_DIR)}")
    converted = 0
    for pdf_path in pdf_files:
        try:
            output_path = PRE_BOX_DIR / f"{pdf_path.stem}.svg"
            if _should_skip(output_path, force):
                _log_info(f"[skip] {pdf_path.name} -> {output_path.relative_to(ROOT_DIR)}")
                converted += 1
                continue
            output_path, box_count = convert_pdf_to_pre_box_svg(pdf_path, PRE_BOX_DIR)
        except Exception as exc:
            _log_error(f"[failed] {pdf_path.name}: {exc}")
            continue

        converted += 1
        _log_info(
            f"[ok] {pdf_path.name} -> {output_path.relative_to(ROOT_DIR)} "
            f"({box_count} boxes)"
        )

    _log_info(f"Prepared {converted}/{len(pdf_files)} SVG file(s).")
    return 0 if converted == len(pdf_files) else 1


def cut_boxes(force: bool = False) -> int:
    svg_files = sorted(ORIGIN_BBOX_SVG_DIR.glob("*.svg"))
    if not svg_files:
        _log_info(f"No SVG files found in {ORIGIN_BBOX_SVG_DIR.relative_to(ROOT_DIR)}.")
        return 0

    total = 0
    converted = 0
    _log_info(f"Found {len(svg_files)} SVG file(s). Output: {RESULTS_DIR.relative_to(ROOT_DIR)}")
    for svg_path in svg_files:
        output_dir = RESULTS_DIR / svg_path.stem
        result_json = output_dir / "result.json"
        try:
            if _should_skip(result_json, force):
                _log_info(f"[skip] {svg_path.name} -> {result_json.relative_to(ROOT_DIR)}")
                converted += 1
                continue
            outputs, metadata = cut_selected_svg_regions(svg_path, output_dir)
        except Exception as exc:
            _log_error(f"[failed] {svg_path.name}: {exc}")
            continue

        result_json.write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        converted += 1
        total += len(outputs)
        _log_info(
            f"[ok] {svg_path.name} -> {output_dir.relative_to(ROOT_DIR)} "
            f"({len(outputs)} cropped SVG file(s), result.json)"
        )

    _log_info(f"Processed {converted}/{len(svg_files)} SVG file(s), created {total} cropped SVG file(s).")
    return 0 if converted == len(svg_files) else 1


def _load_dotenv_key(key: str) -> str | None:
    value = os.environ.get(key)
    if value:
        return value
    env_path = ROOT_DIR / ".env"
    if not env_path.exists():
        return None
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, raw_value = line.split("=", 1)
        if name.strip() == key:
            return raw_value.strip().strip('"').strip("'")
    return None


def _env_flag(key: str, default: bool = False) -> bool:
    value = _load_dotenv_key(key)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _layout_mode() -> int:
    value = _load_dotenv_key("keep_origin_layout")
    if value is None:
        return 0
    value = value.strip().lower()
    if value in {"true", "yes", "on"}:
        return 1
    try:
        parsed = int(value)
    except ValueError:
        return 0
    return parsed if parsed in {0, 1, 2} else 0


def _plan_input(metadata: dict) -> dict:
    return {
        "document_type": metadata.get("document_type"),
        "style_guide": metadata.get("style_guide"),
        "layout_rules": metadata.get("layout_rules"),
        "modules": [
            {
                "id": region["id"],
                "type": region.get("type"),
                "content_type": region.get("content_type"),
                "subtype": region.get("subtype"),
                "semantic_role": region.get("semantic_role"),
                "title": _region_title(region),
                "page_number": region.get("page_number"),
                "bbox": region.get("bbox"),
                "page_bbox": region.get("page_bbox"),
                "asset_size": region.get("asset_size"),
                "layout_position": region.get("layout_position"),
                "has_chinese": region.get("has_chinese"),
                "reading_order": region.get("reading_order"),
                "group_id": region.get("group_id"),
                "text_preview": region.get("text_preview"),
            }
            for region in sorted(metadata["regions"], key=lambda item: item["reading_order"])
        ],
    }


def _fallback_page_plan(metadata: dict) -> dict:
    regions = sorted(metadata["regions"], key=lambda item: item["reading_order"])
    pages = []

    overview_ids = [
        region["id"]
        for region in regions
        if region.get("subtype") in {"top_view_structure", "product_nameplate", "controlled_stamp"}
    ]
    dimension_ids = [
        region["id"]
        for region in regions
        if region.get("type") in {"main_view", "sub_view", "dimension_group"}
        and region["id"] not in overview_ids
    ]
    wiring_ids = [
        region["id"]
        for region in regions
        if "connector" in region.get("subtype", "") or "wire" in region.get("subtype", "")
    ]
    parameter_ids = [
        region["id"]
        for region in regions
        if region.get("type") == "table"
        and region["id"] not in wiring_ids
        and region.get("subtype") != "product_nameplate"
    ]
    document_ids = [
        region["id"]
        for region in regions
        if region.get("type") in {"title_block", "symbol"} or "title_block" in region.get("subtype", "")
    ]

    sections = [
        ("Product Overview", "产品识别、主视图与受控标识。", overview_ids),
        ("Mechanical Dimensions", "外形尺寸、安装视图和相关曲线。", dimension_ids),
        ("Connector And Wiring", "动力线和反馈线连接定义。", wiring_ids),
        ("Performance Parameters", "整机、制动器和减速器参数。", parameter_ids),
        ("Drawing And Revision Information", "图签、版本、比例和归档信息。", document_ids),
    ]
    used = set()
    for page_no, (title, description, ids) in enumerate(sections, start=1):
        unique_ids = [module_id for module_id in ids if module_id not in used]
        if not unique_ids:
            continue
        used.update(unique_ids)
        pages.append(
            {
                "page_no": len(pages) + 1,
                "title": title,
                "description": description,
                "layout": "grid",
                "modules": [
                    {
                        "id": module_id,
                        "region": "auto",
                        "width": "dominant" if index == 0 and title in {"Product Overview", "Mechanical Dimensions"} else "balanced",
                    }
                    for index, module_id in enumerate(unique_ids)
                ],
            }
        )
    remaining = [region["id"] for region in regions if region["id"] not in used]
    if remaining:
        pages.append(
            {
                "page_no": len(pages) + 1,
                "title": "Additional Modules",
                "description": "未被归入主要章节的补充模块。",
                "layout": "grid",
                "modules": [{"id": module_id, "region": "auto", "width": "balanced"} for module_id in remaining],
            }
        )
    return {
        "document_title": "Integrated Servo Motor Dimension Manual",
        "planning_method": "fallback_rules",
        "pages": pages,
        "module_relationships": [],
    }


def _deepseek_page_plan(metadata: dict) -> dict:
    api_key = _load_dotenv_key("DEEPSEEK_API_KEY")
    if not api_key:
        raise RuntimeError("DEEPSEEK_API_KEY is not configured.")

    plan_input = _plan_input(metadata)
    prompt = (
        "You are a senior mechanical documentation layout planner. "
        "Create a constrained page_plan JSON for rebuilding a professional mechanical dimension manual. "
        "Do not write prose. Return JSON only. "
        "Use the given modules only. Keep related modules adjacent. Main views should be visually dominant. "
        "Tables should stay near related diagrams. Do not create a PPT-like collage. "
        "Schema: {document_title:string, planning_method:string, pages:[{page_no:int,title:string,description:string,layout:string,"
        "modules:[{id:string,region:string,width:string,notes?:string}]}], module_relationships:[{from:string,to:string,relation:string}]}.\n"
        f"Input JSON:\n{json.dumps(plan_input, ensure_ascii=False)}"
    )
    payload = {
        "model": "deepseek-chat",
        "messages": [
            {"role": "system", "content": "Return valid JSON only."},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.1,
        "stream": False,
    }
    request = urllib.request.Request(
        "https://api.deepseek.com/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=90) as response:
        body = json.loads(response.read().decode("utf-8"))
    content = body["choices"][0]["message"]["content"]
    plan = _extract_json_object(content)
    plan["planning_method"] = plan.get("planning_method") or "deepseek"
    return plan


def _fallback_origin_optimized_plan(metadata: dict) -> dict:
    return {
        "planning_method": "origin_layout_fallback",
        "document_title": "Original Layout Optimized Manual",
        "pages": [
            {
                "page_no": page["page_number"],
                "source_page_number": page["page_number"],
                "modules": [
                    {
                        "id": region["id"],
                        "x": region.get("layout_position", {}).get("x", 0.0),
                        "y": region.get("layout_position", {}).get("y", 0.0),
                        "width": region.get("layout_position", {}).get("width", 0.0),
                        "height": region.get("layout_position", {}).get("height", 0.0),
                        "notes": "fallback to original position",
                    }
                    for region in sorted(metadata["regions"], key=lambda item: item.get("reading_order", 0))
                    if region.get("page_number") == page["page_number"]
                ],
            }
            for page in metadata.get("pages", [])
        ],
    }


def _clamp(value: float, minimum: float, maximum: float) -> float:
    return max(minimum, min(maximum, value))


def _module_original_position(metadata: dict, module_id: str) -> dict:
    for region in metadata["regions"]:
        if region["id"] == module_id:
            return region.get("layout_position") or {}
    return {}


def _constrain_origin_optimized_plan(plan: dict, metadata: dict) -> dict:
    regions_by_id = {region["id"]: region for region in metadata["regions"]}
    for page in plan.get("pages", []):
        modules = page.get("modules", [])
        for module in modules:
            region = regions_by_id.get(module.get("id"))
            if not region:
                continue
            original = region.get("layout_position") or {}
            original_x = float(original.get("x", module.get("x", 0.0)))
            original_y = float(original.get("y", module.get("y", 0.0)))
            original_w = float(original.get("width", module.get("width", 0.0)))
            original_h = float(original.get("height", module.get("height", 0.0)))
            subtype = region.get("subtype", "")
            content_type = region.get("content_type", "")

            max_shift_x = 0.035
            max_shift_y = 0.045
            width = _clamp(float(module.get("width", original_w)), original_w * 0.92, original_w * 1.08)
            height = _clamp(float(module.get("height", original_h)), original_h * 0.92, original_h * 1.08)
            x = _clamp(float(module.get("x", original_x)), original_x - max_shift_x, original_x + max_shift_x)
            y = _clamp(float(module.get("y", original_y)), original_y - max_shift_y, original_y + max_shift_y)

            # Title blocks and right-bottom engineering info should stay visually anchored.
            if content_type == "title_block" or "title_block" in subtype:
                x = original_x
                y = original_y
                width = original_w
                height = original_h

            # Keep right-side tables/blocks right aligned instead of drifting inward.
            if original_x > 0.55:
                x = max(x, original_x - 0.012)
                x = min(x, 1.0 - width - 0.015)

            # Keep bottom-row modules near the original baseline.
            if original_y > 0.78:
                y = max(y, original_y - 0.012)
                y = min(y, 1.0 - height - 0.015)

            module["x"] = round(_clamp(x, 0.015, 1.0 - width - 0.015), 6)
            module["y"] = round(_clamp(y, 0.015, 1.0 - height - 0.015), 6)
            module["width"] = round(width, 6)
            module["height"] = round(height, 6)

        # Enforce a small vertical gap between modules that share a right-side column.
        right_modules = [
            module
            for module in modules
            if float(module.get("x", 0)) > 0.45 and float(module.get("width", 0)) > 0
        ]
        right_modules.sort(key=lambda item: float(item.get("y", 0)))
        min_gap = 0.025
        for previous, current in zip(right_modules, right_modules[1:]):
            previous_left = float(previous.get("x", 0))
            previous_right = previous_left + float(previous.get("width", 0))
            current_left = float(current.get("x", 0))
            current_right = current_left + float(current.get("width", 0))
            if _overlap_ratio(previous_left, previous_right, current_left, current_right) < 0.25:
                continue
            prev_bottom = float(previous["y"]) + float(previous["height"])
            if float(current["y"]) < prev_bottom + min_gap:
                region = regions_by_id.get(current.get("id"))
                original = region.get("layout_position") if region else {}
                original_y = float(original.get("y", current["y"])) if original else float(current["y"])
                if original_y > 0.78:
                    continue
                current["y"] = round(min(prev_bottom + min_gap, 1.0 - float(current["height"]) - 0.015), 6)
    plan["postprocess_constraints"] = [
        "max module movement from original position is limited",
        "title blocks remain locked to original position and size",
        "right-side modules preserve right alignment",
        "right column modules keep a minimum vertical gap",
    ]
    return plan


def _deepseek_origin_optimized_plan(metadata: dict) -> dict:
    api_key = _load_dotenv_key("DEEPSEEK_API_KEY")
    if not api_key:
        raise RuntimeError("DEEPSEEK_API_KEY is not configured.")

    plan_input = {
        "document_type": metadata.get("document_type"),
        "pages": metadata.get("pages"),
        "modules": [
            {
                "id": region["id"],
                "title": _region_title(region),
                "type": region.get("type"),
                "content_type": region.get("content_type"),
                "semantic_role": region.get("semantic_role"),
                "page_number": region.get("page_number"),
                "layout_position": region.get("layout_position"),
                "bbox": region.get("bbox"),
                "asset_size": region.get("asset_size"),
                "reading_order": region.get("reading_order"),
                "text_preview": region.get("text_preview"),
            }
            for region in sorted(metadata["regions"], key=lambda item: item.get("reading_order", 0))
        ],
    }
    prompt = (
        "You are optimizing a mechanical drawing document while preserving the original page structure. "
        "Return JSON only. Keep every module on its original page and maintain reading order. "
        "This is a conservative cleanup, not a compact redesign. You may only slightly move/resize modules "
        "to reduce obviously awkward whitespace caused by missing unselected content. Preserve engineering drawing whitespace. "
        "Do not make the layout crowded. Do not overlap modules. Leave visible gaps between tables. "
        "Right-bottom title blocks or information blocks should stay right-aligned and near the bottom-right corner. "
        "Keep main views dominant. Keep related tables near related views, but do not force them into a tight row. "
        "All x,y,width,height values must be ratios between 0 and 1 relative to the source page. "
        "Schema: {planning_method:string, document_title:string, pages:[{page_no:int,source_page_number:int,"
        "modules:[{id:string,x:number,y:number,width:number,height:number,notes?:string}]}]}\n"
        f"Input JSON:\n{json.dumps(plan_input, ensure_ascii=False)}"
    )
    payload = {
        "model": "deepseek-chat",
        "messages": [
            {"role": "system", "content": "Return valid JSON only."},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.1,
        "stream": False,
    }
    request = urllib.request.Request(
        "https://api.deepseek.com/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=90) as response:
        body = json.loads(response.read().decode("utf-8"))
    content = body["choices"][0]["message"]["content"]
    plan = _extract_json_object(content)
    plan["planning_method"] = plan.get("planning_method") or "origin_layout_ai_optimized"
    return _constrain_origin_optimized_plan(plan, metadata)


def _deepseek_translate_terms(texts: list[str]) -> dict[str, str]:
    api_key = _load_dotenv_key("DEEPSEEK_API_KEY")
    if not api_key:
        raise RuntimeError("DEEPSEEK_API_KEY is not configured.")
    unique_texts = [text for text in dict.fromkeys(texts) if text.strip()]
    if not unique_texts:
        return {}
    prompt = (
        "Translate mechanical drawing table cell text to concise professional English. "
        "If a cell already contains Chinese + English mixed text, return only the existing English term, corrected if needed. "
        "If a cell contains no Chinese, return it unchanged. "
        "Keep units, numbers, model numbers, symbols, colors, pin names, and abbreviations concise. "
        "If English would be much longer than Chinese, use standard engineering abbreviations. "
        "Return JSON only as an object mapping original strings to translated strings.\n"
        f"Texts:\n{json.dumps(unique_texts, ensure_ascii=False)}"
    )
    payload = {
        "model": "deepseek-chat",
        "messages": [
            {"role": "system", "content": "Return valid JSON only."},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.0,
        "stream": False,
    }
    request = urllib.request.Request(
        "https://api.deepseek.com/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=120) as response:
        body = json.loads(response.read().decode("utf-8"))
    return _extract_json_object(body["choices"][0]["message"]["content"])


def _translate_tables(tables: list[dict]) -> None:
    texts = []
    for table in tables:
        if not table.get("translation_required"):
            continue
        for row in table["rows"]:
            for cell in row:
                if cell.get("text") and not cell.get("image_assets"):
                    texts.append(cell["text"])
    if not texts:
        return
    try:
        translations = _deepseek_translate_terms(texts)
    except Exception as exc:
        _log_warn(f"table translation failed: {exc}")
        translations = {}
    for table in tables:
        for row in table["rows"]:
            for cell in row:
                text = cell.get("text", "")
                if cell.get("image_assets"):
                    cell["translated_text"] = ""
                else:
                    cell["translated_text"] = translations.get(text, text)


def _write_page_plan(result_json: Path, use_ai: bool = True) -> Path:
    metadata = json.loads(result_json.read_text(encoding="utf-8"))
    result_dir = result_json.parent
    page_plan_path = result_dir / "page_plan.json"
    try:
        plan = _deepseek_page_plan(metadata) if use_ai else _fallback_page_plan(metadata)
    except Exception as exc:
        _log_warn(f"AI plan failed for {result_json.relative_to(ROOT_DIR)}: {exc}")
        plan = _fallback_page_plan(metadata)
    page_plan_path.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    return page_plan_path


def ai_layout_plan() -> int:
    result_json_files = _list_result_json_files()
    if not result_json_files:
        _log_error(f"No result.json files found in {RESULTS_DIR.relative_to(ROOT_DIR)}.")
        _log_warn("Run `python main.py cut_modules` first.")
        return 1

    planned = 0
    for result_json in result_json_files:
        page_plan_path = _write_page_plan(result_json, use_ai=True)
        planned += 1
        _log_info(f"[ok] page plan -> {page_plan_path.relative_to(ROOT_DIR)}")
    _log_info(f"Created {planned}/{len(result_json_files)} page plan file(s).")
    return 0


def _write_origin_optimized_plan(result_json: Path) -> Path:
    metadata = json.loads(result_json.read_text(encoding="utf-8"))
    result_dir = result_json.parent
    plan_path = result_dir / "origin_optimized_plan.json"
    try:
        plan = _deepseek_origin_optimized_plan(metadata)
    except Exception as exc:
        _log_warn(f"origin optimization AI failed for {result_json.relative_to(ROOT_DIR)}: {exc}")
        plan = _fallback_origin_optimized_plan(metadata)
    plan_path.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    return plan_path


def ai_origin_layout_opt() -> int:
    result_json_files = _list_result_json_files()
    if not result_json_files:
        _log_error(f"No result.json files found in {RESULTS_DIR.relative_to(ROOT_DIR)}.")
        _log_warn("Run `python main.py cut_modules` first.")
        return 1

    planned = 0
    for result_json in result_json_files:
        plan_path = _write_origin_optimized_plan(result_json)
        planned += 1
        _log_info(f"[ok] origin optimized plan -> {plan_path.relative_to(ROOT_DIR)}")
    _log_info(f"Created {planned}/{len(result_json_files)} origin optimized plan file(s).")
    return 0


def extract_tables(force: bool = False) -> int:
    result_json_files = _list_result_json_files()
    if not result_json_files:
        _log_error(f"No result.json files found in {RESULTS_DIR.relative_to(ROOT_DIR)}.")
        _log_warn("Run `python main.py cut_modules` first.")
        return 1

    processed = 0
    for result_json in result_json_files:
        result_dir = result_json.parent
        metadata = json.loads(result_json.read_text(encoding="utf-8"))
        tables = []
        for region in metadata.get("regions", []):
            if region.get("type") != "table" and region.get("content_type") != "table_data":
                continue
            table_data = _table_from_region(result_dir, metadata, region)
            if table_data is None:
                continue
            tables.append(table_data)
        _translate_tables(tables)

        tables_path = result_dir / TABLE_JSON_NAME
        if _should_skip(tables_path, force):
            _log_info(f"[skip] {tables_path.relative_to(ROOT_DIR)}")
            processed += 1
            continue
        tables_payload = {
            "source_json": str(result_json.relative_to(ROOT_DIR)).replace("\\", "/"),
            "table_count": len(tables),
            "tables": tables,
        }
        tables_path.write_text(json.dumps(tables_payload, ensure_ascii=False, indent=2), encoding="utf-8")

        table_regions = {table["region_id"]: table for table in tables}
        for region in metadata.get("regions", []):
            table = table_regions.get(region["id"])
            if not table:
                continue
            region["table_json"] = str(tables_path.relative_to(ROOT_DIR)).replace("\\", "/")
            region["table_reconstructed"] = True
            region["translation_required"] = table.get("translation_required", False)
            region["embedded_table_images"] = [
                image["source_svg"] for image in table.get("embedded_images", [])
            ]
        result_json.write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
        processed += 1
        _log_info(f"[ok] tables -> {tables_path.relative_to(ROOT_DIR)} ({len(tables)} table region(s))")
    _log_info(f"Extracted tables for {processed}/{len(result_json_files)} result document(s).")
    return 0


def _region_title(region: dict) -> str:
    display_title = (region.get("display_title") or "").strip()
    if display_title:
        return display_title
    titles = {
        "top_view_structure": "顶部结构图",
        "front_side_view_structure": "侧视结构图",
        "side_view_structure": "侧面结构图",
        "torque_speed_curve": "转矩转速曲线",
        "power_wire_connector_table": "动力线连接表",
        "feedback_wire_connector_table": "反馈线连接表",
        "product_nameplate": "产品铭牌",
        "performance_parameter_table": "整机性能参数",
        "brake_performance_table": "制动器性能参数",
        "reducer_performance_table": "减速器性能参数",
        "controlled_stamp": "受控标识",
        "revision_and_title_block": "版本/标题栏",
        "product_title_block": "产品标题栏",
    }
    return titles.get(region.get("subtype"), region.get("id", "区域"))


def _relative_asset(path_text: str, html_path: Path) -> str:
    source = ROOT_DIR / path_text
    return source.relative_to(html_path.parent).as_posix() if source.is_relative_to(html_path.parent) else source.as_posix()


def _attach_table_data(metadata: dict, result_dir: Path) -> None:
    tables_path = result_dir / TABLE_JSON_NAME
    if not tables_path.exists():
        return
    payload = json.loads(tables_path.read_text(encoding="utf-8"))
    tables_by_region = {table["region_id"]: table for table in payload.get("tables", [])}
    for region in metadata.get("regions", []):
        if region["id"] in tables_by_region:
            region["_table_data"] = tables_by_region[region["id"]]


def _render_table_html(table_data: dict, html_path: Path) -> str:
    row_count = max(1, int(table_data.get("row_count") or len(table_data.get("rows", [])) or 1))
    col_count = max(1, int(table_data.get("col_count") or 1))
    bbox = table_data.get("bbox") or {}
    page_size = table_data.get("page_size") or {}
    page_width = float(page_size.get("width") or 1.0)
    page_height = float(page_size.get("height") or 1.0)
    is_landscape = page_width >= page_height
    page_width_mm = 297.0 if is_landscape else 210.0
    page_height_mm = 210.0 if is_landscape else 297.0
    width_mm = max(20.0, float(bbox.get("width", 120.0)) / max(page_width, 1.0) * page_width_mm)
    height_mm = max(12.0, float(bbox.get("height", 80.0)) / max(page_height, 1.0) * page_height_mm)
    longest = max(
        [len(cell.get("translated_text") or cell.get("text") or "") for row in table_data.get("rows", []) for cell in row]
        or [8]
    )
    row_limited_pt = height_mm / row_count * 1.55
    col_limited_pt = width_mm / col_count / max(5, min(longest, 26)) * 3.0
    font_size_pt = _clamp(min(row_limited_pt, col_limited_pt, 7.2), 3.4, 7.2)
    line_height = 1.05 if font_size_pt < 4.8 else 1.12
    row_height = 100.0 / row_count
    rows_html = []
    for row in table_data.get("rows", []):
        cells_html = []
        for cell in row:
            text = html.escape(cell.get("translated_text") or cell.get("text") or "")
            image_html = ""
            for image_asset in cell.get("image_assets", []):
                src = html.escape(_relative_asset(image_asset["source_svg"], html_path))
                label = "contains Chinese" if image_asset.get("has_chinese") else "no Chinese"
                image_html += f'<img class="table-cell-image" src="{src}" alt="{html.escape(label)}" />'
            cells_html.append(
                f'<td rowspan="{int(cell.get("rowspan", 1))}" colspan="{int(cell.get("colspan", 1))}" '
                f'style="height:{row_height:.6f}%;">'
                f'<div class="cell-content">{text}{image_html}</div></td>'
            )
        rows_html.append(f"<tr>{''.join(cells_html)}</tr>")
    return f"""
      <table class="rebuild-table"
             data-region-id="{html.escape(table_data.get('region_id', ''))}"
             style="font-size:{font_size_pt:.3f}pt;line-height:{line_height:.3f};">
        <tbody>
          {''.join(rows_html)}
        </tbody>
      </table>
    """


def _region_visual_html(region: dict, html_path: Path) -> str:
    if region.get("_table_data"):
        return _render_table_html(region["_table_data"], html_path)
    src = html.escape(_relative_asset(region["source_svg"], html_path))
    title = html.escape(_region_title(region))
    return f'<img src="{src}" alt="{title}" />'


def _region_card(region: dict, html_path: Path, extra_class: str = "") -> str:
    title = html.escape(_region_title(region))
    src = html.escape(_relative_asset(region["source_svg"], html_path))
    content_type = html.escape(region.get("content_type", "unknown"))
    chinese = "含中文" if region.get("has_chinese") else "无中文"
    page = region.get("page_number") or "-"
    return f"""
      <section class="card {extra_class}">
        <header>
          <h3>{title}</h3>
          <span>Page {page} · {content_type} · {chinese}</span>
        </header>
        {_region_visual_html(region, html_path)}
      </section>
    """


def build_layout_html(metadata: dict, html_path: Path) -> str:
    regions = sorted(metadata["regions"], key=lambda item: item["reading_order"])
    diagrams = [r for r in regions if r.get("content_type") == "structure_diagram"]
    tables = [r for r in regions if r.get("content_type") == "table_data"]
    supplements = [r for r in regions if r.get("content_type") in {"title_block", "stamp_or_mark"}]

    source_pdf = html.escape(metadata.get("source_pdf") or "")
    diagram_cards = "\n".join(_region_card(region, html_path, "diagram") for region in diagrams)
    table_cards = "\n".join(_region_card(region, html_path, "table-card") for region in tables)
    supplement_cards = "\n".join(_region_card(region, html_path, "supplement") for region in supplements)

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <title>工程图区域重排</title>
  <style>
    @page {{
      size: A4;
      margin: 12mm;
    }}
    * {{
      box-sizing: border-box;
    }}
    body {{
      margin: 0;
      color: #1f1f1f;
      font-family: "Microsoft YaHei", "SimSun", "Noto Sans CJK SC", sans-serif;
      background: #fff;
      font-size: 10pt;
    }}
    .page {{
      break-after: page;
    }}
    .page:last-child {{
      break-after: auto;
    }}
    .cover {{
      border-bottom: 1.5pt solid #333;
      margin-bottom: 8mm;
      padding-bottom: 4mm;
    }}
    h1 {{
      margin: 0 0 2mm;
      font-size: 20pt;
      letter-spacing: .04em;
    }}
    h2 {{
      margin: 0 0 5mm;
      padding-left: 3mm;
      border-left: 4pt solid #806600;
      font-size: 14pt;
    }}
    .meta {{
      color: #666;
      font-size: 9pt;
    }}
    .grid {{
      display: grid;
      gap: 5mm;
    }}
    .diagram-grid {{
      grid-template-columns: 1fr 1fr;
      align-items: start;
    }}
    .table-grid {{
      grid-template-columns: 1fr 1fr;
    }}
    .supplement-grid {{
      grid-template-columns: 1fr 1fr 1fr;
    }}
    .card {{
      border: 0.7pt solid #d8d2bd;
      border-radius: 2mm;
      padding: 3mm;
      break-inside: avoid;
      background: #fffdf7;
    }}
    .card header {{
      display: flex;
      justify-content: space-between;
      gap: 4mm;
      align-items: baseline;
      border-bottom: 0.5pt solid #e6dfc8;
      margin-bottom: 2mm;
      padding-bottom: 1.5mm;
    }}
    .card h3 {{
      margin: 0;
      font-size: 10.5pt;
    }}
    .card span {{
      color: #7c735b;
      font-size: 7.5pt;
      white-space: nowrap;
    }}
    .card img {{
      display: block;
      width: 100%;
      max-height: 93mm;
      object-fit: contain;
    }}
    .table-card img {{
      max-height: 120mm;
    }}
    .supplement img {{
      max-height: 42mm;
    }}
    .wide {{
      grid-column: 1 / -1;
    }}
    @media print {{
      body {{
        print-color-adjust: exact;
        -webkit-print-color-adjust: exact;
      }}
    }}
  </style>
</head>
<body>
  <main>
    <section class="page">
      <div class="cover">
        <h1>工程图区域重排</h1>
        <div class="meta">Source PDF: {source_pdf}</div>
      </div>
      <h2>结构图</h2>
      <div class="grid diagram-grid">
        {diagram_cards}
      </div>
    </section>
    <section class="page">
      <h2>表格与参数数据</h2>
      <div class="grid table-grid">
        {table_cards}
      </div>
    </section>
    <section class="page">
      <h2>标题栏与标识</h2>
      <div class="grid supplement-grid">
        {supplement_cards}
      </div>
    </section>
  </main>
</body>
</html>
"""


def _region_map(regions: list[dict]) -> dict[str, dict]:
    return {region.get("subtype", region["id"]): region for region in regions}


def _manual_img(region: dict | None, html_path: Path, title: str, classes: str = "") -> str:
    if region is None:
        return ""
    page = region.get("page_number") or "-"
    kind = html.escape(region.get("content_type", "unknown"))
    return f"""
      <figure class="manual-card {classes}">
        <figcaption>
          <strong>{html.escape(title)}</strong>
          <span>Page {page} / {kind}</span>
        </figcaption>
        {_region_visual_html(region, html_path)}
      </figure>
    """


def _manual_section(title: str, subtitle: str, body: str, classes: str = "") -> str:
    return f"""
    <section class="manual-section {classes}">
      <div class="section-title">
        <h2>{html.escape(title)}</h2>
        <p>{html.escape(subtitle)}</p>
      </div>
      {body}
    </section>
    """


def build_layout_html(metadata: dict, html_path: Path) -> str:
    regions = sorted(metadata["regions"], key=lambda item: item["reading_order"])
    by_subtype = _region_map(regions)
    source_pdf = html.escape(metadata.get("source_pdf") or "")

    overview = _manual_section(
        "1. Product Overview",
        "产品外观、铭牌与受控标识，用于快速识别型号与版本。",
        f"""
        <div class="hero-grid">
          {_manual_img(by_subtype.get("top_view_structure"), html_path, "Top View / 顶部结构", "primary")}
          <div class="stack">
            {_manual_img(by_subtype.get("product_nameplate"), html_path, "Nameplate / 产品铭牌")}
            {_manual_img(by_subtype.get("controlled_stamp"), html_path, "Controlled Mark / 受控标识", "stamp")}
          </div>
        </div>
        """,
    )

    dimensions = _manual_section(
        "2. Mechanical Dimensions",
        "按安装和外形理解顺序组织视图，先看整体侧视，再看端面与细节。",
        f"""
        <div class="dimension-grid">
          {_manual_img(by_subtype.get("front_side_view_structure"), html_path, "Front / Side Combined View", "wide")}
          {_manual_img(by_subtype.get("side_view_structure"), html_path, "Cable Side View")}
          {_manual_img(by_subtype.get("torque_speed_curve"), html_path, "Torque-Speed Curve")}
        </div>
        """,
    )

    wiring = _manual_section(
        "3. Connector And Wiring",
        "动力线与反馈线分开呈现，便于装配、检修和线束核对。",
        f"""
        <div class="two-col">
          {_manual_img(by_subtype.get("power_wire_connector_table"), html_path, "Power Wire Connector")}
          {_manual_img(by_subtype.get("feedback_wire_connector_table"), html_path, "Feedback Wire Connector")}
        </div>
        """,
    )

    performance = _manual_section(
        "4. Performance Parameters",
        "整机参数作为主规格，制动器和减速器作为关联配置参数。",
        f"""
        <div class="spec-grid">
          {_manual_img(by_subtype.get("performance_parameter_table"), html_path, "Integrated Motor Performance", "tall")}
          <div class="stack">
            {_manual_img(by_subtype.get("brake_performance_table"), html_path, "Brake Performance")}
            {_manual_img(by_subtype.get("reducer_performance_table"), html_path, "Reducer Performance")}
          </div>
        </div>
        """,
    )

    document_info = _manual_section(
        "5. Drawing And Revision Information",
        "保留标题栏、版本记录和产品标题信息，便于 PDF 归档。",
        f"""
        <div class="document-grid">
          {_manual_img(by_subtype.get("product_title_block"), html_path, "Product Title Block")}
          {_manual_img(by_subtype.get("revision_and_title_block"), html_path, "Revision Record And Approval")}
        </div>
        """,
        "last",
    )

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <title>Mechanical Dimension Manual</title>
  <style>
    @page {{
      size: A4;
      margin: 10mm;
    }}
    * {{
      box-sizing: border-box;
    }}
    body {{
      margin: 0;
      color: #191919;
      background: #f5f2ea;
      font-family: "Microsoft YaHei", "SimSun", "Noto Sans CJK SC", serif;
      font-size: 9.5pt;
    }}
    .manual {{
      background: #fffdf8;
    }}
    .manual-cover {{
      padding: 8mm 0 6mm;
      border-bottom: 2pt solid #2f2c25;
      margin-bottom: 6mm;
    }}
    .eyebrow {{
      color: #806600;
      font-size: 8pt;
      font-weight: 700;
      letter-spacing: .14em;
      text-transform: uppercase;
    }}
    h1 {{
      margin: 1mm 0;
      font-size: 22pt;
      line-height: 1.1;
    }}
    .doc-meta {{
      color: #66604f;
      font-size: 8.5pt;
    }}
    .manual-section {{
      break-inside: avoid;
      margin-bottom: 7mm;
      padding: 5mm;
      border: 0.8pt solid #d8d0b7;
      background: #fff;
    }}
    .manual-section:nth-of-type(3),
    .manual-section:nth-of-type(5) {{
      break-before: page;
    }}
    .section-title {{
      display: flex;
      align-items: baseline;
      justify-content: space-between;
      gap: 8mm;
      margin-bottom: 4mm;
      padding-bottom: 2mm;
      border-bottom: 1pt solid #d4aa00;
    }}
    .section-title h2 {{
      margin: 0;
      font-size: 14pt;
      color: #2a261e;
    }}
    .section-title p {{
      margin: 0;
      color: #746b55;
      font-size: 8pt;
      text-align: right;
    }}
    .hero-grid {{
      display: grid;
      grid-template-columns: 1.3fr .9fr;
      gap: 5mm;
      align-items: start;
    }}
    .dimension-grid {{
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 5mm;
      align-items: start;
    }}
    .two-col,
    .spec-grid,
    .document-grid {{
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 5mm;
      align-items: start;
    }}
    .stack {{
      display: grid;
      gap: 5mm;
    }}
    .wide {{
      grid-column: 1 / -1;
    }}
    .manual-card {{
      margin: 0;
      padding: 3mm;
      border: 0.6pt solid #cfc6aa;
      background: linear-gradient(180deg, #fff 0%, #fffdf7 100%);
      break-inside: avoid;
    }}
    .manual-card figcaption {{
      display: flex;
      justify-content: space-between;
      align-items: baseline;
      gap: 4mm;
      margin-bottom: 2mm;
      color: #2f2c25;
      font-size: 8pt;
    }}
    .manual-card figcaption span {{
      color: #8a8068;
      font-size: 7pt;
      white-space: nowrap;
    }}
    .manual-card img {{
      display: block;
      width: 100%;
      max-height: 92mm;
      object-fit: contain;
    }}
    .primary img {{
      max-height: 105mm;
    }}
    .tall img {{
      max-height: 150mm;
    }}
    .stamp img {{
      max-height: 30mm;
    }}
    .document-grid img {{
      max-height: 48mm;
    }}
    @media print {{
      body {{
        background: #fff;
        print-color-adjust: exact;
        -webkit-print-color-adjust: exact;
      }}
    }}
  </style>
</head>
<body>
  <main class="manual">
    <header class="manual-cover">
      <div class="eyebrow">Mechanical Dimension Specification</div>
      <h1>Integrated Servo Motor Dimension Manual</h1>
      <div class="doc-meta">Generated from: {source_pdf}</div>
    </header>
    {overview}
    {dimensions}
    {wiring}
    {performance}
    {document_info}
  </main>
</body>
</html>
"""


def build_layout_html_from_plan(metadata: dict, page_plan: dict, html_path: Path) -> str:
    regions_by_id = {region["id"]: region for region in metadata["regions"]}
    source_pdf = html.escape(metadata.get("source_pdf") or "")
    document_title = html.escape(page_plan.get("document_title") or "Mechanical Dimension Manual")

    page_sections = []
    for page in page_plan.get("pages", []):
        cards = []
        for module in page.get("modules", []):
            region = regions_by_id.get(module.get("id"))
            if region is None:
                continue
            width = module.get("width", "balanced")
            width_class = "dominant" if width in {"dominant", "62%", "wide", "large"} else "balanced"
            title = module.get("title") or _region_title(region)
            cards.append(_manual_img(region, html_path, title, width_class))
        if not cards:
            continue
        page_sections.append(
            _manual_section(
                str(page.get("title") or f"Page {page.get('page_no', len(page_sections) + 1)}"),
                str(page.get("description") or ""),
                f'<div class="plan-grid">{"".join(cards)}</div>',
            )
        )

    relationships = page_plan.get("module_relationships") or []
    relation_rows = "\n".join(
        f"<tr><td>{html.escape(str(item.get('from', '')))}</td>"
        f"<td>{html.escape(str(item.get('relation', '')))}</td>"
        f"<td>{html.escape(str(item.get('to', '')))}</td></tr>"
        for item in relationships
    )
    relationship_block = ""
    if relation_rows:
        relationship_block = f"""
        <section class="manual-section last">
          <div class="section-title">
            <h2>Module Relationship Map</h2>
            <p>AI generated adjacency and dependency hints.</p>
          </div>
          <table class="relation-table">
            <thead><tr><th>From</th><th>Relation</th><th>To</th></tr></thead>
            <tbody>{relation_rows}</tbody>
          </table>
        </section>
        """

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <title>{document_title}</title>
  <style>
    @page {{
      size: A4;
      margin: 10mm;
    }}
    * {{
      box-sizing: border-box;
    }}
    body {{
      margin: 0;
      color: #191919;
      background: #fff;
      font-family: Arial, Helvetica, "Microsoft YaHei", "SimSun", sans-serif;
      font-size: 9.5pt;
    }}
    .manual-cover {{
      padding: 8mm 0 6mm;
      border-bottom: 2pt solid #2f2c25;
      margin-bottom: 6mm;
    }}
    .eyebrow {{
      color: #806600;
      font-size: 8pt;
      font-weight: 700;
      letter-spacing: .14em;
      text-transform: uppercase;
    }}
    h1 {{
      margin: 1mm 0;
      font-size: 22pt;
      line-height: 1.1;
    }}
    .doc-meta {{
      color: #66604f;
      font-size: 8.5pt;
    }}
    .manual-section {{
      break-inside: avoid;
      margin-bottom: 7mm;
      padding: 5mm;
      border: 0.8pt solid #d8d0b7;
      background: #fff;
    }}
    .manual-section:nth-of-type(3),
    .manual-section:nth-of-type(5) {{
      break-before: page;
    }}
    .section-title {{
      display: flex;
      align-items: baseline;
      justify-content: space-between;
      gap: 8mm;
      margin-bottom: 4mm;
      padding-bottom: 2mm;
      border-bottom: 1pt solid #d4aa00;
    }}
    .section-title h2 {{
      margin: 0;
      font-size: 14pt;
    }}
    .section-title p {{
      margin: 0;
      color: #746b55;
      font-size: 8pt;
      text-align: right;
    }}
    .plan-grid {{
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 5mm;
      align-items: start;
    }}
    .manual-card {{
      margin: 0;
      padding: 3mm;
      border: 0.6pt solid #cfc6aa;
      background: #fffdf7;
      break-inside: avoid;
    }}
    .manual-card.dominant {{
      grid-column: span 2;
    }}
    .manual-card figcaption {{
      display: flex;
      justify-content: space-between;
      gap: 4mm;
      margin-bottom: 2mm;
      font-size: 8pt;
    }}
    .manual-card figcaption span {{
      color: #8a8068;
      font-size: 7pt;
      white-space: nowrap;
    }}
    .manual-card img {{
      display: block;
      width: 100%;
      max-height: 105mm;
      object-fit: contain;
    }}
    .dominant img {{
      max-height: 130mm;
    }}
    .relation-table {{
      width: 100%;
      border-collapse: collapse;
      font-size: 8pt;
    }}
    .relation-table th,
    .relation-table td {{
      border: 0.5pt solid #bdb49d;
      padding: 1.5mm;
      text-align: left;
    }}
    @media print {{
      body {{
        print-color-adjust: exact;
        -webkit-print-color-adjust: exact;
      }}
    }}
  </style>
</head>
<body>
  <main class="manual">
    <header class="manual-cover">
      <div class="eyebrow">Mechanical Dimension Specification</div>
      <h1>{document_title}</h1>
      <div class="doc-meta">Generated from: {source_pdf} · Plan: {html.escape(str(page_plan.get("planning_method", "unknown")))}</div>
    </header>
    {"".join(page_sections)}
    {relationship_block}
  </main>
</body>
</html>
"""


def build_origin_layout_html(metadata: dict, html_path: Path) -> str:
    pages = metadata.get("pages") or [
        {
            "page_number": 1,
            "width": metadata.get("canvas", {}).get("width", 210.0),
            "height": metadata.get("canvas", {}).get("height", 297.0),
        }
    ]
    regions = sorted(metadata["regions"], key=lambda item: (item.get("page_number") or 1, item.get("z_index") or 0))
    source_pdf = html.escape(metadata.get("source_pdf") or "")
    first_page = pages[0]
    is_landscape = float(first_page.get("width") or 210.0) >= float(
        first_page.get("height") or 297.0
    )
    page_size_css = "A4 landscape" if is_landscape else "A4"
    page_width_mm = 297 if is_landscape else 210
    page_height_mm = 210 if is_landscape else 297

    page_html = []
    for page in pages:
        page_number = page.get("page_number")
        page_width = float(page.get("width") or 210.0)
        page_height = float(page.get("height") or 297.0)
        region_html = []
        for region in regions:
            if region.get("page_number") != page_number:
                continue
            pos = region.get("layout_position") or {}
            title = html.escape(_region_title(region))
            region_html.append(
                f"""
                <div class="origin-module"
                     aria-label="{title}"
                     style="left:{float(pos.get('x', 0)) * 100:.6f}%;
                            top:{float(pos.get('y', 0)) * 100:.6f}%;
                            width:{float(pos.get('width', 0)) * 100:.6f}%;
                            height:{float(pos.get('height', 0)) * 100:.6f}%;
                            z-index:{int(region.get('z_index') or region.get('reading_order') or 1)};">
                  {_region_visual_html(region, html_path)}
                </div>
                """
            )
        page_html.append(
            f"""
            <section class="origin-page" style="width:{page_width_mm}mm;height:{page_height_mm}mm;">
              {''.join(region_html)}
            </section>
            """
        )

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <title>Original Layout Export</title>
  <style>
    @page {{
      size: {page_size_css};
      margin: 0;
    }}
    * {{
      box-sizing: border-box;
    }}
    body {{
      margin: 0;
      background: #fff;
      font-family: Arial, Helvetica, "Microsoft YaHei", "SimSun", sans-serif;
    }}
    .origin-page {{
      position: relative;
      width: {page_width_mm}mm;
      height: {page_height_mm}mm;
      margin: 0 auto;
      background: #fff;
      break-after: page;
      overflow: hidden;
    }}
    .origin-page:last-child {{
      break-after: auto;
    }}
    .origin-page::before {{
      content: "Source: {source_pdf}";
      position: absolute;
      left: 4mm;
      top: 3mm;
      font-size: 6pt;
      color: #999;
      z-index: 0;
    }}
    .origin-module {{
      position: absolute;
      overflow: hidden;
    }}
    .origin-module > img,
    .origin-module > .rebuild-table {{
      width: 100%;
      height: 100%;
    }}
    .rebuild-table {{
      border-collapse: collapse;
      table-layout: fixed;
      border: 0.55pt solid #111;
      background: #fff;
    }}
    .rebuild-table td {{
      border: 0.45pt solid #111 !important;
      padding: 0.35mm;
      text-align: center;
      vertical-align: middle;
      overflow: hidden;
      overflow-wrap: anywhere;
      word-break: normal;
    }}
    .cell-content {{
      max-height: 100%;
      overflow: hidden;
      display: block;
    }}
    .table-cell-image {{
      display: block;
      width: 88%;
      max-height: 70%;
      margin: 0.25mm auto 0;
      object-fit: contain;
    }}
    .rebuild-table {{
      border-collapse: collapse;
      table-layout: fixed;
      border: 0.55pt solid #111;
      background: #fff;
    }}
    .rebuild-table td {{
      border: 0.45pt solid #111 !important;
      padding: 0.35mm;
      text-align: center;
      vertical-align: middle;
      overflow: hidden;
      overflow-wrap: anywhere;
      word-break: normal;
    }}
    .cell-content {{
      max-height: 100%;
      overflow: hidden;
      display: block;
    }}
    .table-cell-image {{
      display: block;
      width: 88%;
      max-height: 70%;
      margin: 0.25mm auto 0;
      object-fit: contain;
    }}
    @media print {{
      body {{
        print-color-adjust: exact;
        -webkit-print-color-adjust: exact;
      }}
    }}
  </style>
</head>
<body>
  {''.join(page_html)}
</body>
</html>
"""


def build_origin_optimized_layout_html(metadata: dict, plan: dict, html_path: Path) -> str:
    pages = metadata.get("pages") or []
    pages_by_number = {page["page_number"]: page for page in pages}
    regions_by_id = {region["id"]: region for region in metadata["regions"]}
    source_pdf = html.escape(metadata.get("source_pdf") or "")
    first_page = pages[0] if pages else {
        "width": metadata.get("canvas", {}).get("width", 210.0),
        "height": metadata.get("canvas", {}).get("height", 297.0),
    }
    is_landscape = float(first_page.get("width") or 210.0) >= float(
        first_page.get("height") or 297.0
    )
    page_size_css = "A4 landscape" if is_landscape else "A4"
    page_width_mm = 297 if is_landscape else 210
    page_height_mm = 210 if is_landscape else 297

    page_html = []
    for page_plan in plan.get("pages", []):
        source_page_number = page_plan.get("source_page_number") or page_plan.get("page_no")
        if source_page_number not in pages_by_number:
            continue
        region_html = []
        for module in page_plan.get("modules", []):
            region = regions_by_id.get(module.get("id"))
            if region is None:
                continue
            title = html.escape(_region_title(region))
            region_html.append(
                f"""
                <div class="origin-module"
                     aria-label="{title}"
                     style="left:{float(module.get('x', 0)) * 100:.6f}%;
                            top:{float(module.get('y', 0)) * 100:.6f}%;
                            width:{float(module.get('width', 0)) * 100:.6f}%;
                            height:{float(module.get('height', 0)) * 100:.6f}%;
                            z-index:{int(region.get('z_index') or region.get('reading_order') or 1)};">
                  {_region_visual_html(region, html_path)}
                </div>
                """
            )
        page_html.append(
            f"""
            <section class="origin-page" style="width:{page_width_mm}mm;height:{page_height_mm}mm;">
              {''.join(region_html)}
            </section>
            """
        )

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <title>Original Layout Optimized Export</title>
  <style>
    @page {{
      size: {page_size_css};
      margin: 0;
    }}
    * {{
      box-sizing: border-box;
    }}
    body {{
      margin: 0;
      background: #fff;
      font-family: Arial, Helvetica, "Microsoft YaHei", "SimSun", sans-serif;
    }}
    .origin-page {{
      position: relative;
      width: {page_width_mm}mm;
      height: {page_height_mm}mm;
      margin: 0 auto;
      background: #fff;
      break-after: page;
      overflow: hidden;
    }}
    .origin-page:last-child {{
      break-after: auto;
    }}
    .origin-page::before {{
      content: "Source: {source_pdf} · Optimized original layout";
      position: absolute;
      left: 4mm;
      top: 3mm;
      font-size: 6pt;
      color: #999;
      z-index: 0;
    }}
    .origin-module {{
      position: absolute;
      overflow: hidden;
    }}
    .origin-module > img,
    .origin-module > .rebuild-table {{
      width: 100%;
      height: 100%;
    }}
    .rebuild-table {{
      border-collapse: collapse;
      table-layout: fixed;
      border: 0.55pt solid #111;
      background: #fff;
    }}
    .rebuild-table td {{
      border: 0.45pt solid #111 !important;
      padding: 0.35mm;
      text-align: center;
      vertical-align: middle;
      overflow: hidden;
      overflow-wrap: anywhere;
      word-break: normal;
    }}
    .cell-content {{
      max-height: 100%;
      overflow: hidden;
      display: block;
    }}
    .table-cell-image {{
      display: block;
      width: 88%;
      max-height: 70%;
      margin: 0.25mm auto 0;
      object-fit: contain;
    }}
    @media print {{
      body {{
        print-color-adjust: exact;
        -webkit-print-color-adjust: exact;
      }}
    }}
  </style>
</head>
<body>
  {''.join(page_html)}
</body>
</html>
"""


def render_one_result(result_json: Path) -> Path:
    result_json = result_json.resolve()
    result_dir = result_json.parent
    result_html = result_dir / "result.html"
    result_pdf = result_dir / "result.pdf"
    metadata = json.loads(result_json.read_text(encoding="utf-8"))
    _attach_table_data(metadata, result_dir)
    layout_mode = _layout_mode()
    page_plan_path = result_dir / "page_plan.json"
    origin_opt_plan_path = result_dir / "origin_optimized_plan.json"
    if layout_mode == 1:
        html_text = build_origin_layout_html(metadata, result_html)
    elif layout_mode == 2:
        if not origin_opt_plan_path.exists():
            origin_opt_plan_path = _write_origin_optimized_plan(result_json)
            _log_info(f"[ok] origin optimized plan -> {origin_opt_plan_path.relative_to(ROOT_DIR)}")
        origin_opt_plan = json.loads(origin_opt_plan_path.read_text(encoding="utf-8"))
        html_text = build_origin_optimized_layout_html(metadata, origin_opt_plan, result_html)
    elif page_plan_path.exists():
        page_plan = json.loads(page_plan_path.read_text(encoding="utf-8"))
        html_text = build_layout_html_from_plan(metadata, page_plan, result_html)
    else:
        html_text = build_layout_html(metadata, result_html)
    result_html.write_text(html_text, encoding="utf-8")
    _log_info(f"[ok] html -> {result_html.relative_to(ROOT_DIR)}")
    try:
        from weasyprint import HTML

        output_candidates = [
            result_pdf,
            result_pdf.with_name("result_manual.pdf"),
            result_pdf.with_name(f"result_{datetime.now().strftime('%Y%m%d_%H%M%S')}.pdf"),
        ]
        output_pdf = None
        for candidate in output_candidates:
            try:
                HTML(filename=str(result_html), base_url=str(result_html.parent)).write_pdf(str(candidate))
            except PermissionError:
                continue
            output_pdf = candidate
            break
        if output_pdf is None:
            raise PermissionError("All candidate PDF output paths are locked.")
    except Exception as exc:
        _log_error(f"pdf export failed: {exc}")
        _log_warn("HTML has been generated; open it in a browser and print to PDF if needed.")
        raise

    _log_info(f"[ok] pdf -> {output_pdf.relative_to(ROOT_DIR)}")
    return output_pdf


def render_html(force: bool = False) -> int:
    result_json_files = _list_result_json_files()
    if not result_json_files:
        _log_error(f"No result.json files found in {RESULTS_DIR.relative_to(ROOT_DIR)}.")
        _log_warn("Run `python main.py cut_modules` first.")
        return 1

    rendered = 0
    for result_json in result_json_files:
        try:
            result_dir = result_json.parent
            result_html = result_dir / "result.html"
            result_pdf = result_dir / "result.pdf"
            if result_html.exists() and result_pdf.exists() and not force:
                _log_info(f"[skip] {result_pdf.relative_to(ROOT_DIR)}")
                rendered += 1
                continue
            render_one_result(result_json)
        except Exception:
            continue
        rendered += 1

    _log_info(f"Rendered {rendered}/{len(result_json_files)} result document(s).")
    if rendered != len(result_json_files):
        return 1
    return 0


def pdf_to_svg(force: bool = False) -> int:
    return to_svg(force=force)


def cut_modules(force: bool = False) -> int:
    return cut_boxes(force=force)


def render_result(force: bool = False) -> int:
    return render_html(force=force)


def process_bbox_svg(force: bool = False) -> int:
    has_bbox_svg = any(ORIGIN_BBOX_SVG_DIR.glob("*.svg"))
    has_result_json = any(RESULTS_DIR.glob("*/result.json"))
    if not has_bbox_svg and not has_result_json:
        _log_info(
            f"No bbox SVG files found in {ORIGIN_BBOX_SVG_DIR.relative_to(ROOT_DIR)}, nothing to process."
        )
        return 0

    steps = [
        ("cut_modules", cut_modules),
        ("extract_tables", extract_tables),
        ("render_result", render_result),
    ]
    for step_name, handler in steps:
        code = handler(force=force)
        if code != 0:
            _log_error(f"Step failed: {step_name}")
            return code
    _log_info("Completed bbox svg -> html/pdf pipeline.")
    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="PDF -> SVG -> modular result pipeline.")
    parser.add_argument(
        "command",
        choices=[
            "pdf_to_svg",
            "cut_modules",
            "extract_tables",
            "render_result",
            "process_bbox_svg",
            "pre_box",
            "plan_layout",
            "optimize_origin_layout",
            "to_svg",
            "cut_boxes",
            "render_html",
            "ai_layout_plan",
            "ai_origin_layout_opt",
        ],
        help="Run the selected task.",
    )
    parser.add_argument("--force", action="store_true", help="Rebuild outputs even if target files already exist.")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    command_map = {
        "pdf_to_svg": pdf_to_svg,
        "cut_modules": cut_modules,
        "extract_tables": extract_tables,
        "render_result": render_result,
        "process_bbox_svg": process_bbox_svg,
        "pre_box": pre_box,
        "plan_layout": ai_layout_plan,
        "optimize_origin_layout": ai_origin_layout_opt,
        "to_svg": pdf_to_svg,
        "cut_boxes": cut_modules,
        "render_html": render_result,
        "ai_layout_plan": ai_layout_plan,
        "ai_origin_layout_opt": ai_origin_layout_opt,
    }
    handler = command_map[args.command]
    return handler(force=args.force) if "force" in handler.__code__.co_varnames else handler()


if __name__ == "__main__":
    raise SystemExit(main())
