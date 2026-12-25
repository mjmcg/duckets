import { useEffect, useId, useRef } from "react";
import { Link, useLocation, useNavigate } from "react-router";
import {
  householdPath,
  useHouseholdId,
  useHouseholds,
} from "./HouseholdContext";

export function HouseholdSwitcher() {
  const controlId = useId();
  const controlRef = useRef<HTMLSelectElement>(null);
  const householdId = useHouseholdId();
  const query = useHouseholds();
  const location = useLocation();
  const navigate = useNavigate();
  const households = query.data?.households;

  useEffect(() => {
    const shouldFocus =
      typeof location.state === "object" &&
      location.state !== null &&
      "focusSwitcher" in location.state &&
      location.state.focusSwitcher === true;
    if (!households || !shouldFocus || !controlRef.current) return;

    controlRef.current.focus();
    navigate(`${location.pathname}${location.search}${location.hash}`, {
      replace: true,
      state: null,
    });
  }, [
    households,
    location.hash,
    location.pathname,
    location.search,
    location.state,
    navigate,
  ]);

  if (!households) return null;

  function switchHousehold(nextId: string) {
    const tail = location.pathname.split("/").slice(3).join("/");
    navigate(householdPath(nextId, tail ? `/${tail}` : "/"), {
      state: { focusSwitcher: true },
    });
  }

  return (
    <div className="space-y-2 border-b border-line p-3">
      <label htmlFor={controlId} className="block text-small font-semibold">
        Household
      </label>
      <select
        ref={controlRef}
        id={controlId}
        value={householdId}
        onChange={(event) => switchHousehold(event.target.value)}
        className="w-full rounded-md border border-field-line bg-card px-2 py-2 text-small text-ink"
      >
        {households.map(({ id, name }) => (
          <option key={id} value={id}>
            {name}
          </option>
        ))}
      </select>
      <Link to="/households/new" className="block text-small text-ink-muted hover:text-ink">
        New household
      </Link>
    </div>
  );
}
