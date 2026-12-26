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
import { useSignOut } from "../../auth/SignOutButton";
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

// Another household, or a page without one, draws the frame afresh. The cursor stays on the same
// button of it: the one named here, from the old frame to the next.
let cursorOn: "menu" | "household" | null = null;

export function AppShell() {
  const { error, pending } = useSignOut();
  const phone = useMedia("(width < 45rem)"); // the theme's tablet: and desktop:
  const wide = useMedia("(width >= 62.5rem)");
  const [choice, setChoice] = useState(storedMenu);
  const [slidOut, setSlidOut] = useState(false);
  const sliding = phone && slidOut;
  const icons = !phone && (choice ? choice === "icons" : !wide);
  const slidingRef = useRef(sliding);
  const menuRef = useRef<HTMLDivElement>(null);
  const menuButtonRef = useRef<HTMLButtonElement>(null);

  function toggleMenu() {
    if (phone) {
      setSlidOut(!sliding);
      return;
    }
    const next = icons ? "open" : "icons";
    setChoice(next);
    storeMenu(next);
  }

  useEffect(() => {
    if (!phone || error) setSlidOut(false);
  }, [error, phone]);

  useLayoutEffect(() => {
    if (sliding) menuRef.current?.querySelector("a")?.focus();
    else if (slidingRef.current && phone) menuButtonRef.current?.focus();
    slidingRef.current = sliding;
  }, [sliding]);

  useLayoutEffect(() => {
    const household = () =>
      menuRef.current?.querySelector<HTMLElement>("[data-household] button");
    if (cursorOn && document.activeElement === document.body) {
      (cursorOn === "menu" ? menuButtonRef.current : household())?.focus();
    }
    cursorOn = null;
    return () => {
      const { activeElement } = document;
      if (slidingRef.current || activeElement === menuButtonRef.current) cursorOn = "menu";
      else if (activeElement && activeElement === household()) cursorOn = "household";
    };
  }, []);

  function onMenuKeyDown(event: KeyboardEvent) {
    if (!sliding) return;
    if (event.key === "Escape" && !pending) setSlidOut(false);
    if (event.key !== "Tab") return;
    const controls = [
      ...event.currentTarget.querySelectorAll<HTMLElement>("a, button:not(:disabled)"),
    ].filter((control) => !control.closest("[hidden]"));
    const [first, last] = [controls[0], controls[controls.length - 1]];
    if (document.activeElement !== (event.shiftKey ? first : last)) return;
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
            if (!pending) setSlidOut(false);
          }}
        />
      ) : null}
      <div
        aria-label={sliding ? "Menu" : undefined}
        aria-modal={sliding || undefined}
        className={`border-r border-line bg-ground max-tablet:fixed max-tablet:inset-y-0 max-tablet:left-0 max-tablet:z-35 max-tablet:w-3/4 max-tablet:transition-[translate,display] max-tablet:transition-discrete max-tablet:ease-(--ease-sheet) tablet:sticky tablet:top-0 tablet:z-20 tablet:h-dvh tablet:shrink-0 ${
          icons ? "tablet:w-[max(68px,4.25rem)]" : "tablet:w-60"
        } ${
          sliding
            ? "max-tablet:duration-(--duration-sheet) max-tablet:starting:-translate-x-full"
            : "max-tablet:-translate-x-full max-tablet:duration-[calc(var(--duration-sheet)*0.7)]"
        }`}
        hidden={phone && !sliding}
        ref={menuRef}
        role={sliding ? "dialog" : undefined}
        onClick={(event) => {
          if ((event.target as Element).closest("a")) setSlidOut(false);
        }}
        onKeyDown={onMenuKeyDown}
      >
        <Nav icons={icons} />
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
    </div>
  );
}
