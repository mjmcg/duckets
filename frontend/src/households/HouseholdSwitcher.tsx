import { Check, ChevronsUpDown } from "lucide-react";
import { useLayoutEffect, useRef, useState } from "react";
import { Link, useLocation, useNavigationType } from "react-router";
import { Button } from "../components/ui/button";
import { Popup, popupRow } from "../components/ui/popup";
import { householdPath, useHouseholds, useOptionalHouseholdId } from "./HouseholdContext";

// Only on Settings, and only for someone with more than one household.
export function HouseholdSwitcher() {
  const householdId = useOptionalHouseholdId();
  const households = useHouseholds().data?.households;
  const [open, setOpen] = useState(false);
  const buttonRef = useRef<HTMLButtonElement>(null);
  const { state } = useLocation();
  const how = useNavigationType();
  const name = households?.find(({ id }) => id === householdId)?.name;

  // The page is drawn afresh for the household just chosen, and the cursor stays on this button.
  // Not when they come back to it later.
  useLayoutEffect(() => {
    if (how === "PUSH" && state?.switched) buttonRef.current?.focus();
  }, []);

  if (!households || households.length < 2 || name === undefined) return null;

  return (
    <div className="mb-4 flex max-w-lg items-center gap-x-3 gap-y-1 max-tablet:flex-col max-tablet:items-stretch">
      <span className="shrink-0 text-small font-semibold">Household</span>
      <Popup
        as={Button}
        button={{
          "aria-label": `Household: ${name}. Switch household`,
          className: "max-tablet:w-full max-tablet:justify-between",
          children: (
            <>
              {name}
              <ChevronsUpDown aria-hidden="true" className="size-4 shrink-0" />
            </>
          ),
        }}
        buttonRef={buttonRef}
        label="Households"
        open={open}
        place="top-full left-0 mt-1.5 origin-top-left"
        onOpenChange={setOpen}
      >
        {households.map((household) => (
          <Link
            aria-current={household.id === householdId || undefined}
            className={popupRow}
            key={household.id}
            state={{ switched: true }}
            to={householdPath(household.id, "/settings/household")}
            onClick={(event) => {
              if (household.id === householdId) event.preventDefault();
              setOpen(false);
              buttonRef.current?.focus();
            }}
          >
            <span className="min-w-0 flex-1 wrap-anywhere">{household.name}</span>
            {household.id === householdId ? (
              <Check aria-hidden="true" className="shrink-0" size={18} strokeWidth={1.9} />
            ) : null}
          </Link>
        ))}
      </Popup>
    </div>
  );
}
