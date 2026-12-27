import {
  ChevronLeft,
  ChevronRight,
  Contrast,
  KeyRound,
  Link2,
  ScrollText,
  Shield,
  SlidersHorizontal,
  TrendingUp,
  Users,
  type LucideIcon,
} from "lucide-react";
import { useEffect, useRef, useSyncExternalStore } from "react";
import { Link, matchPath, Outlet, useLocation, useNavigationType } from "react-router";
import { linkClasses } from "../components/ui/button";
import { householdPath, useOptionalHouseholdId } from "../households/HouseholdContext";
import { useRole } from "./settings/useRole";

type Page = {
  name: string;
  line: string; // under the name, on a phone
  icon: LucideIcon;
  inside?: string; // its address with a household open, after /h/<id>
  outside?: string; // and with none open
};

const groups: { heading?: string; pages: Page[] }[] = [
  {
    pages: [
      { name: "General", line: "Time zone", icon: SlidersHorizontal, inside: "/settings/general" },
      {
        name: "Appearance",
        line: "Light or dark, and text size",
        icon: Contrast,
        inside: "/settings/appearance",
        outside: "/settings/appearance",
      },
      {
        name: "Security",
        line: "How you sign in, and where",
        icon: Shield,
        inside: "/settings/security",
        outside: "/me/security",
      },
    ],
  },
  {
    heading: "Duckets",
    pages: [
      {
        name: "Household",
        line: "Members and employers",
        icon: Users,
        inside: "/settings/household",
      },
    ],
  },
  {
    heading: "Connections",
    pages: [
      {
        name: "Data sources",
        line: "Where your accounts come from",
        icon: Link2,
        inside: "/settings/data-sources",
      },
      {
        name: "Market data",
        line: "Where prices come from",
        icon: TrendingUp,
        inside: "/settings/market-data",
      },
    ],
  },
  {
    heading: "Admin", // and only for them
    pages: [
      {
        name: "Users",
        line: "Who can sign in, and what they can do",
        icon: KeyRound,
        inside: "/settings/people",
        outside: "/admin/users",
      },
      {
        name: "Logs",
        line: "The security log",
        icon: ScrollText,
        inside: "/settings/log",
        outside: "/admin/log",
      },
    ],
  },
];

// The page an address opens, matched as the router does. None for the list's own address, and for
// one Settings doesn't know.
function openPage(pathname: string): string | undefined {
  if (matchPath("/households/new", pathname)) return "Create a household"; // not in the list
  if (matchPath("/h/:householdId/settings/household/new", pathname)) return "Household";
  return groups
    .flatMap(({ pages }) => pages)
    .find(
      ({ inside, outside }) =>
        (inside && matchPath(`/h/:householdId${inside}`, pathname)) ||
        (outside && matchPath(outside, pathname)),
    )?.name;
}

const phoneWidth = "(width < 45rem)"; // the theme's tablet:, and the frame's

function followWidth(changed: () => void) {
  const media = window.matchMedia(phoneWidth);
  media.addEventListener("change", changed);
  return () => media.removeEventListener("change", changed);
}

// The list, and the page beside it. On a phone, one or the other.
export function Settings() {
  const householdId = useOptionalHouseholdId();
  const role = useRole();
  const { pathname } = useLocation();
  const how = useNavigationType();
  const phone = useSyncExternalStore(followWidth, () => window.matchMedia(phoneWidth).matches);
  const frameRef = useRef<HTMLDivElement>(null);
  const cameFrom = useRef<string | undefined>(undefined);
  const drawn = useRef(false);

  const opened = openPage(pathname);
  const marked = opened ?? (householdId ? "General" : "Appearance");
  const listOnly = phone && !opened;

  // The cursor goes with what it was on: a row, All settings, a button that opened a page. Then
  // it's put on the page's heading, or in the list on the row of the page just left.
  useEffect(() => {
    const left = cameFrom.current;
    cameFrom.current = opened;
    const first = !drawn.current;
    drawn.current = true;
    if (first && how !== "PUSH") return;
    const { activeElement } = document;
    if (activeElement && activeElement !== document.body && !activeElement.closest("[hidden]")) {
      return;
    }
    const frame = frameRef.current;
    if (listOnly) {
      const rows = [...(frame?.querySelectorAll<HTMLElement>("nav a") ?? [])];
      (rows.find(({ dataset }) => dataset.page === left) ?? rows[0])?.focus();
      return;
    }
    const heading = frame?.querySelector<HTMLElement>("[data-page-body] :is(h1, h2)");
    if (!heading) return;
    heading.tabIndex = -1;
    heading.focus();
  }, [pathname, listOnly, phone]);

  return (
    <div className="@container" ref={frameRef}>
      <div className="tablet:grid tablet:grid-cols-[13.5rem_minmax(0,1fr)] tablet:items-start tablet:gap-7 tablet:@max-[640px]:grid-cols-[minmax(0,1fr)] tablet:@max-[640px]:gap-4">
        {phone && opened ? (
          <Link
            className={`${linkClasses} -mt-1.5 mb-2 gap-1`}
            to={householdId ? householdPath(householdId, "/settings") : "/settings"}
          >
            <ChevronLeft aria-hidden="true" className="shrink-0" size={18} />
            All settings
          </Link>
        ) : (
          <nav
            aria-label="Settings"
            className="space-y-4.5 tablet:space-y-3.5 tablet:@max-[640px]:flex tablet:@max-[640px]:flex-wrap tablet:@max-[640px]:gap-0.5 tablet:@max-[640px]:space-y-0"
          >
            {groups.map(({ heading, pages }) => {
              if (heading === "Admin" && role !== "admin") return null;
              const links = pages.flatMap(({ name, line, icon: Icon, inside, outside }) => {
                const to = householdId ? inside && householdPath(householdId, inside) : outside;
                if (!to) return [];
                const current = !phone && name === marked;
                return (
                  <Link
                    aria-current={current ? "page" : undefined}
                    className={`flex items-center rounded-thumb px-2.5 py-1 max-tablet:min-h-14 max-tablet:gap-3 max-tablet:py-1.5 max-tablet:not-first:rounded-none max-tablet:not-first:border-t max-tablet:not-first:border-line tablet:min-h-9 tablet:gap-2.5 pointer-coarse:tablet:min-h-control ${
                      current ? "bg-nav-current font-bold text-on-ink" : "font-medium hover:bg-sunk"
                    }`}
                    data-page={name}
                    key={name}
                    to={to}
                  >
                    <Icon
                      aria-hidden="true"
                      className={`shrink-0 ${current ? "" : "text-ink-muted"}`}
                      size={20}
                      strokeWidth={1.9}
                    />
                    <span className="min-w-0 flex-1 wrap-anywhere">
                      <span className="max-tablet:block max-tablet:font-semibold">{name}</span>
                      {phone ? (
                        <>
                          {" "}
                          <span className="block text-label font-normal text-ink-muted">{line}</span>
                        </>
                      ) : null}
                    </span>
                    {phone ? (
                      <ChevronRight
                        aria-hidden="true"
                        className="shrink-0 text-ink-muted"
                        size={18}
                      />
                    ) : null}
                  </Link>
                );
              });
              if (links.length === 0) return null;
              return (
                <section className="tablet:@max-[640px]:contents" key={heading ?? ""}>
                  {heading ? (
                    <h2 className="mb-1.5 px-1 text-small font-medium text-ink-muted tablet:mb-0.5 tablet:px-2.5 tablet:text-label tablet:@max-[640px]:hidden">
                      {heading}
                    </h2>
                  ) : null}
                  <div className="max-tablet:rounded-card max-tablet:border max-tablet:border-line max-tablet:bg-card max-tablet:p-1 max-tablet:shadow-card tablet:space-y-0.5 tablet:@max-[640px]:contents">
                    {links}
                  </div>
                </section>
              );
            })}
          </nav>
        )}
        {/* Always drawn, so turning a phone keeps what's in it. */}
        <div className="min-w-0 tablet:max-w-[40rem]" data-page-body hidden={listOnly}>
          <Outlet />
        </div>
      </div>
    </div>
  );
}
