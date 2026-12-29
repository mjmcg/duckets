import {
  type QueryClient,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import {
  useCallback,
  createContext,
  type ReactNode,
  useContext,
  useEffect,
  useInsertionEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useSyncExternalStore,
} from "react";
import { useLocation, Navigate } from "react-router";
import {
  api,
  authChangeStorageKey,
  discardPendingConfirmation,
  isPageLeaving,
  noteVisit,
  pageNavigation,
  publishAuthChange,
  setPagePerson,
  subscribeToPageLeaving,
} from "../api/client";
import { Button } from "../components/ui/button";
import { ConfirmationProvider } from "./ConfirmDialog";
import { isPublicAuthPath, signInPath } from "./navigation";

export type AuthState = {
  setup_needed: boolean;
  signed_in: boolean;
};

export type AuthUser = {
  id: string;
  email: string;
  display_name: string;
  is_admin: boolean;
  has_password: boolean;
  totp_on: boolean;
};

type AuthContextValue = {
  state: AuthState;
  user: AuthUser | undefined;
  refresh: () => Promise<void>;
  // Called when an answer has signed someone in. Never rejects.
  finishSignIn: (
    id: string | undefined,
    destination: string,
    stillThere: () => boolean,
  ) => Promise<void>;
};

// What the server answers when it signs someone in.
export type SignInAnswer = { id?: string } | undefined;

type Props = {
  children: ReactNode;
};

type AuthSnapshot = {
  state: AuthState;
  user: AuthUser | undefined;
};

const AuthContext = createContext<AuthContextValue | null>(null);
const authReadSequences = new WeakMap<QueryClient, number>();

function removeProtectedQueries(queryClient: QueryClient): void {
  queryClient.removeQueries({
    predicate: (query) => query.queryKey[0] !== "auth",
  });
}

export async function refreshAuth(
  queryClient: QueryClient,
): Promise<AuthSnapshot | null> {
  const sequence = (authReadSequences.get(queryClient) ?? 0) + 1;
  authReadSequences.set(queryClient, sequence);
  const previousUser = queryClient.getQueryData<AuthUser>(["auth", "me"]);
  const state = await api.get<AuthState>("/api/auth/state");
  let user: AuthUser | undefined;
  if (state.signed_in) user = await api.get<AuthUser>("/api/auth/me");
  if (authReadSequences.get(queryClient) !== sequence) return null;
  if (previousUser && previousUser.id !== user?.id) {
    discardPendingConfirmation();
    removeProtectedQueries(queryClient);
  }
  queryClient.setQueryData(["auth", "state"], state);
  if (user) queryClient.setQueryData(["auth", "me"], user);
  else queryClient.removeQueries({ queryKey: ["auth", "me"], exact: true });
  return { state, user };
}

export function useAuth(): AuthContextValue {
  const auth = useContext(AuthContext);
  if (!auth) throw new Error("useAuth requires AuthGate");
  return auth;
}

export function AuthGate({ children }: Props) {
  const location = useLocation();
  const queryClient = useQueryClient();
  const currentLocation = useRef(location);
  currentLocation.current = location;
  const activeUserId = useRef<string | null>(null);
  const activeUserIsAdmin = useRef(false);
  const pageLeaving = useSyncExternalStore(
    subscribeToPageLeaving,
    isPageLeaving,
    isPageLeaving,
  );
  const auth = useQuery<AuthSnapshot | null>({
    queryKey: ["auth", "snapshot"],
    queryFn: async () =>
      await refreshAuth(queryClient) ??
      queryClient.getQueryData<AuthSnapshot>(["auth", "snapshot"]) ??
      null,
    retry: false,
    // Offline, a check fails instead of waiting: the notice shows and `refresh` finishes.
    networkMode: "always",
    refetchOnReconnect: true,
    // Only after a failed check, with a page to keep. React Query pauses it out of view.
    refetchInterval: ({ state }) =>
      state.status === "error" && state.data ? 30_000 : false,
  });
  const snapshot = auth.data ?? null;
  const nextUserId = snapshot?.user?.id ?? null;
  const identityChanged =
    snapshot !== null &&
    activeUserId.current !== null &&
    activeUserId.current !== nextUserId;
  // The same person stopped being an Admin: load afresh, as for another person.
  const adminLost =
    !identityChanged &&
    activeUserIsAdmin.current &&
    snapshot?.user?.is_admin === false;
  const refresh = useCallback(
    async () => {
      const result = await auth.refetch();
      if (result.error) throw result.error;
    },
    [auth.refetch],
  );
  const finishSignIn = useCallback<AuthContextValue["finishSignIn"]>(
    async (id, destination, stillThere) => {
      publishAuthChange();
      if (stillThere()) {
        pageNavigation.load(destination);
      } else if (activeUserId.current === null) {
        // They've gone to another page, signed out: it learns who they are and keeps its fields.
        await refresh().catch(() => undefined);
      } else if (activeUserId.current !== id) {
        // The page they've gone to is someone else's, or may be.
        pageNavigation.load();
      }
    },
    [refresh],
  );
  const value = useMemo<AuthContextValue | null>(
    () =>
      snapshot
        ? {
            state: snapshot.state,
            user: snapshot.user,
            refresh,
            finishSignIn,
          }
        : null,
    [finishSignIn, refresh, snapshot],
  );

  // Each path drawn is a new visit: a request left behind can't ask to be confirmed. Counted
  // before any layout effect runs, so what a new page sends as it's drawn belongs to it.
  useInsertionEffect(() => {
    noteVisit(location.pathname);
  }, [location.pathname]);

  useLayoutEffect(() => {
    if (!snapshot) return;
    if (!identityChanged && !adminLost) {
      activeUserId.current = nextUserId;
      setPagePerson(nextUserId);
      activeUserIsAdmin.current = snapshot.user?.is_admin === true;
      return;
    }

    discardPendingConfirmation();
    removeProtectedQueries(queryClient);
    publishAuthChange();
    const { pathname, search, hash } = currentLocation.current;
    const currentPath = `${pathname}${search}${hash}`;
    const underAdmin = pathname === "/admin" || pathname.startsWith("/admin/");
    pageNavigation.load(
      adminLost && underAdmin
        ? "/me/security"
        : nextUserId || isPublicAuthPath(pathname)
          ? currentPath
          : signInPath(currentPath, window.location.origin),
    );
  }, [
    adminLost,
    identityChanged,
    nextUserId,
    queryClient,
    snapshot,
  ]);

  useEffect(() => {
    const onSignedOut = () => {
      discardPendingConfirmation();
      removeProtectedQueries(queryClient);
      queryClient.removeQueries({ queryKey: ["auth", "me"], exact: true });
      const signedOut: AuthSnapshot = {
        state: {
          setup_needed: false,
          signed_in: false,
        },
        user: undefined,
      };
      activeUserId.current = null;
      activeUserIsAdmin.current = false;
      queryClient.setQueryData(["auth", "snapshot"], signedOut);
      queryClient.setQueryData<AuthState>(["auth", "state"], {
        setup_needed: false,
        signed_in: false,
      });
    };
    const onAuthChange = (event: StorageEvent) => {
      if (
        event.key !== authChangeStorageKey ||
        event.newValue === null ||
        (event.storageArea !== null && event.storageArea !== window.localStorage)
      ) {
        return;
      }
      discardPendingConfirmation();
      removeProtectedQueries(queryClient);
      pageNavigation.load();
    };
    const onPageShow = (event: PageTransitionEvent) => {
      if (!event.persisted) return;
      pageNavigation.leave();
      discardPendingConfirmation();
      removeProtectedQueries(queryClient);
      pageNavigation.reload();
    };
    window.addEventListener("duckets:signed-out", onSignedOut);
    window.addEventListener("storage", onAuthChange);
    window.addEventListener("pageshow", onPageShow);
    return () => {
      window.removeEventListener("duckets:signed-out", onSignedOut);
      window.removeEventListener("storage", onAuthChange);
      window.removeEventListener("pageshow", onPageShow);
    };
  }, [queryClient]);

  const publicPath = isPublicAuthPath(location.pathname);

  if (pageLeaving) return null;

  if (auth.isPending && !identityChanged) {
    return <p>Checking sign-in…</p>;
  }

  if (auth.isError && !snapshot) {
    return (
      <div>
        <h1>Can't check sign-in</h1>
        <p>Duckets couldn't check sign-in. Try again.</p>
        <Button className="mt-2" onClick={() => void refresh().catch(() => undefined)}>
          Try again
        </Button>
      </div>
    );
  }

  if (!snapshot || identityChanged || adminLost) return <p>Checking sign-in…</p>;

  if (snapshot.state.signed_in && !snapshot.user) {
    return (
      <div>
        <h1>Can't read your account</h1>
        <p>Duckets couldn't read your account. Try again.</p>
        <Button
          className="mt-2"
          working={auth.isFetching}
          onClick={() => void refresh().catch(() => undefined)}
        >
          {auth.isFetching ? "Trying again…" : "Try again"}
        </Button>
      </div>
    );
  }
  if (!value) return null;

  if (!publicPath && snapshot.state.setup_needed) {
    return <Navigate to="/setup" replace />;
  }

  if (!publicPath && !snapshot.state.signed_in) {
    const currentPath = `${location.pathname}${location.search}${location.hash}`;
    return <Navigate to={signInPath(currentPath, window.location.origin)} replace />;
  }

  const showNotice = auth.isError && !publicPath;

  // The page keeps its place in the tree whatever comes after it: moving it would remount it and
  // empty its fields. The confirmation stays after it, as the last dialog in the document.
  return (
    <AuthContext.Provider value={value}>
      {children}
      {value.user ? <ConfirmationProvider key={value.user.id} user={value.user} /> : null}
      {/* Its height is room at the end of the page, so the notice hides nothing. */}
      <div className={showNotice ? "h-48" : undefined}>
        <div
          className={
            showNotice
              ? "fixed inset-x-0 bottom-0 z-30 flex flex-wrap items-center justify-center gap-3 border-t border-line bg-card p-4 shadow-popover tablet:z-15 tablet:pl-64"
              : undefined
          }
        >
          {/* Only the words: the button's change with each check, and would be read out again. */}
          <p className="text-small font-medium" role="status">
            {showNotice ? "Can't check sign-in. Duckets will keep trying." : null}
          </p>
          {showNotice ? (
            <Button
              size="small"
              working={auth.isFetching}
              onClick={() => void refresh().catch(() => undefined)}
            >
              {auth.isFetching ? "Trying again…" : "Try again"}
            </Button>
          ) : null}
        </div>
      </div>
    </AuthContext.Provider>
  );
}
