"use client";

import { useState } from "react";
import { post, when, type Detail } from "@/lib/api";

/** Phone the supplier on the number we already had, then a second person confirms. */
export function BankCheck({ d, reload }: { d: Detail; reload: () => void }) {
  const [person, setPerson] = useState("");
  const [note, setNote] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const b = d.bank_change;
  const run = async (path: string, body: unknown) => {
    setBusy(true);
    setError("");
    try { await post(path, body); } catch (e) { setError((e as Error).message); }
    setBusy(false);
    reload();
  };
  const call = (confirmed: boolean) => {
    if (person.trim().length < 2) { setError("Write the name of the person you spoke to."); document.getElementById("person")?.focus(); return; }
    run(`/bank-changes/${b!.id}/call`, { person, note, confirmed });
  };
  const open = b?.status === "open" || b?.status === "confirmed";
  const step = !open ? 0 : b!.status === "open" ? 1 : 2;
  return (
    <section className="bank" aria-label="Bank details check">
      <h2>Check the new bank details</h2>
      {b?.status === "rejected" && b.invoice_id === d.id && (
        <p className="error">{b.person ? `${b.person} at the supplier did not confirm this account` : "The new account was rejected"}{b.closed_at && ` on ${when(b.closed_at)}`}. Reject this invoice and tell the finance controller.</p>
      )}
      {open && b!.invoice_id !== d.id && <p>This check was started from <a href={`/invoice/${b!.invoice_id}`}>another invoice</a> from {b!.vendor}.</p>}
      {open && (
        <div className="scroll"><table className="ledger">
          <thead><tr><th /><th>Account number</th><th>IFSC</th></tr></thead>
          <tbody>
            <tr><td>Our records</td><td>{b!.old_account}</td><td>{b!.old_ifsc}</td></tr>
            <tr><td>New</td><td>{b!.bank_account === b!.old_account ? b!.bank_account : <mark>{b!.bank_account}</mark>}</td><td>{b!.ifsc === b!.old_ifsc ? b!.ifsc : <mark>{b!.ifsc}</mark>}</td></tr>
          </tbody>
        </table></div>
      )}
      <ol className="steps">
        <li className={step > 0 ? "done" : undefined}>
          <h3>Start the check</h3>
          {step === 0 && (d.vendor
            ? <><p>Approval stays locked for every {d.vendor} invoice with these details until this is finished.</p>
              <button className="primary" disabled={busy} onClick={() => run(`/invoices/${d.id}/bank-change`, {})}>Start the check</button></>
            : <p>This supplier is not on record, so there is no number to phone. Reject the invoice.</p>)}
        </li>
        <li className={step > 1 ? "done" : undefined}>
          <h3>Phone the supplier{step === 1 && b!.vendor_phone ? <> on <a href={`tel:${b!.vendor_phone.replace(/[^+\d]/g, "")}`}>{b!.vendor_phone}</a></> : ""}</h3>
          {step === 1 && !b!.vendor_phone && <p className="error">There is no phone number on record. An administrator can add one on the Suppliers page.</p>}
          {step === 1 && b!.phone_changed_at && <p className="error">This number was changed on {when(b!.phone_changed_at)}. If you did not expect that, check it against a contract or an old order first.</p>}
          {step === 1 && b!.can_call && <>
            <p>This number is from our records. Do not use a number from the invoice or an email. Ask them to read out the new account number.</p>
            <label>Person you spoke to<input id="person" value={person} maxLength={100} onChange={(e) => setPerson(e.target.value)} /></label>
            <label>What they said<input value={note} maxLength={500} onChange={(e) => setNote(e.target.value)} /></label>
            <div className="row">
              <button disabled={busy} onClick={() => call(true)}>They confirmed it</button>
              <button disabled={busy} onClick={() => call(false)}>They did not confirm it</button>
            </div>
          </>}
          {step === 2 && <p>{b!.caller} spoke to {b!.person} on {b!.phone}, {when(b!.called_at!)}.{b!.note && ` “${b!.note}”`}</p>}
        </li>
        <li>
          <h3>A second person confirms</h3>
          {step === 2 && (b!.can_close && !b!.is_caller ? <>
            <p>Compare the new account number with the document. Approving updates our records for {b!.vendor}.</p>
            <div className="row">
              <button className="primary" disabled={busy} onClick={() => run(`/bank-changes/${b!.id}/decision`, { approve: true })}>Approve new bank details</button>
              <button disabled={busy} onClick={() => run(`/bank-changes/${b!.id}/decision`, { approve: false })}>Reject them</button>
            </div>
          </> : <p>{b!.is_caller ? "You made the call, so another approver has to do this." : "An approver who did not make the call has to do this."}</p>)}
        </li>
      </ol>
      {error && <p className="error" role="alert">{error}</p>}
    </section>
  );
}
