import type { UseQueryResult } from "@tanstack/react-query";
import { LoaderCircle, Pencil } from "lucide-react";
import {
  type FocusEvent,
  Fragment,
  type ReactNode,
  type RefObject,
  useLayoutEffect,
  useRef,
} from "react";
import { useAuth } from "../../auth/AuthGate";
import { Button } from "../../components/ui/button";
import { ErrorMessage } from "../../components/ui/field";
import { Card, Unread } from "./parts";

const rowClasses = "flex items-center gap-3 border-t border-line py-2";
const tagClasses =
  "shrink-0 rounded-tag bg-sunk px-2 py-0.5 text-micro font-semibold text-ink-muted";

// It wraps after its @ and its dots. In the middle of a word only where a part is too long itself.
export function Email({ children = "" }: { children?: string }) {
  return children.split(/(?<=[@.])/).map((part, at) => (
    <Fragment key={at}>
      {at > 0 ? <wbr /> : null}
      {part}
    </Fragment>
  ));
}

// What goes takes the cursor with it: then it goes to `place`. For the `onFocus` of what may go.
export function useKeptCursor(place: RefObject<HTMLElement | null>) {
  const lastRef = useRef<HTMLElement | null>(null);
  useLayoutEffect(() => {
    if (!lastRef.current || lastRef.current.isConnected) return;
    if (document.activeElement?.closest("[role=dialog]")) return; // once that has closed
    if (document.activeElement === document.body) place.current?.focus();
    lastRef.current = null;
  });
  return (event: FocusEvent<HTMLElement>) => {
    lastRef.current = event.target;
  };
}

// The last read failed, or can't start: what's shown is from before.
const isStale = (list: UseQueryResult) => list.isError || list.fetchStatus === "paused";

// What there is to say about a list besides its rows. `what` completes "Duckets can't read …".
function ListState({ list, what }: { list: UseQueryResult; what: string }) {
  if (!list.data) return <Unread query={list} what={what} />;
  if (!isStale(list)) return null;
  const reading = list.fetchStatus === "fetching";
  return (
    <div className="space-y-2 pb-2.5">
      <ErrorMessage>Duckets couldn't refresh this list. It may be out of date.</ErrorMessage>
      <Button
        aria-disabled={reading}
        size="small"
        working={reading}
        onClick={() => void list.refetch()}
      >
        {reading ? "Trying again…" : "Try again"}
      </Button>
    </div>
  );
}

export type SignInRow = {
  id: string;
  name: string;
  email: string;
  isAdmin?: boolean; // has the tag
  line: string; // what they can open or do
  onEdit?: (pencil: HTMLElement) => void; // the cursor comes back to it
};

export function SignInCard({
  busy = null,
  headingRef,
  list,
  off = false,
  quiet = false,
  rows,
}: {
  busy?: string | null; // the row something is being done to
  headingRef: RefObject<HTMLHeadingElement | null>; // for a cursor with nowhere else to go
  list: UseQueryResult;
  off?: boolean; // nothing can be changed just now
  quiet?: boolean; // the window in front says already that the list can't be read
  rows: SignInRow[];
}) {
  const { user } = useAuth();
  return (
    <Card aria-label="Can sign in" className="pb-1!">
      <div className="flex min-h-9 flex-wrap items-center justify-between gap-x-3 gap-y-1 pb-1.5">
        <h3 className="text-title font-bold" ref={headingRef} tabIndex={-1}>
          Can sign in
        </h3>
      </div>
      {quiet ? null : <ListState list={list} what="who can sign in" />}
      <ul>
        {rows.map(({ id, name, email, isAdmin, line, onEdit }) => (
          <li className={rowClasses} key={id}>
            <div className="min-w-0 flex-1 wrap-anywhere">
              <p className="flex flex-wrap items-center gap-x-2 font-semibold">
                <span className="min-w-0">{name}</span>
                {isAdmin ? <span className={tagClasses}>Admin</span> : null}
              </p>
              <p className="text-small text-ink-muted">
                <Email>{email}</Email>
              </p>
              <p className="text-small text-ink-muted">{line}</p>
            </div>
            {id === user?.id ? <span className={tagClasses}>You</span> : null}
            {onEdit ? (
              <button
                aria-disabled={off}
                aria-label={`Edit ${name}, ${email}`}
                className={`-mr-2 grid min-h-control min-w-control shrink-0 place-items-center rounded-control border text-ink-muted ${
                  busy === id
                    ? "cursor-progress border-transparent"
                    : off
                      ? "cursor-not-allowed border-line bg-sunk" // as Button looks then
                      : "border-transparent hover:bg-sunk hover:text-ink"
                }`}
                type="button"
                onClick={(event) => {
                  if (!off) onEdit(event.currentTarget);
                }}
              >
                {busy === id ? (
                  <LoaderCircle
                    aria-hidden="true"
                    className="motion-safe:animate-spin"
                    size={18}
                    strokeWidth={1.9}
                  />
                ) : (
                  <Pencil aria-hidden="true" size={18} strokeWidth={1.9} />
                )}
              </button>
            ) : null}
          </li>
        ))}
      </ul>
    </Card>
  );
}

// One tab: the line that says what's in it, and its cards.
export function TabCards({
  about,
  headingRef,
  children,
}: {
  about: string;
  headingRef: RefObject<HTMLElement | null>;
  children: ReactNode;
}) {
  const keepCursor = useKeptCursor(headingRef);
  return (
    <div onFocus={keepCursor}>
      <p className="mb-3.5 max-w-[62ch] text-pretty text-ink-muted wrap-anywhere">{about}</p>
      <div className="space-y-3.5">{children}</div>
    </div>
  );
}
