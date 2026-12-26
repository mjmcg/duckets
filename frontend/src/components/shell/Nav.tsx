import { House } from "lucide-react";
import { Link } from "react-router";
import {
  householdPath,
  useHouseholds,
  useOptionalHouseholdId,
} from "../../households/HouseholdContext";
import { HouseholdSwitcher } from "../../households/HouseholdSwitcher";
import { PersonMenu } from "./PersonMenu";
import { usePageTitle } from "./TopBar";

export const menuRow = (current: boolean) =>
  `flex min-h-8.5 w-full items-center gap-3 rounded-thumb px-3 py-1 text-left pointer-coarse:tablet:min-h-11 max-tablet:min-h-12 ${
    current
      ? "bg-nav-current font-bold text-on-ink"
      : "font-medium text-ink-muted hover:bg-sunk hover:text-ink"
  }`;

// Two lines before a long name is shortened. As icons it's only for a screen reader.
export const menuName = (icons: boolean) =>
  icons ? "sr-only" : "line-clamp-2 min-w-0 flex-1 wrap-anywhere";

// A first letter, as wide as an icon and its room.
export const menuTile =
  "-mx-0.5 grid size-6 shrink-0 place-items-center bg-nav-current text-micro font-bold text-on-ink";

export function Nav({ icons }: { icons: boolean }) {
  const householdId = useOptionalHouseholdId();
  const households = useHouseholds().data?.households;
  const home = householdId ? householdPath(householdId) : "/";
  const onHome = usePageTitle() === "Home";

  return (
    <nav aria-label="Main" className="flex h-full flex-col">
      <Link
        aria-label="Duckets, go to Home"
        className={`mx-3 flex min-h-12 items-center rounded-thumb px-3 text-heading font-bold ${icons ? "justify-center" : ""}`}
        title="Home"
        to={home}
      >
        {/* No logo yet, and the word doesn't fit beside icons. */}
        {icons ? "D" : "Duckets"}
      </Link>
      {householdId ? <HouseholdSwitcher icons={icons} /> : null}
      <div className="min-h-0 flex-1 overflow-y-auto px-3 py-1">
        {households?.length === 0 ? null : (
          <Link
            aria-current={onHome ? "page" : undefined}
            className={menuRow(onHome)}
            title={icons ? "Home" : undefined}
            to={home}
          >
            <House
              aria-hidden="true"
              className={`shrink-0 ${onHome ? "text-mark" : ""}`}
              size={20}
              strokeWidth={1.9}
            />
            <span className={menuName(icons)}>Home</span>
          </Link>
        )}
      </div>
      <div className="border-t border-line px-3 py-px max-tablet:py-1.5">
        <PersonMenu icons={icons} />
      </div>
    </nav>
  );
}
