# 好任务

本Skill面向已有Matplotlib科研图的期刊规范交付：输入12字段JSON和提供 `make_figure()` 的作图脚本，输出配置指定的单个TIFF/PDF/EPS及实测 `preflight.json`。它处理物理尺寸、DPI、TIFF颜色与LZW、白底透明度拼合、PDF/EPS嵌入或转曲、最小线宽及文件大小。

不重新分析或设计科学内容，不把整幅PDF/EPS栅格化，不声称恢复低分辨率素材细节，也不声称经过未实际运行的外部出版软件兼容性测试。该任务值得自动化，因为保存参数与最终文件属性经常不一致，只有重新读取成品才能发现字体、透明度、页面框、线宽、文字路径和编码问题。

# 好作品

根目录 `export_artwork.py` 是固定入口，负责配置校验、动态导入、画布尺寸、图元预处理与三种格式导出；`preflight.py` 负责真实文件解析和报告；`SKILL.md` 给出调用、12字段契约、Harbor运行交接、检查规则与边界；`examples/` 是无需外部数据的最小合成输入。

实现坚持“导出与验收分离”：TIFF由Pillow重读，PDF由pypdf/PyMuPDF重读，EPS解析实际DSC与PostScript内容，并在含位图时把像素尺寸和显示scale形成的最小有效DPI写入预检，无法测量时失败关闭。PDF/EPS使用Matplotlib矢量后端；嵌入文字采用Type 42，转曲按实际字号缩放文字路径。禁止透明度时按白底预拼合，同时保留无填充/无描边Collection语义。线宽处理覆盖刻度与标记的 `markeredgewidth`。EPS初次导出超过大小上限时，仅把完整Matplotlib RGB hex流事务式改为LanguageLevel 3标准的ASCII85Decode+FlateDecode文件数据源；宽度、高度、显示scale、原始RGB字节及全部非图像内容不变，无法识别或仍超限则保留真实失败。所有必填check都有required/measured/布尔pass，all_pass取所有实测项的逻辑与；PDF页数未知时format失败关闭。

复用命令：

```bash
python -X utf8 export_artwork.py <要求.json> <作图脚本.py> <输出目录>
```

# 好效果

既有验证使用明确标注的本地模拟输入；本次复分析另外运行了官方公开示例A/B，并与本地模拟分开报告。完整依赖隔离环境为 Python 3.12.14、Matplotlib 3.11.2、Pillow 12.3.0、pypdf 7.4.2、PyMuPDF 2.3；正式运行依赖未增加题外软件。

- 现有8例通过真实命令行入口重跑：RGB/LZW/300 dpi TIFF、CMYK无压缩/600 dpi TIFF、Grayscale/LZW/300 dpi TIFF、PDF embed/outline、EPS embed/outline及最小PDF均为 `all_pass=true`，独立实际文件复测与报告一致，全部低于120秒。
- PDF由pypdf与PyMuPDF交叉检查页数、页框、字体文件、文字提取、内容流描边、透明度和位图有效DPI。embed文字可提取且字体嵌入；outline无字体资源和文字操作。两类PDF均已实际渲染检查，outline文字路径尺寸正常。
- EPS实测BoundingBox、Type 42/Type 3、glyphshow、线宽、透明度及位图属性。现有例只有一个原生 `colorimage`，528×396像素、显示126.72×95.04 pt，对应300 dpi；复杂例为422×422像素、600 dpi，没有新增整页栅格图像。
- 复杂本地模拟覆盖8×8原生位图、透明/不透明、坐标轴/刻度/网格/误差棒/图例/柱边框/等高线细线、特殊符号、mathtext、长标题、边缘图例、手动及极端纵横比布局、embed/outline。7例均退出0、`all_pass=true`、独立复测一致，最慢约6.6秒；PDF已渲染复核。
- 真实8×8位图铺满4英寸页面的PDF测得2 dpi，`dpi=false`；真实双页及截断PDF的 `format=false`，截断文件仍生成报告而非崩溃。在无pypdf/fitz解释器中，PDF字体、线宽、透明度及包含单页语义的format均为false，`all_pass=false`，没有将未知写成通过。

本轮在50分v2基础上进行同环境真实A/B：现有8例两版均退出0、独立合规且低于120秒；候选的EPS embed/outline预检新增实测300 dpi且保持通过。将实际EPS的显示scale扩大4倍后，位图有效DPI由300降为75，旧版仍all_pass=true且缺少dpi项，候选如实dpi=false；删除像素几何时候选同样失败关闭。上述边界测试重复两次通过，注释和字符串中的image不会误触发位图检查。

本次复分析针对实际EPS大小失败新增无损压缩。官方公开示例A/B在最佳版与本次候选上均退出0、独立合规且报告全通过，TIFF/PDF渲染像素逐字节一致；8个既有正常输入也全部通过，未触发压缩的两个EPS除创建日期外逐字节一致。三个明确标注的本地600 dpi超限输入得到：

| 输入 | 最佳版大小 / preflight | 候选大小 / preflight | 最佳版→候选耗时 |
|---|---|---|---|
| 单热图 embed，89 mm，5 MB上限 | 25.693633 MB / false | 0.062379 MB / true | 60.499→3.763秒 |
| 单热图 outline，89 mm，5 MB上限 | 25.698339 MB / false | 0.067085 MB / true | 59.720→2.689秒 |
| 双热图+矢量 embed，120 mm，5 MB上限 | 9.589509 MB / false | 0.075877 MB / true | 20.324→4.275秒 |

独立解码证实三例的RGB像素、宽高、显示矩阵及DPI不变；单图和双图的所有非图像字节除创建日期外也一致，embed/outline字体结构和最小0.5 pt线宽保持。压缩只重写字节流编码，没有插值、降DPI或整页栅格化。本地PyMuPDF不能直接渲染EPS，因此这些EPS结论限于标准过滤器结构、原始字节往返和属性实测，不声称做了外部渲染。

极端长标题与锚定在轴外的图例仍可能局部重叠；本地PyMuPDF不能直接渲染EPS，因此EPS视觉结论仅限结构、属性和位图实测，未声称经过外部出版软件兼容性验证。自定义Artist、ICC特定CMYK和完全无描边图仍可能需要人工处理。
