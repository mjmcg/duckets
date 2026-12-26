import { Check, ChevronsUpDown } from "lucide-react";
import { useRef, useState } from "react";
import { Link } from "react-router";
import { menuName, menuRow, menuTile } from "../components/shell/Nav";
import { Popup, popupRow } from "../components/ui/popup";
import { householdPath, useHouseholdId, useHouseholds } from "./HouseholdContext";

export function HouseholdSwitcher({ icons }: { icons: boolean }) {
  const householdId = useHouseholdId();
  const households = useHouseholds().data?.households;
  const [open, setOpen] = useState(false);
  const buttonRef = useRef<HTMLButtonElement>(null);
  const name = households?.find(({ id }) => id === householdId)?.name;

  if (!households || households.length < 2 || name === undefined) return null;

  return (
    <div className="mx-3 mb-2" data-household>
      <Popup
        button={{
          "aria-label": `Household: ${name}. Switch household`,
          className: menuRow(false),
          title: name,
          children: (
            <>
              <span aria-hidden="true" className={`${menuTile} rounded-tag`}>
                {[...name][0]}
              </span>
              <span className={menuName(icons)}>{name}</span>
              {icons ? null : <ChevronsUpDown aria-hidden="true" className="size-4 shrink-0" />}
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
            to={householdPath(household.id)}
            onClick={() => {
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
