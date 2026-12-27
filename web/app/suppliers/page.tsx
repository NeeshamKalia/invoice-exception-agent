"use client";

import Link from "next/link";
import { useState } from "react";
import { post, useApi, when, type User } from "@/lib/api";
import { Shell } from "../shell";

type Supplier = {
  id: string; name: string; gstin: string; account: string; ifsc: string; phone: string | null; phone_changed_at: string | null;
  confirmed: boolean; bank_change: "open" | "confirmed" | null; change_invoice: number | null; invoices: number; waiting: number;
};

export default function Page() {
  return <Shell title="Suppliers">{(user) => <Suppliers user={user} />}</Shell>;
}

function Suppliers({ user }: { user: User }) {
  const { data, error, reload } = useApi<{ items: Supplier[] }>("/suppliers");
  const [q, setQ] = useState("");
  const [edit, setEdit] = useState<string | null>(null);
  const [asked, setAsked] = useState(false);
  const shown = data?.items.filter((s) => `${s.name} ${s.gstin}`.toLowerCase().includes(q.trim().toLowerCase())) ?? [];
  return (
    <>
      <div className="head"><h1>Suppliers</h1>{user.role === "admin" && <Link href="/records" className="button">Add suppliers from a file</Link>}</div>
      <p>Bank details change only after someone phones the number here and a second person confirms. Start that from the invoice that shows the new details.</p>
      {error && <p className="error" role="alert">{error}</p>}
      {asked && <p className="good" role="status">The new number is used once an approver or another administrator confirms it on their home page.</p>}
      {!data && !error && <p className="quiet">Loading suppliers…</p>}
      {data && <div className="tools"><label className="search">Search<input type="search" value={q} onChange={(e) => setQ(e.target.value)} placeholder="Name or GSTIN" /></label></div>}
      {data && shown.length === 0 && <p className="empty">{data.items.length ? "No supplier matches." : "No suppliers yet. An administrator can add them from a file."}</p>}
      {shown.length > 0 && (
        <div className="scroll"><table className="ledger cards">
          <thead><tr><th>Supplier</th><th>Bank account</th><th>Phone for checks</th><th className="n">Invoices</th><th className="n">Waiting</th></tr></thead>
          <tbody>{shown.map((s) => (
            <tr key={s.id}>
              <td><strong>{s.name}</strong><small>{s.gstin}</small>{!s.confirmed && <Link href="/">New, waiting for a second person</Link>}</td>
              <td data-label="Bank account">{s.account}<small>{s.ifsc}</small>
                {s.bank_change && <Link href={`/invoice/${s.change_invoice}`}>{s.bank_change === "open" ? "Change waiting for a call" : "Change waiting for a second person"}</Link>}</td>
              <td data-label="Phone for checks">{edit === s.id ? <Phone s={s} done={(saved) => { setEdit(null); setAsked(!!saved); reload(); }} /> : <>
                {s.phone ?? "None on record"}
                {s.phone_changed_at && <small>Changed {when(s.phone_changed_at)}</small>}
                {user.role === "admin" && <button className="link" onClick={() => setEdit(s.id)} aria-label={`Change phone for ${s.name}`}>Change</button>}
              </>}</td>
              <td className="n" data-label="Invoices"><Link href={`/invoices?q=${encodeURIComponent(s.name)}`} aria-label={`${s.invoices} invoices from ${s.name}`}>{s.invoices}</Link></td>
              <td className="n" data-label="Waiting">{s.waiting}</td>
            </tr>
          ))}</tbody>
        </table></div>
      )}
    </>
  );
}

function Phone({ s, done }: { s: Supplier; done: (saved?: boolean) => void }) {
  const [phone, setPhone] = useState(s.phone ?? "");
  const [error, setError] = useState("");
  return (
    <form className="inline" onSubmit={(e) => { e.preventDefault(); post(`/suppliers/${s.id}/phone`, { phone }).then(() => done(true), () => setError("Enter 8 to 20 digits. Spaces and + are fine.")); }}>
      <label className="sr" htmlFor="phone">Phone for {s.name}</label>
      <input id="phone" type="tel" value={phone} onChange={(e) => setPhone(e.target.value)} autoFocus />
      <button className="primary">Ask to change</button><button type="button" onClick={() => done()}>Cancel</button>
      {error && <p className="error" role="alert">{error}</p>}
      <p className="quiet">Confirm the number from a contract or a past order, never from an invoice. A second person has to confirm it.</p>
    </form>
  );
}
