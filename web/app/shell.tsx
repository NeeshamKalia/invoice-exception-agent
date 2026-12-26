"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { post, useApi, type User } from "@/lib/api";

export function Shell({ children }: { children: React.ReactNode }) {
  const path = usePathname();
  const { data: user } = useApi<User>("/me");
  const signOut = async () => { await post("/logout", {}); window.location.assign("/login"); };
  return (
    <div className="shell">
      <a className="skip" href="#main">Skip to content</a>
      <header className="spine">
        <Link href="/" className="wordmark">Milaan</Link>
        <nav aria-label="Main">
          <Link href="/" aria-current={path === "/" || path.startsWith("/invoice") ? "page" : undefined}>Invoices</Link>
          <Link href="/quality" aria-current={path === "/quality" ? "page" : undefined}>Quality</Link>
        </nav>
        {user && (
          <div className="who">
            <span>{user.name}, {user.role}</span>
            <button className="plain" onClick={signOut}>Sign out</button>
          </div>
        )}
      </header>
      <main id="main">{children}</main>
    </div>
  );
}
