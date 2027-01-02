import { Navigate } from "react-router";
import { useAuth } from "../auth/AuthGate";
import { useSignOut } from "../auth/SignOutButton";
import { Button } from "../components/ui/button";
import { CannotOpen } from "../households/CannotOpen";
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
  const signOut = useSignOut();

  if (query.isPending) return <p>Loading…</p>;

  // An empty list from before may be out of date: they may be in one by now.
  if (query.isError && !query.data?.households.length) {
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
      // They're in one: it can't be opened.
      if (query.data?.unavailable) return <CannotOpen />;
      return (
        <section className="max-w-[40rem] rounded-card border border-line bg-card p-3.5 shadow-card">
          <h2 className="text-title font-bold">You're not in a household yet</h2>
          <p className="mt-0.5 text-ink-muted">Ask an Admin to invite you.</p>
          <Button className="mt-3.5" onClick={() => void signOut()}>
            Sign out
          </Button>
        </section>
      );
    }
    return <Navigate to="/households/new" replace />;
  }

  const storedId = storedHouseholdId();
  // The one used last, even if it can't be opened now: not another in its place, unasked.
  const selected =
    households.find(({ id }) => id === storedId) ??
    households.find(({ unavailable }) => !unavailable) ??
    households[0];
  return <Navigate to={householdPath(selected.id)} replace />;
}
