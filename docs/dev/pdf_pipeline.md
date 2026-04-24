# PDF Pipeline

## 改了什么

- 保持 `main.py -> app/pdf_pipeline/service.py` 作为统一入口。
- `extract_tables` 的主链路改为 SVG-only：
  - 不再把 `source_pdf` 作为表格提取前置条件。
  - 不再在 `_table_from_region()` 中调用 PDF `find_tables()`。
  - 固定从框选后的 `region_*.svg` 渲染位图，再做网格检测、OCR、结构化重建和翻译。
- `strict_selection_only` 仍然生效：
  - 表格分析只允许消费框选 region 资产。
  - 不允许回看整页 PDF 或整页 SVG。
  - `embedded_images` 继续默认关闭整页补图逻辑。
- 支持“分类 + 区域特征”联合判定：
  - `content_type == table_data`
  - 标题栏表格
  - 视觉上具备明显网格特征的其他 region
- 允许在单个 region 内检测子表格；`tables.json` 可以出现同一个 `region_id` 对应多个表格条目。

## 涉及文件

- `main.py`
- `app/pdf_pipeline/service.py`
- `app/pdf_pipeline/preview_server.py`
- `config/pipeline.py`
- `docs/dev/pdf_pipeline.md`

## 当前主链路

### 1. PDF 转 SVG

```bash
python main.py pdf_to_svg
```

输入目录：

```text
storage/data/origin_pdf
```

输出目录：

```text
storage/data/origin_svg
```

说明：

- `convert_pdf_to_svg()` 仍然默认使用 `text_as_path=1`。
- 这不会阻塞 SVG-only 表格方案，因为当前默认接受 OCR。

### 2. 裁切模块并生成结果目录

```bash
python main.py cut_modules
```

输入目录：

```text
storage/data/origin_bbox_svg
```

输出目录：

```text
storage/data/result/{svg名称}
```

主要产物：

- `result.json`
- `region_*.svg`
- `selection_debug.json`

严格框选模式下：

- 每个 `region_*.svg` 只保留框选范围内内容。
- `result.json` 与 `selection_debug.json` 会写入 `strict_selection_only=true`。

### 3. 提取表格

```bash
python main.py extract_tables
```

输出目录：

```text
storage/data/result/{svg名称}/tables.json
```

当前表格链路：

```text
region SVG
  ↓
render_region_svg_to_image(...)
  ↓
detect_table_grid_from_image(...)
  ↓
ocr_table_cells_from_image(...)
  ↓
build_table_data_from_svg_region(...)
  ↓
tables.json
```

说明：

- OCR 输入固定为框选后的 `region_*.svg` 渲染结果。
- 默认不依赖原 PDF。
- 若要真正启用视觉 OCR，需要配置一个支持图像输入的 OpenAI 兼容接口：
  - `SVG_ONLY_OCR_BASE_URL`
  - `SVG_ONLY_OCR_API_KEY`
  - `SVG_ONLY_OCR_MODEL`
- 若 region 内存在子表格，允许拆出多个表格条目。
- 输出结构仍兼容现有渲染链路，保留 `rows / bbox / row_count / col_count / translated_text`。

新增审计字段：

- `table_extraction_source: "svg_only_ocr"`
- `ocr_used`
- `grid_detection_method`
- `table_detection_confidence`

严格框选模式下：

- `tables.json` 会写入 `strict_selection_only=true`
- `embedded_images` 默认不再从整页资产恢复
- `page_level_enhancement_disabled=true`

### 4. 生成 HTML / PDF

```bash
python main.py render_result
```

输出目录：

```text
storage/data/result/{svg名称}/result.html
storage/data/result/{svg名称}/result.svg
storage/data/result/{svg名称}/result.pdf
```

说明：

- 表格 region 如果命中结构化重建，会优先渲染为 HTML/SVG 表格，而不是整块截图。
- 非表格 region 仍按原 `source_svg` 图像渲染。
- `result.pdf` 由 `result.html` 导出。

### 5. 一键处理 bbox SVG

```bash
python main.py process_bbox_svg
```

执行顺序：

1. `cut_modules`
2. `extract_tables`
3. `render_result`

### 6. 预览页面

```bash
python main.py preview_server
```

默认地址：

```text
http://127.0.0.1:8765/
```

页面行为：

- 左侧读取 `storage/data/origin_bbox_svg/*.svg`
- 右侧预览 `storage/data/result/{name}/result.html`
- 顶部可直接打开原图、结果 SVG、结果 PDF

## 限制

- 当前 SVG-only 表格方案优先保证“只消费框选 region 资产”。
- OCR 依赖外部可用的视觉识别能力；如果 OCR 失败，仍可能保留结构化表格但单元格文字为空。
- 第一版主打“SVG 渲染 + OCR + 网格检测”主路线，纯 SVG 几何直读不是前置条件。
- 一个 region 内如果检测到多个子表格，`tables.json` 会保留多条记录；当前页面重建优先使用置信度最高的一条作为该 region 的主渲染表格。

## 如何验证

1. 确认 `storage/data/origin_bbox_svg` 下存在 `demo.svg`、`demo2.svg` 等样本。
2. 运行 `python main.py extract_tables --force`。
3. 检查 `storage/data/result/demo2/tables.json`：
   - `table_count` 大于 `0`
   - 存在 `table_extraction_source: "svg_only_ocr"`
   - `rows` 结构存在
4. 检查 `storage/data/result/demo/tables.json`：
   - 已有表格仍能继续提取
   - `strict_selection_only=true`
5. 运行 `python main.py render_result --force`。
6. 打开 `storage/data/result/{name}/result.html` 或访问预览页，确认：
   - 表格 region 以结构化表格渲染
   - 非表格 region 仍显示原 SVG
   - 未框选内容没有重新进入结果

## 后续可选优化

- 评估保留 `<text>` 的 SVG 导出方式，降低 OCR 成本并提升表头精度。
- 针对弱网格表格补充“文本块对齐 + 最近邻分行分列”的恢复策略。
- 为一个 region 内的多子表格渲染补充组合布局，而不是仅选择主表格。
