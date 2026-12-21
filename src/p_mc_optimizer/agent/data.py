"""Read a job-owned data snapshot in a bounded parser process."""

from __future__ import annotations

import csv
from hashlib import sha256
import io
import json
import math
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import subprocess
import sys
import tempfile
from time import monotonic
from typing import Callable
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

import psutil

MAX_UPLOAD = 20 * 1024 * 1024
MAX_XLSX_EXPANDED = 100 * 1024 * 1024
MAX_PARSE_MEMORY = 512 * 1024 * 1024
MAX_RESULT_BYTES = 8 * 1024 * 1024
MAX_DOCUMENT_CHARACTERS = 500_000
ALLOWED_SUFFIXES = {".csv", ".tsv", ".json", ".xlsx", ".txt", ".md", ".pdf"}
DOCUMENT_SUFFIXES = {".txt", ".md", ".pdf"}


class DataError(ValueError):
    def __init__(self, code, message_fa, details=None, *, status="failed"):
        super().__init__(message_fa)
        self.code, self.message_fa, self.details, self.status = code, message_fa, details or {}, status


def _reject_constant(_):
    raise DataError("INVALID_NUMBER", "فایل حاوی مقدار عددی غیرمتناهی است.")


def _json(text):
    def pairs(items):
        result = {}
        for name, value in items:
            if name in result:
                raise DataError("AMBIGUOUS_COLUMN", "نام تکراری در دادهٔ JSON پیدا شد.")
            result[name] = value
        return result

    def number(value):
        parsed = float(value)
        if not math.isfinite(parsed):
            _reject_constant(value)
        return parsed

    return json.loads(text, parse_constant=_reject_constant, parse_float=number, object_pairs_hook=pairs)


def _text(raw):
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise DataError("ENCODING_UNSUPPORTED", "فایل را با کدگذاری UTF-8 یا UTF-8-SIG ذخیره کنید.") from None


def _kind(value):
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "text"
    return "structured"


def _table(columns, rows, options, **metadata):
    if len(set(columns)) != len(columns) or any(not name for name in columns):
        raise DataError("AMBIGUOUS_COLUMN", "نام ستون‌ها باید یکتا و غیرخالی باشد.")
    if len(columns) > 16384:
        raise DataError("DATA_DIMENSION_LIMIT", "تعداد ستون‌ها از ظرفیت خواندن جدول بیشتر است.")
    requested = options.get("columns")
    selected = list(columns if requested is None else requested)
    if not set(selected).issubset(columns):
        raise DataError("MISSING_COLUMN", "ستون در فایل موجود نیست.", {"available_columns": columns})
    positions = [columns.index(name) for name in selected]
    if len(set(selected)) != len(selected):
        raise DataError("AMBIGUOUS_COLUMN", "ستون در درخواست تکرار شده است.")
    missing, kinds = [0] * len(columns), [set() for _ in columns]
    inspect = options.get("operation", "inspect") == "inspect"
    offset = 0 if inspect else options.get("offset", 0)
    limit = min(options.get("limit", 50), 5) if inspect else options.get("limit", 50)
    output = []
    count = 0
    for row in rows:
        if len(row) != len(columns):
            raise DataError("INCONSISTENT_ROW", "تعداد مقدارها با تعداد ستون‌ها یکسان نیست.", {"row": count})
        if inspect:
            for index, value in enumerate(row):
                if value is None or value == "":
                    missing[index] += 1
                else:
                    kinds[index].add(_kind(value))
        if offset <= count < offset + limit:
            output.append([row[index] for index in positions])
        count += 1
    data = {
        "kind": "table", "row_count": count, "column_count": len(columns),
        "columns": selected, "rows": output, "offset": offset, "limit": limit,
        "truncated": offset > 0 or count > offset + len(output),
        "next_offset": offset + len(output) if count > offset + len(output) else None,
        **metadata,
    }
    if inspect:
        data["column_schema"] = [
            {"name": name, "types": sorted(values), "missing": absent}
            for name, values, absent in zip(columns, kinds, missing)
        ]
    return data


def _delimited(raw, suffix, options):
    value = _text(raw)
    if "\x00" in value:
        raise DataError("DATA_FORMAT_INVALID", "فایل متنی دارای نویسهٔ NUL است.")
    delimiters = ("\t",) if suffix == ".tsv" else (",", ";", "\t", "|")
    supported = []
    for delimiter in delimiters:
        try:
            sample = csv.reader(io.StringIO(value, newline=""), delimiter=delimiter, strict=True)
            counts = [len(row) for row in list(_sample_rows(sample, 20)) if row]
        except csv.Error:
            continue
        if counts and counts[0] > 1 and all(size == counts[0] for size in counts):
            supported.append(delimiter)
    if len(supported) > 1:
        raise DataError("DELIMITER_AMBIGUOUS", "جداکنندهٔ ستون‌ها روشن نیست. فایل را به CSV یا TSV صریح تبدیل کنید.")
    delimiter = supported[0] if supported else ("\t" if suffix == ".tsv" else ",")
    rows = csv.reader(io.StringIO(value, newline=""), delimiter=delimiter, strict=True)
    columns = next(rows, [])
    if not columns:
        raise DataError("DATA_EMPTY", "عنوان ستون‌ها در فایل موجود نیست.")
    return _table(columns, (row for row in rows if row), options, delimiter=delimiter, encoding="utf-8-sig",
                  numeric_values_converted=False)


def _sample_rows(reader, count):
    for _ in range(count):
        row = next(reader, None)
        if row is None:
            break
        yield row


def _json_table(raw, options):
    data = _json(_text(raw))
    if isinstance(data, list) and all(isinstance(row, dict) for row in data):
        columns = list(dict.fromkeys(name for row in data for name in row))
        return _table(columns, ([row.get(name) for name in columns] for row in data), options, format="json")
    if isinstance(data, dict):
        columns = list(data)
        return _table(columns, (list(data.values()),), options, format="json")
    if isinstance(data, list):
        return _table(["value"], ([value] for value in data), options, format="json")
    return _table(["value"], ([data],), options, format="json")


_MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_PACKAGE_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"
_CELL_REF = re.compile(r"([A-Z]{1,3})([1-9][0-9]{0,6})\Z")
_XLSX_BAD_XML = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)


def _xml(archive, path):
    with archive.open(path) as stream:
        raw = stream.read(MAX_XLSX_EXPANDED + 1)
    if len(raw) > MAX_XLSX_EXPANDED:
        raise DataError("XLSX_EXPANSION_LIMIT", "حجم بازشدهٔ فایل XLSX از سقف مجاز بیشتر است.")
    text = _text(raw)
    if _XLSX_BAD_XML.search(text) or "\x00" in text:
        raise DataError("XLSX_XML_UNSUPPORTED", "ساختار XML این فایل XLSX قابل خواندن نیست.")
    return ET.fromstring(text)


def _column_index(ref):
    matched = _CELL_REF.fullmatch(ref)
    if not matched:
        raise DataError("XLSX_CELL_REFERENCE_INVALID", "شناسهٔ سلول XLSX معتبر نیست.")
    letters, number = matched.groups()
    index = 0
    for letter in letters:
        index = index * 26 + ord(letter) - ord("A") + 1
    if index > 16384 or int(number) > 1048576:
        raise DataError("DATA_DIMENSION_LIMIT", "ابعاد جدول از سقف XLSX بیشتر است.")
    return index - 1


def _inline_text(node):
    direct = node.findtext(_MAIN + "t")
    if direct is not None:
        return direct
    return "".join(run.findtext(_MAIN + "t", "") for run in node.findall(_MAIN + "r"))


def _cell_value(cell, strings):
    kind = cell.get("t", "n")
    value = cell.findtext(_MAIN + "v")
    if kind == "inlineStr":
        node = cell.find(_MAIN + "is")
        return _inline_text(node) if node is not None else None
    if value is None or value == "":
        return None
    if kind == "s":
        index = int(value)
        if not 0 <= index < len(strings):
            raise DataError("XLSX_CELL_REFERENCE_INVALID", "اندیس رشتهٔ XLSX معتبر نیست.")
        return strings[index]
    if kind == "b":
        if value not in ("0", "1"):
            raise DataError("DATA_FORMAT_INVALID", "مقدار منطقی XLSX معتبر نیست.")
        return value == "1"
    if kind == "n":
        parsed = float(value)
        if not math.isfinite(parsed):
            _reject_constant(value)
        # Preserve a lexical large integer instead of rounding it in float64.
        if re.fullmatch(r"[+-]?\d+", value):
            integer = int(value)
            return integer if abs(integer) <= 2**53 - 1 else value
        return parsed
    if kind in {"str", "e", "d"}:
        return value
    raise DataError("XLSX_CELL_TYPE_UNSUPPORTED", "نوع سلول XLSX پشتیبانی نمی‌شود.")


def _xlsx(raw, options):
    with ZipFile(io.BytesIO(raw)) as archive:
        infos = archive.infolist()
        if len(infos) > 10000 or sum(info.file_size for info in infos) > MAX_XLSX_EXPANDED:
            raise DataError("XLSX_EXPANSION_LIMIT", "حجم بازشدهٔ فایل XLSX از سقف مجاز بیشتر است.")
        names = {item.filename for item in infos}
        if len(names) != len(infos) or any(
            "\\" in name or PurePosixPath(name).is_absolute() or ".." in PurePosixPath(name).parts for name in names
        ):
            raise DataError("DATA_FORMAT_INVALID", "مسیر فایل داخلی XLSX معتبر نیست.")
        workbook = _xml(archive, "xl/workbook.xml")
        sheets = {sheet.attrib["name"]: sheet.attrib[_REL + "id"]
                  for sheet in workbook.findall(f"{_MAIN}sheets/{_MAIN}sheet")}
        if not sheets:
            raise DataError("DATA_EMPTY", "فایل XLSX برگه‌ای ندارد.")
        name = options.get("sheet") or next(iter(sheets))
        if name not in sheets:
            raise DataError("MISSING_SHEET", "برگه در فایل موجود نیست.", {"available_sheets": list(sheets)})
        relationships = _xml(archive, "xl/_rels/workbook.xml.rels")
        rel = next((value for value in relationships.findall(_PACKAGE_REL + "Relationship")
                    if value.get("Id") == sheets[name]), None)
        if rel is None or rel.get("TargetMode") == "External" or not rel.get("Type", "").endswith("/worksheet"):
            raise DataError("XLSX_SHEET_UNSUPPORTED", "این برگه یک جدول داخلی قابل خواندن نیست.")
        target = rel.attrib["Target"]
        path = posixpath.normpath(target.lstrip("/") if target.startswith("/") else posixpath.join("xl", target))
        if not path.startswith("xl/worksheets/") or path not in names:
            raise DataError("XLSX_SHEET_UNSUPPORTED", "مسیر برگهٔ XLSX معتبر نیست.")
        sheet = _xml(archive, path)
        strings = [_inline_text(node) for node in _xml(archive, "xl/sharedStrings.xml").findall(_MAIN + "si")
                   ] if "xl/sharedStrings.xml" in names else []
        sheet_rows = sheet.findall(f"{_MAIN}sheetData/{_MAIN}row")
        if not sheet_rows:
            return _table([], (), options, sheet=name, sheets=list(sheets), formula_evaluation=False,
                          cached_formula_values=0, missing_formula_cache=0, excel_number_formats_applied=False)
        # Use the first physical row as the header. Expand the sheet width for sparse rows.
        width = max((_column_index(cell.attrib["r"]) + 1 for row in sheet_rows
                     for cell in row.findall(_MAIN + "c")), default=0)
        counts = {"cached_formula_values": 0, "missing_formula_cache": 0}

        def cells(row):
            values = [None] * width
            seen = set()
            for cell in row.findall(_MAIN + "c"):
                index = _column_index(cell.attrib["r"])
                if index in seen:
                    raise DataError("DATA_FORMAT_INVALID", "شناسهٔ سلول در ردیف تکرار شده است.")
                seen.add(index)
                value = _cell_value(cell, strings)
                if cell.find(_MAIN + "f") is not None:
                    counts["cached_formula_values" if value is not None else "missing_formula_cache"] += 1
                values[index] = value
            return values

        headers = [str(value) if value is not None and value != "" else f"column_{index + 1}"
                   for index, value in enumerate(cells(sheet_rows[0]))]
        data = _table(
            headers, (cells(row) for row in sheet_rows[1:]), options, sheet=name, sheets=list(sheets),
            formula_evaluation=False, excel_number_formats_applied=False,
        )
        return data | counts


def _lines(value, options, **metadata):
    lines = value.splitlines()
    inspect = options.get("operation", "inspect") == "inspect"
    offset = 0 if inspect else options.get("offset", 0)
    limit = min(options.get("limit", 50), 5) if inspect else options.get("limit", 50)
    result = lines[offset:offset + limit]
    return {
        "kind": "text", "line_count": len(lines), "lines": result, "offset": offset, "limit": limit,
        "truncated": offset > 0 or len(lines) > offset + len(result),
        "next_offset": offset + len(result) if len(lines) > offset + len(result) else None, **metadata,
    }


def _pdf_text(raw):
    from pypdf import PdfReader
    from pypdf.errors import PyPdfError

    try:
        reader = PdfReader(io.BytesIO(raw))
        if reader.is_encrypted:
            raise DataError("PDF_ENCRYPTED", "ابتدا نسخهٔ بدون رمز فایل PDF را بدهید.")
        parts = [page.extract_text() or "" for page in reader.pages]
    except PyPdfError:
        raise DataError("DATA_FORMAT_INVALID", "ساختار PDF قابل خواندن نیست.") from None
    if not any(part.strip() for part in parts):
        raise DataError("OCR_REQUIRED", "این PDF متن قابل استخراج ندارد و به OCR نیاز دارد.")
    return "\n".join(parts), {"page_count": len(parts), "pages_without_text": sum(not part.strip() for part in parts)}


def _parse(path, name, options):
    suffix = Path(name).suffix.lower()
    if suffix not in ALLOWED_SUFFIXES:
        raise DataError("DATA_TYPE_UNSUPPORTED", "پسوند فایل برای این ابزار پشتیبانی نمی‌شود.")
    if options.get("sheet") is not None and suffix != ".xlsx":
        raise DataError("DATA_OPTION_UNSUPPORTED", "انتخاب برگه فقط برای XLSX مجاز است.")
    if options.get("columns") is not None and suffix in {".pdf", ".txt", ".md"}:
        raise DataError("DATA_OPTION_UNSUPPORTED", "این فایل ستون ندارد.")
    with path.open("rb") as stream:
        raw = stream.read(MAX_UPLOAD + 1)
    if len(raw) > MAX_UPLOAD:
        raise DataError("UPLOAD_TOO_LARGE", "اندازهٔ فایل بیشتر از ۲۰ MiB است.")
    if "document_sha256" in options:
        if suffix not in DOCUMENT_SUFFIXES:
            raise DataError("SOURCE_TEXT_UNAVAILABLE", "فقط فایل PDF، Markdown یا متن قابل خواندن است.")
        if sha256(raw).hexdigest() != options["document_sha256"]:
            raise DataError("SOURCE_SNAPSHOT_CHANGED", "محتوای فایل با نسخهٔ ثبت‌شده یکسان نیست.")
        value = _pdf_text(raw)[0] if suffix == ".pdf" else _text(raw)
        if not value.strip():
            raise DataError("SOURCE_TEXT_UNAVAILABLE", "متن قابل خواندنی در فایل وجود ندارد.")
        return {"text": value[:MAX_DOCUMENT_CHARACTERS],
                "document_truncated": len(value) > MAX_DOCUMENT_CHARACTERS}
    if suffix in (".csv", ".tsv"):
        return _delimited(raw, suffix, options)
    if suffix == ".json":
        return _json_table(raw, options)
    if suffix == ".xlsx":
        return _xlsx(raw, options)
    if suffix == ".pdf":
        value, metadata = _pdf_text(raw)
        return _lines(value, options, **metadata)
    return _lines(_text(raw), options, encoding="utf-8-sig")


def _worker(request_path, output_path):
    if sys.platform.startswith("linux"):
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (MAX_PARSE_MEMORY, MAX_PARSE_MEMORY))
    try:
        request = json.loads(request_path.read_bytes())
        data = _parse(Path(request["path"]), request["name"], request["options"])
        payload = {"data": data}
    except DataError as exc:
        payload = {"error": {"code": exc.code, "message_fa": exc.message_fa, "details": exc.details}}
    except MemoryError:
        payload = {"error": {"code": "DATA_MEMORY_LIMIT", "message_fa": "خواندن فایل از سقف حافظه عبور کرد."}}
    except (OSError, ValueError, TypeError, csv.Error, BadZipFile, ET.ParseError, KeyError, RecursionError):
        payload = {"error": {"code": "DATA_FORMAT_INVALID", "message_fa": "ساختار فایل یا داده‌های آن قابل خواندن نیست."}}
    try:
        output = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (ValueError, UnicodeError, RecursionError, MemoryError):
        output = b'{"error":{"code":"DATA_OUTPUT_INVALID","message_fa":"Invalid or oversized parsed data."}}'
    if len(output) > MAX_RESULT_BYTES:
        output = b'{"error":{"code":"DATA_OUTPUT_LIMIT","message_fa":"Request a smaller page."}}'
    output_path.write_bytes(output)


def read_data(path: Path, name: str, options: dict, timeout: float, cancelled: Callable[[], bool]) -> dict:
    """Return a typed page of an already authenticated, job-owned input."""
    deadline = monotonic() + min(15.0, timeout)
    if cancelled():
        raise DataError("USER_CANCELLED", "خواندن فایل لغو شد.", status="cancelled")
    if deadline <= monotonic():
        raise DataError("BUDGET_EXHAUSTED", "مهلت خواندن فایل تمام شده است.", status="rejected")
    with tempfile.TemporaryDirectory(prefix="solverscout-data-") as directory:
        request, output = Path(directory) / "request.json", Path(directory) / "output.json"
        request.write_text(json.dumps({"path": str(path.resolve()), "name": name, "options": options}), encoding="utf-8")
        # The parser needs imports and the local DLL path on Windows. No API variables are forwarded.
        env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR", "PATH", "PYTHONPATH") if key in os.environ}
        process = subprocess.Popen([sys.executable, "-m", __name__, str(request), str(output)],
                                   env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        worker = psutil.Process(process.pid)
        try:
            while process.poll() is None:
                if cancelled():
                    raise DataError("USER_CANCELLED", "خواندن فایل لغو شد.", status="cancelled")
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise DataError("DATA_TIMEOUT", "مهلت خواندن فایل پایان یافت.", status="timed_out")
                try:
                    if worker.memory_info().rss > MAX_PARSE_MEMORY:
                        raise DataError("DATA_MEMORY_LIMIT", "خواندن فایل از سقف حافظه عبور کرد.")
                except psutil.NoSuchProcess:
                    pass
                try:
                    process.wait(timeout=min(0.05, remaining))
                except subprocess.TimeoutExpired:
                    pass
            if process.returncode or not output.is_file():
                raise DataError("DATA_WORKER_FAILED", "پردازشگر فایل خروجی معتبر نداد.")
            result = json.loads(output.read_bytes())
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
        if "error" in result:
            raise DataError(**result["error"])
        return result["data"]


if __name__ == "__main__":
    _worker(Path(sys.argv[1]), Path(sys.argv[2]))
