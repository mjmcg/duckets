import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { App } from "../App";

type Role = "admin" | "editor" | "viewer";

function stubServer(role: Role, households = [{ id: "maple", name: "Maple Street", role }]) {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const path = String(input);
      if (path === "/api/auth/state") {
        return Response.json({ setup_needed: false, signed_in: true });
      }
      if (path === "/api/auth/me") {
        return Response.json({
          id: "user-1",
          email: "alex@example.test",
          display_name: "Alex",
          is_admin: role === "admin",
          has_password: true,
          totp_on: false,
        });
      }
      if (path === "/api/households") return Response.json({ households });
      if (path === "/api/auth/passkeys") return Response.json({ passkeys: [] });
      if (path === "/api/auth/sessions") return Response.json({ sessions: [] });
      if (path === "/api/admin/users") return Response.json({ users: [] });
      if (path.endsWith("/access/users")) return Response.json({ users: [] });
      if (path.endsWith("/security-log")) return Response.json({ events: [], next: null });
      if (path.endsWith("/imports")) return Response.json({ imports: [] });
      throw new Error(`Unexpected fetch: ${path}`);
    }),
  );
}

async function open(path: string) {
  window.history.replaceState({}, "", path);
  render(<App />);
  // The frame is there before the household list is read: wait for the page in it.
  await screen.findByRole("main");
  await waitFor(() => expect(page().queryByText("Loading…")).toBeNull());
}

const page = () => within(screen.getByRole("main"));
const links = () =>
  page()
    .queryAllByRole("link")
    .map((link) => [link.textContent, link.getAttribute("href")]);

beforeEach(() => localStorage.clear());
afterEach(() => vi.unstubAllGlobals());

const inHousehold = [
  ["My security", "/h/maple/settings/security"],
  ["People & roles", "/h/maple/settings/people"],
  ["Security log", "/h/maple/settings/log"],
  ["New household", "/households/new"],
];

test.each([
  ["admin", "/h/maple/settings", inHousehold],
  ["admin", "/h/maple/settings/not-built-yet", inHousehold],
  ["editor", "/h/maple/settings", inHousehold.slice(0, 1)],
  ["viewer", "/h/maple/settings", inHousehold.slice(0, 1)],
  ["admin", "/settings", [["My security", "/me/security"], ["New household", "/households/new"]]],
  ["editor", "/settings", [["My security", "/me/security"]]],
] as const)("%s at %s gets links to what they can use", async (role, path, expected) => {
  stubServer(role);
  await open(path);

  expect(links()).toEqual(expected);
});

const two = (mapleRole: Role, cedarRole: Role) => [
  { id: "maple", name: "Maple Street", role: mapleRole },
  { id: "cedar", name: "Cedar Lane", role: cedarRole },
];
const switcher = (name: string) =>
  screen.queryByRole("button", { name: `Household: ${name}. Switch household` });

test("someone in two households switches here, and the frame follows the new role", async () => {
  const user = userEvent.setup();
  stubServer("editor", two("editor", "viewer"));
  await open("/h/maple/settings");
  expect(page().getByRole("list").compareDocumentPosition(switcher("Maple Street")!)).toBe(
    Node.DOCUMENT_POSITION_PRECEDING,
  );
  expect(screen.getByRole("link", { name: "Imports" })).not.toBeNull();

  await user.click(switcher("Maple Street")!);
  await user.click(screen.getByRole("link", { name: "Cedar Lane" }));

  expect(window.location.pathname).toBe("/h/cedar/settings");
  expect(document.activeElement).toBe(switcher("Cedar Lane"));
  expect(screen.queryByRole("link", { name: "Imports" })).toBeNull();
  expect(links()).toEqual([["My security", "/h/cedar/settings/security"]]);

  // A viewer there can switch back, and coming back later doesn't take the cursor.
  const gear = screen.getByRole("link", { name: "Close Settings" });
  await user.click(gear);
  expect(window.location.pathname).toBe("/h/cedar");
  await act(async () => {
    const popped = new Promise((resolve) =>
      window.addEventListener("popstate", resolve, { once: true }),
    );
    window.history.back();
    await popped;
  });
  expect(switcher("Cedar Lane")).not.toBeNull();
  expect(document.activeElement).toBe(gear);
});

test("there's nothing to switch with no household open", async () => {
  stubServer("admin", two("admin", "admin"));
  await open("/settings");
  expect(page().queryByRole("button")).toBeNull();
});

test.each([
  ["/h/maple/settings/people", "/h/maple/settings"],
  ["/h/maple/settings/log", "/h/maple/settings"],
  ["/h/maple/settings/security", "/h/maple/settings"],
  ["/me/security", "/settings"],
  ["/admin/users", "/settings"],
  ["/admin/log", "/settings"],
  ["/households/new", "/settings"],
])("%s has a way back to all settings", async (path, settings) => {
  stubServer("admin");
  await open(path);

  const back = page().getByRole("link", { name: "All settings" });
  expect(back.getAttribute("href")).toBe(settings);
  // Above the page's own heading.
  const heading = await page().findByRole("heading", { level: 1 });
  expect(back.compareDocumentPosition(heading) & Node.DOCUMENT_POSITION_FOLLOWING).not.toBe(0);
});

test.each(["/h/maple", "/h/maple/imports"])("%s doesn't", async (path) => {
  stubServer("admin");
  await open(path);
  expect(screen.queryByRole("link", { name: "All settings" })).toBeNull();
});

test("everything built can be reached from Home", async () => {
  const user = userEvent.setup();
  stubServer("admin");
  await open("/h/maple");
  await user.click(screen.getByRole("link", { name: "Settings" }));

  for (const [name, path] of inHousehold) {
    await user.click(page().getByRole("link", { name }));
    await waitFor(() => expect(window.location.pathname).toBe(path));
    await user.click(await page().findByRole("link", { name: "All settings" }));
    if (path === "/households/new") break;
    expect(window.location.pathname).toBe("/h/maple/settings");
  }

  await user.click(screen.getByRole("button", { name: "Alex: your menu" }));
  await user.click(screen.getByRole("link", { name: "Duckets Admin" }));
  expect(window.location.pathname).toBe("/admin/users");
});

test.each([
  ["admin", "/households/new", "Create a household", "Settings"],
  ["editor", "/", null, "Home"],
] as const)(
  "with no household, the %s's page is in the frame",
  async (role, path, heading, title) => {
    stubServer(role, []);
    await open("/");
    await waitFor(() => expect(window.location.pathname).toBe(path));

    if (heading) expect(await page().findByRole("heading", { name: heading })).not.toBeNull();
    else expect(await page().findByText(/You're not in a household yet/)).not.toBeNull();
    const bar = within(screen.getByRole("banner"));
    expect(bar.getByRole("heading", { level: 1 }).textContent).toBe(title);
    expect(bar.getByRole("link", { name: /Settings$/ })).not.toBeNull();
    expect(screen.queryByRole("link", { name: "Home" })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Alex: your menu" }));
    const mine = within(screen.getByRole("group", { name: "Your menu" }));
    expect(mine.getByRole("button", { name: "Sign out" })).not.toBeNull();
    expect(screen.getAllByRole("main")).toHaveLength(1);
  },
);
