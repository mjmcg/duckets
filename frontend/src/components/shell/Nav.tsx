import {
  ChartNoAxesCombined,
  ClipboardList,
  Compass,
  FileChartColumn,
  Settings,
  Wallet,
} from "lucide-react";
import { NavLink } from "react-router";
import { householdPath, useHouseholdId } from "../../households/HouseholdContext";
import { Separator } from "../ui/separator";

const later = [
  { label: "Portfolio", icon: ChartNoAxesCombined },
  { label: "Plan", icon: ClipboardList },
  { label: "Reports", icon: FileChartColumn },
];

const item = "flex items-center gap-3 rounded-md px-3 py-2 text-left text-sm";

export function Nav() {
  const householdId = useHouseholdId();
  const links = [
    { label: "Where You Stand", to: householdPath(householdId), icon: Compass },
    {
      label: "Accounts & Imports",
      to: householdPath(householdId, "/accounts"),
      icon: Wallet,
    },
    { label: "Settings", to: householdPath(householdId, "/settings"), icon: Settings },
  ];

  return (
    <nav aria-label="Main">
      <p className="px-5 py-5 text-lg font-semibold">Duckets</p>
      <Separator />
      <div className="flex flex-wrap gap-1 p-3 lg:flex-col">
        {links.map(({ label, to, icon: Icon }) => (
          <NavLink
            key={to}
            to={to}
            end={to === householdPath(householdId)}
            className={({ isActive }) =>
              `${item} ${isActive ? "bg-subtle font-semibold text-ink" : "text-muted hover:bg-subtle"}`
            }
          >
            <Icon aria-hidden="true" size={18} />
            {label}
          </NavLink>
        ))}
        {later.map(({ label, icon: Icon }) => (
          <button key={label} type="button" disabled title="Coming later" className={`${item} text-muted opacity-60`}>
            <Icon aria-hidden="true" size={18} />
            {label}
          </button>
        ))}
      </div>
    </nav>
  );
}
