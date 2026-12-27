import type { UseQueryResult } from "@tanstack/react-query";
import { Pencil, Plus, TriangleAlert } from "lucide-react";
import { type FocusEvent, type RefObject, useLayoutEffect, useRef } from "react";
import { useAuth } from "../../auth/AuthGate";
import { authErrorMessage } from "../../auth/messages";
import { Button } from "../../components/ui/button";
import { ErrorMessage } from "../../components/ui/field";
import { formatDateTime } from "../../lib/format";
import { Card } from "./parts";
import { type Passkey, securityErrorMessage } from "./SecurityWindows";
import type { SecurityChanges, SecurityFailure } from "./useSecurityChange";

export type AuthSession = {
  id: string;
  kind: string;
  device: string;
  started_at: string;
  last_used_at: string;
  confirmed_at: string | null;
  current: boolean;
};

const rowClasses = "flex items-center gap-3 border-t border-line py-2";

// The button that was pressed goes along: the cursor comes back to it.
type Press = (button: HTMLElement) => void;

// A row that goes takes the cursor with it: then it goes to `place`. For the `onFocus` of the rows.
function useKeptCursor(place: RefObject<HTMLElement | null>) {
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

export function PasswordCard({
  changes: { busy, changing },
  failure,
  onPassword,
  onCodes,
}: {
  changes: SecurityChanges;
  failure: SecurityFailure | null; // about the codes
  onPassword: Press;
  onCodes: Press;
}) {
  const { user } = useAuth();
  const { has_password: hasPassword, totp_on: codesOn } = user!;
  const passwordRef = useRef<HTMLButtonElement>(null);
  const keepCursor = useKeptCursor(passwordRef); // the codes go with the password
  return (
    <Card aria-label="Password" className="py-1!">
      <div className={`${rowClasses} flex-wrap border-t-0!`}>
        <div className="min-w-0 flex-1 basis-36">
          <p className="font-semibold">Password</p>
          <p className="text-small text-ink-muted">
            {hasPassword ? "Set." : "Not set. You sign in with a passkey."}
          </p>
        </div>
        <Button
          aria-disabled={changing}
          ref={passwordRef}
          size="small"
          onClick={(event) => onPassword(event.currentTarget)}
        >
          {hasPassword ? "Change password" : "Set a password"}
        </Button>
      </div>
      {hasPassword ? (
        <div className={`${rowClasses} flex-wrap`} onFocus={keepCursor}>
          <div className="min-w-0 flex-1 basis-36">
            <p className="font-semibold">Authenticator codes</p>
            <p className="text-small text-ink-muted">
              {codesOn ? "On. Duckets asks for a code after your password." : "Off."}
            </p>
            {codesOn ? null : (
              <p className="mt-1 flex gap-1.5 text-small font-semibold text-warn">
                <TriangleAlert aria-hidden="true" className="mt-0.5 size-4 shrink-0" />
                <span>With only a password, anyone who learns it can get in.</span>
              </p>
            )}
          </div>
          <Button
            aria-disabled={changing}
            aria-label={
              busy === "codes" ? undefined : `Turn ${codesOn ? "off" : "on"} authenticator codes`
            }
            size="small"
            working={busy === "codes"}
            onClick={(event) => onCodes(event.currentTarget)}
          >
            {busy === "codes"
              ? codesOn
                ? "Turning off…"
                : "Starting…"
              : `Turn ${codesOn ? "off" : "on"}`}
          </Button>
        </div>
      ) : null}
      {failure ? (
        <div className="pb-2">
          <ErrorMessage>{securityErrorMessage(failure)}</ErrorMessage>
        </div>
      ) : null}
    </Card>
  );
}

export function PasskeysCard({
  changes: { changing },
  addedRef,
  list,
  onAdd,
  onEdit,
}: {
  changes: SecurityChanges;
  addedRef: RefObject<{ id: string } | null>; // the one just added, until the cursor is on it
  list: UseQueryResult<{ passkeys: Passkey[] }>;
  onAdd: Press;
  onEdit: (passkey: Passkey, button: HTMLElement) => void;
}) {
  const passkeys = list.data?.passkeys;
  const canAdd = canCreatePasskeys();
  const addRef = useRef<HTMLButtonElement>(null);
  const headingRef = useRef<HTMLHeadingElement>(null);
  const keepCursor = useKeptCursor(canAdd ? addRef : headingRef);
  return (
    <Card aria-label="Passkeys" className="pb-1!">
      <div className="flex min-h-9 flex-wrap items-center justify-between gap-x-3 gap-y-1 pb-1.5">
        <h3 className="text-title font-bold" ref={headingRef} tabIndex={-1}>
          Passkeys
        </h3>
        {canAdd ? (
          <Button
            aria-disabled={changing}
            aria-label="Add a passkey"
            ref={addRef}
            size="small"
            onClick={(event) => onAdd(event.currentTarget)}
          >
            <Plus aria-hidden="true" className="shrink-0" size={16} />
            Add
          </Button>
        ) : null}
      </div>
      {canAdd ? null : (
        <p className="pb-2 text-small text-ink-muted">
          This browser can't create passkeys on this page.
        </p>
      )}
      <ListState list={list} name="passkeys" />
      {passkeys?.length === 0 && !list.isError ? (
        <p className="border-t border-line pt-2.5 pb-3 text-small text-pretty text-ink-muted">
          None yet. A passkey signs you in with your fingerprint, face or screen lock, and can't be
          stolen by a fake site.
        </p>
      ) : null}
      <ul onFocus={keepCursor}>
        {passkeys?.map((passkey) => (
          <li className={rowClasses} key={passkey.id}>
            <div className="min-w-0 flex-1 wrap-anywhere">
              <p className="font-semibold">{passkey.name}</p>
              <p className="text-small text-ink-muted">
                Added {formatDateTime(passkey.created_at)} ·{" "}
                {passkey.last_used_at
                  ? `Last used ${formatDateTime(passkey.last_used_at)}`
                  : "Not used yet"}
              </p>
            </div>
            <button
              aria-disabled={changing}
              aria-label={`Edit ${passkey.name}, added ${formatDateTime(passkey.created_at)}`}
              className={`-mr-2 grid min-h-control min-w-control shrink-0 place-items-center rounded-control border text-ink-muted ${
                changing
                  ? "cursor-not-allowed border-line bg-sunk" // as Button looks then
                  : "border-transparent hover:bg-sunk hover:text-ink"
              }`}
              ref={(pencil) => {
                if (!pencil || addedRef.current?.id !== passkey.id) return;
                addedRef.current = null;
                if (document.activeElement === addRef.current) pencil.focus();
              }}
              type="button"
              onClick={(event) => onEdit(passkey, event.currentTarget)}
            >
              <Pencil aria-hidden="true" size={18} strokeWidth={1.9} />
            </button>
          </li>
        ))}
      </ul>
    </Card>
  );
}

export function SessionsCard({
  changes: { busy, changing },
  failure,
  list,
  tabRef,
  onSignOut,
}: {
  changes: SecurityChanges;
  failure: SecurityFailure | null;
  list: UseQueryResult<{ sessions: AuthSession[] }>;
  tabRef: RefObject<HTMLButtonElement | null>; // its own: the card has no heading
  onSignOut: (session: AuthSession, button: HTMLElement) => void;
}) {
  const keepCursor = useKeptCursor(tabRef);
  return (
    <Card aria-label="Active sessions" className="py-1!">
      <ListState list={list} name="sessions" />
      {failure ? (
        <div className="py-2">
          <ErrorMessage>{securityErrorMessage(failure)}</ErrorMessage>
        </div>
      ) : null}
      <ul onFocus={keepCursor}>
        {list.data?.sessions.map((session) => {
          const started = formatDateTime(session.started_at);
          const ending = busy === session.id;
          return (
            <li className={`${rowClasses} flex-wrap first:border-t-0`} key={session.id}>
              <div className="min-w-0 flex-1 basis-36 wrap-anywhere">
                <p className="font-semibold">{session.device}</p>
                <p className="text-small text-ink-muted">
                  Signed in {started} · Last used {formatDateTime(session.last_used_at)}
                </p>
              </div>
              {session.current ? (
                <span className="shrink-0 rounded-tag bg-sunk px-2 py-0.5 text-micro font-semibold text-ink-muted">
                  This device
                </span>
              ) : (
                <Button
                  aria-disabled={changing}
                  aria-label={ending ? undefined : `Sign out ${session.device}, signed in ${started}`}
                  className="shrink-0"
                  size="small"
                  working={ending}
                  onClick={(event) => onSignOut(session, event.currentTarget)}
                >
                  {ending ? "Signing out…" : "Sign out"}
                </Button>
              )}
            </li>
          );
        })}
      </ul>
    </Card>
  );
}

// A list that was read before and couldn't be read again still shows what it held.
function ListState({ list, name }: { list: UseQueryResult; name: string }) {
  if (list.isPending) return <p className="py-2 text-small text-ink-muted">Loading {name}…</p>;
  if (!list.isError) return null;
  return (
    <div className="py-2">
      <ErrorMessage>
        {list.data
          ? "Duckets couldn't refresh this list. It may be out of date."
          : authErrorMessage(list.error)}
      </ErrorMessage>
    </div>
  );
}

function canCreatePasskeys(): boolean {
  return (
    typeof window.PublicKeyCredential !== "undefined" &&
    typeof navigator.credentials?.create === "function"
  );
}
