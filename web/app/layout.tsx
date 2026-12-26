import type { Metadata } from "next";
import { Anek_Latin } from "next/font/google";
import "./globals.css";

const anek = Anek_Latin({ subsets: ["latin", "latin-ext"], axes: ["wdth"], variable: "--anek" });

export const metadata: Metadata = { title: "Milaan", description: "Checks supplier invoices against orders and receipts." };

export default function Layout({ children }: { children: React.ReactNode }) {
  return <html lang="en-IN" className={anek.variable}><body>{children}</body></html>;
}
