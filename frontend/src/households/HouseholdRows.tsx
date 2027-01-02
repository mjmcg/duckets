import { Check } from "lucide-react";
import { Link, useLocation } from "react-router";
import { popupRow } from "../components/ui/popup";
import { useHouseholds, useOptionalHouseholdId } from "./HouseholdContext";
import { afterSwitch } from "./switching";

// Every household someone can open, the open one marked: under their name, and on Settings ›
// Household. `from` says which, as each puts the cursor back on itself.
export function HouseholdRows({
  from,
  onChoose,
}: {
  from: "name" | "page";
  onChoose: () => void;
}) {
  const householdId = useOptionalHouseholdId();
  const households = useHouseholds().data?.households ?? [];
  const { pathname } = useLocation();

  return households.map((household) => {
    const open = household.id === householdId;
    return (
      <Link
        aria-current={open || undefined}
        className={`${popupRow} leading-snug`}
        key={household.id}
        state={{ switched: from }}
        to={afterSwitch(pathname, household)}
        onClick={(event) => {
          if (open) event.preventDefault();
          onChoose();
        }}
      >
        <span className="min-w-0 flex-1 wrap-anywhere">
          {household.name}
          {household.unavailable ? (
            <>
              {" "}
              <span className="block text-label font-semibold text-warn">Can't be opened</span>
            </>
          ) : null}
        </span>
        {open ? <Check aria-hidden="true" className="shrink-0" size={18} strokeWidth={1.9} /> : null}
      </Link>
    );
  });
}
