import { useAuth } from "../../auth/AuthGate";
import { useHouseholds, useOptionalHouseholdId } from "../../households/HouseholdContext";

export type Role = "admin" | "editor" | "viewer";

// Their role in the household that's open, or with none open whether they're an Admin. For what to
// show: the server checks every request. A missing or unknown role is a Viewer's.
export function useRole(): Role {
  const householdId = useOptionalHouseholdId();
  const households = useHouseholds().data?.households;
  const { user } = useAuth();
  if (householdId === undefined) return user?.is_admin ? "admin" : "viewer";
  const role = households?.find(({ id }) => id === householdId)?.role;
  return role === "admin" || role === "editor" ? role : "viewer";
}
