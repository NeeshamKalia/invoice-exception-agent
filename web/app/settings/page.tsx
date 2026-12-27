"use client";

import { useState } from "react";
import { post, rupees, useApi, type Role, type User } from "@/lib/api";
import { Shell } from "../shell";

type Person = { id: number; email: string; name: string; role: Role; approval_limit: string | null; active: boolean; must_change_password: boolean };
type Answer = { waiting: boolean; password?: string | null; half?: string | null };
type Secret = { name: string; password?: string | null; half?: string | null };
const secretOf = (name: string, r?: Answer): Secret | null => (r?.password || r?.half ? { name, password: r.password, half: r.half } : null);
type Config = {
  rules: { price_tolerance_pct: string; auto_clear_limit: string }; buyer_gstin: string; storage: string; tracing: boolean;
  models: { name: string; model: string; free: boolean }[];
};
const ROLES: [Role, string, string][] = [
  ["clerk", "Clerk", "uploads invoices and phones suppliers"], ["approver", "Approver", "decides, loads records and exports"],
  ["admin", "Administrator", "manages people, suppliers and limits, but cannot approve invoices"],
];
const ASKED = "Nothing has changed yet. An approver or another administrator has to confirm this on their home page.";
const COMPANY: Record<string, string> = { gemini: "Google", claude: "Anthropic", anthropic: "Anthropic", openai: "OpenAI" };

export default function Page() {
  return <Shell title="Settings">{(user) => <Settings user={user} />}</Shell>;
}

function Settings({ user }: { user: User }) {
  const { data, error, reload } = useApi<Config>("/settings");
  return (
    <>
      <h1>Settings</h1>
      {error && <p className="error" role="alert">{error}</p>}
      {user.role === "admin" && <People me={user} />}
      {data && <Limits key={JSON.stringify(data.rules)} c={data} admin={user.role === "admin"} reload={reload} />}
      {data && (
        <section className="prose">
          <h2>Where your data goes</h2>
          {data.models.length === 0 ? <p>Invoices stay on this system. No AI service is switched on, so fixed rules read them and scans go to a person.</p> : <>
            <p>To read an invoice, the whole PDF is sent to <strong>{[...new Set(data.models.map((m) => COMPANY[m.name] ?? m.name))].join(", ")}</strong>, bank details included. The AI can explain problems. It cannot approve an invoice, change a record or pay anyone.</p>
            {data.models.some((m) => m.free) && <p className="error">A free AI plan is in use. The provider may use what you send to improve its products, so upload made-up invoices only.</p>}
          </>}
          <dl className="facts wide">
            <div><dt>Invoice files</dt><dd>{data.storage}</dd></div>
            <div><dt>Kept for</dt><dd>Until your IT team deletes them</dd></div>
            <div><dt>Activity traces to Langfuse</dt><dd>{data.tracing ? "On, with bank and tax numbers hidden" : "Off"}</dd></div>
            <div><dt>Our GSTIN</dt><dd>{data.buyer_gstin}</dd></div>
          </dl>
        </section>
      )}
    </>
  );
}

function Limits({ c, admin, reload }: { c: Config; admin: boolean; reload: () => void }) {
  const [pct, setPct] = useState(String(Number(c.rules.price_tolerance_pct)));
  const [max, setMax] = useState(String(Number(c.rules.auto_clear_limit)));
  const [note, setNote] = useState<[string, boolean] | null>(null);
  return (
    <section className="prose">
      <h2>Checking rules</h2>
      <p>An invoice clears by itself only when every check passes and its total is {rupees(c.rules.auto_clear_limit)} or less. Set this to 0 to have a person see every invoice. A rate may be up to {Number(c.rules.price_tolerance_pct)}% above the order.</p>
      {admin && (
        <form className="row" onSubmit={(e) => { e.preventDefault(); post("/settings", { price_tolerance_pct: pct, auto_clear_limit: max }).then((x) => { setNote([(x as { waiting: boolean }).waiting ? ASKED : "Saved. New invoices use these rules.", true]); reload(); }, (x: Error) => setNote([x.message, false])); }}>
          <label>Clears by itself up to (₹)<input type="number" min={0} max={1000000000} step="any" required value={max} onChange={(e) => setMax(e.target.value)} /></label>
          <label>Rate above order (%)<input type="number" min={0} max={20} step="any" required value={pct} onChange={(e) => setPct(e.target.value)} /></label>
          <button className="primary">Save rules</button>
        </form>
      )}
      {note && <p className={note[1] ? "good" : "error"} role="status">{note[0]}</p>}
    </section>
  );
}

function People({ me }: { me: User }) {
  const { data, error: failed, reload } = useApi<{ items: Person[] }>("/users");
  const [edit, setEdit] = useState<number | "new" | null>(null);
  const [secret, setSecret] = useState<Secret | null>(null);
  const [error, setError] = useState("");
  const [asked, setAsked] = useState(false);
  const reset = async (p: Person) => {
    setError("");
    try {
      const r = await post<Answer>(`/users/${p.id}/reset`, {});
      setAsked(r.waiting);
      setSecret(secretOf(p.name, r));
      reload();
    } catch (e) { setError((e as Error).message); }
  };
  return (
    <section>
      <div className="head"><h2>People</h2>{edit !== "new" && <button onClick={() => { setEdit("new"); setSecret(null); }}>Add a person</button>}</div>
      {(failed || error) && <p className="error" role="alert">{failed ?? error}</p>}
      {asked && <p className="good" role="status">{ASKED}</p>}
      {secret && (
        <div className="notice ok" role="status">
          {secret.password ? <p>Give {secret.name} this temporary password. It is shown only once, and they choose their own when they sign in.</p>
            : <p>This is the <strong>first half</strong> of a temporary password for {secret.name}. It is shown only once. Whoever confirms gets the second half. Each of you gives your half to {secret.name}, who types both with a dot between them, like first.second.</p>}
          <p><code>{secret.password ?? secret.half}</code></p>
          <button onClick={() => setSecret(null)}>Done</button>
        </div>
      )}
      {edit === "new" && <Form done={(name, r) => { setEdit(null); if (r) { setAsked(r.waiting); setSecret(secretOf(name, r)); reload(); } }} />}
      {data && (
        <div className="scroll"><table className="ledger cards">
          <thead><tr><th>Person</th><th>Role</th><th className="n">Can approve up to</th><th>Access</th><th><span className="sr">Actions</span></th></tr></thead>
          <tbody>{data.items.map((p) => edit === p.id ? (
            <tr key={p.id}><td colSpan={5}><Form p={p} done={(name, r) => { setEdit(null); setAsked(!!r?.waiting); setSecret(secretOf(name, r)); reload(); }} /></td></tr>
          ) : (
            <tr key={p.id}>
              <td><strong>{p.name}</strong><small>{p.email}</small></td>
              <td data-label="Role">{ROLES.find(([r]) => r === p.role)![1]}</td>
              <td className="n" data-label={p.role === "approver" ? "Can approve up to" : undefined}>{p.role !== "approver" ? "" : p.approval_limit === null ? "No limit" : rupees(p.approval_limit)}</td>
              <td data-label="Access">{!p.active ? "Switched off" : p.must_change_password ? "Has a temporary password" : "Active"}</td>
              <td className="n">{p.id === me.id ? "You" : <>
                <button className="link" onClick={() => setEdit(p.id)} aria-label={`Change ${p.name}`}>Change</button>{" "}
                {p.active && <button className="link" onClick={() => reset(p)} aria-label={`Reset password for ${p.name}`}>Reset password</button>}
              </>}</td>
            </tr>
          ))}</tbody>
        </table></div>
      )}
    </section>
  );
}

function Form({ p, done }: { p?: Person; done: (name: string, answer?: Answer) => void }) {
  const [role, setRole] = useState<Role>(p?.role ?? "clerk");
  const [error, setError] = useState("");
  async function save(f: FormData) {
    const limit = f.get("limit");
    const body = { role, approval_limit: role === "approver" && limit ? limit : null };
    try {
      const name = p?.name ?? String(f.get("name"));
      done(name, await post<Answer>(p ? `/users/${p.id}` : "/users", p ? { ...body, active: f.get("active") === "on" } : { ...body, name, email: f.get("email") }));
    } catch (e) { setError((e as Error).message); }
  }
  return (
    <form className="panel" onSubmit={(e) => { e.preventDefault(); save(new FormData(e.currentTarget)); }}>
      {p ? <h3>{p.name}</h3> : <div className="row">
        <label>Name<input name="name" required minLength={2} maxLength={80} autoFocus /></label>
        <label>Email<input name="email" type="email" required maxLength={200} /></label>
      </div>}
      <div className="row">
        <label>Role<select value={role} onChange={(e) => setRole(e.target.value as Role)}>{ROLES.map(([k, l]) => <option key={k} value={k}>{l}</option>)}</select></label>
        {role === "approver" && <label>Can approve up to (₹)<input name="limit" type="number" min={0} step="any" defaultValue={p?.approval_limit ?? ""} placeholder="No limit" /></label>}
        {p && <label className="check"><input type="checkbox" name="active" defaultChecked={p.active} /> Can sign in</label>}
      </div>
      <p className="quiet">{ROLES.find(([r]) => r === role)!.slice(1).join(": ")}.{role !== "clerk" && " A second person has to confirm this."}</p>
      {error && <p className="error" role="alert">{error}</p>}
      <div className="row"><button className="primary">{p ? "Save changes" : "Add person"}</button><button type="button" onClick={() => done("")}>Cancel</button></div>
    </form>
  );
}
