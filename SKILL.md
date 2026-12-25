---
name: scientific-artwork-export-preflight
description: 按12字段期刊要求调用既有 make_figure()，导出单页 TIFF/PDF/EPS，并直接读取实际文件生成 preflight.json；适用于尺寸、DPI、颜色、压缩、透明度、字体、线宽和文件大小检查。
---

# 科研图规范导出与实测预检

## 直接调用

在提交包根目录运行（不要改写输入作图脚本）：

```bash
python -X utf8 export_artwork.py <要求.json> <作图脚本.py> <输出目录>
```

作图脚本必须提供无参数 `make_figure()` 并返回 `matplotlib.figure.Figure`。程序使用 Agg，离线运行，不调用 TeX、Ghostscript、Inkscape 或网络服务。示例：

```bash
python -X utf8 export_artwork.py examples/requirements.json examples/make_figure.py out
```

输出严格为 `out/Figure1.pdf`（由 `file_name` 决定）和 `out/preflight.json`。示例只含合成数据，不需要外部文件。

## Harbor 运行交接

- `<输出目录>` 始终由调用方动态指定，导出器不得硬编码本机路径或 `/app/output`。Agent 在 `/app/work` 中处理中间文件；Harbor 测试要求最终产物进入 `/app/output` 时，把该目录作为命令的 `<输出目录>`。
- 正式提交包只含 Skill 与文本资源，不预提交测试图件、正式答案或 `result.json`。
- 平台测试时，由 Agent 根据当前案例输入另行生成 `/app/output/result.json`：保留原始 `case_id` 和 `output_contract` 的全部必填字段，写入真实状态、实际产物路径、来源、限制和变更记录。缺失或失败必须如实说明，不得为填满合同而编造字段值。直接自动化评测器只调用导出器时，导出器本身仍只写目标图件和 `preflight.json`。

## 输入契约

配置必须含以下12字段：`journal`、`file_name`、`format`、`width_mm`、`max_height_mm`、`dpi`、`color_mode`、`compression`、`transparency_allowed`、`fonts`、`min_line_width_pt`、`max_file_size_mb`。`file_name` 是无目录部分的文件名，扩展名必须与 `format` 一致；程序不会另起名称。

- `format`：TIFF、PDF 或 EPS，单页。PDF/EPS 直接走 Matplotlib 矢量后端，禁止把整幅图替换为位图。
- `width_mm`：目标宽度，实测允许 ±0.5 mm；高度保持原图比例，但不超过 `max_height_mm`，高度上限与比例冲突时优先满足两个页面尺寸约束。
- `dpi`：300–1200的整数。TIFF按此像素分辨率实际渲染并写入标签；矢量格式的栅格绘制后端也使用此DPI。
- TIFF：`color_mode` 为 RGB、CMYK 或 Grayscale；`compression` 为 LZW 或 null。
- PDF/EPS：`fonts` 为 embed 或 outline；`min_line_width_pt` 是全部实际描边的最小宽度。
- `transparency_allowed=false`：普通 Matplotlib 图元和原生图像按白底公式预拼合，TIFF去除Alpha，PDF/EPS保留矢量路径。
- `max_file_size_mb`：按 1 MB = 1048576 字节检查。EPS 初次导出超限时，只对 Matplotlib 原生 RGB hex 位图流做无损 ASCII85/Flate 重编码；不降低 DPI、不改像素、页面、矢量或字体，仍超限则如实失败。

## 导出方法

1. 校验12字段，按路径导入输入模块并只调用 `make_figure()`。
2. 调整Figure物理尺寸；非constrained-layout先执行 `tight_layout()`，再用实际Agg renderer检查文字页面边界与相互交叠。初始几何通过时保留该布局；否则在 `max_height_mm` 内搜索页面高度、字号与间距。每次尝试从同一Figure深拷贝开始，避免上一次尝试污染下一次测量。
3. 布局修复只改变位置、间距、旋转及空白/换行，不删除或改写科学文字，不改变数据、颜色、坐标范围或曲线含义。长标题和轴标签按GridSpec预算换行；互相交叠的斜刻度可转为竖排，并用对应 `FixedFormatter` 保持完整标签。手动右侧窄色条使用独立右侧保留区。轴内图例优先保留；只有保留图例的全部尝试仍失败时，才把图例统一放入底部保留区。自动缩小文字的下限为7 pt，输入原本更小者不被放大；仍无法满足几何门槛时报错，不输出声称合格的图件。
4. 禁止额外图元栅格化。已有 `imshow` 等仍是原生位图，不会因此把其它矢量内容栅格化。
5. TIFF先按目标DPI渲染，再白底拼合并转换到指定Pillow模式；LZW使用真实TIFF LZW编码，而非仅修改标签。
6. 若EPS因原生位图的十六进制展开而超过文件大小上限，在事务式临时文件中把每个完整RGB流改为 `currentfile /ASCII85Decode filter /FlateDecode filter false 3 colorimage`。仅在原始像素字节数与宽度×高度×3完全一致、全部块可识别且结果更小时替换；否则保留原文件并继续实测，不能借压缩隐藏失败。
7. PDF/EPS嵌入模式使用 Type 42/TrueType，关闭核心字体替代与外部distiller，保留可提取文字。outline模式在后端绘制阶段把普通文字及mathtext转为路径，并按 `字号 / TextToPath.FONT_SCALE` 缩放路径，不保留文字显示操作或字体资源。
8. 对Matplotlib线条、Patch、Collection等递归提高过细线宽（含hairline零宽、刻度/标记的 `markeredgewidth`）；无描边颜色或linestyle不会因提高宽度而凭空出现。透明度拼合保留空face/edge色表所表达的无填充/无描边语义，仅处理实际颜色与实际hatch。
9. 文件完成后重新打开并测量，再写报告。不会把“导出参数已设置”当作“文件实测合格”。

## 报告契约

`preflight.json` 只以实际输出文件为依据，结构为：

```json
{
  "file": "Figure1.pdf",
  "checks": {
    "format": {"required": "PDF", "measured": "PDF", "pass": true},
    "width_mm": {"required": 89, "measured": 89.0, "pass": true},
    "height_mm": {"required": "<= 80", "measured": 55.6, "pass": true},
    "file_size_mb": {"required": "<= 5", "measured": 0.1, "pass": true}
  },
  "all_pass": true
}
```

每个check必须且恰好有 `required`、`measured`、布尔 `pass`：

- 所有格式：`format`、`width_mm`、`height_mm`、`file_size_mb`。
- TIFF：另有 `dpi`、`color_mode`；要求LZW时另有 `compression`。
- PDF/EPS：另有 `fonts`、`min_line_width_pt`；文件内含位图时另有最小有效 `dpi`。
- 禁止透明度时另有 `transparency`。
- `all_pass` 由全部实际check的布尔值计算，不强制写成true。

TIFF用Pillow读取像素、帧数、DPI标签、模式、压缩标签和Alpha。PDF用pypdf读取页框、页数、字体文件、文字操作、资源透明度及内容流描边，用PyMuPDF读取位图原始像素与显示bbox并计算有效DPI。PDF页数未实测时，包含单页语义的 `format` 必须为false；有效DPI比较允许0.01 dpi的页框浮点误差，真实低分辨率仍失败。EPS直接解析实际BoundingBox、Type 42/Type 3资源、glyphshow、setlinewidth/stroke和透明度操作；含位图时同时读取像素尺寸与显示scale计算最小有效DPI，几何信息缺失时该项失败；无损ASCII85/Flate重编码不改变这一测量，注释或文字字符串中的`image`不冒充位图操作。缺库或无法测量时相应项为false，绝不假设通过。

## 边界与如实失败

- 不修复科学内容，不声称恢复低分辨率原生位图细节。Matplotlib可按目标DPI序列化内嵌位图，但重采样不等于新增真实细节；实测有效DPI不足会失败，不得只改DPI标签。
- 无损重编码后仍文件过大，或页面尺寸不符、缺少可测描边、字体或透明度不符时，保留真实文件与false报告；不静默降DPI、整页栅格化或删除失败检查。EPS压缩仅支持上述Matplotlib RGB块，其他结构不猜测改写。
- CMYK为Pillow模式转换，不声称具备期刊特定ICC色彩管理。
- EPS本身不支持现代PDF式透明度；禁止透明度时可白底拼合，允许透明度不等于承诺EPS保留Alpha。
- 自定义Artist若绕过标准Matplotlib绘制接口，可能无法预拼合或转曲，最终实测可能失败。自动布局不承诺覆盖任意极端密度或任意Artist；无法在页面和7 pt自动字号下限内满足文字几何门槛时导出器报错。没有在外部出版软件中做兼容性验证，本地PyMuPDF也不能直接渲染EPS；EPS视觉结论只限于导出前renderer几何和实际文件结构，不能冒充外部渲染。
- `min_line_width_pt` 需要文件中存在可测描边；完全无描边的图不会虚构一个数值。
