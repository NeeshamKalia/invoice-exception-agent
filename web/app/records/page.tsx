"use client";

import { useRef, useState } from "react";
import { plural, send, useApi, when, type User } from "@/lib/api";
import { Shell } from "../shell";

const KINDS = {
  orders: ["Purchase orders", "One row for each item on an order. Loading an order again updates it."],
  receipts: ["Goods receipts", "One row for each item received. A receipt already loaded is not counted twice."],
  gstr2b: ["GSTR-2B", "The invoices your suppliers have filed. Shows whether you can claim the credit."],
  suppliers: ["Suppliers", "Adds new suppliers. It never changes the bank or phone details of one you have. A second person confirms new ones."],
} as const;
type Kind = keyof typeof KINDS;
type Result = { saved: boolean; added: number; changed: number; same: number; rechecked: number; rejected: { row: number; reason: string }[]; rejected_count: number };
type Past = { id: number; kind: Kind; filename: string; at: string; person: string; added: number; changed: number; same: number; rejected: unknown[] };

export default function Page() {
  return <Shell title="Load records">{(user) => <Records user={user} />}</Shell>;
}

function Records({ user }: { user: User }) {
  const { data, error: failed, reload } = useApi<{ items: Past[]; columns: Record<Kind, { label: string; required: boolean }[]> }>("/imports");
  const [kind, setKind] = useState<Kind>("orders");
  const [file, setFile] = useState<File | null>(null);
  const [result, setResult] = useState<Result | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const input = useRef<HTMLInputElement>(null);
  const kinds = (Object.keys(KINDS) as Kind[]).filter((k) => k !== "suppliers" || user.role === "admin");
  const clear = () => { setFile(null); setResult(null); setError(""); if (input.current) input.current.value = ""; };
  async function check(f: File, save: boolean) {
    setBusy(true);
    setError("");
    try {
      setResult(await send<Result>(`/imports/${kind}?save=${save}`, f));
      if (save) reload();
    } catch (e) { setResult(null); setError((e as Error).message); }
    setBusy(false);
  }
  const good = result ? result.added + result.changed : 0;
  return (
    <>
      <h1>Load records</h1>
      <p className="under">Export these from Tally or your ERP as Excel or CSV. You see what will change before anything is saved. An invoice clears by itself only if different people loaded its order and its receipt.</p>
      <div className="tabs" role="group" aria-label="What to load">
        {kinds.map((k) => <button key={k} aria-pressed={kind === k} onClick={() => { setKind(k); clear(); }}>{KINDS[k][0]}</button>)}
      </div>
      <div className="panel">
        <p>{KINDS[kind][1]}</p>
        {data && <p className="quiet">Columns: {data.columns[kind].map((c) => c.required ? c.label : `${c.label} (optional)`).join(", ")}. Common ERP headings also work. <a href={`/api/imports/${kind}/template`}>Download a template</a></p>}
        <input ref={input} id="records" type="file" accept=".xlsx,.csv" className="hidden" tabIndex={-1} aria-hidden="true"
          onChange={(e) => { const f = e.target.files?.[0]; if (f) { setFile(f); check(f, false); } }} />
        {!result?.saved && <button className={result ? "" : "primary"} disabled={busy} onClick={() => input.current?.click()}>{busy ? "Checking…" : result ? "Choose another file" : "Choose a file"}</button>}
        {error && <p className="error spaced" role="alert">{error}</p>}
        {result && file && (
          <div role="status" className="spaced">
            <h2>{result.saved ? `${file.name} is loaded` : `Nothing is saved yet: ${file.name}`}</h2>
            <p>{plural(result.added, "new row")}, {result.changed} changed, {result.same} already loaded, {result.rejected_count} rejected.
              {result.saved && kind === "suppliers" && result.added > 0 && " A second person has to confirm new suppliers on their home page before anything can be paid to them."}
              {result.saved && result.rechecked > 0 && ` ${plural(result.rechecked, "waiting invoice")} being checked again with the new records.`}</p>
            {result.rejected.length > 0 && (
              <div className="scroll short" tabIndex={0} role="region" aria-label="Rejected rows"><table className="ledger">
                <thead><tr><th className="n">Row</th><th>Why it was rejected</th></tr></thead>
                <tbody>{result.rejected.map((r) => <tr key={r.row}><td className="n">{r.row}</td><td>{r.reason}</td></tr>)}</tbody>
              </table></div>
            )}
            {!result.saved && <div className="row"><button className="primary" disabled={busy || !good} onClick={() => check(file, true)}>{good ? `Load ${plural(good, "row")}` : "No new rows to load"}</button></div>}
            {result.saved && <div className="row"><button onClick={clear}>Load another file</button></div>}
          </div>
        )}
      </div>
      <h2 className="gap">Loaded before</h2>
      {failed && <p className="error" role="alert">{failed}</p>}
      {data?.items.length === 0 && <p className="empty">Files you load are listed here.</p>}
      {!!data?.items.length && (
        <div className="scroll"><table className="ledger cards">
          <thead><tr><th>File</th><th>Loaded</th><th className="n">New</th><th className="n">Changed</th><th className="n">Rejected</th></tr></thead>
          <tbody>{data.items.map((m) => (
            <tr key={m.id}><td>{KINDS[m.kind][0]}<small>{m.filename}</small></td><td data-label="Loaded">{when(m.at)}<small>{m.person}</small></td>
              <td className="n" data-label="New">{m.added}</td><td className="n" data-label="Changed">{m.changed}</td><td className="n" data-label="Rejected">{m.rejected.length}</td></tr>
          ))}</tbody>
        </table></div>
      )}
    </>
  );
}
