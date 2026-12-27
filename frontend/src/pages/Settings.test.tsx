import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { pageNavigation } from "../api/client";
import { App } from "../App";

type Role = "admin" | "editor" | "viewer";

function stubServer(role: Role, households = [{ id: "maple", name: "Maple Street", role }]) {
  const notAllowed = () =>
    Response.json({ error: { code: "not_allowed", message: "server text" } }, { status: 403 });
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
      if (path.endsWith("/settings/household")) {
        return Response.json({
          concentration_threshold: "0.1",
          time_zone: "America/New_York",
          quicken_path_set: false,
          finnhub_api_key_set: false,
        });
      }
      if (path.endsWith("/people")) return Response.json({ people: [] });
      if (path.endsWith("/employers")) return Response.json({ employers: [] });
      if (role !== "admin") return notAllowed();
      if (path === "/api/admin/users") return Response.json({ users: [] });
      if (path.endsWith("/access/users")) return Response.json({ users: [] });
      if (path.endsWith("/security-log")) return Response.json({ events: [], next: null });
      if (path.endsWith("/imports")) return Response.json({ imports: [] });
      throw new Error(`Unexpected fetch: ${path}`);
    }),
  );
}

const PHONE = 375;

async function open(path: string, width?: number) {
  if (width) window.innerWidth = width;
  window.history.replaceState({}, "", path);
  render(<App />);
  // The frame is there before the household list is read: wait for the page in it.
  await screen.findByRole("main");
  await waitFor(() => expect(page().queryByText("Loading…")).toBeNull());
}

function resize(width: number) {
  window.innerWidth = width;
  fireEvent(window, new Event("resize"));
}

const page = () => within(screen.getByRole("main"));
const list = () => within(page().getByRole("navigation", { name: "Settings" }));
const row = (name: string | RegExp) => list().getByRole("link", { name });
const allSettings = () => page().queryByRole("link", { name: "All settings" });
const shown = () =>
  list()
    .getAllByRole("link")
    .map((link) => [link.textContent, link.getAttribute("href")]);
const marked = () =>
  list()
    .getAllByRole("link")
    .filter((link) => link.getAttribute("aria-current") === "page")
    .map((link) => link.textContent);
const titles = () =>
  list()
    .queryAllByRole("heading")
    .map((heading) => heading.textContent);

beforeEach(() => localStorage.clear());
afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

const everyone = [
  ["General", "/h/maple/settings/general"],
  ["Appearance", "/h/maple/settings/appearance"],
  ["Security", "/h/maple/settings/security"],
  ["Household", "/h/maple/settings/household"],
  ["Data sources", "/h/maple/settings/data-sources"],
  ["Market data", "/h/maple/settings/market-data"],
];
const admins = [
  ...everyone,
  ["Users", "/h/maple/settings/people"],
  ["Logs", "/h/maple/settings/log"],
];
const outside = [
  ["Appearance", "/settings/appearance"],
  ["Security", "/me/security"],
];
const adminsOutside = [...outside, ["Users", "/admin/users"], ["Logs", "/admin/log"]];
const headings = ["Duckets", "Connections"];

test.each([
  ["admin", "/h/maple/settings", admins, [...headings, "Admin"]],
  ["editor", "/h/maple/settings", everyone, headings],
  ["viewer", "/h/maple/settings", everyone, headings],
  ["admin", "/settings", adminsOutside, ["Admin"]],
  ["editor", "/settings", outside, []],
] as const)("%s at %s gets exactly the pages they can use", async (role, path, pages, groups) => {
  stubServer(role);
  await open(path);

  expect(shown()).toEqual(pages);
  expect(titles()).toEqual(groups);
});

test.each([
  ["admin", adminsOutside, "/households/new"],
  ["viewer", outside, "/settings"],
] as const)("%s in no household gets exactly the pages they can use", async (role, pages, path) => {
  stubServer(role, []);
  await open(path);
  expect(shown()).toEqual(pages);
});

const addresses = [
  ["/h/maple/settings/general", "General", "General"],
  ["/h/maple/settings/appearance", "Appearance", "Appearance"],
  ["/h/maple/settings/security", "Security", "My security"],
  ["/h/maple/settings/household", "Household", "Household"],
  ["/h/maple/settings/household/new", "Household", "Create a household"],
  ["/h/maple/settings/data-sources", "Data sources", "Data sources"],
  ["/h/maple/settings/market-data", "Market data", "Market data"],
  ["/h/maple/settings/people", "Users", "People & roles"],
  ["/h/maple/settings/log", "Logs", "Security log"],
  ["/settings/appearance", "Appearance", "Appearance"],
  ["/me/security", "Security", "My security"],
  ["/admin/users", "Users", "Duckets Admin"],
  ["/admin/log", "Logs", "Sign-in log"],
] as const;
const inPage = (heading: string) =>
  page()
    .getAllByRole("heading", { name: heading })
    .find((found) => !found.closest("nav"));

test.each([
  ...addresses,
  ["/h/maple/settings", "General", "General"],
  ["/h/maple/settings/not-built-yet", "General", "General"],
  ["/H/maple/Settings/General/", "General", "General"],
  ["/settings", "Appearance", "Appearance"],
  ["/settings/not-built-yet", "Appearance", "Appearance"],
] as const)("on a computer, %s has the list beside it with %s marked", async (path, name, heading) => {
  stubServer("admin");
  await open(path);

  expect(marked()).toEqual([name]);
  expect(inPage(heading)).toBeDefined();
  expect(allSettings()).toBeNull();
  expect(window.location.pathname).toBe(path);
});

test("Create a household with none open has the list beside it, and marks nothing", async () => {
  stubServer("admin");
  await open("/households/new");
  expect(marked()).toEqual([]);
  expect(inPage("Create a household")).toBeDefined();
});

test.each([...addresses, ["/households/new", null, "Create a household"]] as const)(
  "on a phone, %s has All settings above it, and no list",
  async (path, _name, heading) => {
    stubServer("admin");
    await open(path, PHONE);

    expect(page().queryByRole("navigation")).toBeNull();
    expect(allSettings()?.getAttribute("href")).toBe(
      path.startsWith("/h/") ? "/h/maple/settings" : "/settings",
    );
    expect(allSettings()!.compareDocumentPosition(inPage(heading)!)).toBe(
      Node.DOCUMENT_POSITION_FOLLOWING,
    );
  },
);

test.each([
  ["/h/maple/settings", "Users", "Who can sign in, and what they can do"],
  ["/h/maple/settings/not-built-yet", "Household", "Members and employers"],
  ["/settings", "Appearance", "Light or dark, and text size"],
])("on a phone, %s is only the list, with a line under each name", async (path, name, line) => {
  stubServer("admin");
  await open(path, PHONE);

  const rows = list().getAllByRole("link");
  expect(rows).toHaveLength(path === "/settings" ? adminsOutside.length : admins.length);
  for (const link of rows) expect(link.getAttribute("aria-current")).toBeNull();
  expect(row(`${name} ${line}`)).not.toBeNull();
  expect(allSettings()).toBeNull();
  expect(page().queryByRole("heading", { name: "General" })).toBeNull();
  expect(page().queryByRole("heading", { name: "Appearance" })).toBeNull();
});

test("on a computer the list stays, and the cursor on the row chosen", async () => {
  const user = userEvent.setup();
  stubServer("admin");
  await open("/h/maple/settings");
  const nav = page().getByRole("navigation", { name: "Settings" });

  for (const [name, path] of [...admins, ...admins.slice(0, 1)]) {
    const chosen = row(name);
    await user.click(chosen);
    expect(window.location.pathname).toBe(path);
    expect(marked()).toEqual([name]);
    expect(page().getByRole("navigation", { name: "Settings" })).toBe(nav);
    expect(document.activeElement).toBe(chosen);
  }
});

test.each([
  ["/h/maple/settings", admins],
  ["/settings", adminsOutside],
])("on a phone, from %s, the cursor goes to a page's heading and back to its row", async (path, pages) => {
  const user = userEvent.setup();
  stubServer("admin");
  await open(path, PHONE);

  for (const [name, address] of pages) {
    await user.click(row(new RegExp(`^${name} `)));
    expect(window.location.pathname).toBe(address);
    expect(document.activeElement?.tagName).toMatch(/^H[12]$/);

    await user.click(allSettings()!);
    expect(window.location.pathname).toBe(path);
    expect(document.activeElement?.getAttribute("href")).toBe(address);
  }
});

test("on a phone, All settings from Create a household puts the cursor in the list", async () => {
  stubServer("admin");
  await open("/households/new", PHONE);
  await userEvent.click(allSettings()!);
  expect(document.activeElement).toBe(list().getAllByRole("link")[0]);
});

test("opening Settings doesn't move the cursor", async () => {
  stubServer("admin");
  await open("/h/maple/settings/security", PHONE);
  expect(document.activeElement).toBe(document.body);
});

test("what's typed stays when a phone is turned", async () => {
  stubServer("admin");
  await open("/h/maple/settings/household/new", PHONE);
  const typed = page().getByRole("textbox") as HTMLInputElement;
  fireEvent.change(typed, { target: { value: "half typed" } });

  resize(1280);
  expect(list()).not.toBeNull();
  expect(page().getByRole("textbox")).toBe(typed);
  resize(PHONE);

  expect(page().getByRole("textbox")).toBe(typed);
  expect(typed.value).toBe("half typed");
  expect(allSettings()).not.toBeNull();
});

test("a cursor on what goes when a phone is turned isn't lost", async () => {
  stubServer("admin");
  await open("/h/maple/settings/general");
  row("General").focus();
  resize(PHONE);
  expect(document.activeElement).toBe(page().getByRole("heading", { name: "General" }));
});

test.each([
  ["editor", "people"],
  ["viewer", "people"],
  ["editor", "log"],
  ["viewer", "log"],
] as const)(
  "an %s who opens Users or Logs by address (%s) is sent away, as before",
  async (role, address) => {
    const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
    stubServer(role);
    window.history.replaceState({}, "", `/h/maple/settings/${address}`);
    render(<App />); // it can leave before the page is drawn
    await waitFor(() => expect(assign.mock.calls).toEqual([["/h/maple"]]));
  },
);

const two = (mapleRole: Role, cedarRole: Role) => [
  { id: "maple", name: "Maple Street", role: mapleRole },
  { id: "cedar", name: "Cedar Lane", role: cedarRole },
];
const switcher = (name: string) =>
  screen.queryByRole("button", { name: `Household: ${name}. Switch household` });

test("someone in two households switches on the Household page, and the list follows the new role", async () => {
  const user = userEvent.setup();
  stubServer("admin", two("admin", "viewer"));
  await open("/h/maple/settings/household");
  expect(screen.getByRole("link", { name: "Imports" })).not.toBeNull();
  expect(row("Users")).not.toBeNull();

  await user.click(switcher("Maple Street")!);
  await user.click(screen.getByRole("link", { name: "Cedar Lane" }));

  expect(window.location.pathname).toBe("/h/cedar/settings/household");
  expect(document.activeElement).toBe(switcher("Cedar Lane"));
  expect(screen.queryByRole("link", { name: "Imports" })).toBeNull();
  expect(shown()).toEqual(everyone.map(([name, path]) => [name, path.replace("maple", "cedar")]));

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

test("there's nothing to switch on another page", async () => {
  stubServer("admin", two("admin", "admin"));
  await open("/h/maple/settings/data-sources");
  expect(switcher("Maple Street")).toBeNull();
  await userEvent.click(row("Household"));
  expect(switcher("Maple Street")).not.toBeNull();
});

test("there's nothing to switch with no household open", async () => {
  stubServer("admin", two("admin", "admin"));
  await open("/settings");
  expect(page().queryByRole("button", { name: /Switch household$/ })).toBeNull();
});

test.each(["/h/maple", "/h/maple/imports"])("%s has neither the list nor a way to it", async (path) => {
  stubServer("admin");
  await open(path, PHONE);
  expect(allSettings()).toBeNull();
  expect(page().queryByRole("navigation")).toBeNull();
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
