import { useId } from "react";
import { Link, useLocation, useNavigate } from "react-router";
import {
  householdPath,
  useHouseholdId,
  useHouseholds,
} from "./HouseholdContext";

export function HouseholdSwitcher() {
  const controlId = useId();
  const householdId = useHouseholdId();
  const query = useHouseholds();
  const location = useLocation();
  const navigate = useNavigate();
  const households = query.data?.households;

  if (!households) return null;

  function switchHousehold(nextId: string) {
    const tail = location.pathname.split("/").slice(3).join("/");
    navigate(householdPath(nextId, tail ? `/${tail}` : "/"));
  }

  return (
    <div className="space-y-2 border-b border-border p-3">
      <label htmlFor={controlId} className="block text-sm font-semibold">
        Household
      </label>
      <select
        id={controlId}
        value={householdId}
        onChange={(event) => switchHousehold(event.target.value)}
        className="w-full rounded-md border border-border bg-surface px-2 py-2 text-sm text-ink"
      >
        {households.map(({ id, name }) => (
          <option key={id} value={id}>
            {name}
          </option>
        ))}
      </select>
      <Link to="/households/new" className="block text-sm text-muted hover:text-ink">
        New household
      </Link>
    </div>
  );
}
