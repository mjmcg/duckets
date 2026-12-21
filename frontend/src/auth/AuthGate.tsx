import {
  type QueryClient,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import {
  createContext,
  type ReactNode,
  useContext,
  useEffect,
  useLayoutEffect,
  useMemo,
  useState,
} from "react";
import { useLocation, Navigate } from "react-router";
import { api, discardPendingConfirmation } from "../api/client";
import { ConfirmationProvider } from "./ConfirmDialog";
import { signInPath } from "./navigation";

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
const publicAuthPaths = ["/setup", "/sign-in", "/invite/", "/reset/"];

function isPublicAuthPath(pathname: string): boolean {
  return publicAuthPaths.some(
    (path) => pathname === path.replace(/\/$/, "") || pathname.startsWith(path),
  );
}

function removeProtectedQueries(queryClient: QueryClient): void {
  queryClient.removeQueries({
    predicate: (query) => query.queryKey[0] !== "auth",
  });
}

export async function refreshAuth(queryClient: QueryClient): Promise<void> {
  discardPendingConfirmation();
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
  const value = useMemo<AuthContextValue | null>(
    () =>
      state.data
        ? {
            state: state.data,
            user: state.data.signed_in ? user.data : undefined,
            refresh: () => refreshAuth(queryClient),
          }
        : null,
    [queryClient, state.data, user.data],
  );

  useEffect(() => {
    const onSignedOut = () => {
      discardPendingConfirmation();
      removeProtectedQueries(queryClient);
      queryClient.removeQueries({ queryKey: ["auth", "me"], exact: true });
      queryClient.setQueryData<AuthState>(["auth", "state"], {
        setup_needed: false,
        signed_in: false,
      });
      setActiveUserId(null);
    };
    window.addEventListener("duckets:signed-out", onSignedOut);
    return () => window.removeEventListener("duckets:signed-out", onSignedOut);
  }, [queryClient]);

  useLayoutEffect(() => {
    const nextUserId = state.data?.signed_in ? user.data?.id ?? null : null;
    if (nextUserId !== activeUserId) {
      discardPendingConfirmation();
      removeProtectedQueries(queryClient);
      setActiveUserId(nextUserId);
    }
  }, [activeUserId, queryClient, state.data?.signed_in, user.data?.id]);

  if (state.isPending) return <p>Checking sign-in…</p>;

  if (state.isError && !state.data) {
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
  if (state.data?.signed_in && user.isError) {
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

  if (isPublicAuthPath(location.pathname)) {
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
