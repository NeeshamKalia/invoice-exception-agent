"""Reads and writes spreadsheets. Files come from outside, so size is checked before anything is unpacked,
and text that looks like a formula is always written as text."""

import csv
import io
import re
from datetime import date, datetime
from decimal import Decimal

from openpyxl import Workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter

from . import sheetread

_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff]")


class BadFile(Exception):
    """The message is shown to the person who chose the file."""


def _from_csv(data: bytes, limit: int) -> list[list[str]]:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp1252", errors="replace")
    first = text.split("\n", 1)[0]
    mark = max(",;\t", key=first.count)
    out = []
    try:
        for row in csv.reader(io.StringIO(text), delimiter=mark):
            if any(x.strip() for x in row):
                out.append([sheetread.text(x) for x in row[:40]])
            if len(out) > limit + 1:
                break
    except csv.Error as e:
        raise BadFile("This file could not be read as CSV.") from e
    return out


def read_table(data: bytes, limit: int) -> list[list[str]]:
    if data.startswith(b"PK"):
        found = sheetread.read(data, limit)
        if "error" in found:
            raise BadFile(found["error"])
        rows = found["rows"]
    elif data.startswith(b"\xd0\xcf\x11\xe0") or b"\x00" in data[:2000]:
        raise BadFile("Choose an .xlsx or .csv file. In Excel, use Save As.")
    else:
        rows = _from_csv(data, limit)
    if len(rows) < 2:
        raise BadFile("The file needs a row of column names and at least one row below it.")
    if len(rows) > limit + 1:
        raise BadFile(f"The file has more than {limit} rows. Split it into smaller files.")
    return rows


def number(value: str) -> Decimal:
    """Commas must be where Indian or Western grouping puts them: "12,5" may mean 12.5, so it is not guessed."""
    clean = re.sub(r"[₹\s%]", "", value)
    if not re.fullmatch(r"-?(\d{1,12}|\d{1,3}(,\d{3}){1,3}|\d{1,2}(,\d{2}){1,4},\d{3})(\.\d{1,6})?", clean):
        raise ValueError("not a number we can read safely. Write it like 1250.50")
    return Decimal(clean.replace(",", ""))


def day(value: str) -> date | None:
    if not value:
        return None
    for form in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y", "%d-%b-%Y", "%d %b %Y", "%d-%b-%y", "%d-%m-%y"):
        try:
            return datetime.strptime(value, form).date()  # noqa: DTZ007 - a calendar date has no time zone
        except ValueError:
            continue
    raise ValueError("not a date")


def workbook(sheets: dict[str, tuple[list[str], list[list]]]) -> bytes:
    book = Workbook()
    book.remove(book.active)
    for title, (head, rows) in sheets.items():
        ws = book.create_sheet(title)
        for r, row in enumerate([head, *rows], 1):
            for c, value in enumerate(row, 1):
                cell = ws.cell(r, c)
                if isinstance(value, str):
                    cell.value = _CONTROL.sub("", value)[:32000]
                    cell.data_type = "s"  # never a formula, whatever a supplier wrote
                else:
                    cell.value = value
                    if isinstance(value, Decimal):
                        cell.number_format = "#,##0.00"
                    elif isinstance(value, date):
                        cell.number_format = "dd-mmm-yyyy"
                if r == 1:
                    cell.font = Font(bold=True)
        ws.freeze_panes = "A2"
        for c in range(1, len(head) + 1):
            longest = max((len(str(x[c - 1] or "")) for x in [head, *rows[:200]]), default=10)
            ws.column_dimensions[get_column_letter(c)].width = min(max(longest + 2, 12), 60)
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()
