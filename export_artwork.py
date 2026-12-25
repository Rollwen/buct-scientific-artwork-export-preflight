#!/usr/bin/env python3
"""Export a matplotlib Figure and write a measured preflight report.

Usage:
    python -X utf8 export_artwork.py <要求.json> <作图脚本.py> <输出目录>

Only the supplied make_figure() function defines the scientific content.  This
module controls the canvas, export backends, vector text mode, and preflight.
"""
from __future__ import annotations

import base64
import binascii
import copy
import importlib.util
import io
import json
import math
from pathlib import Path
import re
import sys
import uuid
import warnings
import zlib

import matplotlib as mpl

# Select a non-interactive backend before the supplied script imports pyplot.
mpl.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
from matplotlib import colors as mcolors  # noqa: E402
from matplotlib import ticker as mticker  # noqa: E402
from matplotlib.axes import Axes  # noqa: E402
from matplotlib.backends import backend_pdf, backend_ps  # noqa: E402
from matplotlib.collections import Collection  # noqa: E402
from matplotlib.figure import Figure  # noqa: E402
from matplotlib.image import AxesImage  # noqa: E402
from matplotlib.lines import Line2D  # noqa: E402
from matplotlib.patches import Patch  # noqa: E402
from matplotlib.path import Path as MplPath  # noqa: E402
from matplotlib.text import Text  # noqa: E402
from matplotlib.transforms import Affine2D, Bbox  # noqa: E402
from PIL import Image  # noqa: E402

# A sibling import works regardless of the caller's current working directory.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from preflight import write_preflight  # noqa: E402

MM_PER_INCH = 25.4
REQUIRED_FIELDS = {
    "journal", "file_name", "format", "width_mm", "max_height_mm",
    "dpi", "color_mode", "compression", "transparency_allowed",
    "fonts", "min_line_width_pt", "max_file_size_mb",
}


def load_config(path: Path) -> dict:
    with path.open("r", encoding="utf-8-sig") as handle:
        config = json.load(handle)
    if not isinstance(config, dict):
        raise ValueError("要求.json must contain one JSON object")
    missing = sorted(REQUIRED_FIELDS - set(config))
    if missing:
        raise ValueError("Missing required config fields: " + ", ".join(missing))

    config["format"] = str(config["format"]).upper()
    if config["format"] not in {"TIFF", "PDF", "EPS"}:
        raise ValueError("format must be TIFF, PDF, or EPS")
    file_name = config["file_name"]
    if not isinstance(file_name, str) or not file_name.strip():
        raise ValueError("file_name must be a non-empty string")
    if Path(file_name).name != file_name or file_name in {".", ".."}:
        raise ValueError("file_name must be a plain file name, not a path")
    expected_extensions = {"TIFF": {".tif", ".tiff"}, "PDF": {".pdf"}, "EPS": {".eps"}}
    if Path(file_name).suffix.lower() not in expected_extensions[config["format"]]:
        raise ValueError("file_name extension does not agree with format")

    for key in ("width_mm", "max_height_mm", "max_file_size_mb"):
        value = config[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{key} must be numeric")
        if not math.isfinite(float(value)) or float(value) <= 0:
            raise ValueError(f"{key} must be finite and positive")
    dpi = config["dpi"]
    if isinstance(dpi, bool) or not isinstance(dpi, (int, float)):
        raise ValueError("dpi must be numeric")
    if int(dpi) != dpi or not 300 <= int(dpi) <= 1200:
        raise ValueError("dpi must be an integer from 300 through 1200")
    config["dpi"] = int(dpi)
    if not isinstance(config["transparency_allowed"], bool):
        raise ValueError("transparency_allowed must be a JSON boolean")

    if config["format"] == "TIFF":
        if config["color_mode"] not in {"RGB", "CMYK", "Grayscale"}:
            raise ValueError("TIFF color_mode must be RGB, CMYK, or Grayscale")
        if config["compression"] not in {None, "LZW"}:
            raise ValueError("TIFF compression must be LZW or null")
    else:
        if config["fonts"] not in {"embed", "outline"}:
            raise ValueError("PDF/EPS fonts must be embed or outline")
        width = config["min_line_width_pt"]
        if isinstance(width, bool) or not isinstance(width, (int, float)):
            raise ValueError("min_line_width_pt must be numeric for PDF/EPS")
        if not math.isfinite(float(width)) or float(width) < 0:
            raise ValueError("min_line_width_pt must be finite and non-negative")
    return config


def load_figure(script_path: Path) -> Figure:
    """Import the supplied file by path and call exactly make_figure()."""
    module_name = f"_artwork_input_{uuid.uuid4().hex}"
    spec = importlib.util.spec_from_file_location(module_name, script_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot import plotting script: {script_path}")
    module = importlib.util.module_from_spec(spec)
    script_dir = str(script_path.resolve().parent)
    sys.path.insert(0, script_dir)
    try:
        sys.modules[module_name] = module
        spec.loader.exec_module(module)
        make_figure = getattr(module, "make_figure", None)
        if not callable(make_figure):
            raise TypeError("The supplied script must define callable make_figure()")
        figure = make_figure()
    finally:
        try:
            sys.path.remove(script_dir)
        except ValueError:
            pass
    if not isinstance(figure, Figure):
        plt.close("all")
        raise TypeError("make_figure() must return matplotlib.figure.Figure")
    return figure


def _tight_layout(figure: Figure) -> None:
    if figure.get_constrained_layout():
        return
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        try:
            figure.tight_layout()
        except (ValueError, RuntimeError):
            pass


def _layout_texts(figure: Figure) -> list[Text]:
    """Return visible figure/axis decorations without duplicate Text objects."""
    texts = []
    seen = set()
    candidates = list(figure.texts)
    if figure._suptitle is not None:
        candidates.append(figure._suptitle)
    for axes in figure.axes:
        candidates.extend((axes.title, axes._left_title, axes._right_title))
        candidates.extend((axes.xaxis.label, axes.yaxis.label))
        for axis in (axes.xaxis, axes.yaxis):
            candidates.extend(axis.get_ticklabels())
            candidates.append(axis.get_offset_text())
        legend = axes.get_legend()
        if legend is not None:
            candidates.append(legend.get_title())
            candidates.extend(legend.get_texts())
    for text in candidates:
        if id(text) in seen or not text.get_visible() or not str(text.get_text()):
            continue
        seen.add(id(text))
        texts.append(text)
    return texts


def _remember_layout_text(text: Text) -> None:
    if not hasattr(text, "_artwork_original_text"):
        text._artwork_original_text = str(text.get_text())
        text._artwork_original_fontsize = float(text.get_fontsize())


def _layout_geometry(figure: Figure) -> dict:
    """Measure real renderer text boxes before any backend serialization."""
    figure.canvas.draw()
    renderer = figure.canvas.get_renderer()
    canvas = figure.bbox
    margin = 1.0 * figure.dpi / 72.0
    threshold = 0.75 * figure.dpi / 72.0
    overlap_safety = 1.0 * figure.dpi / 72.0
    boxes = []
    overflow = []
    out_of_view_tick_labels = set()
    for axes in figure.axes:
        for axis in (axes.xaxis, axes.yaxis):
            lower, upper = sorted(axis.get_view_interval())
            for tick in (*axis.majorTicks, *axis.minorTicks):
                if not lower <= tick.get_loc() <= upper:
                    out_of_view_tick_labels.add(id(tick.label1))
                    out_of_view_tick_labels.add(id(tick.label2))
    for text in figure.findobj(match=Text, include_self=True):
        if id(text) in out_of_view_tick_labels or not text.get_visible() or not str(text.get_text()).strip():
            continue
        box = text.get_window_extent(renderer)
        if not np.all(np.isfinite([box.x0, box.y0, box.x1, box.y1])):
            overflow.append({"text": str(text.get_text()), "reason": "non-finite bounds"})
            continue
        boxes.append((text, box))
        if (box.x0 < margin or box.y0 < margin
                or box.x1 > canvas.width - margin or box.y1 > canvas.height - margin):
            overflow.append({
                "text": str(text.get_text()),
                "bbox": [box.x0, box.y0, box.x1, box.y1],
            })
    overlaps = []
    for index, (left, a) in enumerate(boxes):
        for right, b in boxes[index + 1:]:
            if left is right or str(left.get_text()) == str(right.get_text()):
                continue
            safe_a = Bbox.from_extents(a.x0 - overlap_safety, a.y0 - overlap_safety, a.x1 + overlap_safety, a.y1 + overlap_safety)
            safe_b = Bbox.from_extents(b.x0 - overlap_safety, b.y0 - overlap_safety, b.x1 + overlap_safety, b.y1 + overlap_safety)
            intersection = Bbox.intersection(safe_a, safe_b)
            if intersection is not None and intersection.width > threshold and intersection.height > threshold:
                overlaps.append({
                    "left": str(left.get_text()), "right": str(right.get_text()),
                    "intersection_px": [intersection.width, intersection.height],
                })
    return {
        "text_count": len(boxes), "overflow": overflow, "overlaps": overlaps,
        "pass": not overflow and not overlaps,
    }


def _split_layout_words(line: str) -> list[str]:
    """Split on spaces outside mathtext; never split or rewrite a word."""
    words = []
    current = []
    in_math = False
    escaped = False
    for char in line:
        if char == "$" and not escaped:
            in_math = not in_math
        if char == " " and not in_math:
            if current:
                words.append("".join(current))
                current = []
        else:
            current.append(char)
        escaped = char == "\\" and not escaped
        if char != "\\":
            escaped = False
    if current:
        words.append("".join(current))
    return words


def _wrap_layout_text(text: Text, maximum_width: float, renderer) -> None:
    """Insert only line breaks, using actual font metrics for every candidate line."""
    _remember_layout_text(text)
    original = text._artwork_original_text
    text._renderer = renderer
    maximum_width = max(float(maximum_width), 20.0)
    wrapped_paragraphs = []
    for paragraph in original.split("\n"):
        words = _split_layout_words(paragraph)
        if not words:
            wrapped_paragraphs.append("")
            continue
        lines = []
        current = ""
        for word in words:
            candidate = word if not current else current + " " + word
            if current and text._get_rendered_text_width(candidate) > maximum_width:
                lines.append(current)
                current = word
            else:
                current = candidate
        if current:
            lines.append(current)
        wrapped_paragraphs.append("\n".join(lines))
    text.set_text("\n".join(wrapped_paragraphs))
    # Explicit measured line breaks supersede Matplotlib's figure-wide wrapper.
    text.set_wrap(False)


def _wrap_layout_texts(figure: Figure, spacing_level: int = 0, horizontal_limit: float = 1.0) -> None:
    """Wrap long decorations to their actual axes, legend, or page allowance."""
    figure.canvas.draw()
    renderer = figure.canvas.get_renderer()
    canvas = figure.bbox
    page_margin = 4.0 * figure.dpi / 72.0
    main_width = canvas.width * horizontal_limit
    for text in list(figure.texts) + ([figure._suptitle] if figure._suptitle is not None else []):
        if text.get_visible() and str(text.get_text()):
            _wrap_layout_text(text, canvas.width - 2 * page_margin, renderer)
    for axes in figure.axes:
        box = axes.get_window_extent(renderer)
        subplotspec = axes.get_subplotspec()
        if subplotspec is not None:
            gridspec = subplotspec.get_gridspec()
            title_allowance = main_width / gridspec.ncols * (0.90 + 0.02 * spacing_level)
            xlabel_allowance = main_width / gridspec.ncols * 0.80
            vertical_allowance = min(
                canvas.height / (gridspec.nrows * 2.5) * 0.85 / (1 + 0.45 * spacing_level),
                (120 - 20 * spacing_level) * figure.dpi / 72,
            )
        else:
            title_allowance = box.width * 0.98
            xlabel_allowance = box.width * 1.05
            vertical_allowance = box.height * 1.20
        for title in (axes.title, axes._left_title, axes._right_title):
            if title.get_visible() and str(title.get_text()):
                _wrap_layout_text(title, title_allowance, renderer)
        if axes.xaxis.label.get_visible() and str(axes.xaxis.label.get_text()):
            _wrap_layout_text(axes.xaxis.label, xlabel_allowance, renderer)
        ylabel = axes.yaxis.label
        if ylabel.get_visible() and str(ylabel.get_text()):
            vertical = abs(math.sin(math.radians(float(ylabel.get_rotation())))) > 0.7
            _wrap_layout_text(ylabel, vertical_allowance if vertical else xlabel_allowance, renderer)

        xlabels = [text for text in axes.xaxis.get_ticklabels() if text.get_visible() and str(text.get_text())]
        if xlabels:
            positions = sorted(text.get_transform().transform(text.get_position())[0] for text in xlabels)
            gaps = [b - a for a, b in zip(positions, positions[1:]) if b - a > 1.0]
            allowance = min(gaps) * 0.90 if gaps else box.width
            diagonal = [text for text in xlabels if 0.17 < abs(math.sin(math.radians(float(text.get_rotation())))) < 0.995]
            diagonal_overlap = False
            for index, left in enumerate(diagonal):
                a = left.get_window_extent(renderer)
                for right in diagonal[index + 1:]:
                    intersection = Bbox.intersection(a, right.get_window_extent(renderer))
                    if intersection is not None and intersection.width > 1.0 and intersection.height > 1.0:
                        diagonal_overlap = True
                        break
                if diagonal_overlap:
                    break
            if diagonal_overlap:
                for text in diagonal:
                    text.set_rotation(90)
                    text.set_horizontalalignment("right")
                    text.set_verticalalignment("top")
                    text.set_rotation_mode("anchor")
            vertical_tick_allowance = (canvas.height / (gridspec.nrows * 2.0)
                                       if subplotspec is not None else canvas.height * 0.25)
            for text in xlabels:
                sine = abs(math.sin(math.radians(float(text.get_rotation()))))
                if sine < 0.7:
                    _wrap_layout_text(text, min(box.width, allowance), renderer)
                elif sine >= 0.995:
                    _wrap_layout_text(text, max(vertical_tick_allowance, 40 * figure.dpi / 72), renderer)
                else:
                    _remember_layout_text(text)
        if any("\n" in text.get_text() for text in xlabels):
            axes.xaxis.set_major_formatter(mticker.FixedFormatter([text.get_text() for text in xlabels]))
        ylabels = [text for text in axes.yaxis.get_ticklabels() if text.get_visible() and str(text.get_text())]
        for text in ylabels:
            _wrap_layout_text(text, min(canvas.width * 0.30, max(box.width * 0.50, 36 * figure.dpi / 72)), renderer)
        if any("\n" in text.get_text() for text in ylabels):
            axes.yaxis.set_major_formatter(mticker.FixedFormatter([text.get_text() for text in ylabels]))

        legend = axes.get_legend()
        if legend is not None and legend.get_visible():
            legend_box = legend.get_window_extent(renderer)
            outside = (legend_box.x0 >= box.x1 - 1 or legend_box.x1 <= box.x0 + 1
                       or legend_box.y0 >= box.y1 - 1 or legend_box.y1 <= box.y0 + 1)
            if not hasattr(legend, "_artwork_external_legend"):
                legend._artwork_external_legend = outside or bool(
                    getattr(figure, "_artwork_relocate_internal_legends", False)
                )
            external = legend._artwork_external_legend
            allowance = canvas.width * 0.75 if external else max(box.width * 0.65, 30 * figure.dpi / 72)
            for text in [legend.get_title(), *legend.get_texts()]:
                if text.get_visible() and str(text.get_text()):
                    _wrap_layout_text(text, allowance, renderer)


def _set_layout_font_scale(figure: Figure, scale: float) -> None:
    """Apply a bounded final-pass adjustment; never shrink readable text below 7 pt."""
    for text in _layout_texts(figure):
        _remember_layout_text(text)
        original = text._artwork_original_fontsize
        text.set_fontsize(min(original, max(7.0, original * scale)))


def _position_external_legends(figure: Figure) -> float:
    """Place external legends in a dedicated bottom band and return its height fraction."""
    figure.canvas.draw()
    renderer = figure.canvas.get_renderer()
    external = []
    for axes in figure.axes:
        legend = axes.get_legend()
        if legend is None or not legend.get_visible():
            continue
        if not hasattr(legend, "_artwork_external_legend"):
            axes_box = axes.get_window_extent(renderer)
            legend_box = legend.get_window_extent(renderer)
            outside = (legend_box.x0 >= axes_box.x1 - 1 or legend_box.x1 <= axes_box.x0 + 1
                       or legend_box.y0 >= axes_box.y1 - 1 or legend_box.y1 <= axes_box.y0 + 1)
            legend._artwork_external_legend = outside or bool(
                getattr(figure, "_artwork_relocate_internal_legends", False)
            )
        if legend._artwork_external_legend:
            external.append(legend)
    if not external:
        return 0.0

    canvas = figure.bbox
    margin = 4.0 * figure.dpi / 72.0
    gap = 3.0 * figure.dpi / 72.0
    for legend in external:
        legend.set_in_layout(False)
        legend.set_loc("lower center")
        legend.set_bbox_to_anchor((0.5, margin / canvas.height), transform=figure.transFigure)
    figure.canvas.draw()
    heights = [legend.get_window_extent(renderer).height for legend in external]
    y = margin
    for legend, height in zip(external, heights):
        legend.set_bbox_to_anchor((0.5, y / canvas.height), transform=figure.transFigure)
        y += height + gap
    return y / canvas.height


def _center_column_decorations(figure: Figure, spacing_level: int = 0, horizontal_limit: float = 1.0) -> None:
    """Center centered titles/xlabels on their grid columns, not shrunken axes."""
    canvas = figure.bbox
    for axes in figure.axes:
        subplotspec = axes.get_subplotspec()
        if subplotspec is None:
            continue
        gridspec = subplotspec.get_gridspec()
        center = horizontal_limit * (subplotspec.colspan.start + subplotspec.colspan.stop) / (2 * gridspec.ncols)
        for text in (axes.title, axes.xaxis.label):
            if not text.get_visible() or not str(text.get_text()) or text.get_horizontalalignment() != "center":
                continue
            transform = text.get_transform()
            display = transform.transform(text.get_position())
            display[0] = center * canvas.width
            text.set_position(transform.inverted().transform(display))
    figure.canvas.draw()


def _reserve_manual_colorbars(figure: Figure) -> float:
    """Return the right page limit after fitting narrow manual axes such as colorbars."""
    if not any(axes.get_subplotspec() is not None for axes in figure.axes):
        return 1.0
    canvas = figure.bbox
    margin = 4.0 * figure.dpi / 72.0
    candidates = [
        axes for axes in figure.axes
        if axes.get_subplotspec() is None and axes.get_position().x0 > 0.5 and axes.get_position().width < 0.25
    ]
    if not candidates:
        return 1.0
    figure.canvas.draw()
    renderer = figure.canvas.get_renderer()
    for axes in candidates:
        tight = axes.get_tightbbox(renderer)
        dx = min(0.0, canvas.width - margin - tight.x1)
        if dx < 0:
            position = axes.get_position()
            position.x0 += dx / canvas.width
            axes.set_position(position)
    figure.canvas.draw()
    left = min(axes.get_tightbbox(renderer).x0 for axes in candidates)
    right_limit = (left - margin) / canvas.width
    return min(1.0, max(0.20, right_limit))


def _apply_repair_layout(figure: Figure, spacing_level: int) -> None:
    """Reserve decoration space without allowing external legends to collapse axes."""
    bottom = _position_external_legends(figure)
    right = _reserve_manual_colorbars(figure)
    if figure.get_constrained_layout():
        figure.set_constrained_layout(False)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        try:
            figure.tight_layout(
                rect=(0, bottom, right, 1),
                pad=1.08 + 0.15 * spacing_level,
                w_pad=1.2 + 0.4 * spacing_level,
                h_pad=1.2 + 0.4 * spacing_level,
            )
        except (ValueError, RuntimeError):
            pass
    figure.canvas.draw()
    _center_column_decorations(figure, spacing_level, right)


def _fit_layout(figure: Figure, max_height_inches: float) -> Figure:
    """Repair demonstrated text failures without changing scientific content."""
    template = copy.deepcopy(figure)
    _tight_layout(figure)
    figure.canvas.draw()
    initial = _layout_geometry(figure)
    if initial["pass"]:
        return figure

    width_inches = float(figure.get_size_inches()[0])
    initial_height = float(figure.get_size_inches()[1])
    heights = []
    for factor in (1.0, 1.5, 2.25, 3.25):
        value = min(max_height_inches, initial_height * factor)
        if value not in heights:
            heights.append(value)
    if max_height_inches not in heights:
        heights.append(max_height_inches)

    best = None
    legend_stages = (False, True) if any(axes.get_legend() is not None for axes in figure.axes) else (False,)
    for relocate_internal in legend_stages:
        for height in heights:
            scales = (1.0,) if height < max_height_inches - 1e-9 else (1.0, 0.90, 0.80, 0.70)
            for scale in scales:
                for spacing_level in (0, 1, 2):
                    working = copy.deepcopy(template)
                    working._artwork_relocate_internal_legends = relocate_internal
                    working.set_size_inches(width_inches, height, forward=True)
                    _set_layout_font_scale(working, scale)
                    # Wrap once against a stable grid budget; repeated post-shrink
                    # rewrapping can otherwise collapse axes in a feedback loop.
                    right_limit = _reserve_manual_colorbars(working)
                    _wrap_layout_texts(working, spacing_level, right_limit)
                    _apply_repair_layout(working, spacing_level)
                    geometry = _layout_geometry(working)
                    if geometry["pass"]:
                        return working
                    if best is None or (len(geometry["overflow"]) + len(geometry["overlaps"])
                                        < len(best["overflow"]) + len(best["overlaps"])):
                        best = geometry
                    plt.close(working)
    raise RuntimeError(
        "Unable to produce a complete non-overlapping text layout within "
        f"width={width_inches:.4f}in and max_height={max_height_inches:.4f}in; "
        f"last/best measured failures={best}"
    )


def prepare_canvas(figure: Figure, config: dict) -> Figure:
    """Set the physical page and reduce measured text clipping/overlap."""
    original_width, original_height = map(float, figure.get_size_inches())
    if not (original_width > 0 and original_height > 0):
        raise ValueError("make_figure() returned a figure with an invalid size")
    width_inches = float(config["width_mm"]) / MM_PER_INCH
    aspect_height = width_inches * original_height / original_width
    height_inches = min(aspect_height, float(config["max_height_mm"]) / MM_PER_INCH)
    figure.set_size_inches(width_inches, height_inches, forward=True)
    figure.set_dpi(config["dpi"])
    return _fit_layout(figure, float(config["max_height_mm"]) / MM_PER_INCH)


def _opaque_on_white(color, alpha=None):
    """Return an RGBA tuple composited over white, without an alpha channel."""
    rgba = np.asarray(mcolors.to_rgba(color, alpha), dtype=float)
    rgb = rgba[:3] * rgba[3] + (1.0 - rgba[3])
    return float(rgb[0]), float(rgb[1]), float(rgb[2]), 1.0


def _flatten_color_array(values) -> np.ndarray:
    array = np.asarray(values, dtype=float)
    if array.size == 0:
        return array
    array = array.reshape((-1, 4))
    alpha = array[:, 3:4]
    rgb = array[:, :3] * alpha + (1.0 - alpha)
    return np.column_stack((rgb, np.ones(len(array))))


def _flatten_explicit_color(value, alpha):
    if value is None:
        return value
    if isinstance(value, str) and value.lower() == "auto":
        return value
    return _opaque_on_white(value, alpha)


def _flatten_image(image: AxesImage) -> None:
    """Composite image pixels at their native array resolution, without resizing."""
    array = image.get_array()
    artist_alpha = image.get_alpha()
    if array is None:
        image.set_alpha(None)
        return
    data = np.ma.getdata(array)
    if data.ndim == 2:
        # Bake the existing norm/colormap to RGB so that removing alpha does
        # not change the appearance.  No pixels are added or interpolated.
        rgba = np.asarray(image.cmap(image.norm(data)), dtype=float)
        if np.ma.isMaskedArray(array):
            rgba[np.ma.getmaskarray(array)] = (1.0, 1.0, 1.0, 1.0)
        alpha = rgba[..., 3]
        if artist_alpha is not None:
            alpha = alpha * np.asarray(artist_alpha)
        rgb = rgba[..., :3] * alpha[..., None] + (1.0 - alpha[..., None])
        image.set_array(np.clip(rgb, 0.0, 1.0))
    elif data.ndim == 3 and data.shape[-1] in {3, 4}:
        original = np.asarray(array)
        work = np.asarray(data, dtype=float)
        integer_input = np.issubdtype(np.asarray(data).dtype, np.integer)
        scale = 255.0 if integer_input else 1.0
        normalized = work / scale
        if original.shape[-1] == 4:
            alpha = normalized[..., 3]
        else:
            alpha = np.ones(original.shape[:2], dtype=float)
        if artist_alpha is not None:
            alpha = alpha * np.asarray(artist_alpha)
        rgb = normalized[..., :3] * alpha[..., None] + (1.0 - alpha[..., None])
        rgb = np.clip(rgb, 0.0, 1.0)
        if np.ma.isMaskedArray(array):
            mask = np.ma.getmaskarray(array)
            if mask.ndim == 3:
                mask = np.any(mask, axis=-1)
            rgb[mask] = 1.0
        if integer_input:
            rgb = np.rint(rgb * 255.0).astype(np.asarray(data).dtype)
        image.set_array(rgb)
    image.set_alpha(None)


def flatten_transparency(figure: Figure) -> None:
    """Replace artist alpha by white-equivalent opaque colors, preserving vectors."""
    for artist in figure.findobj(match=None, include_self=True):
        if isinstance(artist, AxesImage):
            _flatten_image(artist)
            continue
        if isinstance(artist, Collection):
            # Collection getters include both per-color and artist alpha.
            if hasattr(artist, "get_facecolors"):
                facecolors = artist.get_facecolors()
                # Calling set_facecolors([]) changes get_fill() from False to
                # True for line-only collections such as QuadContourSet.
                if np.asarray(facecolors).size:
                    artist.set_facecolors(_flatten_color_array(facecolors))
            if hasattr(artist, "get_edgecolors"):
                edgecolors = artist.get_edgecolors()
                if np.asarray(edgecolors).size:
                    artist.set_edgecolors(_flatten_color_array(edgecolors))
            if hasattr(artist, "get_hatchcolor") and artist.get_hatch() is not None:
                # 'edge' may resolve to a per-path Nx4 color table (contours),
                # not a single RGBA color.  Only actual hatches need this rewrite;
                # touching an unhatched Collection can change its draw semantics.
                artist.set_hatchcolor(_flatten_color_array(artist.get_hatchcolor()))
        elif isinstance(artist, Line2D):
            alpha = artist.get_alpha()
            artist.set_color(_flatten_explicit_color(artist.get_color(), alpha))
            for getter, setter in (
                ("get_markerfacecolor", "set_markerfacecolor"),
                ("get_markeredgecolor", "set_markeredgecolor"),
                ("get_markerfacecoloralt", "set_markerfacecoloralt"),
            ):
                if hasattr(artist, getter):
                    getattr(artist, setter)(
                        _flatten_explicit_color(getattr(artist, getter)(), alpha)
                    )
        elif isinstance(artist, Text):
            artist.set_color(_flatten_explicit_color(artist.get_color(), artist.get_alpha()))
        elif isinstance(artist, (Patch, Figure, Axes)):
            # These getters already include the artist's alpha value.  Preserve
            # a true 'none' edge as an opaque-color, no-stroke linestyle; merely
            # retaining RGBA(0,0,0,0) would emit a zero-alpha PDF graphics state.
            if hasattr(artist, "get_facecolor"):
                face = artist.get_facecolor()
                original_face = getattr(artist, "_original_facecolor", face)
                if face is not None and not (
                    isinstance(original_face, str) and original_face.lower() == "none"
                ):
                    artist.set_facecolor(_opaque_on_white(face))
            if hasattr(artist, "get_edgecolor"):
                edge = artist.get_edgecolor()
                original_edge = getattr(artist, "_original_edgecolor", edge)
                if edge is not None:
                    if isinstance(original_edge, str) and original_edge.lower() == "none":
                        artist.set_edgecolor((1.0, 1.0, 1.0, 1.0))
                        if hasattr(artist, "set_linestyle"):
                            artist.set_linestyle("none")
                    else:
                        artist.set_edgecolor(_opaque_on_white(edge))
        if hasattr(artist, "set_alpha"):
            artist.set_alpha(None)

    # Force a white canvas; this is also the backdrop used above.
    figure.set_facecolor((1.0, 1.0, 1.0, 1.0))
    figure.patch.set_alpha(None)


def enforce_line_widths(figure: Figure, minimum: float) -> None:
    """Raise visible artist stroke settings before vector serialization."""
    if minimum <= 0:
        return
    for artist in figure.findobj(match=None, include_self=True):
        if hasattr(artist, "get_linewidth") and hasattr(artist, "set_linewidth"):
            value = artist.get_linewidth()
            values = np.asarray(value, dtype=float)
            adjusted = np.where(values < minimum, minimum, values)
            if adjusted.ndim == 0:
                artist.set_linewidth(float(adjusted))
            elif not np.array_equal(adjusted, values):
                artist.set_linewidth(adjusted.tolist())
        if isinstance(artist, Line2D) and hasattr(artist, "get_markeredgewidth"):
            # Tick marks are markers: their stroke uses markeredgewidth rather
            # than Line2D.linewidth in the PDF/EPS backends.
            marker_width = float(artist.get_markeredgewidth())
            if marker_width < minimum:
                artist.set_markeredgewidth(minimum)
        if isinstance(artist, Collection) and hasattr(artist, "get_linewidths"):
            values = np.asarray(artist.get_linewidths(), dtype=float)
            adjusted = np.where(values < minimum, minimum, values)
            if not np.array_equal(adjusted, values):
                artist.set_linewidths(adjusted.tolist())
    mpl.rcParams["hatch.linewidth"] = max(float(mpl.rcParams["hatch.linewidth"]), minimum)


def _draw_text_as_outline(self, gc, x, y, text, prop, angle, ismath=False, mtext=None):
    """Backend-level text-to-path conversion with Matplotlib's own layout."""
    if ismath == "TeX":
        # TeX is disabled before export.  This fallback keeps the operation
        # offline rather than invoking an external TeX installation.
        ismath = True
    features = mtext.get_fontfeatures() if mtext is not None else None
    language = mtext.get_language() if mtext is not None else None
    try:
        vertices, codes = self._text2path.get_text_path(
            prop, text, ismath=ismath, features=features, language=language
        )
    except TypeError:
        # Compatibility with older Matplotlib versions lacking shaping kwargs.
        vertices, codes = self._text2path.get_text_path(prop, text, ismath=ismath)
    if len(vertices) == 0:
        return
    path = MplPath(vertices, codes)
    # TextToPath returns outlines at FONT_SCALE (normally 100 pt), regardless
    # of the requested font size.  TextPath applies this same scale internally.
    font_scale = prop.get_size_in_points() / self._text2path.FONT_SCALE
    transform = Affine2D().scale(font_scale).rotate_deg(angle).translate(x, y)
    self.draw_path(gc, path, transform, rgbFace=gc.get_rgb())


def _outline_context(fmt: str):
    """Install and restore renderer overrides; no global persistent patching."""
    class OutlineContext:
        def __enter__(self):
            self.originals = (
                backend_pdf.RendererPdf.draw_text,
                backend_pdf.RendererPdf.draw_mathtext,
                backend_ps.RendererPS.draw_text,
                backend_ps.RendererPS.draw_mathtext,
            )
            backend_pdf.RendererPdf.draw_text = _draw_text_as_outline
            backend_pdf.RendererPdf.draw_mathtext = _draw_text_as_outline
            backend_ps.RendererPS.draw_text = _draw_text_as_outline
            backend_ps.RendererPS.draw_mathtext = _draw_text_as_outline
            return self

        def __exit__(self, exc_type, exc, tb):
            (
                backend_pdf.RendererPdf.draw_text,
                backend_pdf.RendererPdf.draw_mathtext,
                backend_ps.RendererPS.draw_text,
                backend_ps.RendererPS.draw_mathtext,
            ) = self.originals

    return OutlineContext()


def configure_vector_backend(config: dict) -> None:
    mpl.rcParams["text.usetex"] = False
    mpl.rcParams["pdf.use14corefonts"] = False
    mpl.rcParams["ps.useafm"] = False
    mpl.rcParams["pdf.fonttype"] = 42
    mpl.rcParams["ps.fonttype"] = 42
    mpl.rcParams["ps.usedistiller"] = None


def _compress_eps_hex_images(output_path: Path) -> int:
    """Losslessly replace Matplotlib's hex RGB streams with standard PS filters.

    The EPS remains LanguageLevel 3 and every non-image byte is preserved.  A
    direct file DataSource avoids re-reading the compressed stream for each row:
    currentfile -> ASCII85Decode -> FlateDecode -> false 3 colorimage.
    The operation is transactional; an unfamiliar or malformed image block
    leaves the original EPS untouched.
    """
    temporary = output_path.with_name(output_path.name + ".compression.tmp")
    converted = 0
    try:
        with output_path.open("rb") as source, temporary.open("wb") as target:
            pending = None
            while True:
                line = pending if pending is not None else source.readline()
                pending = None
                if not line:
                    break
                data_string = re.fullmatch(
                    rb"/DataString\s+(\d+)\s+string\s+def", line.strip()
                )
                if data_string is None:
                    target.write(line)
                    continue

                header = [line] + [source.readline() for _ in range(4)]
                dimensions = re.fullmatch(
                    rb"(\d+)\s+(\d+)\s+8\s+(\[.*\])", header[1].strip()
                )
                if (
                    dimensions is None
                    or header[2].strip() != b"{"
                    or header[3].strip() != b"currentfile DataString readhexstring pop"
                    or header[4].strip() != b"} bind false 3 colorimage"
                ):
                    raise ValueError("Unrecognized Matplotlib EPS RGB image header")
                width, height = int(dimensions.group(1)), int(dimensions.group(2))
                if width <= 0 or height <= 0 or int(data_string.group(1)) != width:
                    raise ValueError("Invalid Matplotlib EPS RGB image geometry")

                raw_parts = []
                while True:
                    data_line = source.readline()
                    if not data_line:
                        raise ValueError("Truncated Matplotlib EPS RGB image data")
                    token = data_line.strip()
                    if token and len(token) % 2 == 0 and re.fullmatch(rb"[0-9A-Fa-f]+", token):
                        raw_parts.append(binascii.unhexlify(token))
                    else:
                        pending = data_line
                        break
                raw = b"".join(raw_parts)
                if len(raw) != width * height * 3:
                    raise ValueError("Matplotlib EPS RGB image byte count mismatch")

                # ASCII85 is only the transport encoding; Flate is lossless.
                encoded = base64.a85encode(zlib.compress(raw, 9), adobe=False) + b"~>"
                target.write(header[1])
                target.write(
                    b"currentfile /ASCII85Decode filter /FlateDecode filter "
                    b"false 3 colorimage\n"
                )
                for offset in range(0, len(encoded), 128):
                    target.write(encoded[offset:offset + 128] + b"\n")
                converted += 1

        if converted and temporary.stat().st_size < output_path.stat().st_size:
            temporary.replace(output_path)
        else:
            temporary.unlink()
        return converted
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def export_figure(figure: Figure, config: dict, output_path: Path) -> None:
    fmt = config["format"]
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if not config["transparency_allowed"]:
        flatten_transparency(figure)
    for artist in figure.findobj(match=None, include_self=True):
        if isinstance(artist, Text) and hasattr(artist, "set_usetex"):
            artist.set_usetex(False)
        if hasattr(artist, "set_rasterized"):
            # Existing AxesImage objects remain images; do not rasterize vector
            # artists or the whole canvas merely to satisfy a format conversion.
            artist.set_rasterized(False)

    if fmt == "TIFF":
        buffer = io.BytesIO()
        figure.savefig(
            buffer, format="png", dpi=config["dpi"], facecolor="white",
            edgecolor="white", transparent=False, bbox_inches=None, pad_inches=0,
        )
        buffer.seek(0)
        with Image.open(buffer) as rendered:
            rgba = rendered.convert("RGBA")
            white = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            rgb = Image.alpha_composite(white, rgba).convert("RGB")
        if config["color_mode"] == "CMYK":
            image = rgb.convert("CMYK")
        elif config["color_mode"] == "Grayscale":
            image = rgb.convert("L")
        else:
            image = rgb
        save_options = {"dpi": (config["dpi"], config["dpi"])}
        if config["compression"] == "LZW":
            save_options["compression"] = "tiff_lzw"
        image.save(output_path, format="TIFF", **save_options)
        image.close()
        rgb.close()
        return

    configure_vector_backend(config)
    enforce_line_widths(figure, float(config["min_line_width_pt"]))
    save_options = dict(
        format=fmt.lower(), dpi=config["dpi"], facecolor=figure.get_facecolor(),
        edgecolor=figure.get_edgecolor(), transparent=False,
        bbox_inches=None, pad_inches=0,
    )
    if config["fonts"] == "outline":
        with _outline_context(fmt):
            figure.savefig(output_path, **save_options)
    else:
        figure.savefig(output_path, **save_options)

    max_bytes = float(config["max_file_size_mb"]) * 1024 * 1024
    if fmt == "EPS" and output_path.stat().st_size > max_bytes:
        # Do not downsample, change DPI, alter vectors, or hide a size failure.
        # Only exact RGB bytes inside Matplotlib's own hex image blocks are
        # re-encoded, and only when the original exceeds the configured limit.
        try:
            _compress_eps_hex_images(output_path)
        except (OSError, ValueError, binascii.Error) as exc:
            warnings.warn(
                f"Lossless EPS image compression skipped: {exc}; "
                "the original file remains available for preflight",
                RuntimeWarning,
            )


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 3:
        print(
            "Usage: python -X utf8 export_artwork.py <要求.json> <作图脚本.py> <输出目录>",
            file=sys.stderr,
        )
        return 2
    config_path, script_path, output_dir = map(Path, args)
    config = load_config(config_path)
    output_dir.mkdir(parents=True, exist_ok=True)
    output_path = output_dir / config["file_name"]
    figure = load_figure(script_path)
    try:
        # Disable TeX before the first layout draw; otherwise an input with
        # usetex=True could invoke an unavailable external program prematurely.
        mpl.rcParams["text.usetex"] = False
        for artist in figure.findobj(match=None, include_self=True):
            if isinstance(artist, Text) and hasattr(artist, "set_usetex"):
                artist.set_usetex(False)
        figure = prepare_canvas(figure, config)
        export_figure(figure, config, output_path)
    finally:
        plt.close(figure)
    write_preflight(config, output_path, output_dir / "preflight.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
