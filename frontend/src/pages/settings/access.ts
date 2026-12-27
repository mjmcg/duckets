// Who can sign in, as the server lists them, and the words for it.
import { formatDate } from "../../lib/format";
import type { Role } from "./useRole";

export type HouseholdRole = Exclude<Role, "admin">;

// Someone who can open the household. Every Admin can.
export type Person = {
  id: string;
  email: string;
  display_name: string;
  role: Role;
  viewer_until: string | null;
};

export function roleName(role: Role): string {
  return { admin: "Admin", editor: "Editor", viewer: "Viewer" }[role];
}

// "Viewer until Apr 30, 2027"
export function roleWords({ role, viewer_until }: Pick<Person, "role" | "viewer_until">): string {
  return roleName(role) + (viewer_until ? ` until ${formatDate(viewer_until)}` : "");
}
