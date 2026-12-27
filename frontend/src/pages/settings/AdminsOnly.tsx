import { type ReactNode, useEffect } from "react";
import { ApiError, pageNavigation } from "../../api/client";
import { householdPath, useOptionalHouseholdId } from "../../households/HouseholdContext";
import { useRole } from "./useRole";

// For a page that's only an Admin's. Nobody else gets any of it drawn or read: they go to the
// household's first page, or with none open to Security.
export function AdminsOnly({ children }: { children: ReactNode }) {
  const isAdmin = useRole() === "admin";
  useLeave(!isAdmin, useAway());
  return isAdmin ? children : null;
}

// The server's answer to someone who has stopped being an Admin, or whose household is gone.
export function isTurnedAway(error: unknown): boolean {
  return (
    error instanceof ApiError &&
    ((error.status === 403 && error.code === "not_allowed") || error.code === "unknown_household")
  );
}

// Give it the error of each thing such a page reads. Once it says true Duckets is leaving, for the
// same place, and nothing of the page may still be drawn.
export function useTurnedAway(error: unknown): boolean {
  const away = useAway();
  const turnedAway = isTurnedAway(error);
  useLeave(turnedAway, (error as ApiError | null)?.status === 404 ? "/" : away);
  return turnedAway;
}

function useAway() {
  const householdId = useOptionalHouseholdId();
  return householdId === undefined ? "/me/security" : householdPath(householdId);
}

function useLeave(leaves: boolean, to: string) {
  useEffect(() => {
    if (leaves) pageNavigation.load(to);
  }, [leaves, to]);
}
