from __future__ import annotations

import json
import mimetypes
import posixpath
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

from app.logs.syslog import SysLog
from config.pipeline import pipeline_conf


LOGGER = SysLog(mark="preview_server")
ROOT_DIR = pipeline_conf.root_dir
ORIGIN_BBOX_SVG_DIR = pipeline_conf.origin_bbox_svg_dir
RESULTS_DIR = pipeline_conf.result_dir


def _log_info(message: str) -> None:
    LOGGER.log(message)


def _log_warn(message: str) -> None:
    LOGGER.warn(message)


def _sorted_svg_files() -> list[Path]:
    return sorted(ORIGIN_BBOX_SVG_DIR.glob("*.svg"), key=lambda item: item.name.lower())


def _result_svg_path(file_name: str) -> Path:
    return RESULTS_DIR / Path(file_name).stem / "result.svg"


def _viewer_items() -> list[dict[str, object]]:
    items: list[dict[str, object]] = []
    for svg_path in _sorted_svg_files():
        result_svg = _result_svg_path(svg_path.name)
        result_pdf = RESULTS_DIR / svg_path.stem / "result.pdf"
        items.append(
            {
                "name": svg_path.name,
                "stem": svg_path.stem,
                "origin_url": f"/assets/origin/{quote(svg_path.name)}",
                "result_url": f"/assets/result/{quote(svg_path.stem)}/result.svg",
                "result_pdf_url": f"/assets/result/{quote(svg_path.stem)}/result.pdf",
                "has_result": result_svg.exists(),
                "has_result_pdf": result_pdf.exists(),
            }
        )
    return items


def _safe_relative_path(raw_path: str) -> Path:
    normalized = posixpath.normpath("/" + raw_path).lstrip("/")
    path = Path(normalized)
    if path.is_absolute():
        raise ValueError("Absolute paths are not allowed.")
    if any(part == ".." for part in path.parts):
        raise ValueError("Parent traversal is not allowed.")
    return path


def _resolve_asset(path: str) -> Path:
    if path.startswith("/assets/origin/"):
        relative = _safe_relative_path(unquote(path.removeprefix("/assets/origin/")))
        candidate = ORIGIN_BBOX_SVG_DIR / relative
        root = ORIGIN_BBOX_SVG_DIR
    elif path.startswith("/assets/result/"):
        relative = _safe_relative_path(unquote(path.removeprefix("/assets/result/")))
        candidate = RESULTS_DIR / relative
        root = RESULTS_DIR
    else:
        raise FileNotFoundError(path)

    resolved = candidate.resolve()
    root_resolved = root.resolve()
    if root_resolved != resolved and root_resolved not in resolved.parents:
        raise ValueError("Resolved path escapes allowed root.")
    if not resolved.exists() or not resolved.is_file():
        raise FileNotFoundError(path)
    return resolved


def _index_html() -> str:
    return """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>SVG / HTML 对比预览</title>
  <style>
    :root {
      color-scheme: light;
      --bg: #eef1f5;
      --panel: #fbfcfe;
      --panel-strong: #ffffff;
      --line: #d7dde6;
      --line-strong: #b9c4d2;
      --text: #16202b;
      --muted: #66758a;
      --accent: #005fcc;
      --accent-soft: #e9f2ff;
      --shadow: 0 18px 40px rgba(19, 37, 63, 0.08);
    }
    * {
      box-sizing: border-box;
    }
    html, body {
      margin: 0;
      height: 100%;
      background:
        radial-gradient(circle at top left, rgba(0, 95, 204, 0.08), transparent 28%),
        linear-gradient(180deg, #f7f9fc 0%, var(--bg) 100%);
      color: var(--text);
      font-family: "Segoe UI", "Microsoft YaHei", sans-serif;
    }
    body {
      display: grid;
      grid-template-columns: 320px minmax(0, 1fr);
    }
    .sidebar {
      border-right: 1px solid var(--line);
      background: rgba(255, 255, 255, 0.78);
      backdrop-filter: blur(14px);
      padding: 20px 16px;
      overflow: auto;
    }
    .brand {
      margin-bottom: 18px;
      padding: 16px;
      border: 1px solid var(--line);
      border-radius: 18px;
      background: linear-gradient(135deg, #fefefe, #eef5ff);
      box-shadow: var(--shadow);
    }
    .brand h1 {
      margin: 0 0 8px;
      font-size: 22px;
    }
    .brand p {
      margin: 0;
      color: var(--muted);
      line-height: 1.5;
      font-size: 13px;
    }
    .summary {
      margin: 0 0 14px;
      color: var(--muted);
      font-size: 13px;
    }
    .file-list {
      display: grid;
      gap: 10px;
    }
    .file-item {
      display: block;
      width: 100%;
      padding: 12px 14px;
      border: 1px solid var(--line);
      border-radius: 16px;
      background: var(--panel);
      text-align: left;
      cursor: pointer;
      transition: transform .14s ease, border-color .14s ease, background .14s ease;
      box-shadow: 0 10px 24px rgba(12, 31, 56, 0.05);
    }
    .file-item:hover {
      transform: translateY(-1px);
      border-color: var(--line-strong);
    }
    .file-item.active {
      border-color: var(--accent);
      background: var(--accent-soft);
    }
    .file-name {
      display: block;
      font-size: 14px;
      line-height: 1.4;
      word-break: break-all;
    }
    .file-meta {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
      margin-top: 8px;
      color: var(--muted);
      font-size: 12px;
    }
    .badge {
      padding: 2px 8px;
      border-radius: 999px;
      border: 1px solid var(--line);
      background: #fff;
      white-space: nowrap;
    }
    .badge.ready {
      border-color: #97d3ad;
      background: #edf9f0;
      color: #1f6a35;
    }
    .main {
      min-width: 0;
      padding: 18px;
      overflow: auto;
    }
    .toolbar {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 16px;
      margin-bottom: 16px;
      padding: 14px 18px;
      border: 1px solid var(--line);
      border-radius: 18px;
      background: rgba(255, 255, 255, 0.84);
      box-shadow: var(--shadow);
    }
    .toolbar-title {
      min-width: 0;
    }
    .toolbar-title h2 {
      margin: 0 0 6px;
      font-size: 20px;
      word-break: break-all;
    }
    .toolbar-title p {
      margin: 0;
      color: var(--muted);
      font-size: 13px;
    }
    .toolbar-actions {
      display: flex;
      gap: 10px;
      flex-wrap: wrap;
    }
    .toolbar-actions a {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      min-width: 120px;
      padding: 10px 14px;
      border-radius: 999px;
      border: 1px solid var(--line-strong);
      background: #fff;
      color: var(--text);
      text-decoration: none;
      font-size: 13px;
    }
    .toolbar-actions a.disabled {
      pointer-events: none;
      color: #97a3b4;
      background: #f4f6f9;
      border-color: var(--line);
    }
    .compare-grid {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 16px;
      min-height: calc(100vh - 120px);
    }
    .panel {
      display: flex;
      flex-direction: column;
      min-height: 0;
      border: 1px solid var(--line);
      border-radius: 20px;
      background: rgba(255, 255, 255, 0.88);
      overflow: hidden;
      box-shadow: var(--shadow);
    }
    .panel-header {
      display: flex;
      justify-content: space-between;
      align-items: flex-start;
      gap: 16px;
      padding: 14px 16px;
      border-bottom: 1px solid var(--line);
      background: linear-gradient(180deg, #ffffff, #f5f8fc);
    }
    .panel-title {
      min-width: 0;
    }
    .panel-header h3 {
      margin: 0 0 4px;
      font-size: 16px;
    }
    .panel-header p {
      margin: 0;
      color: var(--muted);
      font-size: 12px;
    }
    .zoom-tools {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      padding: 6px 8px;
      border: 1px solid var(--line);
      border-radius: 999px;
      background: rgba(255, 255, 255, 0.92);
      white-space: nowrap;
    }
    .zoom-tools button {
      width: 30px;
      height: 30px;
      padding: 0;
      border: 1px solid var(--line);
      border-radius: 999px;
      background: #fff;
      color: var(--text);
      font-size: 18px;
      line-height: 1;
      cursor: pointer;
    }
    .zoom-tools button:hover {
      border-color: var(--accent);
      color: var(--accent);
    }
    .zoom-tools output {
      min-width: 56px;
      color: var(--muted);
      text-align: center;
      font-size: 12px;
      font-variant-numeric: tabular-nums;
    }
    .panel-body {
      flex: 1;
      min-height: 0;
      overflow: auto;
      background:
        linear-gradient(45deg, rgba(207, 216, 230, 0.3) 25%, transparent 25%, transparent 75%, rgba(207, 216, 230, 0.3) 75%),
        linear-gradient(45deg, rgba(207, 216, 230, 0.3) 25%, transparent 25%, transparent 75%, rgba(207, 216, 230, 0.3) 75%);
      background-position: 0 0, 16px 16px;
      background-size: 32px 32px;
    }
    .zoom-stage {
      height: 100%;
      min-width: 100%;
      min-height: 100%;
      padding: 12px;
      overflow: auto;
    }
    .zoom-frame {
      width: calc(100% / var(--zoom, 1));
      min-width: 100%;
      transform-origin: top left;
      transform: scale(var(--zoom, 1));
    }
    .preview-image {
      display: block;
      width: 100%;
      height: auto;
      background: #fff;
      border: 0;
    }
    .empty {
      display: grid;
      place-items: center;
      min-height: 320px;
      padding: 32px;
      color: var(--muted);
      text-align: center;
      line-height: 1.7;
    }
    @media (max-width: 1100px) {
      body {
        grid-template-columns: 1fr;
        grid-template-rows: auto 1fr;
      }
      .sidebar {
        border-right: 0;
        border-bottom: 1px solid var(--line);
        max-height: 42vh;
      }
      .compare-grid {
        grid-template-columns: 1fr;
        min-height: auto;
      }
      .panel {
        min-height: 56vh;
      }
      .panel-header {
        flex-direction: column;
        align-items: stretch;
      }
      .zoom-tools {
        align-self: flex-start;
      }
    }
  </style>
</head>
<body>
  <aside class="sidebar">
    <section class="brand">
      <h1>对比预览页</h1>
      <p>左侧查看 `storage/data/origin_bbox_svg` 原图，右侧查看对应 `storage/data/result/{name}/result.svg` 结果。</p>
    </section>
    <p class="summary" id="summary">正在加载文件列表...</p>
    <div class="file-list" id="file-list"></div>
  </aside>
  <main class="main">
    <section class="toolbar">
      <div class="toolbar-title">
        <h2 id="current-name">未选择文件</h2>
        <p id="current-state">点击左侧文件开始对比。</p>
      </div>
      <div class="toolbar-actions">
        <a id="open-origin" href="#" target="_blank" rel="noreferrer">打开原图</a>
        <a id="open-result" href="#" target="_blank" rel="noreferrer">打开结果 SVG</a>
        <a id="open-result-pdf" href="#" target="_blank" rel="noreferrer">打开结果 PDF</a>
      </div>
    </section>
    <section class="compare-grid">
      <article class="panel">
        <header class="panel-header">
          <div class="panel-title">
            <h3>原始 bbox SVG</h3>
            <p>来源: `storage/data/origin_bbox_svg`</p>
          </div>
          <div class="zoom-tools" aria-label="origin zoom tools">
            <button type="button" id="origin-zoom-out" title="缩小">-</button>
            <output id="origin-zoom-value">100%</output>
            <button type="button" id="origin-zoom-in" title="放大">+</button>
            <button type="button" id="origin-zoom-reset" title="重置">1:1</button>
          </div>
        </header>
        <div class="panel-body" id="origin-panel">
          <div class="empty">等待选择文件。</div>
        </div>
      </article>
      <article class="panel">
        <header class="panel-header">
          <div class="panel-title">
            <h3>生成 SVG</h3>
            <p>来源: `storage/data/result/{name}/result.svg`</p>
          </div>
          <div class="zoom-tools" aria-label="result zoom tools">
            <button type="button" id="result-zoom-out" title="缩小">-</button>
            <output id="result-zoom-value">100%</output>
            <button type="button" id="result-zoom-in" title="放大">+</button>
            <button type="button" id="result-zoom-reset" title="重置">1:1</button>
          </div>
        </header>
        <div class="panel-body" id="result-panel">
          <div class="empty">等待选择文件。</div>
        </div>
      </article>
    </section>
  </main>
  <script>
    const state = {
      items: [],
      selectedName: null,
      zoom: {
        origin: 1,
        result: 1,
      },
    };

    const fileListEl = document.getElementById("file-list");
    const summaryEl = document.getElementById("summary");
    const currentNameEl = document.getElementById("current-name");
    const currentStateEl = document.getElementById("current-state");
    const originPanelEl = document.getElementById("origin-panel");
    const resultPanelEl = document.getElementById("result-panel");
    const openOriginEl = document.getElementById("open-origin");
    const openResultEl = document.getElementById("open-result");
    const openResultPdfEl = document.getElementById("open-result-pdf");
    const originZoomValueEl = document.getElementById("origin-zoom-value");
    const resultZoomValueEl = document.getElementById("result-zoom-value");
    const originZoomInEl = document.getElementById("origin-zoom-in");
    const originZoomOutEl = document.getElementById("origin-zoom-out");
    const originZoomResetEl = document.getElementById("origin-zoom-reset");
    const resultZoomInEl = document.getElementById("result-zoom-in");
    const resultZoomOutEl = document.getElementById("result-zoom-out");
    const resultZoomResetEl = document.getElementById("result-zoom-reset");

    function syncLinkState(element, href, enabled) {
      element.href = enabled ? href : "#";
      element.classList.toggle("disabled", !enabled);
      element.setAttribute("aria-disabled", enabled ? "false" : "true");
      element.tabIndex = enabled ? 0 : -1;
    }

    function setPanelContent(container, html) {
      container.innerHTML = html;
    }

    function emptyPanel(message) {
      return `<div class="empty">${message}</div>`;
    }

    function zoomLabel(value) {
      return `${Math.round(value * 100)}%`;
    }

    function svgHtml(url, title, zoom) {
      return `
        <div class="zoom-stage">
          <div class="zoom-frame" style="--zoom:${zoom};">
            <img class="preview-image" src="${url}" alt="${title}" />
          </div>
        </div>
      `;
    }

    function updateZoomLabels() {
      originZoomValueEl.textContent = zoomLabel(state.zoom.origin);
      resultZoomValueEl.textContent = zoomLabel(state.zoom.result);
    }

    function renderSelectedPanels() {
      const item = state.items.find((entry) => entry.name === state.selectedName);
      if (!item) {
        setPanelContent(originPanelEl, emptyPanel("没有找到对应原图。"));
        setPanelContent(resultPanelEl, emptyPanel("没有找到对应结果。"));
        updateZoomLabels();
        return;
      }

      setPanelContent(
        originPanelEl,
        svgHtml(item.origin_url, `origin ${item.name}`, state.zoom.origin)
      );

      if (item.has_result) {
        setPanelContent(
          resultPanelEl,
          svgHtml(item.result_url, `result ${item.stem}`, state.zoom.result)
        );
      } else {
        setPanelContent(
          resultPanelEl,
          emptyPanel("未找到对应的 `result.svg`。<br />请先执行生成流程，或检查 `storage/data/result` 目录。")
        );
      }

      updateZoomLabels();
    }

    function adjustZoom(target, delta) {
      const next = Math.max(0.5, Math.min(3, Number((state.zoom[target] + delta).toFixed(2))));
      state.zoom[target] = next;
      renderSelectedPanels();
    }

    function resetZoom(target) {
      state.zoom[target] = 1;
      renderSelectedPanels();
    }

    function renderList() {
      fileListEl.innerHTML = "";
      summaryEl.textContent = `共 ${state.items.length} 个 SVG 文件`;

      for (const item of state.items) {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "file-item" + (item.name === state.selectedName ? " active" : "");
        button.innerHTML = `
          <span class="file-name">${item.name}</span>
          <span class="file-meta">
            <span>${item.stem}</span>
            <span class="badge ${item.has_result ? "ready" : ""}">
              ${item.has_result ? "有结果" : "缺少结果"}
            </span>
          </span>
        `;
        button.addEventListener("click", () => selectItem(item.name, true));
        fileListEl.appendChild(button);
      }
    }

    function updateQuery(name) {
      const url = new URL(window.location.href);
      if (name) {
        url.searchParams.set("file", name);
      } else {
        url.searchParams.delete("file");
      }
      history.replaceState({}, "", url);
    }

    function selectItem(name, syncQuery) {
      state.selectedName = name;
      const item = state.items.find((entry) => entry.name === name);
      renderList();

      if (!item) {
        currentNameEl.textContent = "未找到文件";
        currentStateEl.textContent = "当前查询参数没有匹配到 SVG 文件。";
        setPanelContent(originPanelEl, emptyPanel("没有找到对应原图。"));
        setPanelContent(resultPanelEl, emptyPanel("没有找到对应结果。"));
        syncLinkState(openOriginEl, "#", false);
        syncLinkState(openResultEl, "#", false);
        syncLinkState(openResultPdfEl, "#", false);
        return;
      }

      currentNameEl.textContent = item.name;
      currentStateEl.textContent = item.has_result
        ? "左侧为原始 bbox SVG，右侧为生成 SVG，可直接并排对比。"
        : "已找到原图，但暂时没有对应的 result.svg。";

      renderSelectedPanels();
      syncLinkState(openOriginEl, item.origin_url, true);
      syncLinkState(openResultEl, item.result_url, item.has_result);
      syncLinkState(openResultPdfEl, item.result_pdf_url, item.has_result_pdf);

      if (syncQuery) {
        updateQuery(item.name);
      }
    }

    async function loadItems() {
      const response = await fetch("/api/files", { cache: "no-store" });
      if (!response.ok) {
        throw new Error(`Failed to load files: ${response.status}`);
      }
      return response.json();
    }

    async function boot() {
      try {
        state.items = await loadItems();
        const queryName = new URL(window.location.href).searchParams.get("file");
        const initialName = queryName && state.items.some((item) => item.name === queryName)
          ? queryName
          : (state.items[0] ? state.items[0].name : null);
        renderList();

        if (initialName) {
          selectItem(initialName, !queryName);
        } else {
          summaryEl.textContent = "当前没有找到任何 SVG 文件。";
          currentStateEl.textContent = "请先准备 `storage/data/origin_bbox_svg` 下的文件。";
          setPanelContent(originPanelEl, emptyPanel("当前目录没有 SVG 文件。"));
          setPanelContent(resultPanelEl, emptyPanel("当前目录没有可对比结果。"));
        }
      } catch (error) {
        summaryEl.textContent = "文件列表加载失败";
        currentStateEl.textContent = String(error);
        setPanelContent(originPanelEl, emptyPanel("文件列表加载失败。"));
        setPanelContent(resultPanelEl, emptyPanel("文件列表加载失败。"));
      }
    }

    originZoomInEl.addEventListener("click", () => adjustZoom("origin", 0.1));
    originZoomOutEl.addEventListener("click", () => adjustZoom("origin", -0.1));
    originZoomResetEl.addEventListener("click", () => resetZoom("origin"));
    resultZoomInEl.addEventListener("click", () => adjustZoom("result", 0.1));
    resultZoomOutEl.addEventListener("click", () => adjustZoom("result", -0.1));
    resultZoomResetEl.addEventListener("click", () => resetZoom("result"));
    updateZoomLabels();

    boot();
  </script>
</body>
</html>
"""


class PreviewRequestHandler(BaseHTTPRequestHandler):
    server_version = "PreviewServer/1.0"

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        if path == "/":
            self._send_html(_index_html())
            return
        if path == "/api/files":
            self._send_json(_viewer_items())
            return
        if path.startswith("/assets/"):
            self._send_asset(path)
            return
        if path == "/health":
            self._send_json({"status": "ok", "file_count": len(_viewer_items()), "query": query})
            return
        self.send_error(HTTPStatus.NOT_FOUND, "Not Found")

    def log_message(self, format: str, *args: object) -> None:
        _log_info("%s - %s" % (self.address_string(), format % args))

    def _send_html(self, body: str, status: HTTPStatus = HTTPStatus.OK) -> None:
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_json(self, payload: object, status: HTTPStatus = HTTPStatus.OK) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_asset(self, request_path: str) -> None:
        try:
            asset_path = _resolve_asset(request_path)
        except FileNotFoundError:
            self.send_error(HTTPStatus.NOT_FOUND, "Asset not found")
            return
        except ValueError:
            self.send_error(HTTPStatus.BAD_REQUEST, "Invalid asset path")
            return

        mime_type, _ = mimetypes.guess_type(str(asset_path))
        content_type = mime_type or "application/octet-stream"
        data = asset_path.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def start_preview_server(host: str = "127.0.0.1", port: int = 8765) -> int:
    file_count = len(_viewer_items())
    if file_count == 0:
        _log_warn(f"No SVG files found in {ORIGIN_BBOX_SVG_DIR.relative_to(ROOT_DIR)}.")
    server = ThreadingHTTPServer((host, port), PreviewRequestHandler)
    url = f"http://{host}:{port}/"
    _log_info(f"Preview server started: {url}")
    _log_info(
        f"Watching origin SVG: {ORIGIN_BBOX_SVG_DIR.relative_to(ROOT_DIR)} ; result SVG/PDF: {RESULTS_DIR.relative_to(ROOT_DIR)}"
    )
    _log_info(f"Detected {file_count} SVG file(s). Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        _log_info("Preview server interrupted by user.")
    finally:
        server.server_close()
        _log_info("Preview server stopped.")
    return 0
