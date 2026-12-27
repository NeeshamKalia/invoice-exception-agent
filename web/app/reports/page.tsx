"use client";

import { useState } from "react";
import { plural, post, rupees, useApi, when } from "@/lib/api";
import { Shell } from "../shell";

type Exports = { ready: { n: number; total: string }; items: { id: number; at: string; person: string; n: number; total: string }[] };
const iso = (d: Date) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;

export default function Page() {
  return <Shell title="Tally and audit"><Reports /></Shell>;
}

function Reports() {
  const { data, error: failed, reload } = useApi<Exports>("/exports");
  const { data: chain } = useApi<{ entries: number; broken: number; seal: string }>("/integrity");
  const now = new Date();
  const [start, setStart] = useState(iso(new Date(now.getFullYear(), Math.floor(now.getMonth() / 3) * 3, 1)));
  const [end, setEnd] = useState(iso(now));
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  async function create() {
    setBusy(true);
    setError("");
    try {
      const { id } = await post<{ id: number }>("/exports", {});
      window.location.assign(`/api/exports/${id}/file`);
    } catch (e) { setError((e as Error).message); }
    setBusy(false);
    reload();
  }
  return (
    <>
      <h1>Tally and audit</h1>
      <div className="columns">
        <section>
          <h2>Export for Tally</h2>
          {failed && <p className="error" role="alert">{failed}</p>}
          {data && <>
            <p>{data.ready.n ? <>{plural(data.ready.n, "invoice")} worth {rupees(data.ready.total)} {data.ready.n === 1 ? "is" : "are"} cleared or approved and ready. Each invoice goes into one file only.</> : "Every cleared and approved invoice has been exported."}</p>
            <button className="primary" disabled={busy || !data.ready.n} onClick={create}>{busy ? "Creating…" : "Create Excel file"}</button>
            {error && <p className="error" role="alert">{error}</p>}
            <p className="quiet spaced">In TallyPrime, import the file as purchase vouchers and match its columns once. Try it on a test company first.</p>
            {data.items.length > 0 && (
              <div className="scroll"><table className="ledger cards">
                <thead><tr><th>Created</th><th className="n">Invoices</th><th className="n">Value</th><th>File</th></tr></thead>
                <tbody>{data.items.map((x) => <tr key={x.id}><td>{when(x.at)}<small>{x.person}</small></td><td className="n" data-label="Invoices">{x.n}</td><td className="n" data-label="Value">{rupees(x.total)}</td><td><a href={`/api/exports/${x.id}/file`} aria-label={`Download export ${x.id}`}>Download</a></td></tr>)}</tbody>
              </table></div>
            )}
          </>}
        </section>
        <section>
          <h2>Register for your auditor</h2>
          <p>An Excel file of every invoice uploaded in a period: the problems found, the decision, who made it, when and why. Invoices approved despite a problem are marked.</p>
          <form className="row" action="/api/register">
            <label>From<input type="date" name="start" value={start} max={end} required onChange={(e) => setStart(e.target.value)} /></label>
            <label>To<input type="date" name="end" value={end} min={start} required onChange={(e) => setEnd(e.target.value)} /></label>
            <button className="primary">Download register</button>
          </form>
          <h2 className="gap">Check the log</h2>
          {chain && (chain.broken === 0
            ? <p className="good">No changes found. All {chain.entries.toLocaleString("en-IN")} entries match their seals.</p>
            : <p className="error">Something was changed. {plural(chain.broken, "entry", "entries")} no longer match. Tell your auditor and your IT team.</p>)}
          <p>Every entry is sealed together with the one before it, so changing an old entry breaks the seals after it. This compares the log with itself. To be sure nobody rebuilt it, compare a register you downloaded earlier: its entries and seals must be the same in a new one.</p>
        </section>
      </div>
    </>
  );
}
