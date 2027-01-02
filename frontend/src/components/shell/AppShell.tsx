import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import { Outlet, useLocation, useNavigationType } from "react-router";
import { useHouseholds, useOptionalHouseholdId } from "../../households/HouseholdContext";
import { isTopmostDialog, questionsId } from "../ui/question";
import { Nav } from "./Nav";
import { TopBar } from "./TopBar";

type MenuChoice = "open" | "icons";

const menuKey = "duckets.menu";

function storedMenu(): MenuChoice | null {
  try {
    const stored = localStorage.getItem(menuKey);
    return stored === "open" || stored === "icons" ? stored : null;
  } catch {
    return null;
  }
}

function storeMenu(choice: MenuChoice): void {
  try {
    localStorage.setItem(menuKey, choice);
  } catch {
    return;
  }
}

function useMedia(query: string): boolean {
  const subscribe = useCallback(
    (changed: () => void) => {
      const media = window.matchMedia(query);
      media.addEventListener("change", changed);
      return () => media.removeEventListener("change", changed);
    },
    [query],
  );
  return useSyncExternalStore(subscribe, () => window.matchMedia(query).matches);
}

export function AppShell() {
  const { key, state } = useLocation();
  const how = useNavigationType();
  const householdId = useOptionalHouseholdId();
  const households = useHouseholds().data?.households;
  const switched = how === "PUSH" && Boolean(state?.switched);
  // Said when they switch household, not when they come back to a page later.
  const switchedTo = switched ? households?.find(({ id }) => id === householdId)?.name : undefined;
  const phone = useMedia("(width < 45rem)"); // the theme's tablet: and desktop:
  const wide = useMedia("(width >= 62.5rem)");
  const [choice, setChoice] = useState(storedMenu);
  const [slidOut, setSlidOut] = useState(false);
  const [tapped, setTapped] = useState(false); // only a tap moves it: all else is instant
  const sliding = phone && slidOut;
  const icons = !phone && (choice ? choice === "icons" : !wide);
  const slidingRef = useRef(sliding);
  const menuRef = useRef<HTMLDivElement>(null);
  const menuButtonRef = useRef<HTMLButtonElement>(null);
  const personRef = useRef<HTMLButtonElement>(null);

  function slide(out: boolean, tapped = false) {
    setTapped(tapped);
    setSlidOut(out);
  }

  function toggleMenu(tapped: boolean) {
    if (phone) {
      slide(!sliding, tapped);
      return;
    }
    const next = icons ? "open" : "icons";
    setChoice(next);
    storeMenu(next);
  }

  // The key changes with every page chosen, a redirect and Back, and for the page that's open too.
  useLayoutEffect(() => slide(false), [key, phone]);

  // The page of a household just chosen starts at its top. One chosen on the card took the card
  // with it, so the cursor goes where it does from under their name.
  useLayoutEffect(() => {
    if (!switched) return;
    document.documentElement.scrollTop = 0;
    if (state.switched === "card") (phone ? menuButtonRef : personRef).current?.focus();
  }, [key]);

  useLayoutEffect(() => {
    if (sliding) menuRef.current?.querySelector("a")?.focus();
    else if (slidingRef.current && phone) menuButtonRef.current?.focus();
    slidingRef.current = sliding;
  }, [sliding]);

  // On the document: a tap on an empty part, or a row that goes, leaves the cursor nowhere. A popup
  // in the menu keeps Escape from getting here, and a question over it has handled its keys first.
  useEffect(() => {
    if (!sliding) return;
    const pressed = (event: KeyboardEvent) => {
      const menu = menuRef.current;
      if (!menu || event.defaultPrevented || !isTopmostDialog(menu)) return;
      if (event.key === "Escape") slide(false);
      if (event.key !== "Tab") return;
      const controls = [...menu.querySelectorAll<HTMLElement>("a, button:not(:disabled)")].filter(
        (control) => !control.closest("[hidden]"),
      );
      const [first, last] = [controls[0], controls[controls.length - 1]];
      const { activeElement } = document;
      if (menu.contains(activeElement) && activeElement !== (event.shiftKey ? first : last)) return;
      event.preventDefault();
      (event.shiftKey ? last : first).focus();
    };
    document.addEventListener("keydown", pressed);
    return () => document.removeEventListener("keydown", pressed);
  }, [sliding]);

  const menuLabel = phone ? "Open menu" : icons ? "Expand menu" : "Collapse menu";

  return (
    <div className="tablet:flex">
      {sliding ? (
        <div
          aria-hidden="true"
          className="fixed inset-0 z-35 touch-none bg-[rgb(var(--tint)/0.35)]"
          data-testid="menu-backdrop"
          onClick={() => slide(false, true)}
        />
      ) : null}
      <div
        aria-label={sliding ? "Menu" : undefined}
        aria-modal={sliding || undefined}
        className={`border-r border-line bg-ground max-tablet:fixed max-tablet:inset-y-0 max-tablet:left-0 max-tablet:z-35 max-tablet:w-3/4 tablet:sticky tablet:top-0 tablet:z-20 tablet:h-dvh tablet:shrink-0 ${
          icons ? "tablet:w-[max(68px,4.25rem)]" : "tablet:w-60"
        } ${sliding ? "" : "max-tablet:-translate-x-full"} ${
          tapped
            ? `max-tablet:transition-[translate,display] max-tablet:transition-discrete max-tablet:ease-(--ease-sheet) ${
                sliding
                  ? "max-tablet:duration-(--duration-sheet) max-tablet:starting:-translate-x-full"
                  : "max-tablet:duration-[calc(var(--duration-sheet)*0.7)]"
              }`
            : ""
        }`}
        hidden={phone && !sliding}
        ref={menuRef}
        role={sliding ? "dialog" : undefined}
      >
        <Nav
          icons={icons}
          personRef={personRef}
          onClose={phone ? (tapped) => slide(false, tapped) : undefined}
        />
      </div>
      <div className="min-w-0 flex-1" inert={sliding}>
        <TopBar
          menuLabel={menuLabel}
          menuOpen={phone ? sliding : !icons}
          menuRef={menuButtonRef}
          onMenu={toggleMenu}
        />
        <main className="px-4 py-4 tablet:px-[clamp(20px,3vw,36px)] tablet:py-3">
          <div className="mx-auto max-w-[67.5rem]">
            <Outlet />
          </div>
        </main>
      </div>
      {/* Outside the menu, which a phone hides. */}
      <p aria-live="polite" className="sr-only">
        {switchedTo ? `Now showing ${switchedTo}` : ""}
      </p>
      <div id={questionsId} />
    </div>
  );
}
