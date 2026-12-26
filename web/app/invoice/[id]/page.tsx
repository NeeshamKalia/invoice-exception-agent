"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { useState } from "react";
import { day, post, qty, rupees, useApi, when, type Detail, type Finding, type MatchLine, type Report } from "@/lib/api";
import { Shell } from "../../shell";

const SUGGESTION: Record<Report["suggestion"], string> = {
  approve: "Suggested: approve, because the agreement allows it",
  ask_supplier: "Suggested: ask the supplier for a correction",
  reject: "Suggested: reject",
  review: "Suggested: compare with the document and decide",
};
const ACTION: Record<string, string> = {
  uploaded: "uploaded the file", sent_for_review: "sent it for review", cleared: "cleared it, every check passed",
  approved: "approved it", rejected: "rejected it", processing_failed: "could not process it", retried: "tried again",
  records_changed: "found that our records had changed, and checked it again",
};
const TOOL: Record<string, string> = {
  get_order_and_receipts: "Looked up the order and receipts", get_supplier_invoices: "Looked up earlier invoices",
  search_policy: "Searched agreements and policy",
};
const CHECKING = ["queued", "processing"];

export default function Invoice() {
  const { id } = useParams<{ id: string }>();
  const { data: d, error, reload } = useApi<Detail>(`/invoices/${id}`, (x) => CHECKING.includes(x.status));
  return (
    <Shell>
      <p><Link href="/" className="back">All invoices</Link></p>
      {error && <p className="error" role="alert">{error}</p>}
      {!d && !error && <p className="quiet">Loading invoice…</p>}
      {d && (
        <div className="split">
          <div>
            <h1>{d.vendor ?? d.data?.vendor_name ?? d.filename}</h1>
            <dl className="facts">
              {d.invoice_number && <div><dt>Invoice</dt><dd>{d.invoice_number}</dd></div>}
              {d.invoice_date && <div><dt>Dated</dt><dd>{day(d.invoice_date)}</dd></div>}
              {d.po_number && <div><dt>Order</dt><dd>{d.po_number}</dd></div>}
              {d.total && <div><dt>Total</dt><dd>{rupees(d.total)}</dd></div>}
            </dl>
            {CHECKING.includes(d.status) && <p className="notice" role="status">Checking this invoice. This page updates by itself.</p>}
            {d.status === "cleared" && <p className="notice ok">Cleared. The order, the receipt and the invoice agree.</p>}
            {(d.status === "approved" || d.status === "rejected") && (
              <p className={d.status === "approved" ? "notice ok" : "notice"}>
                {d.status === "approved" ? "Approved" : "Rejected"} by {d.decider}. Reason: {d.decision_note}
              </p>
            )}
            {!!d.match?.findings.length && <Findings findings={d.match.findings} report={d.report} />}
            {d.can_decide && <Decide d={d} reload={reload} />}
            {d.status === "needs_review" && !d.can_decide && (
              <p className="quiet">An approver who did not upload this invoice has to decide it.</p>
            )}
            {d.match?.findings[0]?.code === "FAILED" && d.status === "needs_review" && <Retry id={d.id} reload={reload} />}
            {!!d.match?.lines.length && <Ledger lines={d.match.lines} findings={d.match.findings} />}
            {d.report?.supplier_message && <Message text={d.report.supplier_message} />}
            <History d={d} />
          </div>
          <div className="paper">
            <iframe src={`/api/invoices/${d.id}/file#view=FitH&toolbar=0&navpanes=0`} title={`Invoice document ${d.filename}`} />
            <a href={`/api/invoices/${d.id}/file`} target="_blank" rel="noreferrer">Open the document in a new tab</a>
          </div>
        </div>
      )}
    </Shell>
  );
}

function Findings({ findings, report }: { findings: Finding[]; report: Report | null }) {
  return (
    <section>
      <h2>{findings.length === 1 ? "One problem found" : `${findings.length} problems found`}</h2>
      {report && report.engine !== "rules" && <p>{report.summary}</p>}
      <ul className="findings">
        {findings.map((f, i) => {
          const x = report?.explanations.find((e) => e.finding === i + 1);
          return (
            <li key={i}>
              <h3>{f.title}</h3>
              {f.expected && f.actual ? (
                <p className="versus">Expected {f.expected}, invoice shows <mark>{f.actual}</mark></p>
              ) : f.actual && <p className="versus">Invoice shows <mark>{f.actual}</mark></p>}
              <p>{x?.explanation ?? f.detail}</p>
              {x?.within_agreement && <p className="good">A cited clause allows this.</p>}
              {x?.clause_ids.map((id) => {
                const c = report?.clauses[id];
                return c && (
                  <details key={id}>
                    <summary>{c.heading}, {c.title}</summary>
                    <blockquote>{c.body}</blockquote>
                  </details>
                );
              })}
            </li>
          );
        })}
      </ul>
      {report?.warnings.map((w) => <p key={w} className="quiet">{w}</p>)}
      {report && <p className="suggest">{SUGGESTION[report.suggestion]}</p>}
    </section>
  );
}

function Decide({ d, reload }: { d: Detail; reload: () => void }) {
  const [note, setNote] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  async function send(action: "approve" | "reject") {
    if (note.trim().length < 5) {
      setError("Write a short reason first. It is kept with the invoice.");
      document.getElementById("note")?.focus();
      return;
    }
    setBusy(true);
    setError("");
    try {
      await post(`/invoices/${d.id}/decision`, { action, note });
    } catch (e) {
      setError((e as Error).message);
    }
    setBusy(false);
    reload();
  }
  return (
    <section className="decide" aria-label="Your decision">
      <label htmlFor="note">Reason for your decision</label>
      <textarea id="note" rows={2} maxLength={1000} value={note} onChange={(e) => setNote(e.target.value)}
        aria-describedby={error ? "decide-error" : undefined} />
      {error && <p id="decide-error" className="error" role="alert">{error}</p>}
      <div className="row">
        <button className="primary" disabled={busy || !d.can_approve} onClick={() => send("approve")}>Approve invoice</button>
        <button disabled={busy} onClick={() => send("reject")}>Reject invoice</button>
      </div>
      <p className="quiet">
        {d.can_approve ? "Approving records your decision. It does not send a payment."
          : "This document was not read, so it cannot be approved here."}
      </p>
    </section>
  );
}

function Retry({ id, reload }: { id: number; reload: () => void }) {
  return <p><button onClick={() => post(`/invoices/${id}/retry`, {}).finally(reload)}>Try again</button></p>;
}

/** The three-way match: what was ordered, what arrived and what is billed, side by side. */
function Ledger({ lines, findings }: { lines: MatchLine[]; findings: Finding[] }) {
  const has = (line: number, code: string) => findings.some((f) => f.line === line && f.code === code);
  const cell = (text: string, wrong: boolean) => (wrong ? <mark>{text}<span className="sr"> (differs)</span></mark> : text);
  return (
    <section>
      <h2>Order, receipt and invoice</h2>
      <div className="scroll" tabIndex={0} role="region" aria-label="Order, receipt and invoice comparison">
        <table className="ledger match">
          <thead>
            <tr><th rowSpan={2}>Item</th><th colSpan={4} className="g">Quantity</th><th colSpan={2} className="g">Rate</th></tr>
            <tr>
              <th className="n g">Ordered</th><th className="n">Received</th><th className="n">Billed before</th><th className="n">This invoice</th>
              <th className="n g">Agreed</th><th className="n">This invoice</th>
            </tr>
          </thead>
          <tbody>
            {lines.map((l) => (
              <tr key={l.line}>
                <td>{cell(l.description, has(l.line, "UNMATCHED_LINE"))}<small>{l.sku}</small></td>
                <td className="n g">{qty(l.ordered)}</td>
                <td className="n">{qty(l.received)}</td>
                <td className="n">{qty(l.billed_before)}</td>
                <td className="n">{cell(qty(l.invoiced), has(l.line, "QTY_OVER_RECEIVED"))}</td>
                <td className="n g">{rupees(l.po_price)}</td>
                <td className="n">{cell(rupees(l.invoice_price), has(l.line, "PRICE_VARIANCE"))}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}

function Message({ text }: { text: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <section>
      <h2>Draft message to the supplier</h2>
      <pre>{text}</pre>
      <button onClick={async () => { await navigator.clipboard.writeText(text); setCopied(true); }}>
        {copied ? "Copied" : "Copy message"}
      </button>
      <p className="quiet">Nothing is sent from here.</p>
    </section>
  );
}

function History({ d }: { d: Detail }) {
  const steps = d.report?.steps ?? [];
  return (
    <section>
      <h2>History</h2>
      <ol className="history">
        {d.history.map((h, i) => (
          <li key={i}><time dateTime={h.at}>{when(h.at)}</time> {h.actor} {ACTION[h.action] ?? h.action}</li>
        ))}
      </ol>
      {!!steps.length && (
        <details>
          <summary>What the assistant looked at</summary>
          <ul>{steps.map((s, i) => <li key={i}>{TOOL[s.tool] ?? s.tool}{s.input.question ? `: ${s.input.question}` : ""}</li>)}</ul>
        </details>
      )}
      <p className="quiet">
        {d.engine === "rules" || d.engine === "none" || !d.engine ? "Checked with fixed rules, without a language model."
          : `Read by ${d.engine}. ${d.usage.calls} model calls${d.usage.cost ? `, $${Number(d.usage.cost).toFixed(3)}` : ""}.`}
      </p>
    </section>
  );
}
