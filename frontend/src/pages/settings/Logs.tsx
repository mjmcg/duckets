import { useInfiniteQuery } from "@tanstack/react-query";
import { TriangleAlert } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { api } from "../../api/client";
import { Button } from "../../components/ui/button";
import { ErrorMessage } from "../../components/ui/field";
import { Tabs, useTab } from "../../components/ui/tabs";
import { type Household, householdKey } from "../../households/HouseholdContext";
import { formatDateTime } from "../../lib/format";
import { AdminsOnly, isTurnedAway, useTurnedAway } from "./AdminsOnly";
import { Card } from "./parts";
import {
  describe,
  householdSentences,
  type SecurityEvent,
  type Sentences,
  serverSentences,
} from "./securityEvents";
import { useOpenHousehold } from "./useRole";

const AT_A_TIME = 10; // the server sends 100

export function Logs() {
  return (
    <AdminsOnly>
      <h2 className="text-heading font-semibold">Logs</h2>
      <section aria-labelledby="security-log" className="mt-3">
        <h3 className="mb-1 text-title font-bold" id="security-log">
          Security log
        </h3>
        <SecurityLog />
      </section>
    </AdminsOnly>
  );
}

const tabs = [
  { value: "household", label: "Household" },
  { value: "server", label: "Server" },
] as const;

function SecurityLog() {
  const household = useOpenHousehold();
  const [open, setOpen] = useTab(["household", "server"], "server");
  if (!household) return <ServerLog />;
  return (
    <Tabs name="Security log" open={open} tabs={tabs} onOpen={setOpen}>
      {open === "household" ? <HouseholdLog household={household} /> : <ServerLog />}
    </Tabs>
  );
}

export function HouseholdLog({ household: { id, name } }: { household: Household }) {
  return (
    <Log
      about={`Who changed what in ${name}. For another household, switch to it first.`}
      address={`/api/households/${encodeURIComponent(id)}/security-log`}
      queryKey={householdKey(id, "security-log")}
      sentences={householdSentences}
      unnamed="Someone"
    />
  );
}

export function ServerLog() {
  return (
    <Log
      about="Sign-ins, and changes to accounts and Admins. The same for every household."
      address="/api/admin/security-log"
      queryKey={["admin", "security-log"]}
      sentences={serverSentences}
      unnamed="an unknown email"
    />
  );
}

function Log({
  about,
  address,
  queryKey,
  sentences,
  unnamed,
}: {
  about: string;
  address: string;
  queryKey: readonly unknown[];
  sentences: Sentences;
  unnamed: string;
}) {
  const log = useInfiniteQuery({
    queryKey,
    queryFn: ({ pageParam }) =>
      api.get<{ events: SecurityEvent[]; next: number | null }>(
        pageParam === null ? address : `${address}?before=${pageParam}`,
      ),
    initialPageParam: null as number | null,
    getNextPageParam: (page) => page.next,
    retry: (failureCount, error) => !isTurnedAway(error) && failureCount < 1,
    // Offline, a read fails at once, so the page can say so.
    networkMode: "always",
    refetchOnReconnect: true,
  });
  const turnedAway = useTurnedAway(log.error);
  const [shown, setShown] = useState(AT_A_TIME);
  const listRef = useRef<HTMLUListElement>(null);
  const emptyRef = useRef<HTMLParagraphElement>(null);

  // The entry the cursor goes to once it's drawn: the first new one after Show more, the first of
  // all after Try again, which goes away. Only from the button that was pressed, or from nowhere: a
  // cursor that's been moved stays.
  const goTo = useRef<{ entry: number; from: HTMLElement } | null>(null);
  useEffect(() => {
    if (goTo.current === null || log.isFetching) return;
    const { entry, from } = goTo.current;
    if (entry === 0 && log.isError) return;
    const place = listRef.current?.children[entry] ?? (entry === 0 ? emptyRef.current : null);
    if (!place) return;
    goTo.current = null;
    const cursor = document.activeElement ?? document.body;
    if (cursor === from || cursor === document.body) (place as HTMLElement).focus();
  });

  if (turnedAway) return null;

  const events = log.data?.pages.flatMap((page) => page.events) ?? [];

  function showMore(from: HTMLElement) {
    if (log.isFetching) return;
    if (log.isFetchNextPageError) return tryAgain(from); // these ten were asked for already
    goTo.current = { entry: Math.min(shown, events.length), from };
    setShown(shown + AT_A_TIME);
    // A second press joins the request already running; here and in Try again.
    if (events.length < shown + AT_A_TIME && log.hasNextPage) {
      void log.fetchNextPage({ cancelRefetch: false });
    }
  }

  function tryAgain(from: HTMLElement) {
    if (log.isFetchNextPageError) {
      goTo.current = { entry: events.length, from };
      void log.fetchNextPage({ cancelRefetch: false });
      return;
    }
    goTo.current = { entry: 0, from };
    void log.refetch({ cancelRefetch: false });
  }

  return (
    <div className="space-y-2.5">
      <p className="text-pretty text-ink-muted wrap-anywhere">{about}</p>
      {log.isPending ? <p>Loading…</p> : null}
      {log.isSuccess && events.length === 0 ? (
        <p ref={emptyRef} tabIndex={-1}>
          Nothing recorded yet.
        </p>
      ) : null}
      {events.length > 0 ? (
        <Card className="py-1!">
          <ul aria-label="Security log" ref={listRef}>
            {events.slice(0, shown).map((event) => {
              const refused = event.outcome === "refused";
              return (
                <li
                  className="border-t border-line py-2 wrap-anywhere first:border-t-0"
                  key={event.id}
                  tabIndex={-1}
                >
                  <p className={refused ? "flex gap-1.5 font-semibold" : ""}>
                    {refused ? (
                      <TriangleAlert
                        aria-label="Refused"
                        className="mt-0.5 size-4.5 shrink-0 text-warn"
                        role="img"
                      />
                    ) : null}
                    <span className="min-w-0">{describe(event, sentences, unnamed)}</span>
                  </p>
                  <p className="text-small text-ink-muted">
                    {[formatDateTime(event.at), event.device, event.address]
                      .filter(Boolean)
                      .join(" · ")}
                  </p>
                </li>
              );
            })}
          </ul>
        </Card>
      ) : null}
      {log.isError ? (
        <div className="space-y-2">
          <ErrorMessage>Duckets can't read this log right now.</ErrorMessage>
          <Button
            aria-disabled={log.isFetching}
            working={log.isFetching}
            onClick={(event) => tryAgain(event.currentTarget)}
          >
            {log.isFetching ? "Trying again…" : "Try again"}
          </Button>
        </div>
      ) : null}
      {events.length > shown || log.hasNextPage ? (
        <Button
          aria-disabled={log.isFetching}
          className="-ml-2.5"
          kind="quiet"
          working={log.isFetchingNextPage}
          onClick={(event) => showMore(event.currentTarget)}
        >
          Show more
        </Button>
      ) : null}
    </div>
  );
}
