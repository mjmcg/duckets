import { useQueryClient } from "@tanstack/react-query";
import {
  createContext,
  type ReactNode,
  useContext,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import { useLocation } from "react-router";
import {
  api,
  authChangeStorageKey,
  isPageLeaving,
  pageNavigation,
  publishAuthChange,
  subscribeToPageLeaving,
  watchPage,
} from "../api/client";
import { Button } from "../components/ui/button";
import { ErrorMessage } from "../components/ui/field";
import { authErrorMessage } from "./messages";
import { isPublicAuthPath, signInPath } from "./navigation";

type Props = {
  main?: boolean; // the page's main button, as wide as its card
  label?: string;
  // Loaded after signing out, in place of the sign-in page, if the person hasn't left.
  destination?: string;
  onPendingChange?: (pending: boolean) => void;
};

// Asks the server, then leaves the page. Rejects if it didn't work.
function useSignOutRequest(destination?: string) {
  const queryClient = useQueryClient();
  const location = useLocation();
  const here = useRef(location);
  here.current = location;

  return async () => {
    const stillThere = watchPage();
    await api.send<void>("POST", "/api/auth/sign-out");
    publishAuthChange();
    window.dispatchEvent(new CustomEvent("duckets:signed-out"));
    queryClient.clear();
    if (destination && stillThere()) {
      pageNavigation.load(destination);
      return;
    }
    // Someone who left the page that named a destination signs out from the one open now.
    const { pathname, search, hash } = destination ? window.location : here.current;
    const currentPath = `${pathname}${search}${hash}`;
    pageNavigation.load(
      isPublicAuthPath(pathname) ? currentPath : signInPath(currentPath, window.location.origin),
    );
  };
}

const answerWithin = 15_000;

const SignOutContext = createContext<(() => Promise<void>) | null>(null);

// The one sign-out for every button but the invite's. From the press, a card is drawn in place of
// everything else, so nothing can be pressed, and nothing that arrives late is shown to whoever is
// at the screen by then. Only a page load takes the card away.
export function SignOutProvider({ children }: { children: ReactNode }) {
  const request = useSignOutRequest();
  const [card, setCard] = useState<{ error: string | null } | null>(null);
  const [changed, setChanged] = useState(false); // the sign-in, in another tab, as the card shows
  const latest = useRef(0);
  const leaving = useSyncExternalStore(subscribeToPageLeaving, isPageLeaving);
  const shown = card !== null;

  async function signOut() {
    const attempt = (latest.current += 1);
    const fail = (error: string) => {
      if (attempt === latest.current) setCard({ error });
    };
    setCard({ error: null });
    // The request goes on: an answer that comes later and worked still signs out.
    const timer = setTimeout(() => fail("Duckets didn't answer."), answerWithin);
    try {
      await request();
    } catch (caught) {
      fail(authErrorMessage(caught));
    } finally {
      clearTimeout(timer);
    }
  }

  // AuthGate hears both for the pages, and isn't there now. It loads the page again for a change of
  // sign-in. The card stays: the change may be to someone still signed in, whose page would show.
  useEffect(() => {
    if (!shown) return;
    const onAuthChange = ({ key, newValue, storageArea }: StorageEvent) => {
      if (key !== authChangeStorageKey || newValue === null) return;
      if (storageArea !== null && storageArea !== window.localStorage) return;
      setChanged(true);
    };
    const onPageShow = (event: PageTransitionEvent) => {
      if (event.persisted) pageNavigation.reload();
    };
    window.addEventListener("storage", onAuthChange);
    window.addEventListener("pageshow", onPageShow);
    return () => {
      window.removeEventListener("storage", onAuthChange);
      window.removeEventListener("pageshow", onPageShow);
    };
  }, [shown]);

  if (card && leaving) return null;
  // Each is drawn afresh, so a screen reader says the new heading.
  if (card?.error && changed) {
    // No Try again: it could sign out someone who has signed in since.
    return <SignOutCard error="The sign-in changed in another tab." key="changed" />;
  }
  if (card) {
    return (
      <SignOutCard error={card.error} key={card.error ? "failed" : "working"} onRetry={signOut} />
    );
  }
  return <SignOutContext.Provider value={signOut}>{children}</SignOutContext.Provider>;
}

function SignOutCard({ error, onRetry }: { error: string | null; onRetry?: () => void }) {
  const headingRef = useRef<HTMLHeadingElement>(null);
  useLayoutEffect(() => headingRef.current?.focus(), []);

  return (
    <main className="mx-auto flex min-h-dvh max-w-md items-center px-6 py-12">
      <section className="w-full rounded-card border border-line bg-card p-6 shadow-card">
        {/* "May": when only the answer was lost, the server has signed them out. */}
        <h1 className="text-headline font-semibold outline-none" ref={headingRef} tabIndex={-1}>
          {error ? "You may still be signed in" : "Signing out…"}
        </h1>
        {error ? (
          <>
            <p className="mt-2 mb-1 text-small text-ink-muted">Sign-out didn't finish.</p>
            <ErrorMessage>{error}</ErrorMessage>
            {onRetry ? (
              <Button className="mt-6 w-full" kind="main" onClick={onRetry}>
                Try again
              </Button>
            ) : null}
            <Button
              className={onRetry ? "mt-3 w-full" : "mt-6 w-full"}
              kind={onRetry ? "standard" : "main"}
              onClick={() => pageNavigation.load()}
            >
              Back to Duckets
            </Button>
          </>
        ) : null}
      </section>
    </main>
  );
}

export function useSignOut() {
  const signOut = useContext(SignOutContext);
  if (!signOut) throw new Error("useSignOut requires SignOutProvider");
  return signOut;
}

export function SignOutButton({
  main = false,
  label = "Sign out",
  destination,
  onPendingChange,
}: Props) {
  const request = useSignOutRequest(destination);
  const running = useRef(false);
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState(false);

  async function signOut() {
    if (running.current) return;
    running.current = true;
    setPending(true);
    onPendingChange?.(true);
    setError(null);
    try {
      await request();
    } catch (caught) {
      setError(authErrorMessage(caught));
    } finally {
      running.current = false;
      setPending(false);
      onPendingChange?.(false);
    }
  }

  return (
    <>
      <Button
        className={main ? "w-full" : "mt-2"}
        disabled={pending}
        kind={main ? "main" : "standard"}
        size={main ? "normal" : "small"}
        working={pending}
        onClick={() => void signOut()}
      >
        {pending ? "Signing out…" : label}
      </Button>
      {error ? (
        <div className="mt-2">
          <ErrorMessage>{error}</ErrorMessage>
        </div>
      ) : null}
    </>
  );
}
