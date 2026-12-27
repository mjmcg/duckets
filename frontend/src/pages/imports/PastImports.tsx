import { CircleAlert } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { Button } from "../../components/ui/button";
import { ErrorMessage } from "../../components/ui/field";
import { useHouseholdId } from "../../households/HouseholdContext";
import { formatDateTime } from "../../lib/format";
import {
  counted,
  listedImports,
  useHouseholdSettings,
  useImports,
  type ImportRun,
} from "./reads";

const shownFirst = 10;

function whatChanged({ added, changed, removed }: ImportRun): string {
  const parts = [
    [added, "added"],
    [changed, "changed"],
    [removed, "removed"],
  ] as const;
  return (
    parts
      .filter(([count]) => count > 0)
      .map(([count, word]) => counted(count, word, word))
      .join(", ") || "Nothing new"
  );
}

function warningsOf({ warnings, lots_skipped, lot_assignments_dropped }: ImportRun): string[] {
  const leftOut = (count: number, what: string) =>
    count > 0 ? [`${counted(count, what)} ${count === 1 ? "was" : "were"} left out.`] : [];
  return [
    ...warnings,
    ...leftOut(lots_skipped, "tax lot"),
    ...leftOut(lot_assignments_dropped, "tax lot choice"),
  ];
}

export function PastImports() {
  const householdId = useHouseholdId();
  const imports = useImports(householdId);
  const fileSet = useHouseholdSettings(householdId).data?.quicken_path_set;
  const [all, setAll] = useState(false);
  const [opened, setOpened] = useState<number | null>(null);
  const nextRef = useRef<HTMLLIElement>(null);
  const runs = imports.data?.imports ?? [];

  // "Show more" is gone, so the cursor goes to the first it showed.
  useEffect(() => {
    if (all) nextRef.current?.focus();
  }, [all]);

  return (
    <section
      aria-labelledby="past-imports"
      className="rounded-card border border-line bg-card p-5 shadow-card"
    >
      <h2 className="text-title font-semibold" id="past-imports">
        Past imports
      </h2>
      {imports.isPending ? <p className="mt-2 text-ink-muted">Loading…</p> : null}
      {imports.isError ? (
        <div className="mt-2 space-y-2">
          <ErrorMessage>Duckets can't read past imports.</ErrorMessage>
          <Button size="small" onClick={() => void imports.refetch()}>
            Try again
          </Button>
        </div>
      ) : null}
      {imports.isSuccess && runs.length === 0 ? (
        <div className="mt-2 text-ink-muted">
          <p>Nothing yet.</p>
          {fileSet ? <p>To read Quicken, use Sync at the top of the page.</p> : null}
        </div>
      ) : null}
      {runs.length > 0 ? (
        <ul className="mt-2 divide-y divide-line">
          {(all ? runs : runs.slice(0, shownFirst)).map((run, index) => {
            const when = formatDateTime(run.started_at);
            const warnings = warningsOf(run);
            const label = counted(warnings.length, "warning");
            return (
              <li
                key={run.id}
                className="flex flex-wrap items-center gap-x-4 gap-y-0.5 py-2 tablet:grid tablet:min-h-10.5 tablet:grid-cols-[11rem_5rem_1fr_auto]"
                ref={index === shownFirst ? nextRef : undefined}
                tabIndex={index === shownFirst ? -1 : undefined}
              >
                <div className="flex w-full flex-wrap justify-between gap-x-4 tablet:contents">
                  <p className="text-ink-muted">{when}</p>
                  <p className="font-semibold max-tablet:order-first">
                    {run.source === "quicken" ? "Quicken" : "File"}
                  </p>
                </div>
                {run.status === "failed" ? (
                  <p className="flex gap-1.5 font-semibold text-danger">
                    <CircleAlert aria-hidden="true" className="mt-1 size-4 shrink-0" />
                    Failed
                  </p>
                ) : (
                  <p className="flex-1 basis-40">{whatChanged(run)}</p>
                )}
                {warnings.length > 0 ? (
                  <Button
                    aria-expanded={opened === run.id}
                    aria-label={`${label}, ${when}`}
                    className="-mr-3 justify-self-end whitespace-nowrap"
                    kind="quiet"
                    size="small"
                    onClick={() => setOpened(opened === run.id ? null : run.id)}
                  >
                    {label}
                  </Button>
                ) : null}
                {run.message ? (
                  <p className="col-span-full w-full text-ink-muted wrap-anywhere tablet:col-start-3">
                    {run.message}
                  </p>
                ) : null}
                {opened === run.id ? (
                  <ul className="col-span-full w-full list-disc pb-1 pl-4.5 text-ink-muted wrap-anywhere tablet:col-start-3">
                    {warnings.map((warning, line) => (
                      <li key={line}>{warning}</li>
                    ))}
                  </ul>
                ) : null}
              </li>
            );
          })}
        </ul>
      ) : null}
      {!all && runs.length > shownFirst ? (
        <Button className="mt-1 -ml-4" kind="quiet" onClick={() => setAll(true)}>
          Show more
        </Button>
      ) : null}
      {all && runs.length >= listedImports ? (
        <p className="mt-2 text-small text-ink-muted">Only the last {listedImports} are listed.</p>
      ) : null}
    </section>
  );
}
