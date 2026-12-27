"use client";

import { useCallback, useEffect, useState } from "react";

export type Finding = {
  code: string; title: string; detail: string; line: number | null;
  expected: string | null; actual: string | null; amount: string | null;
};
export type MatchLine = {
  line: number; description: string; sku: string | null; ordered: string | null; received: string | null;
  billed_before: string | null; invoiced: string; po_price: string | null; invoice_price: string;
};
export type Report = {
  summary: string; suggestion: "approve" | "ask_supplier" | "reject" | "review"; supplier_message: string | null;
  explanations: { finding: number; explanation: string; within_agreement: boolean; clause_ids: string[] }[];
  clauses: Record<string, { title: string; heading: string; body: string }>;
  warnings: string[]; engine: string; steps: { tool: string; input: Record<string, string> }[];
};
export type Status = "queued" | "processing" | "needs_review" | "cleared" | "approved" | "rejected";
export type Row = {
  id: number; status: Status; filename: string; invoice_number: string | null; po_number: string | null;
  vendor: string | null; total: string | null; at_stake: string | null; findings: string[]; created_at: string;
  priority: number; hold_reason: string | null;
};
export type BankChange = {
  id: number; status: "open" | "confirmed" | "approved" | "rejected"; invoice_id: number; vendor: string;
  bank_account: string; ifsc: string; old_account: string; old_ifsc: string; vendor_phone: string | null;
  phone: string | null; person: string | null; note: string | null; requester: string; caller: string | null; phone_changed_at: string | null;
  called_at: string | null; closer: string | null; closed_at: string | null;
  can_call: boolean; can_close: boolean; is_caller: boolean;
};
export type Detail = {
  version: string; first_approval: string | null; needs_two: boolean; priority: number; created_at: string; decided_at: string | null; export_id: number | null; vendor_phone: string | null;
  hold_reason: string | null; held_at: string | null; holder: string | null; bank_change: BankChange | null;
  in_gstr2b: "matches" | "missing" | "tax differs" | "not loaded"; blocked: string | null; approvers: string[]; can_retry: boolean;
  id: number; status: Status; filename: string; vendor: string | null; invoice_number: string | null;
  invoice_date: string | null; po_number: string | null; total: string | null; engine: string | null;
  uploader: string | null; decider: string | null; decision_note: string | null;
  data: { vendor_name: string; taxable: string; cgst: string; sgst: string; igst: string } | null;
  match: { findings: Finding[]; lines: MatchLine[] } | null; report: Report | null;
  history: { actor: string; action: string; at: string; detail: { note?: string } }[];
  usage: { calls: number; cost: string | null; ms: number | null };
  can_decide: boolean; can_approve: boolean;
};
export type Role = "clerk" | "approver" | "admin";
export type User = {
  id: number; name: string; email: string; role: Role; approval_limit: string | null; must_change_password: boolean; models: string[];
};

export class ApiError extends Error {
  constructor(message: string, readonly status: number) { super(message); }
}

export async function api<T>(path: string, init: RequestInit = {}): Promise<T> {
  let res: Response;
  try {
    res = await fetch(`/api${path}`, { ...init, headers: { "x-requested-with": "app", ...init.headers } });
  } catch {
    throw new ApiError("Could not reach the server. Check your connection and try again.", 0);
  }
  if (res.status === 401 && path !== "/login" && path !== "/password") window.location.assign("/login");
  if (!res.ok) {
    const body = await res.json().catch(() => null);
    throw new ApiError(typeof body?.detail === "string" ? body.detail : "Something went wrong on the server. Try again.", res.status);
  }
  return res.json();
}

export const send = <T,>(path: string, file: File) => {
  const body = new FormData();
  body.append("file", file);
  return api<T>(path, { method: "POST", body });
};

export const post = <T,>(path: string, body: unknown) =>
  api<T>(path, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body) });

/** Loads a path, and keeps reloading while `poll` says the data is still moving. */
export function useApi<T>(path: string, poll?: (data: T) => boolean) {
  const [state, setState] = useState<{ path: string; data?: T; error?: string }>({ path });
  const [tick, setTick] = useState(0);
  const reload = useCallback(() => setTick((n) => n + 1), []);
  useEffect(() => {
    let live = true;
    let timer: ReturnType<typeof setTimeout>;
    api<T>(path).then(
      (data) => {
        if (!live) return;
        setState({ path, data });
        if (poll?.(data)) timer = setTimeout(reload, 1500);
      },
      (e: Error) => live && setState((s) => ({ ...(s.path === path ? s : { path }), error: e.message })),
    );
    return () => { live = false; clearTimeout(timer); };
  }, [path, tick]); // eslint-disable-line react-hooks/exhaustive-deps
  return state.path === path ? { ...state, reload } : { path, data: undefined, error: undefined, reload };
}

const money = new Intl.NumberFormat("en-IN", { style: "currency", currency: "INR" });
export const rupees = (v: string | null | undefined) => (v == null ? "" : money.format(Number(v)));
export const qty = (v: string | null | undefined) => (v == null ? "" : Number(v).toLocaleString("en-IN"));
export const when = (v: string) =>
  new Date(v).toLocaleString("en-IN", { day: "numeric", month: "short", year: "numeric", hour: "numeric", minute: "2-digit" });
export const day = (v: string | null) =>
  v ? new Date(v).toLocaleDateString("en-IN", { day: "numeric", month: "short", year: "numeric" }) : "";

export const plural = (n: number, one: string, many = `${one}s`) => `${n.toLocaleString("en-IN")} ${n === 1 ? one : many}`;
export const waited = (v: string) => {
  const hours = (Date.now() - new Date(v).getTime()) / 36e5;
  return hours < 1 ? "Just now" : hours < 24 ? plural(Math.floor(hours), "hour") : plural(Math.floor(hours / 24), "day");
};
