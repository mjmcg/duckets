import { expect, test } from "vitest";
import { cedar } from "../pages/settings/testing";
import { afterSwitch } from "./switching";

const households = [
  { ...cedar, role: "admin" },
  { ...cedar, role: "editor" },
  { ...cedar, role: "viewer" },
  { ...cedar, role: "admin", unavailable: true }, // only an Admin is told of one
];

// The page that's open, then where it leads after /h/cedar: an Admin's, an Editor's, a Viewer's.
test.each([
  ["/h/maple", "", "", ""],
  ["/h/maple/imports", "/imports", "/imports", ""],
  ["/h/maple/imports/check", "/imports/check", "/imports/check", ""],
  ["/h/maple/settings", "/settings", "/settings", "/settings"],
  ["/h/maple/settings/general", "/settings/general", "/settings/general", "/settings/general"],
  [
    "/h/maple/settings/appearance",
    "/settings/appearance",
    "/settings/appearance",
    "/settings/appearance",
  ],
  ["/h/maple/settings/security", "/settings/security", "/settings/security", "/settings/security"],
  [
    "/h/maple/settings/household",
    "/settings/household",
    "/settings/household",
    "/settings/household",
  ],
  [
    "/h/maple/settings/household/new",
    "/settings/household",
    "/settings/household",
    "/settings/household",
  ],
  [
    "/h/maple/settings/data-sources",
    "/settings/data-sources",
    "/settings/data-sources",
    "/settings/data-sources",
  ],
  [
    "/h/maple/settings/market-data",
    "/settings/market-data",
    "/settings/market-data",
    "/settings/market-data",
  ],
  ["/h/maple/settings/people", "/settings/people", "", ""],
  ["/h/maple/settings/log", "/settings/log", "", ""],
  ["/h/maple/accounts/abc", "", "", ""],
  ["/admin/users", "", "", ""],
  ["/admin/backup", "", "", ""],
  ["/settings/appearance", "", "", ""],
  ["/me/security", "", "", ""],
  ["/households/new", "", "", ""],
  ["/", "", "", ""],
])("switching from %s", (page, admin, editor, viewer) => {
  expect(households.map((to) => afterSwitch(page, to))).toEqual(
    // One that can't be opened: its own address, whatever the page.
    [admin, editor, viewer, ""].map((rest) => `/h/cedar${rest}`),
  );
});

test("a household's id stays one part of the address", () => {
  const to = { ...cedar, id: "c/d" };

  expect(afterSwitch("/h/a%2Fb/settings/household", to)).toBe("/h/c%2Fd/settings/household");
});
