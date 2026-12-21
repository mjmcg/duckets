import { useQuery } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { Link, useParams } from "react-router";
import { api, containedPath } from "../api/client";
import { AppShell } from "../components/shell/AppShell";

export type Household = { id: string; name: string };

type HouseholdList = { households: Household[] };

const lastHouseholdKey = "duckets.lastHousehold";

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
