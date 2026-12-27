"use client";

import { useState } from "react";
import { post, useApi } from "@/lib/api";

const DEMO = [["approver", "Approver"], ["clerk", "Clerk"], ["admin", "Administrator"]];

export default function Login() {
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const { data } = useApi<{ demo: boolean }>("/health");
  async function submit(email: unknown, password: unknown) {
    setBusy(true);
    setError("");
    try {
      await post("/login", { email, password });
      window.location.assign("/");
    } catch (e) {
      setError((e as Error).message);
      setBusy(false);
    }
  }
  return (
    <main className="login">
      <div className="cover">
        <p className="wordmark">Milaan</p>
        <p>Every invoice, checked against what you ordered and what arrived.</p>
      </div>
      <form onSubmit={(e) => { e.preventDefault(); const f = new FormData(e.currentTarget); submit(f.get("email"), f.get("password")); }}>
        <h1>Sign in</h1>
        <label>Email<input name="email" type="email" autoComplete="username" required autoFocus /></label>
        <label>Password<input name="password" type="password" autoComplete="current-password" required /></label>
        {error && <p className="error" role="alert">{error}</p>}
        <button className="primary" disabled={busy}>{busy ? "Signing in…" : "Sign in"}</button>
        {data?.demo && (
          <div className="demo">
            <p>This is a demo with made-up invoices. Look around as:</p>
            <div className="row">{DEMO.map(([who, label]) => (
              <button key={who} type="button" disabled={busy} onClick={() => submit(`${who}@example.com`, "demo-only-password")}>{label}</button>
            ))}</div>
          </div>
        )}
        <p className="quiet">Forgotten your password? Ask your administrator to reset it.</p>
      </form>
    </main>
  );
}
