import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { api, ApiError, type ConfirmationWords } from "../../api/client";
import { confirmAction } from "../../auth/ConfirmDialog";
import { authErrorMessage } from "../../auth/messages";
import { refetchAfterWrite } from "../../households/HouseholdContext";
import { isTurnedAway } from "./AdminsOnly";

export type UsersTab = "household" | "server";

// The page's lists, and the person's own households. Every change can show in any of them.
type List = "people" | "invites" | "accounts" | "adminInvites" | "households";

export const accessChanged = "This person's access changed. Nothing was sent.";

// The check before a request stopped it. `cause` is why that check couldn't be made, if it couldn't.
export class NotSent extends Error {}

// That check's own read, just before someone is taken away. Not through TanStack: a read of the list
// that's cancelled gives back its old rows, and with no connection it waits, then sends the request.
export async function readFirst<T>(path: string): Promise<T[]> {
  try {
    return (await api.get<{ users: T[] }>(path)).users;
  } catch (cause) {
    throw new NotSent("unread", { cause });
  }
}

type Change<T> = {
  name: string; // what `busy` says while it's under way
  tab: UsersTab; // where it says how it went
  what?: ConfirmationWords; // with it, "Confirm it's you" is asked first
  // Given `what` for its requests: the server may ask again, and that says what it's for too.
  send: (what?: ConfirmationWords) => Promise<T>;
  said?: string;
  done?: (answer: T) => void;
  failed?: (error: unknown) => void;
  words?: (error: unknown) => string | null; // null: `after` says it
  // Once it was sent and everything has been read again. `current`: whether that list was.
  after?: (error: unknown, current: (list: List) => boolean) => void;
};

// Nothing here goes through TanStack's mutations: they'd keep a link that's shown once.
export function useUserChange(keys: Record<List, readonly unknown[]>) {
  const queryClient = useQueryClient();
  const [busy, setBusy] = useState<string | null>(null);
  // One change at a time: true from the press until every list has been read again.
  const [changing, setChanging] = useState(false);
  const inFlight = useRef(false);
  const [said, setSaid] = useState<{ tab: UsersTab; text: string } | null>(null);
  const [failure, setFailure] = useState<{ tab: UsersTab; text: string } | null>(null);
  const [, redraw] = useState({});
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
    tab,
    what,
    send,
    said: text,
    done,
    failed,
    words = userErrorMessage,
    after,
  }: Change<T>) {
    if (inFlight.current) return;
    inFlight.current = true;
    setChanging(true);
    setBusy(name);
    forget();
    let confirmed = false;
    let error: unknown = null;
    const action = () => {
      confirmed = true;
      redraw({}); // "Confirm it's you" has closed: a question that's still open takes the cursor back
      return send(what);
    };
    try {
      const answer = await (what ? confirmAction(what, action) : action());
      if (here.current) {
        done?.(answer);
        if (text) setSaid({ tab, text });
      }
    } catch (caught) {
      error = caught;
      // A confirmation that's cancelled isn't a failure.
      if (confirmed && here.current) {
        failed?.(caught);
        const why = words(caught);
        if (why) setFailure({ tab, text: why });
      }
    }
    setBusy(null);
    const notSent = error instanceof NotSent;
    // A check that failed has nothing new to show, unless it says they're no longer let in: the lists
    // are what sends them away.
    const unread = error instanceof NotSent && error.cause && !isTurnedAway(error.cause);
    if (confirmed && !unread) {
      // All of them, at once: each says itself if it can't be read again. This page may have gone, and
      // another may show them by now. Signing out leaves none to read.
      const lists = Object.keys(keys) as List[];
      const read = await Promise.all(
        lists.map((list) => refetchAfterWrite(queryClient, keys[list])),
      );
      for (const list of lists) {
        // One nobody's looking at is only marked old, and read when it's next opened.
        const unseen = { type: "inactive", refetchType: "none" } as const;
        void queryClient.invalidateQueries({ queryKey: keys[list], exact: true, ...unseen });
      }
      if (here.current && !notSent) after?.(error, (list) => read[lists.indexOf(list)]);
    }
    inFlight.current = false;
    setChanging(false);
  }

  return { busy, changing, said, failure, here, run, forget, setSaid, setFailure };
}

export type UserChanges = ReturnType<typeof useUserChange>;

// It failed with no reason given, so it may have been done all the same.
export function isUnsure(error: unknown): boolean {
  const refused = error instanceof ApiError && error.status >= 400 && error.status < 500;
  return !refused && authErrorMessage(error) === authErrorMessage(null);
}

export function userErrorMessage(error: unknown): string {
  if (error instanceof NotSent) {
    if (!error.cause) return accessChanged;
    return isUnsure(error.cause)
      ? "Duckets couldn't check this person first, so nothing was sent. Try again."
      : `${authErrorMessage(error.cause)} Nothing was sent.`;
  }
  // The words for "no reason given" say to try again, which could do it twice.
  return isUnsure(error)
    ? "Duckets didn't get an answer, so this may have been done. Check what's shown here before you try again."
    : authErrorMessage(error);
}
