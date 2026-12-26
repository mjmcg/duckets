import {
  type KeyboardEvent,
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import { Outlet } from "react-router";
import { SignOutFailure, useSignOut } from "../../auth/SignOutButton";
import { questionsId } from "../ui/question";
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
  const { error, pending } = useSignOut();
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

  useEffect(() => {
    if (!phone || error) slide(false);
  }, [error, phone]);

  useLayoutEffect(() => {
    if (sliding) menuRef.current?.querySelector("a")?.focus();
    else if (slidingRef.current && phone) menuButtonRef.current?.focus();
    slidingRef.current = sliding;
  }, [sliding]);

  function onMenuKeyDown(event: KeyboardEvent) {
    if (!sliding) return;
    if (event.key === "Escape" && !pending) slide(false);
    if (event.key !== "Tab") return;
    const controls = [
      ...event.currentTarget.querySelectorAll<HTMLElement>("a, button:not(:disabled)"),
    ].filter((control) => !control.closest("[hidden]"));
    const [first, last] = [controls[0], controls[controls.length - 1]];
    const { activeElement } = document;
    // A tap on an empty part puts the cursor on the menu itself, which is before the first.
    const atEnd = event.shiftKey
      ? activeElement === first || activeElement === menuRef.current
      : activeElement === last;
    if (!atEnd) return;
    event.preventDefault();
    (event.shiftKey ? last : first).focus();
  }

  const menuLabel = phone ? "Open menu" : icons ? "Expand menu" : "Collapse menu";

  return (
    <div className="tablet:flex">
      {sliding ? (
        <div
          aria-hidden="true"
          className="fixed inset-0 z-35 touch-none bg-[rgb(var(--tint)/0.35)]"
          data-testid="menu-backdrop"
          onClick={() => {
            if (!pending) slide(false, true);
          }}
        />
      ) : null}
      <div
        aria-label={sliding ? "Menu" : undefined}
        aria-modal={sliding || undefined}
        className={`border-r border-line bg-ground max-tablet:fixed max-tablet:inset-y-0 max-tablet:left-0 max-tablet:z-35 max-tablet:w-3/4 outline-none tablet:sticky tablet:top-0 tablet:z-20 tablet:h-dvh tablet:shrink-0 ${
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
        tabIndex={sliding ? -1 : undefined}
        onClick={(event) => {
          if (!pending && (event.target as Element).closest("a")) slide(false);
        }}
        onKeyDown={onMenuKeyDown}
      >
        <Nav icons={icons} />
      </div>
      <div className="min-w-0 flex-1">
        {/* Never inert, or a screen reader may not say it. */}
        <SignOutFailure />
        <div inert={sliding}>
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
      </div>
      <div id={questionsId} />
    </div>
  );
}
