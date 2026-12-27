"""Reads the first sheet of an .xlsx in a separate process with limits, because a file of a few KB can unpack to
gigabytes. Run by path with -I: it must import nothing from the app."""

import json
import re
import subprocess
import sys

SECONDS = 30
MEMORY = 1024 * 1024 * 1024
MB = 1024 * 1024
MAX_SHEETS, MAX_STYLES, MAX_ROW = 40 * MB, 2 * MB, 50_000
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff]")
_ROW = re.compile(rb"<(?:\w+:)?row\b[^>]*?\sr=[\"'](\d+)")


def text(value, form: str = "") -> str:
    from datetime import datetime

    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, (int, float)) and not isinstance(value, bool) and "%" in form:
        value = round(value * 100, 6)  # Excel stores 18% as 0.18
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, int) and not isinstance(value, bool) and abs(value) >= 10**15:
        # Excel keeps 15 digits. A longer account number stored as a number has already lost its last ones.
        return f"{value:.5e}"
    return _CONTROL.sub("", str(value)).strip()


def main(limit: int) -> dict:
    import zipfile
    from io import BytesIO

    from openpyxl import load_workbook

    try:
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (MEMORY, MEMORY))
    except ImportError:
        pass  # Windows: the size and time limits still apply
    data = sys.stdin.buffer.read()
    try:
        with zipfile.ZipFile(BytesIO(data)) as z:
            files = z.infolist()
            other = sum(x.file_size for x in files if "worksheets/" not in x.filename and "sharedStrings" not in x.filename)
            if sum(x.file_size for x in files) > MAX_SHEETS or other > MAX_STYLES:
                return {"error": "This workbook is too large. Copy the rows into a new workbook, or save it as .csv."}
            for x in files:
                if "worksheets/" in x.filename and x.filename.endswith(".xml") \
                        and any(int(n) > MAX_ROW for n in _ROW.findall(z.read(x))):
                    return {"error": f"This workbook has rows below row {MAX_ROW}. Copy the rows into a new workbook."}
        sheet = load_workbook(BytesIO(data), read_only=True, data_only=True).worksheets[0]
        out = []
        for row in sheet.iter_rows(max_row=MAX_ROW, max_col=40):
            if any(x.value is not None for x in row):
                out.append([text(x.value, getattr(x, "number_format", "") or "") for x in row])
            if len(out) > limit + 1:
                break
        return {"rows": out}
    except Exception:
        return {"error": "This workbook could not be opened. Save it again as .xlsx or .csv."}


def read(data: bytes, limit: int) -> dict:
    try:
        done = subprocess.run([sys.executable, "-I", __file__, str(limit)],  # noqa: S603 - fixed command
                              input=data, capture_output=True, timeout=SECONDS, check=True)
        return json.loads(done.stdout)
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError, json.JSONDecodeError):
        return {"error": "This workbook took too long to open. Copy the rows into a new workbook, or save it as .csv."}


if __name__ == "__main__":
    print(json.dumps(main(int(sys.argv[1]))))
