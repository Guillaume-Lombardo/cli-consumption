import type { Metadata } from "next";
import type { ReactNode } from "react";

import "./globals.css";

export const metadata: Metadata = {
  title: "CLI Consumption",
  description: "Private, metadata-only analytics for AI coding CLIs.",
};

// Apply a stored theme before the first paint, on every page including sign-in.
// Without a stored choice the stylesheet follows prefers-color-scheme.
const THEME_SCRIPT = `try{var t=localStorage.getItem("cli-consumption-theme");if(t==="light"||t==="dark")document.documentElement.dataset.theme=t}catch(e){}`;

export default function RootLayout({ children }: Readonly<{ children: ReactNode }>) {
  return (
    <html lang="en" suppressHydrationWarning>
      <head>
        {/* biome-ignore lint/security/noDangerouslySetInnerHtml: constant theme bootstrap with no interpolated input. */}
        <script dangerouslySetInnerHTML={{ __html: THEME_SCRIPT }} />
      </head>
      <body>{children}</body>
    </html>
  );
}
