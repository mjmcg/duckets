import { ChevronsUpDown, LogOut } from "lucide-react";
import { type RefObject, useId, useLayoutEffect, useState } from "react";
import { useLocation } from "react-router";
import { useAuth } from "../../auth/AuthGate";
import { useSignOut } from "../../auth/SignOutButton";
import { useHouseholds, useOptionalHouseholdId } from "../../households/HouseholdContext";
import { HouseholdRows } from "../../households/HouseholdRows";
import { Popup, popupRow } from "../ui/popup";
import { menuName, menuRow } from "./Nav";

export function PersonMenu({
  buttonRef,
  icons,
}: {
  buttonRef: RefObject<HTMLButtonElement | null>;
  icons: boolean;
}) {
  const { user } = useAuth();
  const signOut = useSignOut();
  const [open, setOpen] = useState(false);
  const name = user?.display_name ?? "You";
  const { key } = useLocation();
  const householdId = useOptionalHouseholdId();
  const households = useHouseholds().data?.households;
  const several = households !== undefined && households.length > 1;
  // The open household's name, for someone who has more than one.
  const house = several ? households.find(({ id }) => id === householdId)?.name : undefined;
  const headingId = useId();

  useLayoutEffect(() => setOpen(false), [key]); // on going to any page, as the phone's menu does

  return (
    <Popup
      button={{
        "aria-label": `${name}${house ? `, in ${house}` : ""}: your menu`,
        className: menuRow(false),
        title: house ? `${name}, ${house}` : name,
        children: (
          <>
            {/* As wide as an icon and its room. */}
            <span
              aria-hidden="true"
              className="-mx-0.5 grid size-6 shrink-0 place-items-center rounded-full bg-nav-current text-micro font-bold text-on-ink"
            >
              {[...name][0]}
            </span>
            {house && !icons ? (
              <span className="min-w-0 flex-1 leading-tight">
                <span className="line-clamp-2 text-ink wrap-anywhere">{name}</span>
                <span className="mt-px block truncate text-micro font-medium">{house}</span>
              </span>
            ) : (
              <span className={`text-ink ${menuName(icons)}`}>{name}</span>
            )}
            {icons ? null : <ChevronsUpDown aria-hidden="true" className="size-4 shrink-0" />}
          </>
        ),
      }}
      buttonRef={buttonRef}
      label="Your menu"
      open={open}
      place="bottom-full left-0 mb-1.5 origin-bottom-left"
      onOpenChange={setOpen}
    >
      <div className="mb-1.5 border-b border-line px-2.5 py-2 wrap-anywhere">
        <p className="font-semibold">{name}</p>
        <p className="text-small text-ink-muted">{user?.email}</p>
      </div>
      {several ? (
        <div aria-labelledby={headingId} className="mb-1.5 border-b border-line pb-1.5" role="group">
          <h3 className="mt-1 mb-0.5 px-2.5 text-label font-semibold text-ink-muted" id={headingId}>
            Household
          </h3>
          <div className="max-h-[min(260px,40vh)] overflow-y-auto">
            <HouseholdRows
              from="name"
              onChoose={() => {
                setOpen(false);
                buttonRef.current?.focus();
              }}
            />
          </div>
        </div>
      ) : null}
      <button className={popupRow} type="button" onClick={() => void signOut()}>
        <LogOut aria-hidden="true" className="shrink-0" size={18} strokeWidth={1.9} />
        Sign out
      </button>
    </Popup>
  );
}
