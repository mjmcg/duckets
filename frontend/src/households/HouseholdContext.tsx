import {
  type QueryClient,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { Link, useParams } from "react-router";
import { useAuth } from "../auth/AuthGate";
import { api, ApiError, containedPath, pageNavigation } from "../api/client";
import { AppShell } from "../components/shell/AppShell";

export type Household = { id: string; name: string };
export type AdminDirectoryUser = {
  id: string;
  email: string;
  display_name: string;
  is_admin: boolean;
  households: string[];
};

type HouseholdList = { households: Household[] };
type AdminDirectory = { users: AdminDirectoryUser[] };

const lastHouseholdKey = "duckets.lastHousehold";
export const adminDirectoryQueryKey = ["admin", "users"] as const;

function checkHouseholdId(id: string): void {
  if (!id || id === "." || id === "..") {
    throw new Error("Household id must name one path segment");
  }
}

function rememberLastHousehold(id: string): void {
  try {
    localStorage.setItem(lastHouseholdKey, id);
  } catch {
    return;
  }
}

export function householdPath(id: string, path = "/"): string {
  checkHouseholdId(id);
  const base = `/h/${encodeURIComponent(id)}`;
  return path === "/" ? base : containedPath(base, path);
}

export function householdKey(id: string, ...parts: unknown[]): unknown[] {
  return ["household", id, ...parts];
}

export async function refetchAfterWrite(
  queryClient: QueryClient,
  queryKey: readonly unknown[],
): Promise<boolean> {
  await queryClient.cancelQueries({ queryKey, exact: true });
  await queryClient.refetchQueries({
    queryKey,
    exact: true,
    type: "active",
  });
  return queryClient.getQueryState(queryKey)?.status === "success";
}

export function useAdminDirectory() {
  const { user } = useAuth();
  const queryClient = useQueryClient();
  const directory = useQuery({
    queryKey: adminDirectoryQueryKey,
    queryFn: () => api.get<AdminDirectory>("/api/admin/users"),
    enabled: user?.is_admin === true,
    retry: (failureCount, error) =>
      !(
        error instanceof ApiError &&
        error.status === 403 &&
        error.code === "not_allowed"
      ) && failureCount < 1,
  });

  useEffect(() => {
    if (user && !user.is_admin) {
      queryClient.removeQueries({
        queryKey: adminDirectoryQueryKey,
        exact: true,
      });
    }
  }, [queryClient, user]);

  useEffect(() => {
    if (
      directory.error instanceof ApiError &&
      directory.error.status === 403 &&
      directory.error.code === "not_allowed"
    ) {
      pageNavigation.load("/me/security");
    }
  }, [directory.error]);

  return directory;
}

export function useHouseholdId(): string {
  const id = useParams().householdId;
  if (id === undefined) throw new Error("useHouseholdId requires a household route");
  return id;
}

export function useOptionalHouseholdId(): string | undefined {
  return useParams().householdId;
}

export function useHouseholds() {
  return useQuery({
    queryKey: ["households"],
    queryFn: () => api.get<HouseholdList>("/api/households"),
  });
}

export function HouseholdLayout() {
  const householdId = useHouseholdId();
  const query = useHouseholds();
  const listed = query.data?.households.some(({ id }) => id === householdId) ?? false;
  const [listFailed, setListFailed] = useState(false);

  useEffect(() => {
    if (listed) rememberLastHousehold(householdId);
  }, [householdId, listed]);

  useEffect(() => {
    if (query.isError) setListFailed(true);
    else if (query.isSuccess) setListFailed(false);
  }, [query.isError, query.isSuccess]);

  if (
    (query.isError ||
      query.fetchStatus === "paused" ||
      (listFailed && query.fetchStatus !== "idle")) &&
    (!query.data || !listed)
  ) {
    return (
      <div>
        <p>Duckets can't read the household list.</p>
        <button
          type="button"
          disabled={query.fetchStatus !== "idle"}
          onClick={() => void query.refetch({ cancelRefetch: false })}
        >
          Try again
        </button>
      </div>
    );
  }

  if (query.isPending || (!listed && query.fetchStatus === "fetching")) {
    return <p>Loading…</p>;
  }

  if (!listed) {
    return (
      <div>
        <h1>No such household</h1>
        <Link to="/">Choose a household</Link>
      </div>
    );
  }

  return <AppShell key={householdId} />;
}
