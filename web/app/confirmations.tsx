"use client";

import { useState } from "react";
import { post, useApi, when } from "@/lib/api";

type Request = { id: number; kind: string; summary: string; requested_at: string; requester: string; mine: boolean; about_me: boolean };

/** Changes one administrator must not make alone. The second person decides here. */
export function Confirmations() {
  const { data, reload } = useApi<{ items: Request[] }>("/confirmations");
  const [error, setError] = useState("");
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  async function answer(id: number, approve: boolean) {
    setBusy(true);
    setError("");
    try {
      const r = await post<{ password: string | null }>(`/confirmations/${id}`, { approve });
      setPassword(r.password ?? "");
    } catch (e) { setError((e as Error).message); }
    setBusy(false);
    reload();
  }
  if (!data?.items.length && !password) return null;
  return (
    <section>
      <h2>Needs a second person</h2>
      {error && <p className="error" role="alert">{error}</p>}
      {password && (
        <div className="notice ok" role="status">
          <p>Confirmed. Give this temporary password to that person yourself. It is shown only once.</p>
          <p><code>{password}</code></p>
          <button onClick={() => setPassword("")}>Done</button>
        </div>
      )}
      {!!data?.items.length && <ul className="tasks">
        {data.items.map((r) => (
          <li key={r.id}>
            <strong>{r.summary}</strong>
            <small>Asked by {r.mine ? "you" : r.requester}, {when(r.requested_at)}</small>
            {r.mine || r.about_me
              ? <p className="quiet">{r.mine ? "You asked for this, so another approver or administrator has to confirm it." : "This is about your account, so someone else has to confirm it."}</p>
              : <div className="row"><button disabled={busy} onClick={() => answer(r.id, true)}>Confirm</button><button disabled={busy} onClick={() => answer(r.id, false)}>Refuse</button></div>}
          </li>
        ))}
      </ul>}
    </section>
  );
}
