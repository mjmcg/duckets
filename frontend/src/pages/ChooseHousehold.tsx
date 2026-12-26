import { Navigate } from "react-router";
import { useAuth } from "../auth/AuthGate";
import { SignOutButton } from "../auth/SignOutButton";
import { Button } from "../components/ui/button";
import { householdPath, useHouseholds } from "../households/HouseholdContext";

function storedHouseholdId(): string | null {
  try {
    return localStorage.getItem("duckets.lastHousehold");
  } catch {
    return null;
  }
}

export function ChooseHousehold() {
  const query = useHouseholds();
  const { user } = useAuth();

  if (query.isPending) return <p>Loading…</p>;

  if (query.isError && !query.data) {
    return (
      <div>
        <p>Duckets can't read the household list.</p>
        <Button className="mt-2" onClick={() => void query.refetch()}>
          Try again
        </Button>
      </div>
    );
  }

  const households = query.data?.households ?? [];
  if (households.length === 0) {
    if (!user?.is_admin) {
      return (
        <div>
          <p>You're not in a household yet. Ask a Duckets Admin to invite you.</p>
          <SignOutButton />
        </div>
      );
    }
    return <Navigate to="/households/new" replace />;
  }

  const storedId = storedHouseholdId();
  const selected = households.find(({ id }) => id === storedId) ?? households[0];
  return <Navigate to={householdPath(selected.id)} replace />;
}
