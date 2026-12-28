import { useAuth } from "../../auth/AuthGate";
import {
  type Household,
  useHouseholds,
  useOptionalHouseholdId,
} from "../../households/HouseholdContext";

export type Role = "admin" | "editor" | "viewer";

// The household that's open, as the server lists it.
export function useOpenHousehold(): Household | undefined {
  const householdId = useOptionalHouseholdId();
  return useHouseholds().data?.households.find(({ id }) => id === householdId);
}

// Their role in the household that's open, or with none open whether they're an Admin. For what to
// show: the server checks every request. A missing or unknown role is a Viewer's.
export function useRole(): Role {
  const open = useOptionalHouseholdId() !== undefined;
  const role = useOpenHousehold()?.role;
  const { user } = useAuth();
  if (!open) return user?.is_admin ? "admin" : "viewer";
  return role === "admin" || role === "editor" ? role : "viewer";
}
