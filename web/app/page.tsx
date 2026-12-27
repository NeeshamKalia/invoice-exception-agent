"use client";

import Link from "next/link";
import { plural, rupees, useApi, waited, when, type User } from "@/lib/api";
import { Confirmations } from "./confirmations";
import { Shell } from "./shell";

type Overview = {
  since: string;
  month: { checked: number; cleared: number; approved: number; rejected: number; rejected_value: string };
  waiting: { n: number; urgent: number; oldest: string | null; value: string }; held: number;
  found: { code: string; title: string; n: number }[];
  bank_changes: { id: number; status: "open" | "confirmed"; invoice_id: number; vendor: string; mine: boolean }[];
  to_export: number; loaded: Record<string, string>;
};

// Titles of line problems name a line number, which means nothing across invoices.
const NAME: Record<string, string> = {
  PRICE_VARIANCE: "Charged more than the agreed rate", QTY_OVER_RECEIVED: "Billed for more than we received",
  UNMATCHED_LINE: "Item not on the order", FREIGHT: "Freight not on the order", ITEM_DIFFERS: "Item described differently from the order",
  HSN_DIFFERS: "Different HSN code", GST_RATE: "Different GST rate", TOTAL_MATH: "Amounts do not add up",
  NOT_ON_DOCUMENT: "Value could not be confirmed", BAD_LINE: "Zero or negative line",
};

export default function Home() {
  return <Shell title="Home">{(user) => <Today user={user} />}</Shell>;
}

function Today({ user }: { user: User }) {
  const { data: d, error } = useApi<Overview>("/overview");
  if (error) return <p className="error" role="alert">{error}</p>;
  if (!d) return <p className="quiet">Loading…</p>;
  const senior = user.role !== "clerk";
  const tasks: [string, string, string, string][] = [];
  if (d.waiting.urgent) tasks.push(["urgent", "/invoices", `Check ${plural(d.waiting.urgent, "invoice")} for possible fraud or double payment`,
    "Changed bank details, repeated invoices or hidden instructions"]);
  for (const b of d.bank_changes) {
    if (b.status === "open") tasks.push([`b${b.id}`, `/invoice/${b.invoice_id}`, `Phone ${b.vendor} about new bank details`, "Nobody has made the call yet"]);
    else if (user.role === "approver" && !b.mine) tasks.push([`b${b.id}`, `/invoice/${b.invoice_id}`, `Confirm new bank details for ${b.vendor}`, "A colleague made the call and needs a second person"]);
  }
  const rest = d.waiting.n - d.waiting.urgent;
  if (rest > 0) tasks.push(["rest", "/invoices", `Review ${plural(rest, "other invoice")}`, d.waiting.oldest ? `The oldest has waited ${waited(d.waiting.oldest).toLowerCase()}` : ""]);
  if (senior && d.to_export) tasks.push(["export", "/reports", `Export ${plural(d.to_export, "invoice")} for Tally`, "Cleared or approved, and not exported yet"]);
  if (senior && !d.loaded.receipts) tasks.push(["load", "/records", "Load your orders and receipts", "Invoices are checked against them"]);
  return (
    <>
      <h1>{d.waiting.n ? <>{plural(d.waiting.n, "invoice")} worth {rupees(d.waiting.value)} {d.waiting.n === 1 ? "is" : "are"} waiting</> : "Nothing is waiting"}</h1>
      <div className="columns">
        <div>
        <section>
          <h2>What to do next</h2>
          {tasks.length === 0 ? (
            <div className="empty"><p>You are up to date.</p><Link href="/invoices" className="button">Upload invoices</Link></div>
          ) : (
            <ul className="tasks">
              {tasks.map(([key, href, text, why]) => (
                <li key={key} className={key === "urgent" ? "urgent" : undefined}><Link href={href} className="rowlink">{text}</Link><small>{why}</small></li>
              ))}
            </ul>
          )}
          {d.held > 0 && <p className="quiet"><Link href="/invoices?group=held">{plural(d.held, "invoice")} on hold</Link></p>}
          {senior && d.loaded.receipts && <p className="quiet">Receipts were last loaded {when(d.loaded.receipts)}.</p>}
        </section>
        {senior && <Confirmations />}
        </div>
        <section>
          <h2>Since {new Date(d.since).toLocaleDateString("en-IN", { day: "numeric", month: "long" })}</h2>
          <div className="scroll"><table className="ledger">
            <tbody>
              <tr><td>Checked</td><td className="n">{d.month.checked}</td></tr>
              <tr><td>Cleared without anyone’s time</td><td className="n">{d.month.cleared}</td></tr>
              <tr><td>Approved by a person</td><td className="n">{d.month.approved}</td></tr>
              <tr><td>Rejected</td><td className="n">{d.month.rejected}</td></tr>
              <tr className="sum"><td>Value of rejected invoices</td><td className="n">{rupees(d.month.rejected_value)}</td></tr>
            </tbody>
          </table></div>
          {d.found.length > 0 && <>
            <h2 className="gap">Problems found</h2>
            <div className="scroll"><table className="ledger">
              <tbody>{d.found.slice(0, 7).map((f) => <tr key={f.code}><td>{NAME[f.code] ?? f.title}</td><td className="n">{f.n}</td></tr>)}</tbody>
            </table></div>
          </>}
        </section>
      </div>
    </>
  );
}
