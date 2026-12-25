"""Read exported TIFF/PDF/EPS files and produce the challenge preflight schema.

PDF object, content-stream, and font checks use pypdf.  Effective resolution of
placed PDF images uses PyMuPDF (fitz), because it supplies both native pixel
sizes and displayed bounding boxes.  These runtime dependencies are imported
lazily; their absence is reported as a failed/unknown check, never as a pass.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
import re

from PIL import Image

MM_PER_POINT = 25.4 / 72.0
MB = 1024 * 1024


def _round(value, digits=6):
    if value is None:
        return None
    value = float(value)
    if not math.isfinite(value):
        return None
    return round(value, digits)


def _number_text(value) -> str:
    value = float(value)
    return str(int(value)) if value.is_integer() else str(value)


def _check(required, measured, passed) -> dict:
    return {"required": required, "measured": measured, "pass": bool(passed)}


def _deref(value):
    try:
        return value.get_object()
    except AttributeError:
        return value


def _matrix_multiply(left, right):
    a, b, c, d, e, f = left
    g, h, i, j, k, l = right
    return (
        a * g + c * h,
        b * g + d * h,
        a * i + c * j,
        b * i + d * j,
        a * k + c * l + e,
        b * k + d * l + f,
    )


class PdfInspection:
    def __init__(self, path: Path):
        self.path = path
        self.error = None
        self.reader = None
        self.page = None
        self.fonts = []
        self.has_images = False
        self.transparency = False
        self.min_stroke_width = None
        self.has_text_operators = False
        self.extracted_text = ""
        self._seen_resources = set()
        try:
            from pypdf import PdfReader
            from pypdf.generic import ContentStream
            self._ContentStream = ContentStream
            self.reader = PdfReader(str(path), strict=False)
            if len(self.reader.pages):
                self.page = self.reader.pages[0]
                self._inspect_page()
        except Exception as exc:  # Missing dependency or malformed PDF.
            self.error = f"{type(exc).__name__}: {exc}"

    @property
    def available(self):
        return self.reader is not None and self.page is not None and self.error is None

    @property
    def page_count(self):
        if self.reader is None:
            return None
        try:
            return len(self.reader.pages)
        except Exception:
            # A partially readable file may construct a reader but still have an
            # unavailable page tree.  Unknown page count must fail closed.
            return None

    def dimensions_mm(self):
        if not self.available:
            return self._fallback_dimensions()
        try:
            box = self.page.cropbox
            return (
                float(box.width) * MM_PER_POINT,
                float(box.height) * MM_PER_POINT,
            )
        except Exception:
            return self._fallback_dimensions()

    def _fallback_dimensions(self):
        # Matplotlib writes an uncompressed MediaBox even when other PDF objects
        # are compressed.  This fallback is only for local dependency-poor runs.
        match = re.search(
            rb"/MediaBox\s*\[\s*0\s+0\s+([0-9.+-]+)\s+([0-9.+-]+)\s*\]",
            self.path.read_bytes(),
        )
        if not match:
            return None, None
        return (
            float(match.group(1)) * MM_PER_POINT,
            float(match.group(2)) * MM_PER_POINT,
        )

    def _resource_identity(self, resources):
        reference = getattr(resources, "indirect_reference", None)
        if reference is not None:
            return (reference.idnum, reference.generation)
        return ("object", id(resources))

    def _inspect_page(self):
        if self.page.get("/Group") is not None:
            group = _deref(self.page.get("/Group"))
            if str(group.get("/S")) == "/Transparency":
                self.transparency = True
        resources = _deref(self.page.get("/Resources", {}))
        self._inspect_resources(resources)
        self._inspect_content()

    def _inspect_resources(self, resources):
        resources = _deref(resources)
        if not hasattr(resources, "get"):
            return
        identity = self._resource_identity(resources)
        if identity in self._seen_resources:
            return
        self._seen_resources.add(identity)

        font_dict = _deref(resources.get("/Font", {}))
        if hasattr(font_dict, "values"):
            for font in font_dict.values():
                self.fonts.append(self._font_info(_deref(font)))

        states = _deref(resources.get("/ExtGState", {}))
        if hasattr(states, "values"):
            for state in states.values():
                state = _deref(state)
                for key in ("/ca", "/CA"):
                    if key in state:
                        try:
                            if float(state[key]) < 1.0:
                                self.transparency = True
                        except (TypeError, ValueError):
                            self.transparency = True
                if "/SMask" in state and str(state.get("/SMask")) != "/None":
                    self.transparency = True

        xobjects = _deref(resources.get("/XObject", {}))
        if hasattr(xobjects, "values"):
            for xobject in xobjects.values():
                xobject = _deref(xobject)
                subtype = str(xobject.get("/Subtype"))
                if subtype == "/Image":
                    self.has_images = True
                    if "/SMask" in xobject and str(xobject.get("/SMask")) != "/None":
                        self.transparency = True
                elif subtype == "/Form":
                    group = _deref(xobject.get("/Group", {}))
                    if hasattr(group, "get") and str(group.get("/S")) == "/Transparency":
                        self.transparency = True
                    self._inspect_resources(_deref(xobject.get("/Resources", {})))

    def _font_info(self, font):
        info = {
            "subtype": str(font.get("/Subtype", "unknown")).lstrip("/"),
            "embedded": False,
            "kind": str(font.get("/Subtype", "unknown")).lstrip("/"),
        }
        target = font
        if info["subtype"] == "Type0":
            descendants = _deref(font.get("/DescendantFonts", []))
            if len(descendants):
                target = _deref(descendants[0])
                descendant_type = str(target.get("/Subtype", "")).lstrip("/")
                info["kind"] = "TrueType" if descendant_type == "CIDFontType2" else descendant_type
        descriptor = _deref(target.get("/FontDescriptor", {}))
        if hasattr(descriptor, "get"):
            if descriptor.get("/FontFile2") is not None:
                info["embedded"] = True
                info["kind"] = "TrueType"
            elif descriptor.get("/FontFile") is not None:
                info["embedded"] = True
                if info["kind"] not in {"Type0", "CIDFontType0"}:
                    info["kind"] = "Type1"
            elif descriptor.get("/FontFile3") is not None:
                info["embedded"] = True
                info["kind"] = "OpenType"
        if info["subtype"] == "Type3":
            info["kind"] = "Type3"
        return info

    def _inspect_content(self):
        contents = self.page.get_contents()
        if contents is None:
            return
        stream = self._ContentStream(contents, self.reader)
        state = {"width": 1.0, "matrix": (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)}
        stack = []
        stroke_ops = {b"S", b"s", b"B", b"B*", b"b", b"b*"}
        text_ops = {b"Tj", b"TJ", b"'", b'"'}
        for operands, operator in stream.operations:
            if operator in text_ops:
                self.has_text_operators = True
            if operator == b"q":
                stack.append({"width": state["width"], "matrix": state["matrix"]})
            elif operator == b"Q":
                if stack:
                    state = stack.pop()
            elif operator == b"w" and operands:
                state = dict(state)
                state["width"] = float(operands[0])
            elif operator == b"cm" and len(operands) == 6:
                matrix = tuple(float(value) for value in operands)
                state = dict(state)
                state["matrix"] = _matrix_multiply(state["matrix"], matrix)
            elif operator in stroke_ops:
                a, b, c, d, _, _ = state["matrix"]
                determinant_scale = math.sqrt(max(0.0, abs(a * d - b * c)))
                width = state["width"] * determinant_scale
                if self.min_stroke_width is None or width < self.min_stroke_width:
                    self.min_stroke_width = width
        if self.has_text_operators:
            try:
                self.extracted_text = self.page.extract_text() or ""
            except Exception:
                self.extracted_text = ""

    def font_measurement(self, required):
        if not self.available:
            return f"unavailable ({self.error})", False
        if required == "outline":
            passed = not self.fonts and not self.has_text_operators
            return ("outline" if passed else "fonts or text operators present"), passed
        if not self.fonts:
            return "none", not self.has_text_operators
        labels = {font["kind"] for font in self.fonts}
        embedded = all(
            font["embedded"] and font["subtype"] != "Type3" and font["kind"] != "Type3"
            for font in self.fonts
        )
        extractable = not self.has_text_operators or bool(self.extracted_text.strip())
        measured = "+".join(sorted(labels))
        if not embedded:
            measured += " (not all embedded non-Type-3)"
        if not extractable:
            measured += " (text not extractable)"
        return measured, embedded and extractable


def _pdf_image_dpi(path: Path):
    """Return (image_present, minimum effective dpi, error message)."""
    try:
        import fitz
        document = fitz.open(str(path))
        minimum = None
        present = False
        try:
            for page in document:
                for info in page.get_image_info(xrefs=True):
                    present = True
                    bbox = info.get("bbox")
                    if not bbox or bbox[2] <= bbox[0] or bbox[3] <= bbox[1]:
                        return True, None, "image has an invalid displayed bounding box"
                    x_dpi = float(info["width"]) * 72.0 / (bbox[2] - bbox[0])
                    y_dpi = float(info["height"]) * 72.0 / (bbox[3] - bbox[1])
                    value = min(x_dpi, y_dpi)
                    minimum = value if minimum is None else min(minimum, value)
        finally:
            document.close()
        return present, minimum, None
    except Exception as exc:
        return None, None, f"{type(exc).__name__}: {exc}"


def _eps_text(path: Path) -> str:
    return path.read_bytes().decode("latin-1", errors="replace")


def _eps_dimensions(text):
    match = re.search(
        r"^%%HiResBoundingBox:\s*([0-9.+-]+)\s+([0-9.+-]+)\s+"
        r"([0-9.+-]+)\s+([0-9.+-]+)", text, re.MULTILINE
    )
    if match is None:
        match = re.search(
            r"^%%BoundingBox:\s*([0-9.+-]+)\s+([0-9.+-]+)\s+"
            r"([0-9.+-]+)\s+([0-9.+-]+)", text, re.MULTILINE
        )
    if match is None:
        return None, None
    values = [float(value) for value in match.groups()]
    return (values[2] - values[0]) * MM_PER_POINT, (values[3] - values[1]) * MM_PER_POINT


def _eps_body(text):
    parts = text.split("%%EndProlog", 1)
    return parts[1] if len(parts) == 2 else text


def _eps_fonts(text, required):
    prolog = text.split("%%EndProlog", 1)[0]
    body = _eps_body(text)
    type42 = bool(re.search(r"/FontType\s+42\b", prolog))
    type3 = bool(re.search(r"/FontType\s+3\b", prolog))
    glyphshow = bool(re.search(r"\bglyphshow\b", body))
    if required == "outline":
        passed = not type42 and not type3 and not glyphshow
        return ("outline" if passed else "fonts or glyphshow present"), passed
    if not type42 and not type3:
        return "none", not glyphshow
    measured = "TrueType" if type42 else "Type3"
    if type42 and type3:
        measured = "TrueType+Type3"
    return measured, type42 and not type3


def _eps_min_line_width(text):
    width = 1.0
    stack = []
    minimum = None
    for raw_line in _eps_body(text).splitlines():
        line = raw_line.strip()
        if re.search(r"\bgsave\b", line):
            stack.append(width)
        match = re.search(r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s+setlinewidth", line)
        if match:
            width = float(match.group(1))
        if re.search(r"(?:^|\s)(?:stroke|rectstroke)(?:\s|$)", line):
            minimum = width if minimum is None else min(minimum, width)
        if re.search(r"\bgrestore\b", line) and stack:
            width = stack.pop()
    return minimum


def _eps_has_transparency(text):
    patterns = (
        r"\bsetopacityalpha\b", r"\bsetalpha\b", r"\.setconstantalpha",
        r"/SMask\b", r"\bsoftmask\b", r"\bsetsoftmask\b",
    )
    return any(re.search(pattern, text, re.IGNORECASE) for pattern in patterns)


def _eps_image_dpi(text):
    """Measure placed EPS bitmap DPI; unknown image geometry fails closed."""
    dimensions = None
    display_scale = None
    minimum = None
    present = False
    number = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
    image_operator = re.compile(r"(?<![A-Za-z])(?:colorimage|image|imagemask)(?![A-Za-z])\s*$")
    for raw_line in _eps_body(text).splitlines():
        line = raw_line.strip()
        found_dimensions = re.search(r"(?<![\d.])(\d+)\s+(\d+)\s+8\s*\[", line)
        if found_dimensions:
            dimensions = (int(found_dimensions.group(1)), int(found_dimensions.group(2)))
        found_scale = re.search(rf"({number})\s+({number})\s+scale\b", line)
        if found_scale:
            display_scale = (abs(float(found_scale.group(1))), abs(float(found_scale.group(2))))
        if not image_operator.search(line):
            continue
        present = True
        if not dimensions or not display_scale or min(display_scale) <= 0:
            return True, None, "image pixel dimensions or displayed scale unavailable"
        x_dpi = dimensions[0] * 72.0 / display_scale[0]
        y_dpi = dimensions[1] * 72.0 / display_scale[1]
        value = min(x_dpi, y_dpi)
        minimum = value if minimum is None else min(minimum, value)
        dimensions = None
        display_scale = None
    return present, minimum, None


def _preflight_tiff(config, path, checks):
    with Image.open(path) as image:
        image.load()
        frames = getattr(image, "n_frames", 1)
        checks["format"] = _check(
            "TIFF", image.format or "unknown", image.format == "TIFF" and frames == 1
        )
        x_dpi, y_dpi = image.info.get("dpi", (None, None))
        unit = image.tag_v2.get(296, 2)
        if x_dpi and y_dpi and unit == 3:
            x_dpi, y_dpi = float(x_dpi) * 2.54, float(y_dpi) * 2.54
        if not x_dpi or not y_dpi:
            checks["dpi"] = _check(config["dpi"], None, False)
            width_mm = height_mm = None
        else:
            x_dpi, y_dpi = float(x_dpi), float(y_dpi)
            width_mm = image.width / x_dpi * 25.4
            height_mm = image.height / y_dpi * 25.4
            measured_dpi = min(x_dpi, y_dpi)
            checks["dpi"] = _check(
                config["dpi"], _round(measured_dpi, 4),
                abs(x_dpi - config["dpi"]) <= 0.01 and abs(y_dpi - config["dpi"]) <= 0.01,
            )
        checks["width_mm"] = _check(
            config["width_mm"], _round(width_mm, 5),
            width_mm is not None and abs(width_mm - config["width_mm"]) <= 0.5,
        )
        checks["height_mm"] = _check(
            f"<= {_number_text(config['max_height_mm'])}", _round(height_mm, 5),
            height_mm is not None and height_mm <= config["max_height_mm"] + 1e-6,
        )
        mode_map = {"RGB": "RGB", "CMYK": "CMYK", "Grayscale": "L"}
        measured_mode = {"RGB": "RGB", "CMYK": "CMYK", "L": "Grayscale"}.get(image.mode, image.mode)
        checks["color_mode"] = _check(
            config["color_mode"], measured_mode, image.mode == mode_map[config["color_mode"]]
        )
        if config["compression"] == "LZW":
            compression = image.tag_v2.get(259)
            measured = {1: "none", 5: "LZW"}.get(compression, str(compression))
            checks["compression"] = _check("LZW", measured, compression == 5)
        if not config["transparency_allowed"]:
            has_alpha = image.mode in {"RGBA", "LA", "PA"} or "transparency" in image.info
            if "A" in image.getbands():
                alpha = image.getchannel("A")
                has_alpha = True
                alpha_nonopaque = alpha.getextrema()[0] < 255
            else:
                alpha_nonopaque = False
            present = has_alpha or alpha_nonopaque
            checks["transparency"] = _check("none", "present" if present else "none", not present)


def _preflight_pdf(config, path, checks):
    inspection = PdfInspection(path)
    magic = path.read_bytes()[:5] == b"%PDF-"
    page_count = inspection.page_count
    checks["format"] = _check(
        "PDF", "PDF" if magic else "unknown",
        # This check includes the single-page contract.  A PDF header alone
        # cannot prove page count when pypdf is unavailable or parsing fails.
        magic and page_count == 1,
    )
    width_mm, height_mm = inspection.dimensions_mm()
    checks["width_mm"] = _check(
        config["width_mm"], _round(width_mm, 5),
        width_mm is not None and abs(width_mm - config["width_mm"]) <= 0.5,
    )
    checks["height_mm"] = _check(
        f"<= {_number_text(config['max_height_mm'])}", _round(height_mm, 5),
        height_mm is not None and height_mm <= config["max_height_mm"] + 1e-6,
    )
    measured_fonts, fonts_pass = inspection.font_measurement(config["fonts"])
    checks["fonts"] = _check(config["fonts"], measured_fonts, fonts_pass)
    minimum = inspection.min_stroke_width
    required_width = float(config["min_line_width_pt"])
    checks["min_line_width_pt"] = _check(
        f">= {_number_text(required_width)}", _round(minimum, 6),
        minimum is not None and minimum + 1e-6 >= required_width,
    )
    # If there are no strokes, there is no numeric minimum to report.  Do not
    # invent one merely to make this unusual case pass.
    if not config["transparency_allowed"]:
        if inspection.available:
            present = inspection.transparency
            checks["transparency"] = _check("none", "present" if present else "none", not present)
        else:
            checks["transparency"] = _check(
                "none", f"unavailable ({inspection.error})", False
            )

    image_present, minimum_dpi, image_error = _pdf_image_dpi(path)
    if image_present is True or (image_present is None and inspection.has_images):
        # Display bounding boxes are floating-point coordinates.  Match the
        # 0.01 dpi measurement tolerance used for TIFF rather than rejecting a
        # nominal 300 dpi image measured as 299.99998 solely from page rounding.
        dpi_tolerance = 0.01
        dpi_pass = minimum_dpi is not None and minimum_dpi + dpi_tolerance >= config["dpi"]
        measured = _round(minimum_dpi, 4) if minimum_dpi is not None else f"unavailable ({image_error})"
        checks["dpi"] = _check(config["dpi"], measured, dpi_pass)


def _preflight_eps(config, path, checks):
    text = _eps_text(path)
    magic = text.startswith("%!PS-Adobe") and "EPSF-" in text[:100]
    page_marks = re.findall(r"^%%Page:\s*\d+", text, re.MULTILINE)
    checks["format"] = _check("EPS", "EPS" if magic else "unknown", magic and len(page_marks) <= 1)
    width_mm, height_mm = _eps_dimensions(text)
    checks["width_mm"] = _check(
        config["width_mm"], _round(width_mm, 5),
        width_mm is not None and abs(width_mm - config["width_mm"]) <= 0.5,
    )
    checks["height_mm"] = _check(
        f"<= {_number_text(config['max_height_mm'])}", _round(height_mm, 5),
        height_mm is not None and height_mm <= config["max_height_mm"] + 1e-6,
    )
    measured_fonts, fonts_pass = _eps_fonts(text, config["fonts"])
    checks["fonts"] = _check(config["fonts"], measured_fonts, fonts_pass)
    minimum = _eps_min_line_width(text)
    required_width = float(config["min_line_width_pt"])
    checks["min_line_width_pt"] = _check(
        f">= {_number_text(required_width)}", _round(minimum, 6),
        minimum is not None and minimum + 1e-6 >= required_width,
    )
    if not config["transparency_allowed"]:
        present = _eps_has_transparency(text)
        checks["transparency"] = _check("none", "present" if present else "none", not present)
    image_present, minimum_dpi, image_error = _eps_image_dpi(text)
    if image_present:
        dpi_pass = minimum_dpi is not None and minimum_dpi + 0.01 >= config["dpi"]
        measured = _round(minimum_dpi, 4) if minimum_dpi is not None else f"unavailable ({image_error})"
        checks["dpi"] = _check(config["dpi"], measured, dpi_pass)


def write_preflight(config: dict, output_path: Path, report_path: Path) -> dict:
    """Measure the completed file and atomically write the exact report schema."""
    checks = {}
    if not output_path.is_file():
        raise FileNotFoundError(f"Export did not create {output_path}")
    fmt = config["format"]
    if fmt == "TIFF":
        _preflight_tiff(config, output_path, checks)
    elif fmt == "PDF":
        _preflight_pdf(config, output_path, checks)
    elif fmt == "EPS":
        _preflight_eps(config, output_path, checks)
    else:
        raise ValueError(f"Unsupported format: {fmt}")

    size_mb = output_path.stat().st_size / MB
    checks["file_size_mb"] = _check(
        f"<= {_number_text(config['max_file_size_mb'])}", _round(size_mb, 6),
        size_mb <= float(config["max_file_size_mb"]),
    )
    report = {
        "file": config["file_name"],
        "checks": checks,
        "all_pass": all(item["pass"] for item in checks.values()),
    }
    report_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = report_path.with_name(report_path.name + ".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2, allow_nan=False)
        handle.write("\n")
    temporary.replace(report_path)
    return report
