"""
Lab report text reader.

Plain rule-based reading. No AI service and no key.

1. PDF: read the PDF's own text first. Only pages with no text are OCR'd.
2. Images and scanned PDF pages: EasyOCR. Boxes are grouped into rows by
   vertical position so table rows stay together.
3. A rule-based parser turns lines like
   "Hemoglobin 11.2 g/dL 13.5 - 17.5 g/dL" into name, value, unit and range.

The EasyOCR reader loads on first use, not at import.
Pages go to the reader as in-memory arrays. No temp files.
"""

import logging
import re
import threading
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pypdfium2 as pdfium
from PIL import Image

logger = logging.getLogger(__name__)

NOT_STATED = "Not stated in report"
READ_FAILED_MESSAGE = "The lab report could not be read. Please try again with a clearer copy."
NO_TEXT_MESSAGE = "No readable text was found in this file."
TOO_MANY_PAGES_MESSAGE = "This PDF has more than 20 pages. Nothing was saved."

MAX_PDF_PAGES = 20
PDF_RENDER_SCALE = 2
MIN_DIGITAL_CHARS = 20


class OcrReadError(Exception):
    """Raised when a file cannot be read. The message is safe to show to the patient."""


class LabOcrService:
    def __init__(self) -> None:
        self._reader: Any = None
        self._reader_lock = threading.Lock()

    def _get_reader(self) -> Any:
        if self._reader is None:
            with self._reader_lock:
                if self._reader is None:
                    import easyocr  # imported here so the server starts without loading the model

                    self._reader = easyocr.Reader(["en"], gpu=False, verbose=False)
        return self._reader

    def extract_text_from_file(self, file_path: str) -> str:
        try:
            if file_path.lower().endswith(".pdf"):
                text = self._read_pdf(file_path)
            else:
                text = self._read_image(file_path)
        except OcrReadError:
            raise
        except Exception:
            logger.exception("Lab file could not be read: %s", file_path)
            raise OcrReadError(READ_FAILED_MESSAGE) from None

        text = text.strip()
        if not text:
            raise OcrReadError(NO_TEXT_MESSAGE)
        return text

    def _read_pdf(self, file_path: str) -> str:
        pdf = pdfium.PdfDocument(file_path)
        try:
            page_count = len(pdf)
            if page_count > MAX_PDF_PAGES:
                raise OcrReadError(TOO_MANY_PAGES_MESSAGE)

            pages: List[str] = []
            for index in range(page_count):
                page = pdf[index]
                try:
                    digital = self._digital_text(page)
                    if len(digital) >= MIN_DIGITAL_CHARS:
                        pages.append(digital)
                    else:
                        pages.append(self._ocr_page(page))
                finally:
                    page.close()
            return "\n".join(pages)
        finally:
            pdf.close()

    @staticmethod
    def _digital_text(page: Any) -> str:
        textpage = page.get_textpage()
        try:
            return textpage.get_text_range().replace("\r", "\n").strip()
        finally:
            textpage.close()

    def _ocr_page(self, page: Any) -> str:
        bitmap = page.render(scale=PDF_RENDER_SCALE)
        image = bitmap.to_pil().convert("RGB")
        pixels = np.asarray(image)
        return self._ocr_array(pixels)

    def _read_image(self, file_path: str) -> str:
        with Image.open(file_path) as img:
            pixels = np.asarray(img.convert("RGB"))
        return self._ocr_array(pixels)

    def _ocr_array(self, pixels: np.ndarray) -> str:
        reader = self._get_reader()
        results = reader.readtext(pixels, detail=1, paragraph=False)
        return _group_into_rows(results)


def _group_into_rows(results: List[Any]) -> str:
    """Join EasyOCR boxes into text lines by vertical position, left to right."""
    boxes: List[Dict[str, Any]] = []
    for item in results:
        bbox, text = item[0], str(item[1]).strip()
        if not text:
            continue
        xs = [float(p[0]) for p in bbox]
        ys = [float(p[1]) for p in bbox]
        top, bottom = min(ys), max(ys)
        boxes.append(
            {
                "text": text,
                "left": min(xs),
                "cy": (top + bottom) / 2,
                "h": max(bottom - top, 1.0),
            }
        )

    boxes.sort(key=lambda b: b["cy"])

    rows: List[Dict[str, Any]] = []
    for box in boxes:
        if rows:
            row = rows[-1]
            tolerance = 0.5 * max(row["h"], box["h"])
            if abs(box["cy"] - row["cy"]) <= tolerance:
                row["items"].append(box)
                row["cy"] = sum(b["cy"] for b in row["items"]) / len(row["items"])
                row["h"] = max(row["h"], box["h"])
                continue
        rows.append({"cy": box["cy"], "h": box["h"], "items": [box]})

    lines = []
    for row in rows:
        ordered = sorted(row["items"], key=lambda b: b["left"])
        lines.append(" ".join(b["text"] for b in ordered))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Rule-based biomarker parser
# ---------------------------------------------------------------------------

_NUM = r"\d+(?:\.\d+)?"
_UNIT = r"(?!to\b)[A-Za-zµμ%/][A-Za-zµμ%/^.\-0-9]{0,15}"
_RANGE = (
    rf"<=\s*{_NUM}|>=\s*{_NUM}|<\s*{_NUM}|>\s*{_NUM}|"
    rf"{_NUM}\s*(?:-|to)\s*{_NUM}"
)
_LINE_RE = re.compile(
    rf"^\s*(?P<name>[A-Za-z][A-Za-z0-9 ()/%,.+\-]{{1,80}}?)\s*:?\s+"
    rf"(?P<value>{_NUM})"
    rf"(?:\s+(?P<unit1>{_UNIT}))?"
    rf"(?:\s+(?P<range>{_RANGE}))?"
    rf"(?:\s+(?P<unit2>{_UNIT}))?",
    re.IGNORECASE,
)

_BLOCKED_NAME_WORDS = {
    "date", "dob", "age", "sex", "gender", "time", "page", "collected",
    "collection", "reported", "received", "sample", "specimen", "patient",
    "mrn", "phone", "ref", "reference", "report", "id", "doctor",
    "consultant", "lab", "address", "visit",
}


def _normalize_line(line: str) -> str:
    text = line.replace("\u2013", "-").replace("\u2014", "-").replace("\u2212", "-")
    text = text.replace("\u2264", "<=").replace("\u2265", ">=")
    text = re.sub(r"^\s*(?:[•*·\-]+|\d+[.)])\s*", "", text)
    return " ".join(text.split())


def _is_plausible_name(name: str) -> bool:
    if len(name) < 2 or len(name) > 80:
        return False
    words = name.split()
    if len(words) > 6:
        return False
    if not re.search(r"[A-Za-z]{2}", name):
        return False
    return words[0].lower() not in _BLOCKED_NAME_WORDS


def _value_in_text(value: str, text: str) -> bool:
    return re.search(rf"(?<![\d.]){re.escape(value)}(?![\d])", text) is not None


def _range_bounds(ref_range: str) -> Optional[Tuple[Optional[float], Optional[float]]]:
    compact = ref_range.replace(" ", "")
    m = re.fullmatch(rf"({_NUM})(?:-|to)({_NUM})", compact, re.IGNORECASE)
    if m:
        return float(m.group(1)), float(m.group(2))
    m = re.fullmatch(rf"(?:<=|<)({_NUM})", compact)
    if m:
        return None, float(m.group(1))
    m = re.fullmatch(rf"(?:>=|>)({_NUM})", compact)
    if m:
        return float(m.group(1)), None
    return None


def _status(value: str, bounds: Optional[Tuple[Optional[float], Optional[float]]]) -> str:
    if bounds is None:
        return NOT_STATED
    low, high = bounds
    number = float(value)
    if low is not None and number < low:
        return "LOW"
    if high is not None and number > high:
        return "HIGH"
    return "NORMAL"


def parse_biomarkers(text: str) -> List[Dict[str, str]]:
    """
    Read biomarker lines from OCR or PDF text.
    Keeps only values that appear in the text.
    Status comes only from the range printed in the report.
    """
    results: List[Dict[str, str]] = []
    seen: set = set()

    for raw_line in text.splitlines():
        line = _normalize_line(raw_line)
        match = _LINE_RE.match(line)
        if not match:
            continue

        name = " ".join(match.group("name").split()).strip(" :-")
        value = match.group("value")
        unit = match.group("unit1") or match.group("unit2")
        range_text = match.group("range")

        if not _is_plausible_name(name):
            continue
        has_letter_unit = bool(unit and re.search(r"[A-Za-zµμ%]", unit))
        if not range_text and not has_letter_unit:
            continue
        if not _value_in_text(value, text):
            continue

        key = name.lower()
        if key in seen:
            continue
        seen.add(key)

        if range_text:
            ref_range = " ".join(range_text.split())
            bounds = _range_bounds(ref_range)
        else:
            ref_range = NOT_STATED
            bounds = None

        results.append(
            {
                "analyte": name,
                "value": value,
                "unit": unit or NOT_STATED,
                "ref_range": ref_range,
                "status": _status(value, bounds),
            }
        )

    return results


ocr_service = LabOcrService()