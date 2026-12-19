import { useQuery } from "@tanstack/react-query";
import { useEffect } from "react";
import { Link, useParams } from "react-router";
import { api } from "../api/client";
import { AppShell } from "../components/shell/AppShell";

export type Household = { id: string; name: string };

type HouseholdList = { households: Household[] };

const lastHouseholdKey = "duckets.lastHousehold";

function checkHouseholdId(id: string): void {
  if (!id || id === "." || id === "..") {
    throw new Error("Household id must name one path segment");
  }
}

function checkPath(path: string): void {
  if (!path.startsWith("/")) throw new Error("Household paths must start with /");
  const pathname = path.split(/[?#]/, 1)[0];
  const unsafeSegment = pathname.split("/").some((segment) => segment === "." || segment === "..");
  if (unsafeSegment || path.includes("\\") || /%(?:2e|2f|5c)/i.test(path)) {
    throw new Error("Household paths cannot contain traversal or encoded separators");
  }
}

export function householdPath(id: string, path = "/"): string {
  checkHouseholdId(id);
  checkPath(path);
  const base = `/h/${encodeURIComponent(id)}`;
  return path === "/" ? base : `${base}${path}`;
}

export function householdKey(id: string, ...parts: unknown[]): unknown[] {
  return ["household", id, ...parts];
}

export function useHouseholdId(): string {
  const id = useParams().householdId;
  if (id === undefined) throw new Error("useHouseholdId requires a household route");
  return id;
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

  useEffect(() => {
    if (listed) localStorage.setItem(lastHouseholdKey, householdId);
  }, [householdId, listed]);

  if (query.isPending) return <p>Loading…</p>;

  if (query.isError && (!query.data || !listed)) {
    return (
      <div>
        <p>Duckets can't read the household list.</p>
        <button type="button" onClick={() => void query.refetch()}>
          Try again
        </button>
      </div>
    );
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
