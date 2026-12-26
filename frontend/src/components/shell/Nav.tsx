import { useQueryClient } from "@tanstack/react-query";
import {
  ChartNoAxesCombined,
  ClipboardList,
  Compass,
  FileChartColumn,
  ShieldCheck,
  Settings,
  Users,
  Wallet,
} from "lucide-react";
import { NavLink } from "react-router";
import {
  householdPath,
  useOptionalHouseholdId,
} from "../../households/HouseholdContext";
import { Separator } from "../ui/separator";

const later = [
  { label: "Portfolio", icon: ChartNoAxesCombined },
  { label: "Plan", icon: ClipboardList },
  { label: "Reports", icon: FileChartColumn },
];

const item = "flex items-center gap-3 rounded-md px-3 py-2 text-left text-small";

export function Nav() {
  const householdId = useOptionalHouseholdId();
  const queryClient = useQueryClient();
  const isAdmin =
    queryClient.getQueryData<{ is_admin: boolean }>(["auth", "me"])?.is_admin ??
    false;
  const links = householdId
    ? [
        { label: "Where You Stand", to: householdPath(householdId), icon: Compass },
        {
          label: "Accounts & Imports",
          to: householdPath(householdId, "/accounts"),
          icon: Wallet,
        },
        ...(isAdmin
          ? [
              {
                label: "People & roles",
                to: householdPath(householdId, "/settings/people"),
                icon: Users,
              },
            ]
          : []),
        {
          label: "Settings",
          to: householdPath(householdId, "/settings"),
          icon: Settings,
        },
      ]
    : [];
  links.push({
    label: "My security",
    to: "/me/security",
    icon: ShieldCheck,
  });
  if (isAdmin) {
    links.push({
      label: "Duckets Admin",
      to: "/admin/users",
      icon: Users,
    });
  }

  return (
    <nav aria-label="Main">
      <p className="px-5 py-5 text-title font-semibold">Duckets</p>
      <Separator />
      <div className="flex flex-wrap gap-1 p-3 lg:flex-col">
        {links.map(({ label, to, icon: Icon }) => (
          <NavLink
            key={to}
            to={to}
            end
            className={({ isActive }) =>
              `${item} ${isActive ? "bg-sunk font-semibold text-ink" : "text-ink-muted hover:bg-sunk"}`
            }
          >
            <Icon aria-hidden="true" size={18} />
            {label}
          </NavLink>
        ))}
        {householdId
          ? later.map(({ label, icon: Icon }) => (
              <button
                key={label}
                type="button"
                disabled
                title="Coming later"
                className={`${item} text-ink-muted opacity-60`}
              >
                <Icon aria-hidden="true" size={18} />
                {label}
              </button>
            ))
          : null}
      </div>
    </nav>
  );
}
