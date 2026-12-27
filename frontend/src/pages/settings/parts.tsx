import type { UseQueryResult } from "@tanstack/react-query";
import type { ComponentProps, ReactNode } from "react";
import { Button } from "../../components/ui/button";
import { ErrorMessage } from "../../components/ui/field";

// A page's heading, what's beside it, and the line under it that says what it's for.
export function PageHeading({
  title,
  beside,
  children,
}: {
  title: string;
  beside?: ReactNode;
  children: ReactNode;
}) {
  return (
    <div className="mb-3.5">
      <div className="flex items-center gap-3 max-tablet:flex-wrap">
        <h2 className="text-heading font-semibold">{title}</h2>
        {beside}
      </div>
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

// In place of what a read hasn't given yet: it never looks empty. `what` completes "Duckets can't
// read …".
export function Unread({ query, what }: { query: UseQueryResult; what: string }) {
  if (!query.isError && query.fetchStatus !== "paused") return <p>Loading…</p>;
  const reading = query.fetchStatus === "fetching";
  return (
    <div className="space-y-2">
      <ErrorMessage>Duckets can't read {what}.</ErrorMessage>
      <Button aria-disabled={reading} working={reading} onClick={() => void query.refetch()}>
        {reading ? "Trying again…" : "Try again"}
      </Button>
    </div>
  );
}

// What was just done, or what went wrong, with what can be done about it. The status is always
// drawn, so what it says is read out.
export function Said({
  text,
  errors = [],
  children,
}: {
  text?: string | null;
  errors?: string[];
  children?: ReactNode;
}) {
  const shown = Boolean(text || errors.length);
  return (
    <div
      className={
        shown
          ? "sticky bottom-3 mt-3 flex flex-wrap items-center justify-between gap-x-3 gap-y-1 rounded-control border border-info-line bg-info-subtle py-1.5 pr-2 pl-3.5 text-small shadow-popover"
          : ""
      }
    >
      <div className="min-w-0 flex-1 space-y-1">
        <p className="wrap-anywhere" role="status">
          {text}
        </p>
        {errors.map((words) => (
          <ErrorMessage key={words}>{words}</ErrorMessage>
        ))}
      </div>
      {shown ? children : null}
    </div>
  );
}
