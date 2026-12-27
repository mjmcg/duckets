import type { ComponentProps, ReactNode } from "react";

// A page's heading, and the line under it that says what it's for.
export function PageHeading({ title, children }: { title: string; children: ReactNode }) {
  return (
    <div className="mb-3.5">
      <h2 className="text-heading font-semibold">{title}</h2>
      <p className="mt-0.5 max-w-[62ch] text-pretty text-ink-muted wrap-anywhere">{children}</p>
    </div>
  );
}

export function Card({ className = "", ...section }: ComponentProps<"section">) {
  return (
    <section
      {...section}
      className={`rounded-card border border-line bg-card px-3.5 py-3 shadow-card ${className}`}
    />
  );
}
