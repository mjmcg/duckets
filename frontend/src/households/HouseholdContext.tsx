import { type QueryClient, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { Link, Navigate, Outlet, useParams } from "react-router";
import { useAuth } from "../auth/AuthGate";
import { api, ApiError, containedPath, pageNavigation } from "../api/client";
import { Button, linkClasses } from "../components/ui/button";
import { CannotOpen } from "./CannotOpen";

// `unavailable`: it can't be opened. Only an Admin's list has such a household; anyone else's says
// that there is one, and not which.
export type Household = { id: string; name: string; role?: string; unavailable?: boolean };
export type AdminDirectoryUser = {
  id: string;
  email: string;
  display_name: string;
  is_admin: boolean;
  households: string[];
};

type HouseholdList = { households: Household[]; unavailable?: boolean };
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
  const state = queryClient.getQueryState(queryKey);
  // Offline, the read is paused while the status still says the old data succeeded.
  return state?.status === "success" && state.fetchStatus === "idle";
}

export function useAdminDirectory() {
  const { user } = useAuth();
  const householdId = useOptionalHouseholdId();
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
    if (
      directory.error instanceof ApiError &&
      directory.error.status === 403 &&
      directory.error.code === "not_allowed"
    ) {
      pageNavigation.load(householdId === undefined ? "/me/security" : householdPath(householdId));
    }
  }, [directory.error, householdId]);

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

// The household the frame's links lead to. Not one the list doesn't have: they'd lead back to
// "No such household". Nor one that can't be opened: it has no pages.
export function useLinkedHouseholdId(): string | undefined {
  const householdId = useOptionalHouseholdId();
  const households = useHouseholds().data?.households;
  const household = households?.find(({ id }) => id === householdId);
  if (households && (!household || household.unavailable)) return undefined;
  return householdId;
}

// For what to show: the server checks every request. A missing or unknown role is a Viewer's.
export function useCanImport(): boolean {
  const householdId = useOptionalHouseholdId();
  const household = useHouseholds().data?.households.find(({ id }) => id === householdId);
  if (household?.unavailable) return false;
  return household?.role === "admin" || household?.role === "editor";
}

export function HouseholdLayout() {
  const householdId = useHouseholdId();
  const queryClient = useQueryClient();
  const query = useHouseholds();
  const household = query.data?.households.find(({ id }) => id === householdId);
  const listed = household !== undefined;
  const [listFailed, setListFailed] = useState(false);

  useEffect(() => {
    if (listed) rememberLastHousehold(householdId);
  }, [householdId, listed]);

  // It can stop opening while it's in use, before the list says so. Asked once: a list that still
  // has it as fine isn't asked over and over.
  useEffect(() => {
    let asked = false;
    return queryClient.getQueryCache().subscribe((event) => {
      if (asked || event.type !== "updated" || event.action.type !== "error") return;
      const [scope, id] = event.query.queryKey;
      const { error } = event.action;
      if (scope !== "household" || id !== householdId) return;
      if (!(error instanceof ApiError) || error.code !== "household_unavailable") return;
      asked = true;
      void queryClient.invalidateQueries({ queryKey: ["households"] });
    });
  }, [householdId, queryClient]);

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
        <Button
          className="mt-2"
          disabled={query.fetchStatus !== "idle"}
          working={query.fetchStatus === "fetching"}
          onClick={() => void query.refetch({ cancelRefetch: false })}
        >
          {query.fetchStatus === "fetching" ? "Trying again…" : "Try again"}
        </Button>
      </div>
    );
  }

  if (query.isPending || (!listed && query.fetchStatus === "fetching")) {
    return <p>Loading…</p>;
  }

  if (!household) {
    // Anyone but an Admin isn't told which one can't be opened, so it isn't in their list. `/`
    // opens another, or says so.
    if (query.data?.unavailable) return <Navigate to="/" replace />;
    return (
      <div>
        <h1>No such household</h1>
        <Link className={linkClasses} to="/">
          Choose a household
        </Link>
      </div>
    );
  }

  // Drawn afresh for each household: nothing typed or read in one shows in another.
  if (household.unavailable) return <CannotOpen key={householdId} name={household.name} />;
  return <Outlet key={householdId} />;
}
