"""Loads orders, receipts, suppliers and GSTR-2B from the files an ERP exports.

A file can add suppliers but never change the bank or phone details of one we have. That is how payment fraud
is done, so those changes go through a phone call and a second person (see suppliers.py)."""

import re
from dataclasses import dataclass, field

from psycopg.types.json import Jsonb

from . import db
from .gst import valid_gstin
from .matching import norm_number
from .spreadsheets import BadFile, day, number, read_table
from .workflow import recheck


@dataclass
class Column:
    label: str
    names: tuple[str, ...]  # other headings an export may use, in lower case with only letters and digits
    example: str
    required: bool = True


GSTIN = Column("Supplier GSTIN", ("gstin", "vendorgstin", "partygstin", "gstinofsupplier", "gstinuin"), "03AAXFS1204M1Z0")
ORDER = Column("Order number", ("ponumber", "pono", "purchaseorder", "ordernumber", "orderno"), "PO-2026-2001")
ITEM = Column("Item code", ("sku", "itemcode", "partnumber", "partno", "stockitem", "materialcode"), "STL-ROD-12")
QTY = Column("Quantity", ("qty", "quantity", "orderedqty", "receivedqty", "acceptedqty"), "40")
DATE = Column("Date", ("date", "grndate", "receiptdate", "invoicedate"), "2026-12-20", required=False)
INVOICE = Column("Invoice number", ("invoicenumber", "invoiceno", "supplierinvoiceno"), "01/26-27/501")

KINDS: dict[str, dict[str, Column]] = {
    "suppliers": {
        "name": Column("Supplier name", ("name", "suppliername", "vendorname", "partyname", "ledgername"), "Example Steels"),
        "gstin": GSTIN,
        "bank_account": Column("Bank account", ("bankaccount", "accountnumber", "accountno", "bankaccountno"), "50100829340000"),
        "ifsc": Column("IFSC", ("ifsc", "ifsccode"), "HDFC0001201"),
        "phone": Column("Phone", ("phone", "phonenumber", "mobile", "contactnumber"), "0161 555 0199"),
    },
    "orders": {
        "po_number": ORDER, "gstin": GSTIN, "sku": ITEM,
        "description": Column("Description", ("description", "itemname", "itemdescription"), "TMT bar 12 mm"),
        "hsn": Column("HSN", ("hsn", "hsncode", "hsnsac"), "7214"), "qty": QTY,
        "unit_price": Column("Rate", ("rate", "unitprice", "price", "unitrate"), "612.50"),
        "gst_rate": Column("GST %", ("gst", "gstrate", "taxrate", "gstpercent"), "18"),
    },
    "receipts": {
        "grn_number": Column("Receipt number", ("grnnumber", "grnno", "grn", "receiptnumber", "receiptnoteno"), "GRN-3001"),
        "po_number": ORDER, "sku": ITEM, "qty": QTY, "date": DATE,
    },
    "gstr2b": {
        "gstin": GSTIN, "invoice_number": INVOICE, "date": DATE,
        "taxable": Column("Taxable value", ("taxablevalue", "taxable", "taxableamount"), "24500.00"),
        "tax": Column("Total GST", ("totalgst", "totaltax", "tax", "gstamount"), "4410.00"),
    },
}


class Reject(Exception):
    pass


@dataclass
class Result:
    added: int = 0
    changed: int = 0
    same: int = 0
    rejected: list[dict] = field(default_factory=list)
    orders: set[str] = field(default_factory=set)

    def count(self, what: str) -> None:
        setattr(self, what, getattr(self, what) + 1)


def template(kind: str) -> str:
    cols = KINDS[kind].values()
    return ",".join(c.label for c in cols) + "\r\n" + ",".join(c.example for c in cols) + "\r\n"


def _rows(kind: str, data: bytes, limit: int) -> list[tuple[int, dict]]:
    head, *body = read_table(data, limit)
    keys = [re.sub(r"[^a-z0-9]", "", h.lower()) for h in head]
    where, missing = {}, []
    for name, col in KINDS[kind].items():
        wanted = (re.sub(r"[^a-z0-9]", "", col.label.lower()), *col.names)
        found = next((keys.index(w) for w in wanted if w in keys), None)
        if found is not None:
            where[name] = found
        elif col.required:
            missing.append(col.label)
    if missing:
        raise BadFile(f"These columns are missing: {', '.join(missing)}. Download the template to see the layout.")
    return [(n, {k: (r[i] if i < len(r) else "") for k, i in where.items()}) for n, r in enumerate(body, 2)]


def _need(row: dict, kind: str, *numbers: str) -> dict:
    out = dict(row)
    for name, col in KINDS[kind].items():
        value = row.get(name, "")
        if col.required and not value:
            raise Reject(f"{col.label} is empty")
        if len(value) > 200:
            raise Reject(f"{col.label} is too long")
        try:
            if name in numbers:
                out[name] = number(value)
            elif name == "date":
                out[name] = day(value)
        except ValueError as e:
            raise Reject(f"{col.label} “{value[:40]}” is {e}") from None
    if "gstin" in out:
        out["gstin"] = out["gstin"].upper().replace(" ", "")
        if not valid_gstin(out["gstin"]):
            raise Reject(f"Supplier GSTIN {out['gstin'][:20]} is not valid")
    return out


def _supplier(c, r: dict, user: dict) -> str:
    r = _need(r, "suppliers")
    account = re.sub(r"[\s-]", "", r["bank_account"])
    if not re.fullmatch(r"\d{9,18}", account):
        raise Reject("Bank account must be 9 to 18 digits. In Excel, format the column as text so no digits are lost")
    ifsc = r["ifsc"].upper()
    if not re.fullmatch(r"[A-Z]{4}0[A-Z0-9]{6}", ifsc):
        raise Reject(f"IFSC “{ifsc[:20]}” is not valid")
    digits = re.sub(r"\D", "", r["phone"])
    if not 8 <= len(digits) <= 13:
        raise Reject("Phone must have 8 to 13 digits")
    old = c.execute("select * from vendors where gstin = %s", (r["gstin"],)).fetchone()
    if not old:
        c.execute("insert into vendors (id, name, gstin, bank_account, ifsc, phone) values (%s,%s,%s,%s,%s,%s)",
                  (r["gstin"], r["name"], r["gstin"], account, ifsc, r["phone"]))
        return "added"
    if (old["bank_account"], old["ifsc"]) != (account, ifsc):
        raise Reject(f"{old['name']} has other bank details on record. A file cannot change them: use the supplier's page")
    if re.sub(r"\D", "", old["phone"] or "") != digits:
        raise Reject(f"{old['name']} has another phone number on record. A file cannot change it: use the supplier's page")
    return "same"


def _order(c, r: dict, user: dict) -> str:
    r = _need(r, "orders", "qty", "unit_price", "gst_rate")
    if r["qty"] <= 0 or r["unit_price"] < 0 or not 0 <= r["gst_rate"] <= 100:
        raise Reject("Quantity, rate or GST % is out of range")
    vendor = c.execute("select id from vendors where gstin = %s", (r["gstin"],)).fetchone()
    if not vendor:
        raise Reject(f"No supplier has GSTIN {r['gstin']}. Load suppliers first")
    number_ = r["po_number"].upper()
    lines = c.execute("select * from po_lines where upper(po_number) = %s order by line_no", (number_,)).fetchall()
    if lines and lines[0]["vendor_id"] != vendor["id"]:
        raise Reject(f"{number_} belongs to another supplier")
    old = next((x for x in lines if norm_number(x["sku"]) == norm_number(r["sku"])), None)
    new = (r["description"], r["hsn"], r["qty"], r["unit_price"], r["gst_rate"])
    if not old:
        c.execute("insert into po_lines (po_number, line_no, vendor_id, sku, description, hsn, qty, unit_price, gst_rate, "
                  "imported_by) values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                  (lines[0]["po_number"] if lines else number_, max((x["line_no"] for x in lines), default=0) + 1,
                   vendor["id"], r["sku"], *new, user["id"]))
        return "added"
    if (old["description"], old["hsn"], old["qty"], old["unit_price"], old["gst_rate"]) == new:
        return "same"
    c.execute("update po_lines set description=%s, hsn=%s, qty=%s, unit_price=%s, gst_rate=%s, imported_by=%s "
              "where po_number=%s and line_no=%s", (*new, user["id"], old["po_number"], old["line_no"]))
    db.audit(c, None, user["email"], "order_changed", order=old["po_number"], item=old["sku"],
             qty=[str(old["qty"]), str(r["qty"])], rate=[str(old["unit_price"]), str(r["unit_price"])])
    return "changed"


def _receipt(c, r: dict, user: dict) -> str:
    r = _need(r, "receipts", "qty")
    if r["qty"] <= 0:
        raise Reject("Quantity must be more than zero")
    lines = c.execute("select po_number, line_no, sku from po_lines where upper(po_number) = %s",
                      (r["po_number"].upper(),)).fetchall()
    line = next((x for x in lines if norm_number(x["sku"]) == norm_number(r["sku"])), None)
    if not line:
        raise Reject(f"{r['sku']} is not on order {r['po_number']}" if lines else f"Order {r['po_number']} is not loaded")
    key = (r["grn_number"].upper(), line["po_number"], line["sku"])
    old = c.execute("select qty from receipts where grn_number=%s and po_number=%s and sku=%s", key).fetchone()
    if old:
        if old["qty"] == r["qty"]:
            return "same"
        raise Reject(f"{key[0]} is already recorded with quantity {old['qty'].normalize():f}")
    c.execute("insert into receipts (grn_number, po_number, sku, qty, received_on, imported_by) values (%s,%s,%s,%s,%s,%s)",
              (*key, r["qty"], r.get("date"), user["id"]))
    c.execute("update po_lines set received = received + %s where po_number=%s and line_no=%s",
              (r["qty"], line["po_number"], line["line_no"]))
    return "added"


def _gstr2b(c, r: dict, user: dict) -> str:
    r = _need(r, "gstr2b", "taxable", "tax")
    key = (r["gstin"], norm_number(r["invoice_number"]))
    new = (r["invoice_number"], r.get("date"), r["taxable"], r["tax"])
    old = c.execute("select invoice_number, invoice_date, taxable, tax from gstr2b where gstin=%s and number_key=%s",
                    key).fetchone()
    if old and tuple(old.values()) == new:
        return "same"
    c.execute("insert into gstr2b (gstin, number_key, invoice_number, invoice_date, taxable, tax) "
              "values (%s,%s,%s,%s,%s,%s) on conflict (gstin, number_key) do update set invoice_number=excluded.invoice_number, "
              "invoice_date=excluded.invoice_date, taxable=excluded.taxable, tax=excluded.tax", (*key, *new))
    return "changed" if old else "added"


LOAD = {"suppliers": _supplier, "orders": _order, "receipts": _receipt, "gstr2b": _gstr2b}


def _join_split_receipts(rows: list[tuple[int, dict]]) -> list[tuple[int, dict]]:
    """One receipt may list an item on several lines. They are one delivery, so they are added up."""
    seen: dict[tuple, dict] = {}
    out = []
    for n, r in rows:
        key = tuple(norm_number(r[k]) for k in ("grn_number", "po_number", "sku"))
        try:
            if key in seen:
                seen[key]["qty"] = str(number(seen[key]["qty"]) + number(r["qty"]))
                continue
        except ValueError:
            pass  # the row is rejected on its own below, with a reason
        else:
            seen[key] = r
        out.append((n, r))
    return out


def load(kind: str, data: bytes, filename: str, user: dict, *, save: bool, limit: int) -> dict:
    """Checks every row. With save=False nothing is kept, so a person can look before they commit."""
    rows = _rows(kind, data, limit)
    if kind == "receipts":
        rows = _join_split_receipts(rows)
    out, checked = Result(), 0
    with db.pool().connection() as c, c.transaction(force_rollback=not save):
        c.execute("select pg_advisory_xact_lock(7003)")  # two files at once must not add the same receipt twice
        for n, row in rows:
            try:
                with c.transaction():
                    out.count(LOAD[kind](c, row, user))
                if row.get("po_number"):
                    out.orders.add(row["po_number"].upper())
            except Reject as e:
                out.rejected.append({"row": n, "reason": str(e)})
        c.execute("insert into imports (kind, filename, user_id, added, changed, same, rejected) "
                  "values (%s,%s,%s,%s,%s,%s,%s)", (kind, filename, user["id"], out.added, out.changed, out.same,
                                                   Jsonb(out.rejected[:200])))
        if out.added or out.changed:
            if kind in ("orders", "receipts"):
                checked = recheck(c, "upper(po_number) = any(%s)", list(out.orders))
            elif kind == "suppliers":
                checked = recheck(c, "vendor_id is null")
        db.audit(c, None, user["email"], "records_loaded", kind=kind, file=filename, added=out.added,
                 changed=out.changed, rejected=len(out.rejected))
    return {"saved": save, "added": out.added, "changed": out.changed, "same": out.same, "rechecked": checked,
            "rejected": out.rejected[:200], "rejected_count": len(out.rejected)}
