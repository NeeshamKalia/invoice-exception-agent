"use client";

import Link from "next/link";
import { useRef, useState } from "react";
import { api, rupees, useApi, when, type Row } from "@/lib/api";
import { Shell } from "./shell";

const GROUPS = [
  ["review", "To review"], ["working", "Being checked"], ["cleared", "Cleared"], ["decided", "Decided"],
] as const;
type Group = (typeof GROUPS)[number][0];
type List = { items: Row[]; counts: Record<Group, number> };

const EMPTY: Record<Group, string> = {
  review: "Nothing is waiting for you. Upload an invoice to check it.",
  working: "No invoices are being checked right now.",
  cleared: "Invoices that pass every check appear here.",
  decided: "Invoices you approve or reject appear here.",
};

export default function Invoices() {
  const [group, setGroup] = useState<Group>("review");
  const { data, error, reload } = useApi<List>(`/invoices?group=${group}`, (d) => d.counts.working > 0);
  const [notes, setNotes] = useState<{ text: string; bad: boolean }[]>([]);
  const [busy, setBusy] = useState(false);
  const [over, setOver] = useState(false);
  const input = useRef<HTMLInputElement>(null);

  async function upload(files: FileList | null) {
    if (!files?.length) return;
    setBusy(true);
    const out: typeof notes = [];
    for (const file of files) {
      const body = new FormData();
      body.append("file", file);
      try {
        await api("/invoices", { method: "POST", body });
        out.push({ text: `${file.name} uploaded.`, bad: false });
      } catch (e) {
        out.push({ text: `${file.name}: ${(e as Error).message}`, bad: true });
      }
    }
    setNotes(out);
    setBusy(false);
    if (input.current) input.current.value = "";
    reload();
  }

  return (
    <Shell>
      <div
        className={over ? "drop over" : "drop"}
        onDragOver={(e) => { e.preventDefault(); setOver(true); }}
        onDragLeave={() => setOver(false)}
        onDrop={(e) => { e.preventDefault(); setOver(false); upload(e.dataTransfer.files); }}
      >
        <div className="head">
          <h1>Invoices</h1>
          <input ref={input} id="file" type="file" accept="application/pdf" multiple className="hidden"
            tabIndex={-1} aria-hidden="true" onChange={(e) => upload(e.target.files)} />
          <button className="primary" disabled={busy} onClick={() => input.current?.click()}>
            {busy ? "Uploading…" : "Upload PDFs"}
          </button>
        </div>
        <div role="status">
          {notes.map((n) => <p key={n.text} className={n.bad ? "error" : "good"}>{n.text}</p>)}
        </div>
        <div className="tabs" role="group" aria-label="Show">
          {GROUPS.map(([key, label]) => (
            <button key={key} aria-pressed={group === key} onClick={() => setGroup(key)}>
              {label} <span>{data?.counts[key] ?? ""}</span>
            </button>
          ))}
        </div>
        {error && <p className="error" role="alert">{error} <button className="link" onClick={reload}>Try again</button></p>}
        {!data && !error && <p className="quiet">Loading invoices…</p>}
        {data?.items.length === 0 && <p className="empty">{EMPTY[group]}</p>}
        {!!data?.items.length && (
          <div className="scroll">
            <table className="ledger stack">
              <thead>
                <tr><th>Supplier</th><th>What we found</th><th className="n">In question</th><th className="n">Invoice total</th></tr>
              </thead>
              <tbody>
                {data.items.map((r) => (
                  <tr key={r.id}>
                    <td>
                      <Link href={`/invoice/${r.id}`} className="rowlink">{r.vendor ?? r.filename}</Link>
                      <small>{r.invoice_number ?? `Uploaded ${when(r.created_at)}`}</small>
                    </td>
                    <td>{summary(r)}</td>
                    <td className="n">{group === "review" && r.at_stake ? <mark>{rupees(r.at_stake)}</mark> : null}</td>
                    <td className="n">{rupees(r.total)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </Shell>
  );
}

function summary(r: Row) {
  if (r.status === "queued") return "Waiting to be checked";
  if (r.status === "processing") return "Checking now";
  if (r.status === "cleared") return "Agrees with the order and receipt";
  const [first, ...rest] = r.findings;
  const text = rest.length ? `${first}, and ${rest.length} more` : first;
  if (r.status === "approved") return `Approved. ${text}`;
  if (r.status === "rejected") return `Rejected. ${text}`;
  return text;
}
