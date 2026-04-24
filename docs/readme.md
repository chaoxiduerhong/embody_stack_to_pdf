# 命令说明

本文档用于说明当前 PDF 处理主链路中的各条命令、输入输出目录，以及每条命令负责的功能。

## 主链路

当前主流程如下：

`PDF -> SVG -> 人工预处理 SVG -> 模块裁切/AI识别 -> 表格提取 -> HTML/PDF 生成`

对应目录：

- 原始 PDF：`storage/data/origin_pdf`
- 原始 SVG：`storage/data/origin_svg`
- 人工框选 SVG：`storage/data/origin_bbox_svg`
- 结果目录：`storage/data/result/{svg名称}`

## 命令列表

### `python main.py pdf_to_svg`

功能：
将 `storage/data/origin_pdf` 下的 PDF 转为 SVG，并输出到 `storage/data/origin_svg`。

输入目录：
`storage/data/origin_pdf`

输出目录：
`storage/data/origin_svg`

说明：
- 默认只处理还没有生成 SVG 的 PDF。
- 如果目标 SVG 已存在，会自动跳过。
- 可配合 `--force` 重新生成。

### `python main.py cut_modules`

功能：
读取 `storage/data/origin_bbox_svg` 下人工处理后的 SVG，识别其中的矩形框，按框选区域裁切模块，并调用 AI 识别区域业务类型。

输入目录：
`storage/data/origin_bbox_svg`

输出目录：
`storage/data/result/{svg名称}`

主要产物：
- `result.json`
- `selection_debug.json`
- `region_*.svg`

说明：
- 每个 SVG 会按自身的真实尺寸、`viewBox` 和框选矩形动态处理。
- 不再依赖固定模板尺寸或固定区域编号映射。
- AI 分类是强依赖，执行前需要在 `.env` 中配置 `DEEPSEEK_API_KEY`。
- 默认只处理还没有 `result.json` 的结果目录。

### `python main.py extract_tables`

功能：
读取 `cut_modules` 产出的结果，提取表格结构，并写入 `tables.json`。

输入目录：
`storage/data/result/{svg名称}`

输出文件：
`storage/data/result/{svg名称}/tables.json`

说明：
- 只会处理需要提取表格的区域。
- 默认只处理还没有 `tables.json` 的结果目录。

### `python main.py render_result`

功能：
基于 `result.json` 和 `tables.json` 生成最终的 `result.html` 与 `result.pdf`。

输入目录：
`storage/data/result/{svg名称}`

输出文件：
- `storage/data/result/{svg名称}/result.html`
- `storage/data/result/{svg名称}/result.pdf`

说明：
- `result.pdf` 由 `result.html` 导出生成。
- 默认只处理缺少最终结果文件的目录。

### `python main.py process_bbox_svg`

功能：
从人工框选 SVG 开始，一条命令执行完整处理流程，直到生成 HTML 和 PDF。

执行顺序：
1. `cut_modules`
2. `extract_tables`
3. `render_result`

输入目录：
`storage/data/origin_bbox_svg`

输出目录：
`storage/data/result/{svg名称}`

说明：
- 这是人工处理后进入程序主链路的汇总命令。
- 默认跳过已经生成完成的阶段，只补齐缺失结果。

### `python main.py pre_box`

功能：
根据 PDF 或 SVG 内容生成参考框选文件，供人工预处理时参考。

说明：
- 该命令不是当前主链路的事实输入来源。
- 当前正式流程仍以人工完成后的 `storage/data/origin_bbox_svg` 为准。

### `python main.py plan_layout`

功能：
根据 `result.json` 生成重排版计划，用于后续 HTML 排版。

说明：
- 主要用于调试或查看布局规划结果。

### `python main.py optimize_origin_layout`

功能：
对原始布局做优化规划，输出原图侧的布局建议。

说明：
- 主要用于辅助对比、调试和布局分析。

## 跳过策略

默认情况下，程序遵循“只新增，不重复处理”的原则。
如果目标产物已经存在，则该步骤自动跳过。

可以使用：

```bash
python main.py <command> --force
```

强制重新执行当前命令。

## 推荐使用顺序

如果你要从头处理一批 PDF，推荐顺序如下：

1. 执行 `python main.py pdf_to_svg`
2. 人工处理 `storage/data/origin_svg` 中的 SVG，并保存到 `storage/data/origin_bbox_svg`
3. 执行 `python main.py process_bbox_svg`

如果只想补跑某一个阶段，也可以分别执行对应命令。
