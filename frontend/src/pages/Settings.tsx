import { ChevronRight } from "lucide-react";
import { Link, Outlet } from "react-router";
import { useAuth } from "../auth/AuthGate";
import { linkClasses } from "../components/ui/button";
import { householdPath, useOptionalHouseholdId } from "../households/HouseholdContext";
import { HouseholdSwitcher } from "../households/HouseholdSwitcher";

// Links to what's built, until p4-37 builds the page.
export function Settings() {
  const householdId = useOptionalHouseholdId();
  const { user } = useAuth();
  const links = [
    {
      label: "My security",
      to: householdId ? householdPath(householdId, "/settings/security") : "/me/security",
    },
  ];
  if (user?.is_admin) {
    if (householdId) {
      links.push(
        { label: "People & roles", to: householdPath(householdId, "/settings/people") },
        { label: "Security log", to: householdPath(householdId, "/settings/log") },
      );
    }
    links.push({ label: "New household", to: "/households/new" });
  }

  return (
    <>
      <HouseholdSwitcher />
      <ul className="max-w-lg rounded-card border border-line bg-card p-1.5 shadow-card">
        {links.map(({ label, to }) => (
          <li key={to}>
            <Link
              className="flex min-h-control items-center gap-3 rounded-thumb px-2.5 py-1 font-medium hover:bg-sunk"
              to={to}
            >
              <span className="min-w-0 flex-1">{label}</span>
              <ChevronRight aria-hidden="true" className="shrink-0 text-ink-muted" size={18} />
            </Link>
          </li>
        ))}
      </ul>
    </>
  );
}

// Around each page Settings leads to, because the gear closes Settings there.
export function SettingsPage() {
  const householdId = useOptionalHouseholdId();
  return (
    <>
      <Link
        className={linkClasses}
        to={householdId ? householdPath(householdId, "/settings") : "/settings"}
      >
        All settings
      </Link>
      <Outlet />
    </>
  );
}
