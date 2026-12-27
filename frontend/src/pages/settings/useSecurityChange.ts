import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { ApiError, type ConfirmationWords } from "../../api/client";
import { useAuth } from "../../auth/AuthGate";
import { confirmAction } from "../../auth/ConfirmDialog";
import { refetchAfterWrite } from "../../households/HouseholdContext";

export type SecurityTab = "login" | "sessions";

type Change<T> = {
  name: string; // what `busy` says while it's sent
  tab?: SecurityTab; // where it says how it went
  what?: ConfirmationWords; // with it, "Confirm it's you" is asked first
  // Given `what` for its requests: the server may ask again, and that says what it's for too.
  send: (what?: ConfirmationWords) => Promise<T>;
  said?: string;
  done?: (answer: T) => void;
  unsure?: () => void; // it failed, but may have been made
  read: ("account" | "sessions" | "passkeys")[]; // again, once it's been sent; none: it made nothing
};

// `unsure`: it may have been made all the same.
export type SecurityFailure = { tab: SecurityTab; error: unknown; unsure: boolean };

// Nothing here goes through TanStack's mutations: they'd keep a typed password.
export function useSecurityChange() {
  const { refresh } = useAuth();
  const queryClient = useQueryClient();
  const [busy, setBusy] = useState<string | null>(null);
  // One change at a time: true from the press until the page has been read again.
  const [changing, setChanging] = useState(false);
  const inFlight = useRef(false);
  const [said, setSaid] = useState<{ tab: SecurityTab; text: string } | null>(null);
  const [failure, setFailure] = useState<SecurityFailure | null>(null);
  const here = useRef(true);

  useEffect(() => {
    here.current = true;
    return () => {
      here.current = false;
    };
  }, []);

  function forget() {
    setSaid(null);
    setFailure(null);
  }

  async function run<T>({
    name,
    tab = "login",
    what,
    send,
    said: words,
    done,
    unsure,
    read,
  }: Change<T>) {
    if (inFlight.current) return;
    inFlight.current = true;
    setChanging(true);
    setBusy(name);
    forget();
    let sent = false;
    const action = () => {
      sent = true;
      return send(what);
    };
    try {
      const answer = await (what ? confirmAction(what, action) : action());
      if (here.current) {
        done?.(answer);
        if (words) setSaid({ tab, text: words });
      }
    } catch (error) {
      // A confirmation that's cancelled isn't a failure.
      if (sent && here.current) {
        const notSure = read.length > 0 && mayHaveBeenMade(error);
        if (notSure) unsure?.();
        setFailure({ tab, error, unsure: notSure }); // last: closing a window forgets what it said
      }
    }
    setBusy(null);
    // What can't be read again says so itself: each list, and the gate's notice for the account.
    for (const each of sent ? read : []) {
      if (!here.current) break;
      if (each === "account") await refresh().catch(() => undefined);
      else await refetchAfterWrite(queryClient, ["security", each]);
    }
    inFlight.current = false;
    setChanging(false);
  }

  return { busy, changing, said, failure, here, run, forget, setSaid, setFailure };
}

export type SecurityChanges = ReturnType<typeof useSecurityChange>;

function mayHaveBeenMade(error: unknown): boolean {
  return !(error instanceof ApiError && error.status >= 400 && error.status < 500);
}
