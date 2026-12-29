import { useQuery } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { flushSync } from "react-dom";
import { Link } from "react-router";
import { api } from "../../api/client";
import { useAuth } from "../../auth/AuthGate";
import { needed } from "../../auth/ConfirmDialog";
import { Button, linkClasses } from "../../components/ui/button";
import { Question } from "../../components/ui/question";
import { Tabs, useTab } from "../../components/ui/tabs";
import {
  householdPath,
  useAdminDirectory,
  useOptionalHouseholdId,
} from "../../households/HouseholdContext";
import { formatDateTime } from "../../lib/format";
import { Card, PageHeading, Said } from "./parts";
import { type AuthSession, PasskeysCard, PasswordCard, SessionsCard } from "./SecurityCards";
import {
  CodesWindow,
  type Passkey,
  PasskeyWindow,
  PasswordWindow,
  RemoveQuestion,
  type TotpEnrollment,
} from "./SecurityWindows";
import { useSecurityChange } from "./useSecurityChange";

const tabs = [
  { value: "login", label: "Login" },
  { value: "sessions", label: "Active sessions" },
] as const;

// Offline or out of view, a read fails at once, so the list can say it may be out of date.
const reads = { retry: false, networkMode: "always", refetchOnReconnect: true } as const;

type Open =
  | { window: "password" | "codes-off" }
  | { window: "passkey"; passkey: Passkey | null }
  | { window: "sign-out"; session: AuthSession };

export function Security() {
  const { user } = useAuth();
  const [tab, setTab] = useTab(["login", "sessions"], "login");
  // Everything that can be under way is held here, not in a tab: going to the other one ends none.
  const changes = useSecurityChange();
  const { changing, said, failure, forget, run, setSaid, setFailure } = changes;
  const [open, setOpen] = useState<Open | null>(null);
  const [enrollment, setEnrollment] = useState<TotpEnrollment | null>(null); // the app's secret
  const pressedRef = useRef<HTMLElement | null>(null);
  const addedRef = useRef<{ id: string } | null>(null);
  const openTabRef = useRef<HTMLButtonElement>(null);
  const householdId = useOptionalHouseholdId();
  const passkeys = useQuery({
    queryKey: ["security", "passkeys"],
    queryFn: () => api.get<{ passkeys: Passkey[] }>("/api/auth/passkeys"),
    ...reads,
  });
  const sessions = useQuery({
    queryKey: ["security", "sessions"],
    queryFn: () => api.get<{ sessions: AuthSession[] }>("/api/auth/sessions"),
    ...reads,
  });
  const admins = useAdminDirectory();

  // What a tab said goes on leaving it. What comes later for the other one waits there.
  useEffect(
    () => () => {
      setSaid((now) => (now?.tab === tab ? null : now));
      setFailure((now) => (now?.tab === tab ? null : now));
    },
    [tab, setSaid, setFailure],
  );

  const canEnroll = user?.has_password === true && !user.totp_on;
  useEffect(() => {
    if (!enrollment || canEnroll) return;
    setEnrollment(null);
    setFailure(null);
  }, [enrollment, canEnroll, setFailure]);

  if (!user) return null;

  const listedAdmins =
    user.is_admin && admins.isSuccess ? admins.data.users.filter(({ is_admin }) => is_admin) : [];
  const loneAdmin = listedAdmins.length === 1 && listedAdmins[0].id === user.id;
  const anyWindow = open !== null || enrollment !== null;
  // A window says itself what went wrong in it.
  const failureIn = (where: typeof tab) => (failure?.tab === where && !anyWindow ? failure : null);

  function openWindow(next: Open, pressed: HTMLElement) {
    if (changing) return;
    forget();
    pressedRef.current = pressed;
    setOpen(next);
  }

  function close() {
    setOpen(null);
    setEnrollment(null);
    forget();
  }

  function turnCodesOn(pressed: HTMLElement) {
    pressedRef.current = pressed;
    void run({
      name: "codes",
      send: () =>
        api.send<TotpEnrollment>(
          "POST",
          "/api/auth/totp/start",
          undefined,
          needed`turn on authenticator codes`,
        ),
      done: setEnrollment,
      read: [],
    });
  }

  function turnCodesOff() {
    void run({
      name: "codes",
      send: () =>
        api.send("DELETE", "/api/auth/totp", undefined, needed`turn off authenticator codes`),
      said: "Authenticator codes are off.",
      read: ["account", "sessions"],
    });
  }

  function signOut({ id, device }: AuthSession) {
    flushSync(() => setOpen(null)); // first, so the cursor is back on the button
    void run({
      name: id,
      tab: "sessions",
      send: () => api.send("DELETE", `/api/auth/sessions/${encodeURIComponent(id)}`),
      said: `Signed out ${device}.`,
      read: ["sessions"],
    });
  }

  const windowProps = { changes, returnFocusRef: pressedRef, onClose: close };
  return (
    <>
      <PageHeading title="Security">
        How you sign in to Duckets, and where you're signed in now.
      </PageHeading>
      <Tabs name="Security" open={tab} openTabRef={openTabRef} tabs={tabs} onOpen={setTab}>
        {tab === "login" ? (
          <div className="space-y-3.5">
            <PasswordCard
              changes={changes}
              failure={failureIn("login")}
              onCodes={(pressed) =>
                user.totp_on ? openWindow({ window: "codes-off" }, pressed) : turnCodesOn(pressed)
              }
              onPassword={(pressed) => openWindow({ window: "password" }, pressed)}
            />
            <PasskeysCard
              addedRef={addedRef}
              changes={changes}
              list={passkeys}
              onAdd={(pressed) => openWindow({ window: "passkey", passkey: null }, pressed)}
              onEdit={(passkey, pressed) => openWindow({ window: "passkey", passkey }, pressed)}
            />
          </div>
        ) : (
          <SessionsCard
            changes={changes}
            failure={failureIn("sessions")}
            list={sessions}
            tabRef={openTabRef}
            onSignOut={(session, pressed) => openWindow({ window: "sign-out", session }, pressed)}
          />
        )}
      </Tabs>
      {loneAdmin ? (
        <Card className="mt-3.5">
          <p className="text-small">
            You're the only Admin. If you lose your way in, you can only reset it on the computer
            that runs Duckets, with the command duckets reset-admin.
          </p>
          <Link
            className={linkClasses}
            to={
              householdId ? householdPath(householdId, "/settings/people?tab=server") : "/admin/users"
            }
          >
            Add a second Admin.
          </Link>
        </Card>
      ) : null}
      <Said text={said?.tab === tab ? said.text : null} />
      {open?.window === "password" ? <PasswordWindow {...windowProps} /> : null}
      {open?.window === "passkey" ? (
        <PasskeyWindow {...windowProps} addedRef={addedRef} passkey={open.passkey} />
      ) : null}
      {enrollment && canEnroll ? <CodesWindow {...windowProps} enrollment={enrollment} /> : null}
      {open?.window === "codes-off" ? (
        <RemoveQuestion
          answer="Turn off"
          returnFocusRef={pressedRef}
          title="Turn off authenticator codes?"
          onAnswer={turnCodesOff}
          onClose={close}
        >
          Your other devices are signed out.
        </RemoveQuestion>
      ) : null}
      {open?.window === "sign-out" ? (
        <Question
          returnFocusRef={pressedRef}
          title={`Sign out ${open.session.device}?`}
          onClose={close}
        >
          <p className="mt-1.5">
            It signed in {formatDateTime(open.session.started_at)}. That device has to sign in again
            to use Duckets.
          </p>
          <div className="mt-5 flex flex-wrap gap-2">
            <Button kind="danger" onClick={() => signOut(open.session)}>
              Sign out
            </Button>
            {/* The cursor starts here: Enter pressed twice signs nothing out. */}
            <Button data-dialog-initial-focus onClick={close}>
              Cancel
            </Button>
          </div>
        </Question>
      ) : null}
    </>
  );
}
