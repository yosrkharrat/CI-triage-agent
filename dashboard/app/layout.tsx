import type { Metadata } from "next";
import localFont from "next/font/local";
import Link from "next/link";

import { Wordmark } from "@/components/logo";
import { DEMO } from "@/lib/demo";
import "./globals.css";

// Instrument Serif sets the headlines, as an engraved print would; Departure
// Mono, a pixel face, the name and the labels; Geist everything else; and
// JetBrains Mono the logs.
//
// The fonts are checked in (app/fonts/, Latin subset, SIL OFL) rather than
// loaded with next/font/google, which downloads them on every build. On
// 2026-12-10 GitHub's runners twice failed to fetch JetBrains Mono, and the
// whole build failed with them, for a change that touched no dashboard code.
const geist = localFont({
  variable: "--font-geist",
  src: [{ path: "./fonts/geist-variable-latin.woff2", weight: "400 600" }],
});
const serif = localFont({
  variable: "--font-instrument-serif",
  src: [
    { path: "./fonts/instrument-serif-400-latin.woff2", weight: "400", style: "normal" },
    { path: "./fonts/instrument-serif-400-italic-latin.woff2", weight: "400", style: "italic" },
  ],
});
const pixel = localFont({
  variable: "--font-departure-mono",
  src: [{ path: "./fonts/departure-mono-400.woff2", weight: "400" }],
});
const mono = localFont({
  variable: "--font-jetbrains-mono",
  src: [
    { path: "./fonts/jetbrains-mono-400-latin.woff2", weight: "400" },
    { path: "./fonts/jetbrains-mono-500-latin.woff2", weight: "500" },
  ],
});

export const metadata: Metadata = {
  title: "kintsugi: every red build, mended in gold",
  description:
    "Kintsugi diagnoses failed GitHub Actions runs, proves the cause with the log lines it checks, and proposes the fix.",
};

const REPO = "https://github.com/yosrkharrat/CI-triage-agent";

export default function RootLayout({ children }: LayoutProps<"/">) {
  return (
    <html lang="en" className={`${geist.variable} ${serif.variable} ${pixel.variable} ${mono.variable} antialiased`}>
      <body className="min-h-screen font-sans text-[15px]">
        <header className="border-b border-line">
          <nav className="mx-auto flex max-w-6xl items-center gap-6 px-4 py-3.5 text-sm">
            <Link href="/" aria-label="kintsugi, home" className="mr-2">
              <Wordmark />
            </Link>
            {DEMO ? (
              <>
                <Link href="/runs" className="label text-[13px] text-muted hover:text-fg">
                  Fix chains
                </Link>
                <Link href="/#install" className="label text-[13px] text-muted hover:text-fg">
                  Install
                </Link>
                <a href={REPO} className="label text-[13px] text-muted hover:text-fg" target="_blank" rel="noreferrer">
                  Source
                </a>
                <span className="label ml-auto hidden items-center gap-2 rounded-sm border border-line px-2.5 py-1 text-[11px] text-muted sm:inline-flex">
                  <span className="size-1.5 rounded-full bg-warn" />
                  Recorded runs · no live model
                </span>
              </>
            ) : (
              <>
                <Link href="/" className="label text-[13px] text-muted hover:text-fg">
                  Your CI
                </Link>
                <Link href="/lab" className="label text-[13px] text-muted hover:text-fg">
                  Accuracy lab
                </Link>
              </>
            )}
          </nav>
        </header>
        <main className="mx-auto max-w-6xl px-4 py-10">{children}</main>
      </body>
    </html>
  );
}
