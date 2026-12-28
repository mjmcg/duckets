import { ChevronRight, Import, PanelLeft, Settings, type LucideIcon } from "lucide-react";
import type { RefObject } from "react";
import { Link, useMatch } from "react-router";
import {
  householdPath,
  useCanImport,
  useHouseholds,
  useLinkedHouseholdId,
  useOptionalHouseholdId,
} from "../../households/HouseholdContext";
import { Sync } from "./Sync";

export function usePageTitle() {
  // As the router matches them, so an oddly encoded address has the title of its page.
  const check = useMatch("/h/:householdId/imports/check");
  const imports = useMatch("/h/:householdId/imports");
  const home = useMatch("/h/:householdId");
  const root = useMatch("/");
  if (check) return "Check accounts";
  if (imports) return "Imports";
  return home || root ? "Home" : "Settings";
}

// 40px to press, or the control size (44px) on a phone or by touch, with a 36px outline in the middle.
// On a phone they, and the space around them, keep those sizes when the text grows (the header holds
// the control size), or four of them would leave no room for the title.
const barButton =
  "relative isolate grid size-10 min-h-control min-w-control shrink-0 place-items-center rounded-control max-tablet:size-[44px]";
const outline =
  "before:absolute before:inset-0 before:-z-10 before:m-auto before:size-9 before:rounded-control before:border before:shadow-btn max-tablet:before:size-[36px]";
const outlineOff =
  "text-ink-muted before:border-btn-edge before:bg-card hover:text-ink hover:before:bg-sunk";

// Opens a page, and once it's open, closes it. F5 has nowhere to go back to but Home.
function PageButton({
  current,
  home,
  icon: Icon,
  name,
  to,
}: {
  current: boolean;
  home: string;
  icon: LucideIcon;
  name: string;
  to: string;
}) {
  const label = current ? `Close ${name}` : name;
  return (
    <Link
      aria-current={current ? "page" : undefined}
      aria-label={label}
      className={`${barButton} ${outline} ${
        current ? "text-on-ink before:border-nav-current before:bg-nav-current" : outlineOff
      }`}
      title={label}
      to={current ? home : to}
      onClick={(event) => {
        // A double-click would open the page and close it again.
        if (event.detail > 1) event.preventDefault();
      }}
    >
      <Icon aria-hidden="true" size={20} strokeWidth={1.9} />
    </Link>
  );
}

export function TopBar({
  menuLabel,
  menuOpen,
  menuRef,
  onMenu,
}: {
  menuLabel: string;
  menuOpen: boolean;
  menuRef: RefObject<HTMLButtonElement | null>;
  onMenu: (tapped: boolean) => void; // or from the keyboard
}) {
  const householdId = useLinkedHouseholdId();
  const missing = useOptionalHouseholdId() !== householdId; // "No such household" is shown
  const canImport = useCanImport();
  const isOpen = useHouseholds().data?.households.some(({ id }) => id === householdId);
  const title = usePageTitle();
  const home = householdId ? householdPath(householdId) : "/";
  const imports = householdId ? householdPath(householdId, "/imports") : "/";
  const checking = title === "Check accounts";

  return (
    <header className="sticky top-0 z-10 flex min-h-12 items-center gap-1 border-b border-line bg-ground pr-4 pl-3 max-tablet:gap-[4px] max-tablet:pr-[6px] max-tablet:pl-[4px] max-tablet:[--control-height:44px]">
      <button
        aria-expanded={menuOpen}
        aria-label={menuLabel}
        className={`${barButton} text-ink-muted hover:bg-sunk hover:text-ink`}
        ref={menuRef}
        title={menuLabel}
        type="button"
        onClick={(event) => onMenu(event.detail > 0)}
      >
        <PanelLeft aria-hidden="true" size={20} strokeWidth={1.9} />
      </button>
      <div className="flex min-w-0 flex-1 flex-wrap items-center gap-x-0.5 px-1.5 py-1 max-tablet:px-[6px]">
        {checking && canImport ? (
          <>
            <Link
              className="-ml-1.5 inline-flex min-h-control items-center rounded-thumb px-1.5 font-medium text-link hover:bg-sunk"
              to={imports}
            >
              Imports
            </Link>
            <ChevronRight aria-hidden="true" className="shrink-0 text-ink-muted" size={16} />
          </>
        ) : null}
        <h1 className="min-w-0 text-heading font-bold wrap-anywhere">{title}</h1>
      </div>
      {canImport ? (
        <PageButton
          current={checking || title === "Imports"}
          home={home}
          icon={Import}
          name="Imports"
          to={imports}
        />
      ) : null}
      {householdId && isOpen ? (
        <Sync
          key={householdId}
          canSync={canImport}
          className={`${barButton} ${outline} ${outlineOff}`}
          householdId={householdId}
        />
      ) : null}
      <PageButton
        current={title === "Settings" && !missing}
        home={home}
        icon={Settings}
        name="Settings"
        to={householdId ? householdPath(householdId, "/settings") : "/settings"}
      />
    </header>
  );
}
