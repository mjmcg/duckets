import { householdPath, type Household } from "./HouseholdContext";

const importers = ["/imports", "/imports/check"];
const adminOnly = ["/settings/people", "/settings/log"];

// Where choosing another household leads: the same page there, if it has it and their role there
// includes it, and Home otherwise. Only the path is asked for, so nothing after ? or # goes along.
export function afterSwitch(pathname: string, to: Household): string {
  // One that can't be opened shows its card at every address, so its own will do.
  if (to.unavailable) return householdPath(to.id);
  const page = /^\/h\/[^/]+(\/.*?)\/?$/.exec(pathname)?.[1] ?? "/";
  if (page === "/settings/household/new") return householdPath(to.id, "/settings/household");
  const settings = page === "/settings" || page.startsWith("/settings/");
  const kept =
    (settings && (to.role === "admin" || !adminOnly.includes(page))) ||
    (importers.includes(page) && (to.role === "admin" || to.role === "editor"));
  return householdPath(to.id, kept ? page : "/");
}
