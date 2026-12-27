"use client";

import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { Suspense, useEffect, useRef, useState } from "react";
import { plural, rupees, send, useApi, waited, when, type Row } from "@/lib/api";
import { Shell } from "../shell";

const GROUPS = [
  ["review", "To review"], ["held", "On hold"], ["working", "Being checked"], ["cleared", "Cleared"], ["decided", "Decided"],
] as const;
type Group = (typeof GROUPS)[number][0];
type List = { items: Row[]; counts: Record<Group, number>; found: number; page_size: number };

const EMPTY: Record<Group, string> = {
  review: "Nothing is waiting for you. Upload an invoice to check it.",
  held: "Put an invoice on hold while you wait for the supplier, and it moves here.",
  working: "No invoices are being checked right now.",
  cleared: "Invoices that pass every check appear here.",
  decided: "Invoices that were approved or rejected appear here.",
};

export default function Page() {
  return <Shell title="Invoices"><Suspense><Invoices /></Suspense></Shell>;
}

function Invoices() {
  const router = useRouter();
  const params = useSearchParams();
  const group = (GROUPS.find(([k]) => k === params.get("group"))?.[0] ?? "review") as Group;
  const q = params.get("q") ?? "", sort = params.get("sort") ?? (group === "review" ? "urgent" : "newest"), page = Number(params.get("page") ?? 1);
  const go = (next: Record<string, string>) => {
    const p = new URLSearchParams({ group, q, sort: params.get("sort") ?? "", ...next });
    for (const [k, v] of [...p]) if (!v) p.delete(k);
    router.replace(`/invoices?${p}`, { scroll: false });
  };
  // A search looks everywhere, because whoever phones does not say which list the invoice is in.
  const query = new URLSearchParams({ group: q ? "all" : group, q, sort, page: String(page) });
  const { data, error, reload } = useApi<List>(`/invoices?${query}`, (d) => d.counts.working > 0);
  const [text, setText] = useState(q);
  const [notes, setNotes] = useState<{ text: string; bad: boolean }[]>([]);
  const [busy, setBusy] = useState(false);
  const [over, setOver] = useState(false);
  const input = useRef<HTMLInputElement>(null);
  useEffect(() => {
    if (text === q) return;
    const t = setTimeout(() => go({ q: text, page: "" }), 300);
    return () => clearTimeout(t);
  }, [text]); // eslint-disable-line react-hooks/exhaustive-deps

  async function upload(files: FileList | null) {
    if (!files?.length) return;
    setBusy(true);
    const bad: typeof notes = [];
    let done = 0;
    for (const file of files) {
      try {
        await send("/invoices", file);
        done++;
      } catch (e) {
        bad.push({ text: `${file.name}: ${(e as Error).message}`, bad: true });
      }
    }
    setNotes([...(done ? [{ text: `${plural(done, "invoice")} uploaded. Checking takes a few seconds each.`, bad: false }] : []), ...bad]);
    setBusy(false);
    if (input.current) input.current.value = "";
    reload();
  }

  const pages = data ? Math.ceil(data.found / data.page_size) : 1;
  return (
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
      <div role="status">{notes.map((n) => <p key={n.text} className={n.bad ? "error" : "good"}>{n.text}</p>)}</div>
      <div className="tools">
        <label className="search">Search
          <input type="search" value={text} onChange={(e) => setText(e.target.value)} placeholder="Supplier, invoice or order number" maxLength={100} />
        </label>
        <label>Show first
          <select value={sort} onChange={(e) => go({ sort: e.target.value, page: "" })}>
            <option value="urgent">Most serious</option><option value="oldest">Longest waiting</option>
            <option value="newest">Newest</option><option value="largest">Largest</option>
          </select>
        </label>
      </div>
      {q ? <p>{data ? plural(data.found, "invoice") : "Searching"} for “{q}” in every list. <button className="link" onClick={() => { setText(""); go({ q: "", page: "" }); }}>Clear search</button></p> : (
        <div className="tabs" role="group" aria-label="Show">
          {GROUPS.map(([key, label]) => (
            <button key={key} aria-pressed={group === key} onClick={() => go({ group: key, sort: "", page: "" })}>
              {label} <span>{data?.counts[key] ?? ""}</span>
            </button>
          ))}
        </div>
      )}
      {error && <p className="error" role="alert">{error} <button className="link" onClick={reload}>Try again</button></p>}
      {!data && !error && <p className="quiet">Loading invoices…</p>}
      {data?.items.length === 0 && <p className="empty">{q ? "No supplier, invoice number or order number matches. Check the spelling, or search for part of it." : EMPTY[group]}</p>}
      {!!data?.items.length && (
        <div className="scroll">
          <table className="ledger stack">
            <thead>
              <tr><th>Supplier</th><th>What we found</th><th className="n">In question</th><th className="n">Invoice total</th>
                <th className="n">{group === "review" || q ? "Waiting" : "Uploaded"}</th></tr>
            </thead>
            <tbody>
              {data.items.map((r) => (
                <tr key={r.id} className={r.status === "needs_review" && r.priority === 0 ? "urgent" : undefined}>
                  <td>
                    <Link href={`/invoice/${r.id}`} className="rowlink">{r.vendor ?? r.filename}</Link>
                    <small>{r.invoice_number ?? "Number not read"}</small>
                  </td>
                  <td>{summary(r)}</td>
                  <td className="n">{r.status === "needs_review" && r.at_stake ? <mark>{rupees(r.at_stake)}</mark> : null}</td>
                  <td className="n">{rupees(r.total)}</td>
                  <td className="n when">{r.status === "needs_review" ? waited(r.created_at) : when(r.created_at)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {pages > 1 && (
        <div className="pager">
          <button disabled={page <= 1} onClick={() => go({ page: String(page - 1) })}>Previous</button>
          <span>Page {page} of {pages}</span>
          <button disabled={page >= pages} onClick={() => go({ page: String(page + 1) })}>Next</button>
        </div>
      )}
    </div>
  );
}

function summary(r: Row) {
  if (r.status === "queued") return "Waiting to be checked";
  if (r.status === "processing") return "Checking now";
  if (r.status === "cleared") return "Agrees with the order and receipt";
  const [first, ...rest] = r.findings;
  const text = <>{first}{rest.length > 0 && <small>Also: {rest.slice(0, 2).join("; ")}{rest.length > 2 && `, and ${rest.length - 2} more`}</small>}</>;
  if (r.status === "approved") return <>Approved. {text}</>;
  if (r.status === "rejected") return <>Rejected. {text}</>;
  return <>{text}{r.hold_reason && <small>On hold: {r.hold_reason}</small>}</>;
}
