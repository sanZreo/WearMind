import type { ReactNode } from "react";

type PageKind = "wardrobe" | "history" | "settings" | "admin";

export function PageIntro({ kind, children }: { kind: PageKind; children: ReactNode }) {
  return (
    <header className={`wm-page-intro wm-intro-${kind}`}>
      <div className="wm-intro-art" aria-hidden="true" />
      <div className="wm-intro-copy">{children}</div>
    </header>
  );
}
