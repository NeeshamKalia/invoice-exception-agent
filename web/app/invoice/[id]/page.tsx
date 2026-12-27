"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { useState } from "react";
import { BankCheck } from "./bank";
import { day, post, qty, rupees, useApi, when, type Detail, type Finding, type MatchLine, type Report } from "@/lib/api";
import { Shell } from "../../shell";

const SUGGESTION: Record<Report["suggestion"], string> = {
  approve: "The assistant suggests approving, because it reads the agreement as allowing this",
  ask_supplier: "Suggested: ask the supplier for a correction",
  reject: "Suggested: reject",
  review: "Suggested: compare these with the document, then decide",
};
const ACTION: Record<string, string> = {
  uploaded: "uploaded the file", sent_for_review: "sent it for review", cleared: "cleared it, every check passed",
  approved: "approved it", rejected: "rejected it", processing_failed: "could not process it", retried: "tried again",
  first_approval: "approved it, and a second approver has to agree", signed_in: "signed in",
  records_changed: "found that our records had changed, and checked it again", held: "put it on hold", released: "took it off hold",
  bank_check_started: "started a check on the new bank details", bank_call_confirmed: "phoned the supplier, who confirmed the new details",
  bank_call_denied: "phoned the supplier, who did not confirm the new details", bank_change_approved: "approved the new bank details",
  bank_change_rejected: "rejected the new bank details",
};
const TOOL: Record<string, string> = {
  get_order_and_receipts: "Looked up the order and receipts", get_supplier_invoices: "Looked up earlier invoices",
  search_policy: "Searched agreements and policy",
};
const CHECKING = ["queued", "processing"];

const CREDIT = {
  matches: "Yes, tax agrees", missing: "Not yet, so credit cannot be claimed", "tax differs": "Yes, but the tax differs", "not loaded": "",
};

export default function Page() {
  return <Shell title="Invoice"><Invoice /></Shell>;
}

function Invoice() {
  const { id } = useParams<{ id: string }>();
  const { data: d, error, reload } = useApi<Detail>(`/invoices/${id}`, (x) => CHECKING.includes(x.status));
  if (error && !d) return <><p><Link href="/invoices" className="back">All invoices</Link></p><p className="error" role="alert">{error}</p></>;
  if (!d) return <p className="quiet">Loading invoice…</p>;
  const waiting = d.status === "needs_review";
  const bank = d.bank_change && (d.bank_change.status === "open" || d.bank_change.status === "confirmed" || d.bank_change.invoice_id === d.id);
  const changed = d.match?.findings.some((f) => f.code === "BANK_CHANGED");
  return (
    <>
      <p><Link href="/invoices" className="back">All invoices</Link></p>
      <div className="split">
        <div>
          <h1>{d.vendor ?? d.data?.vendor_name ?? d.filename}</h1>
          <dl className="facts">
            {d.invoice_number && <div><dt>Invoice</dt><dd>{d.invoice_number}</dd></div>}
            {d.invoice_date && <div><dt>Dated</dt><dd>{day(d.invoice_date)}</dd></div>}
            {d.po_number && <div><dt>Order</dt><dd>{d.po_number}</dd></div>}
            {d.total && <div><dt>Total</dt><dd>{rupees(d.total)}</dd></div>}
            {d.data && CREDIT[d.in_gstr2b] && <div><dt>In GSTR-2B</dt><dd>{CREDIT[d.in_gstr2b]}</dd></div>}
          </dl>
          {CHECKING.includes(d.status) && <p className="notice" role="status">Checking this invoice. This page updates by itself.</p>}
          {d.status === "cleared" && <p className="notice ok">Cleared. The order, the receipt and the invoice agree.</p>}
          {(d.status === "approved" || d.status === "rejected") && (
            <div className={d.status === "approved" ? "notice ok" : "notice"}>
              <p>{d.status === "approved" ? "Approved" : "Rejected"} by {d.decider}{d.decided_at && ` on ${when(d.decided_at)}`}. Reason: {d.decision_note}</p>
              <Next />
            </div>
          )}
          {d.hold_reason && waiting && <Held d={d} reload={reload} />}
          {!!d.match?.findings.length && <Findings findings={d.match.findings} report={d.report} locked={waiting && !!changed} />}
          {waiting && (changed || (bank && d.bank_change?.status !== "rejected")) && <BankCheck d={d} reload={reload} />}
          {d.can_retry && <Retry id={d.id} reload={reload} />}
          {waiting && <Decide d={d} reload={reload} />}
          {!!d.match?.lines.length && <Ledger lines={d.match.lines} findings={d.match.findings} />}
          {d.report?.supplier_message && waiting && <Message text={d.report.supplier_message} />}
          <History d={d} />
        </div>
        <div className="paper">
          <Paper id={d.id} />
          <a href={`/api/invoices/${d.id}/file`} target="_blank" rel="noreferrer">Open the document in a new tab</a>
        </div>
      </div>
    </>
  );
}

/** Pages drawn by the server: built-in PDF viewers crop, turn grey, or are missing on phones. */
function Paper({ id }: { id: number }) {
  const { data, error } = useApi<{ pages: number }>(`/invoices/${id}/pages`);
  return (
    <div className="pages" tabIndex={0} role="region" aria-label="Invoice document">
      {error && <p className="quiet">This document cannot be shown here. Open it in a new tab instead.</p>}
      {!data && !error && <p className="quiet">Opening the document…</p>}
      {data && Array.from({ length: data.pages }, (_, i) => (
        // eslint-disable-next-line @next/next/no-img-element
        <img key={i} src={`/api/invoices/${id}/pages/${i + 1}`} alt={`Page ${i + 1} of ${data.pages}. Open the document in a new tab to read its text.`} loading={i ? "lazy" : "eager"} />
      ))}
    </div>
  );
}

function Next() {
  const { data } = useApi<{ items: { id: number }[] }>("/invoices?group=review");
  const next = data?.items[0];
  return next ? <p><Link href={`/invoice/${next.id}`}>Review the next invoice</Link></p> : <p><Link href="/invoices">Back to all invoices</Link></p>;
}

function Held({ d, reload }: { d: Detail; reload: () => void }) {
  return (
    <div className="notice">
      <p>On hold since {when(d.held_at!)}. {d.holder}: {d.hold_reason}</p>
      <button onClick={() => post(`/invoices/${d.id}/hold`, { on: false }).finally(reload)}>Take off hold</button>
    </div>
  );
}

function Findings({ findings, report, locked }: { findings: Finding[]; report: Report | null; locked: boolean }) {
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
              {x?.within_agreement && <p className="good">The assistant reads the clause below as allowing this. Check that you agree.</p>}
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
      {report && <p className="suggest">{locked ? "Do not pay yet. Phone the supplier first." : SUGGESTION[report.suggestion]}</p>}
    </section>
  );
}

function Decide({ d, reload }: { d: Detail; reload: () => void }) {
  const [note, setNote] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  async function act(action: "approve" | "reject" | "hold") {
    if (note.trim().length < 5) {
      setError(action === "hold" ? "Write what you are waiting for." : "Write a short reason first. It is kept with the invoice.");
      document.getElementById("note")?.focus();
      return;
    }
    setBusy(true);
    setError("");
    try {
      if (action === "hold") await post(`/invoices/${d.id}/hold`, { on: true, reason: note });
      else await post(`/invoices/${d.id}/decision`, { action, note, seen: d.version });
      setNote("");
    } catch (e) {
      setError((e as Error).message);
    }
    setBusy(false);
    reload();
  }
  const names = d.approvers.length > 1 ? `${d.approvers.slice(0, -1).join(", ")} or ${d.approvers.at(-1)}` : d.approvers[0];
  // Approval is offered as the main action only when nothing points to fraud or wrong money.
  const calm = d.priority > 1 && d.can_approve;
  if (!d.can_decide && d.hold_reason) return <p className="quiet">{names ? `${names} can decide this invoice.` : "No approver has a high enough limit for this invoice."}</p>;
  return (
    <section className="decide" aria-label={d.can_decide ? "Your decision" : "Waiting"}>
      {!d.can_decide && <p>{names ? <><strong>{names}</strong> can decide this invoice.</> : "No approver has a high enough limit for this invoice. An administrator can change that in Settings."}</p>}
      {d.first_approval && <p><strong>{d.first_approval} has approved this.</strong> It is paid only if a second approver agrees.</p>}
      {d.can_approve && d.needs_two && !d.first_approval && <p>This may be fraud or a double payment, so approving it takes two approvers. You would be the first.</p>}
      <label htmlFor="note">{d.can_decide ? "Reason for your decision" : "What are you waiting for?"}</label>
      <textarea id="note" rows={2} maxLength={500} value={note} onChange={(e) => setNote(e.target.value)}
        aria-describedby={error ? "decide-error" : undefined} />
      {error && <p id="decide-error" className="error" role="alert">{error}</p>}
      <div className="row">
        {d.can_decide && <button className={calm ? "primary" : ""} disabled={busy || !d.can_approve} aria-describedby={d.blocked ? "blocked" : undefined} onClick={() => act("approve")}>Approve invoice</button>}
        {d.can_decide && <button disabled={busy} onClick={() => act("reject")}>Reject invoice</button>}
        {!d.hold_reason && <button disabled={busy} onClick={() => act("hold")}>Put on hold</button>}
      </div>
      {d.can_decide && <p className="quiet" id={d.blocked ? "blocked" : undefined}>
        {d.blocked ? <>{d.blocked}{d.blocked.includes("limit") && names && ` ${names} can approve it.`}</>
          : "Approving records your decision. It does not send a payment."}
      </p>}
    </section>
  );
}

function Retry({ id, reload }: { id: number; reload: () => void }) {
  const [error, setError] = useState("");
  const again = () => post(`/invoices/${id}/retry`, {}).catch((e: Error) => setError(e.message)).finally(reload);
  return <p className="spaced"><button onClick={again}>Read the document again</button>{error && <span className="error" role="alert"> {error}</span>}</p>;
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
          <li key={i}><time dateTime={h.at}>{when(h.at)}</time><span>{h.actor === "system" ? "Milaan" : h.actor} {ACTION[h.action] ?? h.action.replaceAll("_", " ")}{h.detail.note && `: ${h.detail.note}`}</span></li>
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
          : `Read with the help of AI (${d.engine!.split("/")[1]}). Fixed rules did the checking.`}
      </p>
    </section>
  );
}
