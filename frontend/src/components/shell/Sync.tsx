import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  CircleAlert,
  Cloud,
  CloudCheck,
  CloudDownload,
  CloudExclamationPoint,
} from "lucide-react";
import { useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { useLocation } from "react-router";
import { api } from "../../api/client";
import { householdKey } from "../../households/HouseholdContext";
import { formatSince } from "../../lib/format";
import {
  listedImports,
  refusalOf,
  useHouseholdSettings,
  useImports,
  within,
} from "../../pages/imports/reads";
import { Button } from "../ui/button";
import { Popup } from "../ui/popup";

type PriceStatus = { enabled: boolean; last_refreshed: string | null; securities: number };
type Connection = "quicken" | "prices";

// How a sync from this page went. It counts until that connection's next press, or a reload.
type Outcome = {
  how?: "worked" | "failed" | "unanswered";
  message?: string;
  busy?: string; // its last press found Duckets busy, which says nothing about the one before
};

const syncMinutes = 5;
const unansweredWords = "Duckets didn't answer. The sync may still be going.";

async function syncQuicken(householdId: string): Promise<Outcome> {
  const { ok, message, reason } = await api
    .household(householdId)
    .send<{ ok: boolean; message: string; reason: string | null }>("POST", "/imports/quicken");
  if (ok === true) return { how: "worked" };
  if (ok !== false) return { how: "unanswered" };
  return reason === "busy" ? { busy: message } : { how: "failed", message };
}

async function syncPrices(householdId: string): Promise<Outcome | undefined> {
  const { fetched, failed, asked, skipped_disabled } = await api
    .household(householdId)
    .send<{ fetched: number; failed: number; asked: number; skipped_disabled: boolean }>(
      "POST",
      "/prices/refresh",
    );
  if (![fetched, failed, asked].every(Number.isInteger)) return { how: "unanswered" };
  if (skipped_disabled) return undefined; // the row says prices are turned off
  if (failed === 0) return { how: "worked" };
  // Two holdings can share a symbol, and past prices can come without today's.
  if (fetched === 0 && failed >= asked) {
    return { how: "failed", message: "Duckets got no prices. Try again later." };
  }
  const missed = `${failed} ${failed === 1 ? "security" : "securities"}`;
  return { how: "worked", message: `Duckets couldn't get a new price for ${missed}.` };
}

function whyNot(error: unknown): Outcome | undefined {
  const refusal = refusalOf(error);
  // Reading again takes the row away.
  if (refusal?.code === "no_quicken_path") return undefined;
  if (refusal?.status === 503) return { busy: refusal.message };
  if (refusal) return { how: "failed", message: refusal.message };
  if ((error as { status?: number }).status === 500) {
    return {
      how: "failed",
      message: "Something went wrong, so this sync may not have finished.",
    };
  }
  return { how: "unanswered" };
}

function Row({
  name,
  says,
  problem,
  note,
  again,
  children,
}: {
  name: string;
  says: string;
  problem?: string | null;
  note?: string;
  again?: () => void;
  children: ReactNode;
}) {
  return (
    // The button goes under the words when large text leaves them no room.
    <div className="flex flex-wrap items-start gap-x-3 gap-y-1.5 border-b border-line px-2.5 py-2.5 last:border-b-0">
      <div className="min-w-0 flex-1 basis-40">
        <div className="wrap-anywhere" role="status">
          <p className="font-medium">{name}</p>
          <p className="text-small text-ink-muted">{says}</p>
          {problem ? (
            <p className="flex gap-1.5 text-small font-semibold text-danger">
              <CircleAlert aria-hidden="true" className="mt-0.5 size-4 shrink-0" />
              <span className="min-w-0">{problem}</span>
            </p>
          ) : null}
          {note ? <p className="text-small">{note}</p> : null}
        </div>
        {again ? (
          <Button className="mt-1.5" size="small" onClick={again}>
            Try again
          </Button>
        ) : null}
      </div>
      {children}
    </div>
  );
}

// Drawn afresh for each household, by its key: nothing seen in one shows in another.
export function Sync({
  canSync,
  className,
  householdId,
}: {
  canSync: boolean;
  className: string;
  householdId: string;
}) {
  const queryClient = useQueryClient();
  const [open, setOpen] = useState(false);
  const [running, setRunning] = useState<Connection | null>(null);
  const [seen, setSeen] = useState<Partial<Record<Connection, Outcome>>>({});
  const runningRef = useRef(false);
  const lastPress = useRef<Partial<Record<Connection, object>>>({});
  const buttonRef = useRef<HTMLButtonElement>(null);
  const cursorIn = useRef(false);
  const { key } = useLocation();
  const settings = useHouseholdSettings(householdId);
  const imports = useImports(householdId);
  const status = useQuery({
    queryKey: householdKey(householdId, "prices", "status"),
    queryFn: () => api.household(householdId).get<PriceStatus>("/prices/status"),
    enabled: open, // it looks at every holding
  });

  useLayoutEffect(() => setOpen(false), [key]); // on going to any page, as the person's menu does

  // A row or "Try again" that goes can have the cursor on it.
  useLayoutEffect(() => {
    if (open && cursorIn.current && document.activeElement === document.body) {
      buttonRef.current?.focus();
    }
  });

  const readAgain = () =>
    queryClient.invalidateQueries({ queryKey: householdKey(householdId) });

  async function sync(...connections: Connection[]) {
    if (runningRef.current) return;
    runningRef.current = true;
    const before = seen;
    const press = {};
    for (const connection of connections) lastPress.current[connection] = press;
    setSeen(({ ...kept }) => {
      for (const connection of connections) delete kept[connection];
      return kept;
    });
    // One after the other: each needs the household's writer.
    for (const connection of connections) {
      setRunning(connection);
      const settle = (outcome?: Outcome) => {
        if (lastPress.current[connection] !== press) return;
        const now = outcome && "busy" in outcome ? { ...before[connection], ...outcome } : outcome;
        setSeen((known) => ({ ...known, [connection]: now }));
      };
      const start = connection === "quicken" ? syncQuicken : syncPrices;
      const answer = start(householdId).catch(whyNot);
      const late = () =>
        void answer.then((outcome) => {
          settle(outcome);
          void readAgain();
        });
      const unanswered = (): Outcome => ({ how: "unanswered" });
      // Before everything is read again: a late answer can come meanwhile, and it counts.
      settle(await within(answer, syncMinutes * 60_000, late).catch(unanswered));
      // Offline, a read waits for the connection, so the row doesn't wait for the read.
      await within(readAgain(), 15_000).catch(() => undefined);
    }
    runningRef.current = false;
    setRunning(null);
  }

  const fileSet = settings.isError ? undefined : settings.data?.quicken_path_set;
  const runs = imports.isError ? undefined : imports.data;
  const reads = runs?.imports.filter((run) => run.source === "quicken");
  const lastWorked = reads?.find((run) => run.status === "ok");
  const lastFailed = reads?.[0]?.status === "failed" ? reads[0] : undefined;
  const prices = status.isError ? undefined : status.data;
  const failedBefore = fileSet && lastFailed;

  function known(): "failed" | "worked" | "unknown" {
    const here = [fileSet === false ? undefined : seen.quicken?.how, seen.prices?.how];
    if (failedBefore || here.includes("failed")) return "failed";
    if (here.includes("unanswered")) return "unknown";
    if (settings.isError || imports.isError || status.isError) return "unknown";
    return (fileSet && lastWorked) || here.includes("worked") ? "worked" : "unknown";
  }
  const state = running ? "syncing" : known();
  const Icon =
    running || open
      ? CloudDownload
      : { failed: CloudExclamationPoint, worked: CloudCheck, unknown: Cloud }[known()];
  const name = {
    syncing: "Sync, syncing",
    failed: "Sync, the last one failed",
    worked: "Sync, the last one worked",
    unknown: "Sync",
  }[state];

  const quickenRow = fileSet || settings.isError;
  const offered: Connection[] = [];
  if (canSync && fileSet) offered.push("quicken");
  if (canSync && (prices ? prices.enabled : status.isError)) offered.push("prices");

  function quickenSays() {
    if (settings.isError || imports.isError) return "Duckets can't read the last sync.";
    if (!runs) return "Checking…";
    if (lastWorked) return `Last read ${formatSince(lastWorked.started_at)}`;
    return runs.imports.length >= listedImports
      ? `Not in the last ${listedImports} imports.`
      : "Not read yet";
  }

  function pricesSay() {
    if (status.isError) return "Duckets can't read the last update.";
    if (!prices) return "Checking…";
    if (!prices.enabled) return "Market prices are turned off on this server.";
    if (prices.securities === 0) return "Nothing here needs a market price.";
    return prices.last_refreshed
      ? `Updated ${formatSince(prices.last_refreshed)}`
      : "Not updated yet";
  }

  function row(
    connection: Connection,
    title: string,
    says: string,
    again: (() => void) | undefined,
    saved?: string,
  ) {
    const now = running === connection;
    const { how, message, busy } = seen[connection] ?? {};
    const failed = how === "failed";
    const note = busy ?? (how === "unanswered" ? unansweredWords : failed ? undefined : message);
    return (
      <Row
        again={now ? undefined : again}
        name={title}
        note={now ? undefined : note}
        problem={now ? undefined : failed ? message : saved}
        says={now ? "Syncing…" : says}
      >
        {offered.includes(connection) ? (
          <Button
            aria-disabled={running !== null}
            aria-label={`Sync now, ${title}`}
            className="shrink-0"
            size="small"
            working={now}
            onClick={() => void sync(connection)}
          >
            Sync now
          </Button>
        ) : null}
      </Row>
    );
  }

  return (
    <Popup
      button={{
        "aria-label": name,
        className,
        title: "Sync",
        children: (
          <Icon
            aria-hidden="true"
            className={
              running ? "motion-safe:animate-pulse" : state === "failed" ? "text-danger" : undefined
            }
            size={20}
            strokeWidth={1.9}
          />
        ),
      }}
      buttonRef={buttonRef}
      label="Sync"
      open={open}
      // On a phone, as far right as the gear beside it: it's nearly as wide as the screen.
      place="top-full right-0 mt-1.5 origin-top-right max-tablet:-right-[calc(var(--control-height)+4px)]"
      width="w-85"
      onOpenChange={setOpen}
    >
      <div
        onBlur={() => {
          cursorIn.current = false;
        }}
        onFocus={() => {
          cursorIn.current = true;
        }}
      >
        <h2 className="px-2.5 pt-1.5 text-title font-semibold">Sync</h2>
        {quickenRow
          ? row(
              "quicken",
              "Quicken",
              quickenSays(),
              settings.isError || imports.isError
                ? () => {
                    if (settings.isError) void settings.refetch();
                    if (imports.isError) void imports.refetch();
                  }
                : undefined,
              failedBefore ? `The last sync failed. ${failedBefore.message ?? ""}` : undefined,
            )
          : null}
        {row(
          "prices",
          "Market prices",
          pricesSay(),
          status.isError ? () => void status.refetch() : undefined,
        )}
        {offered.length > 1 ? (
          <div className="px-2.5 pt-1 pb-1.5">
            <Button
              aria-disabled={running !== null}
              className="w-full"
              kind="main"
              onClick={() => void sync(...offered)}
            >
              Sync all
            </Button>
          </div>
        ) : null}
      </div>
    </Popup>
  );
}
