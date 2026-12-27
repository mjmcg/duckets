import { useQuery } from "@tanstack/react-query";
import { api, ApiError } from "../../api/client";
import { householdKey } from "../../households/HouseholdContext";

export type ImportRun = {
  id: number;
  source: "quicken" | "snapshot";
  started_at: string;
  added: number;
  changed: number;
  removed: number;
  status: "ok" | "failed";
  warnings: string[];
  lots_skipped: number;
  lot_assignments_dropped: number;
  message: string | null;
};

// `GET /imports` gives the newest 50.
export const listedImports = 50;

export const importsKey = (householdId: string) => householdKey(householdId, "imports");

export function useImports(householdId: string) {
  return useQuery({
    queryKey: importsKey(householdId),
    queryFn: () => api.household(householdId).get<{ imports: ImportRun[] }>("/imports"),
  });
}

export function useHouseholdSettings(householdId: string) {
  return useQuery({
    queryKey: householdKey(householdId, "settings", "household"),
    queryFn: () =>
      api.household(householdId).get<{ quicken_path_set: boolean }>("/settings/household"),
  });
}

// "1 holding", "2,140 holdings"
export function counted(count: number, one: string, many = `${one}s`): string {
  return `${count.toLocaleString("en-US")} ${count === 1 ? one : many}`;
}

// The answer, or a failure once the time is up. The request itself goes on: `late` runs when it ends.
export function within<T>(answer: Promise<T>, ms: number, late?: () => void): Promise<T> {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      reject(new Error("No answer in time"));
      if (late) answer.then(late, late);
    }, ms);
    answer.then(resolve, reject).finally(() => clearTimeout(timer));
  });
}

// What Duckets itself said no with. Anything else, like a proxy's page or its own 502, says nothing
// about whether the request was carried out. Of the 5xx, Duckets refuses only with 503.
export function refusalOf(error: unknown): ApiError | null {
  if (!(error instanceof ApiError) || error.code === `http_${error.status}`) return null;
  return error.status < 500 || error.status === 503 ? error : null;
}
