"use client";

import { useState } from "react";
import { post } from "@/lib/api";

const demo = process.env.NODE_ENV === "development";

export default function Login() {
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  async function submit(form: FormData) {
    setBusy(true);
    setError("");
    try {
      await post("/login", { email: form.get("email"), password: form.get("password") });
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
      <form onSubmit={(e) => { e.preventDefault(); submit(new FormData(e.currentTarget)); }}>
        <h1>Sign in</h1>
        <label>Email<input name="email" type="email" autoComplete="username" required autoFocus /></label>
        <label>Password<input name="password" type="password" autoComplete="current-password" required /></label>
        {error && <p className="error" role="alert">{error}</p>}
        <button className="primary" disabled={busy}>{busy ? "Signing in…" : "Sign in"}</button>
        {demo && (
          <p className="quiet">Demo accounts: clerk@example.com uploads, approver@example.com decides. Both use the password demo-only-password.</p>
        )}
      </form>
    </main>
  );
}
