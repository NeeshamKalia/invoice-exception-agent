"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useEffect } from "react";
import { post, useApi, type Role, type User } from "@/lib/api";

const ALL: Role[] = ["clerk", "approver", "admin"];
const SENIOR: Role[] = ["approver", "admin"];
const PAGES: [string, string, Role[]][] = [
  ["/", "Home", ALL], ["/invoices", "Invoices", ALL], ["/suppliers", "Suppliers", ALL],
  ["/records", "Load records", SENIOR], ["/reports", "Tally and audit", SENIOR], ["/settings", "Settings", SENIOR],
  ["/quality", "Accuracy", ALL],
];
const ROLE: Record<Role, string> = { clerk: "Clerk", approver: "Approver", admin: "Administrator" };

export function Shell({ title, children }: { title: string; children: React.ReactNode | ((user: User) => React.ReactNode) }) {
  const path = usePathname();
  const { data: user, error } = useApi<User>("/me");
  const mustChange = !!user?.must_change_password && path !== "/account";
  useEffect(() => { document.title = `${title} | Milaan`; }, [title]);
  useEffect(() => { if (mustChange) window.location.assign("/account"); }, [mustChange]);
  useEffect(() => { document.querySelector(".spine [aria-current]")?.scrollIntoView({ block: "nearest", inline: "center" }); }, [path, user]);
  const signOut = async () => { await post("/logout", {}); window.location.assign("/login"); };
  const here = (href: string) => (href === "/" ? path === "/" : path === href || (href === "/invoices" && path.startsWith("/invoice/")));
  return (
    <div className="shell">
      <a className="skip" href="#main">Skip to content</a>
      <header className="spine">
        <Link href="/" className="wordmark">Milaan</Link>
        {user && !user.must_change_password && (
          <nav aria-label="Main">
            {PAGES.filter(([, , roles]) => roles.includes(user.role)).map(([href, label]) => (
              <Link key={href} href={href} aria-current={here(href) ? "page" : undefined}>{label}</Link>
            ))}
          </nav>
        )}
        {user && (
          <div className="who">
            <Link href="/account">{user.name}<small>{ROLE[user.role]}</small></Link>
            <button className="plain" onClick={signOut}>Sign out</button>
          </div>
        )}
      </header>
      <main id="main">
        {error && <p className="error" role="alert">{error}</p>}
        {user && !mustChange && (typeof children === "function" ? children(user) : children)}
      </main>
    </div>
  );
}
