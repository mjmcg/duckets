import { ChevronRight, Import, PanelLeft, Settings, type LucideIcon } from "lucide-react";
import type { RefObject } from "react";
import { Link, useMatch } from "react-router";
import {
  householdPath,
  useCanImport,
  useLinkedHouseholdId,
  useOptionalHouseholdId,
} from "../../households/HouseholdContext";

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

// 40px to press, with a 36px outline drawn inside; on a phone 44px tall.
const barButton =
  "relative isolate grid size-10 shrink-0 place-items-center rounded-control max-tablet:min-h-11 pointer-coarse:min-h-11 pointer-coarse:tablet:min-w-11";
const outline =
  "before:absolute before:inset-0.5 before:-z-10 before:rounded-control before:border before:shadow-btn max-tablet:before:inset-y-1";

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
        current
          ? "text-on-ink before:border-nav-current before:bg-nav-current"
          : "text-ink-muted before:border-btn-edge before:bg-card hover:text-ink hover:before:bg-sunk"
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
  const title = usePageTitle();
  const home = householdId ? householdPath(householdId) : "/";
  const imports = householdId ? householdPath(householdId, "/imports") : "/";
  const checking = title === "Check accounts";

  return (
    <header className="sticky top-0 z-10 flex min-h-12 items-center gap-1 border-b border-line bg-ground pr-4 pl-3 max-tablet:pr-1.5 max-tablet:pl-1">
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
      <div className="flex min-w-0 flex-1 flex-wrap items-center gap-x-0.5 px-1.5 py-1">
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
