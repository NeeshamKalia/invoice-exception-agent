"use client";

import { useState } from "react";
import { post, rupees, type User } from "@/lib/api";
import { Shell } from "../shell";

export default function Page() {
  return <Shell title="Your account">{(user) => <Account user={user} />}</Shell>;
}

function Account({ user }: { user: User }) {
  const [error, setError] = useState("");
  const [saved, setSaved] = useState(false);
  async function save(form: HTMLFormElement) {
    const f = new FormData(form);
    setError("");
    setSaved(false);
    if (f.get("new") !== f.get("again")) { setError("The two new passwords are different."); return; }
    try {
      await post("/password", { current: f.get("current"), new: f.get("new") });
      if (user.must_change_password) { window.location.assign("/"); return; }
      form.reset();
      setSaved(true);
    } catch (e) {
      const text = (e as Error).message;
      setError(text === "Email or password is wrong." ? "Your current password is wrong." : text);
    }
  }
  return (
    <div className="prose">
      <h1>{user.must_change_password ? "Choose your own password" : user.name}</h1>
      {user.must_change_password ? <p className="under">You signed in with a temporary password that someone else has seen.</p> : (
        <dl className="facts">
          <div><dt>Email</dt><dd>{user.email}</dd></div>
          {user.role === "approver" && <div><dt>You can approve up to</dt><dd>{user.approval_limit === null ? "Any amount" : rupees(user.approval_limit)}</dd></div>}
        </dl>
      )}
      <section>
        {!user.must_change_password && <h2>Change password</h2>}
        <form className="narrow" onSubmit={(e) => { e.preventDefault(); save(e.currentTarget); }}>
          <label>{user.must_change_password ? "Temporary password" : "Current password"}<input type="password" name="current" autoComplete="current-password" required /></label>
          <label>New password<input type="password" name="new" autoComplete="new-password" minLength={12} maxLength={200} required aria-describedby="hint" /></label>
          <p className="quiet" id="hint">At least 12 characters. A few unrelated words work well.</p>
          <label>New password again<input type="password" name="again" autoComplete="new-password" required /></label>
          {error && <p className="error" role="alert">{error}</p>}
          {saved && <p className="good" role="status">Password changed. Your other devices are signed out.</p>}
          <button className="primary">Change password</button>
        </form>
      </section>
    </div>
  );
}
