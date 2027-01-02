import { House, X } from "lucide-react";
import type { RefObject } from "react";
import { Link } from "react-router";
import {
  householdPath,
  useHouseholds,
  useLinkedHouseholdId,
  useOptionalHouseholdId,
} from "../../households/HouseholdContext";
import { PersonMenu } from "./PersonMenu";
import { usePageTitle } from "./TopBar";

export const menuRow = (current: boolean) =>
  `flex min-h-8.5 w-full items-center gap-3 rounded-thumb px-3 py-1 text-left pointer-coarse:tablet:min-h-control max-tablet:min-h-[max(var(--control-height),3rem)] ${
    current
      ? "bg-nav-current font-bold text-on-ink"
      : "font-medium text-ink-muted hover:bg-sunk hover:text-ink"
  }`;

// Two lines before a long name is shortened. As icons it's only for a screen reader.
export const menuName = (icons: boolean) =>
  icons ? "sr-only" : "line-clamp-2 min-w-0 flex-1 wrap-anywhere";

export function Nav({
  icons,
  onClose,
  personRef,
}: {
  icons: boolean;
  onClose?: (tapped: boolean) => void; // on a phone; or from the keyboard
  personRef: RefObject<HTMLButtonElement | null>;
}) {
  const householdId = useLinkedHouseholdId();
  const openId = useOptionalHouseholdId();
  const { data, isSuccess } = useHouseholds();
  const noPages =
    (isSuccess && data.households.length === 0) ||
    data?.households.find(({ id }) => id === openId)?.unavailable;
  const home = householdId ? householdPath(householdId) : "/";
  const onHome = usePageTitle() === "Home";

  return (
    <nav aria-label="Main" className="flex h-full flex-col">
      <div className="mx-3 flex items-center">
        <Link
          aria-label="Duckets, go to Home"
          className="flex min-h-[max(var(--control-height),3rem)] min-w-0 flex-1 items-center gap-[10px] rounded-thumb px-[5px] text-heading font-bold"
          title="Home"
          to={home}
        >
          <span className="grid size-[34px] shrink-0 place-items-center rounded-control bg-nav-current">
            <img alt="" className="size-[26px]" src="/brand/small-on-dark.svg" />
          </span>
          {icons ? null : "Duckets"}
        </Link>
        {onClose ? (
          <button
            aria-label="Close menu"
            className="grid min-h-control min-w-control shrink-0 place-items-center rounded-control text-ink-muted hover:bg-sunk hover:text-ink"
            title="Close menu"
            type="button"
            onClick={(event) => onClose(event.detail > 0)}
          >
            <X aria-hidden="true" size={20} strokeWidth={1.9} />
          </button>
        ) : null}
      </div>
      <div className="min-h-0 flex-1 overflow-y-auto px-3 py-1">
        {noPages ? null : (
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
        <PersonMenu buttonRef={personRef} icons={icons} />
      </div>
    </nav>
  );
}
