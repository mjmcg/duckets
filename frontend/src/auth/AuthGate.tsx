import {
  type QueryClient,
  useQueryClient,
} from "@tanstack/react-query";
import {
  useCallback,
  createContext,
  type ReactNode,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { useLocation, Navigate } from "react-router";
import {
  api,
  authChangeStorageKey,
  discardPendingConfirmation,
  pageNavigation,
  publishAuthChange,
} from "../api/client";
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
};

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
  const [snapshot, setSnapshot] = useState<AuthSnapshot | null>(null);
  const [refreshStatus, setRefreshStatus] = useState<"pending" | "idle" | "error">(
    "pending",
  );
  const refreshSequence = useRef(0);
  const activeUserId = useRef<string | null>(null);
  const refresh = useCallback(
    async () => {
      const sequence = ++refreshSequence.current;
      setRefreshStatus("pending");
      try {
        const next = await refreshAuth(queryClient);
        if (!next || sequence !== refreshSequence.current) return;
        const nextUserId = next.user?.id ?? null;
        const previousUserId = activeUserId.current;
        if (previousUserId && previousUserId !== nextUserId) {
          discardPendingConfirmation();
          removeProtectedQueries(queryClient);
          publishAuthChange();
          const currentPath =
            `${currentLocation.current.pathname}` +
            `${currentLocation.current.search}` +
            `${currentLocation.current.hash}`;
          pageNavigation.load(
            nextUserId || isPublicAuthPath(currentLocation.current.pathname)
              ? currentPath
              : signInPath(currentPath, window.location.origin),
          );
          return;
        }
        activeUserId.current = nextUserId;
        setSnapshot(next);
        setRefreshStatus("idle");
      } catch (error) {
        if (sequence === refreshSequence.current) setRefreshStatus("error");
        throw error;
      }
    },
    [queryClient],
  );
  const value = useMemo<AuthContextValue | null>(
    () =>
      snapshot
        ? {
            state: snapshot.state,
            user: snapshot.user,
            refresh,
          }
        : null,
    [refresh, snapshot],
  );

  useEffect(() => {
    void refresh().catch(() => undefined);
  }, [refresh]);

  useEffect(() => {
    const onSignedOut = () => {
      refreshSequence.current += 1;
      setRefreshStatus("idle");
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
      queryClient.setQueryData<AuthState>(["auth", "state"], {
        setup_needed: false,
        signed_in: false,
      });
      activeUserId.current = null;
      setSnapshot(signedOut);
    };
    const onAuthChange = (event: StorageEvent) => {
      if (
        event.key !== authChangeStorageKey ||
        event.newValue === null ||
        (event.storageArea !== null && event.storageArea !== window.localStorage)
      ) {
        return;
      }
      refreshSequence.current += 1;
      setRefreshStatus("pending");
      discardPendingConfirmation();
      removeProtectedQueries(queryClient);
      const nextLocation = currentLocation.current;
      pageNavigation.load(
        `${nextLocation.pathname}${nextLocation.search}${nextLocation.hash}`,
      );
    };
    window.addEventListener("duckets:signed-out", onSignedOut);
    window.addEventListener("storage", onAuthChange);
    return () => {
      window.removeEventListener("duckets:signed-out", onSignedOut);
      window.removeEventListener("storage", onAuthChange);
    };
  }, [queryClient]);

  const publicPath = isPublicAuthPath(location.pathname);

  if (refreshStatus === "pending" && !publicPath) return <p>Checking sign-in…</p>;

  if (refreshStatus === "error" && !publicPath) {
    return (
      <div>
        <h1>Can't check sign-in</h1>
        <p>Duckets couldn't check sign-in. Try again.</p>
        <button type="button" onClick={() => void refresh().catch(() => undefined)}>
          Try again
        </button>
      </div>
    );
  }

  if (refreshStatus === "error" && !snapshot) {
    return (
      <div>
        <h1>Can't check sign-in</h1>
        <p>Duckets couldn't check sign-in. Try again.</p>
        <button type="button" onClick={() => void refresh().catch(() => undefined)}>
          Try again
        </button>
      </div>
    );
  }

  if (!snapshot) return <p>Checking sign-in…</p>;

  if (snapshot.state.signed_in && !snapshot.user) {
    return (
      <div>
        <h1>Can't read your account</h1>
        <p>Duckets couldn't read your account. Try again.</p>
        <button type="button" onClick={() => void refresh().catch(() => undefined)}>
          Try again
        </button>
      </div>
    );
  }
  if (!value) return null;

  const content = value.user ? (
    <ConfirmationProvider key={value.user.id} user={value.user}>
      {children}
    </ConfirmationProvider>
  ) : (
    children
  );

  if (publicPath) {
    return <AuthContext.Provider value={value}>{content}</AuthContext.Provider>;
  }

  if (snapshot.state.setup_needed) {
    return <Navigate to="/setup" replace />;
  }

  if (!snapshot.state.signed_in) {
    const currentPath = `${location.pathname}${location.search}${location.hash}`;
    return <Navigate to={signInPath(currentPath, window.location.origin)} replace />;
  }

  return <AuthContext.Provider value={value}>{content}</AuthContext.Provider>;
}
