"use client";

import { useApi } from "@/lib/api";
import { Shell } from "../shell";

type Score = { n: number; "hit@1": number; "hit@3": number; mrr: number };
type Data = {
  now: string;
  report: null | {
    at: string; reader: string; cost_usd: string | null;
    pipeline: {
      invoices: number; field_accuracy: number;
      false_clears: { count: number; of: number; upper_95: number }; needless_reviews: { count: number; of: number };
      by_layout: Record<string, { documents: number; read: number; fields_right: number; fields: number }>;
    };
    search: { test: Record<string, Score>; cut_off: { in_use: { test: Record<string, number> } } };
  };
  calls: { provider: string; model: string; purpose: string; calls: number; failed: number; cost: string | null; p50_ms: number; p95_ms: number }[];
};
const pct = (v: number) => `${Math.round(v * 100)}%`;
const LAYOUT: Record<string, string> = {
  table: "Standard table", compact: "No item codes", wrapped: "Wrapped descriptions", scan: "Scanned image",
};

export default function Quality() {
  const { data, error } = useApi<Data>("/quality");
  const r = data?.report;
  return (
    <Shell title="Accuracy">
      <h1>Accuracy</h1>
      {error && <p className="error" role="alert">{error}</p>}
      {!data && !error && <p className="quiet">Loading results…</p>}
      {data && !r && <p className="empty">No test results yet. Run <code>uv run python -m evals.run</code> in the api folder.</p>}
      {r && (
        <div className="prose">
          <p className="lead">
            Of {r.pipeline.false_clears.of} readable test invoices with a known problem, {r.pipeline.false_clears.count === 0 ? "none were" : <mark>{r.pipeline.false_clears.count} were</mark>} cleared by mistake.
          </p>
          <p>
            With a sample this size the real rate could still be as high as {pct(r.pipeline.false_clears.upper_95)}.
            Of {r.pipeline.needless_reviews.of} correct invoices, {r.pipeline.needless_reviews.count} went to a person anyway.
          </p>
          <p className="quiet">
            {r.pipeline.invoices} made-up invoices, read by {r.reader === "rules" ? "fixed rules written for these layouts" : r.reader}, scored {new Date(r.at).toLocaleDateString("en-IN", { dateStyle: "medium" })}.
            {r.reader === "rules" && " This confirms the checks work. It does not predict results on real suppliers' invoices."}
          </p>
          {data!.now !== r.reader && <p><strong>This system now reads with {data!.now === "rules" ? "fixed rules" : data!.now}, which is not what was scored here.</strong></p>}
          <p>Scans are included, and they always go to a person.</p>
          <p>These are test invoices, not yours. Before you rely on Milaan, run it beside your current process on a few hundred of your own invoices and compare.</p>
          <h2>Reading invoices</h2>
          <div className="scroll"><table className="ledger">
            <thead><tr><th>Layout</th><th className="n">Documents</th><th className="n">Read</th><th className="n">Values correct</th></tr></thead>
            <tbody>{Object.entries(r.pipeline.by_layout).map(([k, v]) => (
              <tr key={k}><td>{LAYOUT[k] ?? k}</td><td className="n">{v.documents}</td><td className="n">{v.read}</td><td className="n">{pct(v.fields_right / v.fields)}</td></tr>
            ))}</tbody>
          </table></div>
          <details className="gap"><summary>Details for your IT team</summary>
          <h2>Finding the right clause</h2>
          <p>How often the correct agreement or policy clause came back. The better methods are too close to separate on this few questions, so the simplest is in use: vector search, with a cut-off that returns nothing rather than a poor match.</p>
          <div className="scroll"><table className="ledger">
            <thead><tr><th>Method</th><th className="n">First result</th><th className="n">Top three</th></tr></thead>
            <tbody>{Object.entries(r.search.test).map(([k, v]) => (
              <tr key={k}><td>{k === "in use" ? <>Vector with cut-off<small>In use</small></> : k[0]!.toUpperCase() + k.slice(1)}</td><td className="n">{pct(v["hit@1"])}</td><td className="n">{pct(v["hit@3"])}</td></tr>
            ))}</tbody>
          </table></div>
          <p className="quiet">{Object.values(r.search.test)[0]?.n} questions. A difference of one question is about 4 points.</p>
          <Models calls={data!.calls} />
          </details>
        </div>
      )}
    </Shell>
  );
}

function Models({ calls }: { calls: Data["calls"] }) {
  return (
    <>
          <h2>Model use</h2>
          {calls.length === 0 ? <p>No model has been called. Add a key to have invoices read and explained by one.</p> : (
            <div className="scroll"><table className="ledger">
              <thead><tr><th>Model</th><th className="n">Calls</th><th className="n">Failed</th><th className="n">Typical time</th><th className="n">Slowest 5%</th><th className="n">Cost</th></tr></thead>
              <tbody>{calls.map((c) => (
                <tr key={c.model + c.purpose}><td>{c.model}<small>{c.purpose === "extract" ? "Reading" : "Explaining"}</small></td>
                  <td className="n">{c.calls}</td><td className="n">{c.failed}</td><td className="n">{(c.p50_ms / 1000).toFixed(1)} s</td>
                  <td className="n">{(c.p95_ms / 1000).toFixed(1)} s</td><td className="n">{c.cost ? `$${Number(c.cost).toFixed(3)}` : "Not known"}</td></tr>
              ))}</tbody>
            </table></div>
          )}
    </>
  );
}
