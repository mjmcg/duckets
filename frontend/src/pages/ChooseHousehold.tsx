import { Navigate } from "react-router";
import { householdPath, useHouseholds } from "../households/HouseholdContext";

export function ChooseHousehold() {
  const query = useHouseholds();

  if (query.isPending) return <p>Loading…</p>;

  if (query.isError && !query.data) {
    return (
      <div>
        <p>Duckets can't read the household list.</p>
        <button type="button" onClick={() => void query.refetch()}>
          Try again
        </button>
      </div>
    );
  }

  const households = query.data?.households ?? [];
  if (households.length === 0) {
    return <Navigate to="/households/new" replace />;
  }

  const storedId = localStorage.getItem("duckets.lastHousehold");
  const selected = households.find(({ id }) => id === storedId) ?? households[0];
  return <Navigate to={householdPath(selected.id)} replace />;
}
