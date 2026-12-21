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
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { useLocation, Navigate } from "react-router";
import {
  api,
  authChangeStorageKey,
  beginAuthTransition,
  discardPendingConfirmation,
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

const AuthContext = createContext<AuthContextValue | null>(null);

function removeProtectedQueries(queryClient: QueryClient): void {
  queryClient.removeQueries({
    predicate: (query) => query.queryKey[0] !== "auth",
  });
}

export async function refreshAuth(
  queryClient: QueryClient,
  publish = true,
): Promise<void> {
  beginAuthTransition(publish);
  removeProtectedQueries(queryClient);
  const state = await api.get<AuthState>("/api/auth/state");
  let user: AuthUser | undefined;
  if (state.signed_in) user = await api.get<AuthUser>("/api/auth/me");
  queryClient.setQueryData(["auth", "state"], state);
  if (user) queryClient.setQueryData(["auth", "me"], user);
  else queryClient.removeQueries({ queryKey: ["auth", "me"], exact: true });
}

export function useAuth(): AuthContextValue {
  const auth = useContext(AuthContext);
  if (!auth) throw new Error("useAuth requires AuthGate");
  return auth;
}

export function AuthGate({ children }: Props) {
  const location = useLocation();
  const queryClient = useQueryClient();
  const [activeUserId, setActiveUserId] = useState<string | null>(null);
  const [refreshStatus, setRefreshStatus] = useState<"idle" | "pending" | "error">("idle");
  const refreshSequence = useRef(0);
  const state = useQuery<AuthState>({
    queryKey: ["auth", "state"],
    queryFn: () => api.get<AuthState>("/api/auth/state"),
    retry: false,
  });
  const user = useQuery<AuthUser>({
    queryKey: ["auth", "me"],
    queryFn: () => api.get<AuthUser>("/api/auth/me"),
    enabled: state.data?.signed_in === true,
    retry: false,
  });
  const refresh = useCallback(
    async (publish = true) => {
      const sequence = ++refreshSequence.current;
      setRefreshStatus("pending");
      try {
        await refreshAuth(queryClient, publish);
        if (sequence === refreshSequence.current) setRefreshStatus("idle");
      } catch (error) {
        if (sequence === refreshSequence.current) setRefreshStatus("error");
        throw error;
      }
    },
    [queryClient],
  );
  const value = useMemo<AuthContextValue | null>(
    () =>
      state.data
        ? {
            state: state.data,
            user: state.data.signed_in ? user.data : undefined,
            refresh,
          }
        : null,
    [refresh, state.data, user.data],
  );

  useEffect(() => {
    const onSignedOut = () => {
      beginAuthTransition(false);
      refreshSequence.current += 1;
      setRefreshStatus("idle");
      removeProtectedQueries(queryClient);
      queryClient.removeQueries({ queryKey: ["auth", "me"], exact: true });
      queryClient.setQueryData<AuthState>(["auth", "state"], {
        setup_needed: false,
        signed_in: false,
      });
      setActiveUserId(null);
    };
    const onAuthChange = (event: StorageEvent) => {
      if (
        event.key !== authChangeStorageKey ||
        event.newValue === null ||
        (event.storageArea !== null && event.storageArea !== window.localStorage)
      ) {
        return;
      }
      void refresh(false).catch(() => undefined);
    };
    window.addEventListener("duckets:signed-out", onSignedOut);
    window.addEventListener("storage", onAuthChange);
    return () => {
      window.removeEventListener("duckets:signed-out", onSignedOut);
      window.removeEventListener("storage", onAuthChange);
    };
  }, [queryClient, refresh]);

  useLayoutEffect(() => {
    const nextUserId = state.data?.signed_in ? user.data?.id ?? null : null;
    if (nextUserId !== activeUserId) {
      discardPendingConfirmation();
      removeProtectedQueries(queryClient);
      setActiveUserId(nextUserId);
    }
  }, [activeUserId, queryClient, state.data?.signed_in, user.data?.id]);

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

  if (state.isPending) return <p>Checking sign-in…</p>;

  if (state.isError && (!state.data || !publicPath)) {
    return (
      <div>
        <h1>Can't check sign-in</h1>
        <p>Duckets couldn't check sign-in. Try again.</p>
        <button type="button" onClick={() => void state.refetch()}>
          Try again
        </button>
      </div>
    );
  }

  if (state.data?.signed_in && user.isPending) return <p>Checking your account…</p>;
  if (state.data?.signed_in && user.isError && (!user.data || !publicPath)) {
    return (
      <div>
        <h1>Can't read your account</h1>
        <p>Duckets couldn't read your account. Try again.</p>
        <button type="button" onClick={() => void user.refetch()}>
          Try again
        </button>
      </div>
    );
  }
  if (
    state.data?.signed_in &&
    user.data &&
    activeUserId !== user.data.id
  ) {
    return <p>Checking your account…</p>;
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

  if (state.data.setup_needed) {
    return <Navigate to="/setup" replace />;
  }

  if (!state.data.signed_in) {
    const currentPath = `${location.pathname}${location.search}${location.hash}`;
    return <Navigate to={signInPath(currentPath, window.location.origin)} replace />;
  }

  return <AuthContext.Provider value={value}>{content}</AuthContext.Provider>;
}
