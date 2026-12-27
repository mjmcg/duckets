import type { UseQueryResult } from "@tanstack/react-query";
import { LoaderCircle, Pencil, Plus } from "lucide-react";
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
import { formatDateTime } from "../../lib/format";
import { type Invite, roleWords } from "./access";
import { Card, Unread } from "./parts";

const rowClasses = "flex items-center gap-3 border-t border-line py-2";
const tagClasses =
  "shrink-0 rounded-tag bg-sunk px-2 py-0.5 text-micro font-semibold text-ink-muted";

// It wraps after its @ and its dots. In the middle of a word only where a part is too long itself.
export function Email({ children = "" }: { children?: string }) {
  return children.split(/(?<=[@.])/).map((part, at) => (
    <Fragment key={at}>
      {at > 0 ? <wbr /> : null}
      {/* Or the browser breaks after the hyphen, where the whole part would fit on the next line. */}
      {part.includes("-") ? <span className="inline-block">{part}</span> : part}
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
        onClick={() => {
          if (!reading) void list.refetch(); // it would cancel the one under way
        }}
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
  invite,
  headingRef,
  list,
  off = false,
  quiet = false,
  rows,
}: {
  busy?: string | null; // the row something is being done to
  invite?: { label: string; onInvite: (button: HTMLElement) => void };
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
        {invite ? (
          <Button
            aria-disabled={off}
            size="small"
            onClick={(event) => {
              if (!off) invite.onInvite(event.currentTarget);
            }}
          >
            <Plus aria-hidden="true" size={16} strokeWidth={2.2} />
            {invite.label}
          </Button>
        ) : null}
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

// The invites nobody has used yet. Not drawn when there are none, or before they're first read.
export function InvitesCard({
  busy,
  list,
  off,
  onRevoke,
}: {
  busy: string | null;
  list: UseQueryResult<{ invites: Invite[] }>;
  off: boolean;
  onRevoke: (invite: Invite, button: HTMLElement) => void;
}) {
  const invites = list.data?.invites ?? [];
  if (!invites.length && !isStale(list)) return null;
  return (
    <Card aria-label="Waiting invites" className="pb-1!">
      <h3 className="text-title font-bold">Waiting invites</h3>
      <p className="pb-2.5 text-small text-pretty text-ink-muted">
        Lost the link? Revoke the invite and make a new one.
      </p>
      <ListState list={list} what="the waiting invites" />
      <ul>
        {invites.map((invite) => (
          <li className={rowClasses} key={invite.id}>
            <div className="min-w-0 flex-1 wrap-anywhere">
              <p className="font-semibold">
                <Email>{invite.email}</Email>
              </p>
              <p className="text-small text-ink-muted">
                {roleWords(invite.role ?? "admin", invite.viewer_until)} · Expires{" "}
                {formatDateTime(invite.expires_at)}
              </p>
            </div>
            <Button
              aria-disabled={off}
              // Two can be for the same email.
              aria-label={`Revoke the invite for ${invite.email}, expires ${formatDateTime(invite.expires_at)}`}
              className="shrink-0"
              kind="remove"
              size="small"
              working={busy === invite.id}
              onClick={(event) => {
                if (!off) onRevoke(invite, event.currentTarget);
              }}
            >
              {busy === invite.id ? "Revoking…" : "Revoke"}
            </Button>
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
