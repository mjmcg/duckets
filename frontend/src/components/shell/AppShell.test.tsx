import { QueryClient } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import { App } from "../../App";
import { api, authChangeStorageKey, pageNavigation } from "../../api/client";

type Household = { id: string; name: string; role?: string };

const maple = { id: "maple", name: "Maple Street", role: "admin" };
const cedar = { id: "cedar", name: "Cedar Lane", role: "admin" };

const busy = () =>
  Response.json(
    { error: { code: "busy_try_again", message: "<strong>server text</strong>" } },
    { status: 503 },
  );

function held<T>() {
  let release!: (value: T) => void;
  const promise = new Promise<T>((resolve) => {
    release = resolve;
  });
  return { promise, release };
}

function stubServer({
  isAdmin = true,
  households = [maple],
  list = () => Response.json({ households }),
  signOut = () => new Response(null, { status: 204 }),
  other = () => undefined,
}: {
  other?: (path: string) => Promise<Response> | Response | undefined;
  isAdmin?: boolean;
  households?: Household[];
  list?: () => Promise<Response> | Response;
  signOut?: () => Promise<Response> | Response;
} = {}) {
  const fetch = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
    const path = String(input);
    const answer = other(path);
    if (answer) return answer;
    if (path === "/api/auth/state") {
      return Response.json({ setup_needed: false, signed_in: true });
    }
    if (path === "/api/auth/me") {
      return Response.json({
        id: "user-1",
        email: "alex@example.test",
        display_name: "Alex",
        is_admin: isAdmin,
        has_password: true,
        totp_on: false,
      });
    }
    if (path === "/api/households") return list();
    if (path === "/api/auth/sign-out") return signOut();
    if (path === "/api/auth/passkeys") return Response.json({ passkeys: [] });
    if (path === "/api/auth/sessions") return Response.json({ sessions: [] });
    if (path === "/api/admin/users") return Response.json({ users: [] });
    if (path.endsWith("/access/users")) return Response.json({ users: [] });
    if (path.endsWith("/security-log")) return Response.json({ events: [], next: null });
    if (path.endsWith("/imports")) return Response.json({ imports: [] });
    if (path.endsWith("/accounts")) return Response.json({ accounts: [] });
    if (path.endsWith("/people")) return Response.json({ people: [] });
    if (path.endsWith("/settings/household")) {
      return Response.json({ time_zone: "America/New_York" });
    }
    throw new Error(`Unexpected fetch: ${path}`);
  });
  vi.stubGlobal("fetch", fetch);
  return {
    signOuts: () => fetch.mock.calls.filter(([path]) => path === "/api/auth/sign-out").length,
  };
}

async function open(path: string, width?: number) {
  if (width) window.innerWidth = width;
  window.history.replaceState({}, "", path);
  render(<App />);
  await drawn();
}

// The frame is there before the household list is read: wait for the page in it.
async function drawn() {
  const page = await screen.findByRole("main");
  await waitFor(() => expect(within(page).queryByText("Loading…")).toBeNull());
}

// Each with a key of its own, as the router gives them.
function visits(...paths: string[]) {
  window.history.replaceState({ key: "0" }, "", paths[0]);
  paths.slice(1).forEach((path, i) => window.history.pushState({ key: `${i + 1}` }, "", path));
}

async function goBack() {
  await act(async () => {
    const popped = new Promise((resolve) =>
      window.addEventListener("popstate", resolve, { once: true }),
    );
    window.history.back();
    await popped;
  });
}

const settle = () => act(() => new Promise<void>((resolve) => setTimeout(resolve, 0)));

const bar = () => within(screen.getByRole("banner"));
const title = () => bar().getByRole("heading", { level: 1 }).textContent;
const menu = () => within(screen.getByRole("navigation", { name: "Main" }));
const menuButton = () => bar().getByRole("button", { name: /menu$/ });
const person = () => screen.getByRole("button", { name: "Alex: your menu" });
const personMenu = () => screen.queryByRole("group", { name: "Your menu" });
const names = (elements: HTMLElement[]) =>
  elements.map((element) => element.getAttribute("aria-label") ?? element.textContent);

beforeEach(() => localStorage.clear());

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("one frame", () => {
  test("stays when the household changes, or none is open", async () => {
    stubServer({ households: [maple, cedar] });
    visits("/me/security", "/h/cedar", "/h/maple");
    render(<App />);
    await drawn();
    const top = screen.getByRole("banner");
    const mine = person();
    mine.focus();

    for (const path of ["/h/cedar", "/me/security"]) {
      await goBack();
      expect(window.location.pathname).toBe(path);
      await drawn();
      expect(screen.getByRole("banner")).toBe(top);
      expect(person()).toBe(mine);
      expect(document.activeElement).toBe(mine);
    }
  });

  test("is there while the household list is read, and when it can't be", async () => {
    const list = held<Response>();
    stubServer({ list: () => list.promise });
    window.history.replaceState({}, "", "/h/maple");
    render(<App />);

    const main = within(await screen.findByRole("main"));
    expect(main.getByText("Loading…")).not.toBeNull();
    expect(person()).not.toBeNull();
    list.release(Response.json({ error: { code: "x" } }, { status: 403 }));
    expect(await main.findByText("Duckets can't read the household list.")).not.toBeNull();
    expect(menu().getByRole("link", { name: "Home" }).getAttribute("href")).toBe("/h/maple");
  });

  test("with no such household, nothing in it leads back to the same message", async () => {
    stubServer();
    await open("/h/gone");

    expect(
      within(screen.getByRole("main")).getByRole("heading", { name: "No such household" }),
    ).not.toBeNull();
    for (const link of menu().getAllByRole("link")) expect(link.getAttribute("href")).toBe("/");
    expect(bar().getByRole("link", { name: "Settings" }).getAttribute("href")).toBe("/settings");
  });

  test("a menu left open doesn't take the cursor on a later page", async () => {
    stubServer();
    window.innerWidth = 375;
    visits("/h/maple", "/reset/made-up", "/h/maple");
    render(<App />);
    await drawn();
    await userEvent.click(menuButton());

    await goBack();
    expect(await screen.findByRole("heading", { name: "Reset sign-in" })).not.toBeNull();
    await goBack();
    await drawn();

    expect(document.activeElement).toBe(document.body);
  });
});

describe("the menu", () => {
  test("holds Duckets, Home and the person, and nothing else", async () => {
    stubServer({ households: [maple, cedar] });
    await open("/h/maple");

    expect(names(menu().getAllByRole("link"))).toEqual(["Duckets, go to Home", "Home"]);
    expect(names(menu().getAllByRole("button"))).toEqual(["Alex: your menu"]);
    for (const link of menu().getAllByRole("link")) {
      expect(link.getAttribute("href")).toBe("/h/maple");
    }
  });

  test("goes to / with no household open", async () => {
    stubServer({ households: [maple, cedar] });
    await open("/me/security");

    expect(await screen.findByRole("heading", { name: "Security" })).not.toBeNull();
    await settle();
    for (const link of menu().getAllByRole("link")) {
      expect(link.getAttribute("href")).toBe("/");
    }
  });

  test.each([
    ["is being read", () => new Promise<Response>(() => undefined), true],
    ["couldn't be read", () => Response.json({ error: { code: "x" } }, { status: 403 }), true],
    ["is empty", () => Response.json({ households: [] }), false],
  ])("when the household list %s, shows Home: %#", async (_name, list, shown) => {
    stubServer({ list });
    await open("/me/security");
    await settle();

    expect(menu().queryByRole("link", { name: "Home" }) !== null).toBe(shown);
    expect(menu().getByRole("link", { name: "Duckets, go to Home" })).not.toBeNull();
  });

  test("shows Home again when an empty list can't be read afresh, and / says so", async () => {
    let readable = true;
    stubServer({
      isAdmin: false,
      list: () =>
        readable
          ? Response.json({ households: [] })
          : Response.json({ error: { code: "x" } }, { status: 403 }),
    });
    window.history.replaceState({}, "", "/me/security");
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(<App queryClient={queryClient} />);
    await drawn();
    await waitFor(() => expect(menu().queryByRole("link", { name: "Home" })).toBeNull());

    readable = false;
    await act(() => queryClient.refetchQueries({ queryKey: ["households"] }));
    await userEvent.click(await screen.findByRole("link", { name: "Home" }));

    expect(window.location.pathname).toBe("/");
    expect(screen.getByText("Duckets can't read the household list.")).not.toBeNull();
    readable = true;
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByText(/You're not in a household yet/)).not.toBeNull();
  });

  test("marks Home only on Home", async () => {
    stubServer();
    await open("/h/maple");
    const current = () => menu().getByRole("link", { name: "Home" }).getAttribute("aria-current");
    expect(current()).toBe("page");

    await userEvent.click(bar().getByRole("link", { name: "Settings" }));
    expect(current()).toBeNull();
  });

  test.each([
    [1000, "Collapse menu", "Expand menu", "icons"],
    [999, "Expand menu", "Collapse menu", "open"],
  ])("at %s px it starts by the width, then keeps the person's choice", async (width, first, then, kept) => {
    stubServer();
    await open("/h/maple", width);
    expect(menuButton().getAttribute("aria-label")).toBe(first);
    expect(localStorage.getItem("duckets.menu")).toBeNull();

    await userEvent.click(menuButton());
    expect(menuButton().getAttribute("aria-label")).toBe(then);
    expect(localStorage.getItem("duckets.menu")).toBe(kept);

    // At the other width, and the next time Duckets opens, the choice still wins.
    window.innerWidth = width === 1000 ? 999 : 1000;
    fireEvent(window, new Event("resize"));
    expect(menuButton().getAttribute("aria-label")).toBe(then);
    cleanup();
    await open("/h/maple");
    expect(menuButton().getAttribute("aria-label")).toBe(then);
  });

  test("as icons, every row keeps its name, and shows it as a tooltip", async () => {
    stubServer();
    await open("/h/maple", 860);
    expect(menuButton().getAttribute("aria-label")).toBe("Expand menu");

    for (const [name, tip] of [
      ["Duckets, go to Home", "Home"],
      ["Home", "Home"],
    ]) {
      expect(menu().getByRole("link", { name }).title).toBe(tip);
    }
    expect(person().title).toBe("Alex");
  });

  test("works by the width when storage is blocked", async () => {
    for (const method of ["getItem", "setItem"] as const) {
      vi.spyOn(Storage.prototype, method).mockImplementation(() => {
        throw new DOMException("Blocked", "SecurityError");
      });
    }
    stubServer();
    await open("/h/maple", 860);
    expect(menuButton().getAttribute("aria-label")).toBe("Expand menu");

    await userEvent.click(menuButton());
    expect(menuButton().getAttribute("aria-label")).toBe("Collapse menu");
  });
});

describe("the menu on a phone", () => {
  const sliding = () => screen.queryByRole("dialog", { name: "Menu" });
  const behind = () => screen.getByRole("banner").closest("[inert]");

  async function openMenu(path = "/h/maple") {
    await open(path, 375);
    expect(sliding()).toBeNull();
    expect(screen.queryByRole("navigation", { name: "Main" })).toBeNull();
    expect(behind()).toBeNull();
    await userEvent.click(menuButton());
    expect(sliding()).not.toBeNull();
  }

  function expectClosed() {
    expect(sliding()).toBeNull();
    expect(screen.queryByRole("navigation", { name: "Main" })).toBeNull();
    expect(behind()).toBeNull();
    expect(document.activeElement).toBe(menuButton());
  }

  test("keeps the cursor inside, and nothing behind it can be reached", async () => {
    const user = userEvent.setup();
    stubServer({ households: [maple, cedar] });
    await openMenu();

    expect(behind()).not.toBeNull();
    expect(screen.getByRole("main").closest("[inert]")).not.toBeNull();
    const first = menu().getByRole("link", { name: "Duckets, go to Home" });
    expect(document.activeElement).toBe(first);
    await user.tab({ shift: true });
    expect(document.activeElement).toBe(person());
    await user.tab();
    expect(document.activeElement).toBe(first);
    for (let presses = 0; presses < 9; presses += 1) {
      await user.tab();
      expect(sliding()!.contains(document.activeElement)).toBe(true);
    }
  });

  test("the cursor goes through an open person's menu before it goes round", async () => {
    const user = userEvent.setup();
    stubServer();
    await openMenu();
    await user.click(person());

    await user.tab();
    expect(document.activeElement).toBe(screen.getByRole("link", { name: "Duckets Admin" }));
    await user.tab();
    expect(document.activeElement).toBe(screen.getByRole("button", { name: "Sign out" }));
    await user.tab();
    expect(document.activeElement).toBe(menu().getByRole("link", { name: "Duckets, go to Home" }));
    expect(personMenu()).toBeNull();
  });

  test("isn't remembered", async () => {
    stubServer();
    localStorage.setItem("duckets.menu", "open");
    await openMenu();
    await userEvent.keyboard("{Escape}");

    expect(localStorage.getItem("duckets.menu")).toBe("open");
  });

  // A question that Escape closed can be gone by the time the menu hears the same key.
  test("ignores a key that's already handled", async () => {
    stubServer();
    await openMenu("/h/maple");
    const handle = (event: Event) => event.preventDefault();
    document.addEventListener("keydown", handle, true);

    await userEvent.keyboard("{Escape}");
    document.removeEventListener("keydown", handle, true);

    expect(sliding()).not.toBeNull();
    await userEvent.keyboard("{Escape}");
    expectClosed();
  });

  test("Escape closes a menu in it first, then the menu", async () => {
    const user = userEvent.setup();
    stubServer();
    await openMenu();
    await user.click(person());

    await user.keyboard("{Escape}");
    expect(personMenu()).toBeNull();
    expect(sliding()).not.toBeNull();
    expect(document.activeElement).toBe(person());

    await user.keyboard("{Escape}");
    expectClosed();
  });

  test("a tap outside closes it", async () => {
    stubServer();
    await openMenu();

    await userEvent.click(screen.getByTestId("menu-backdrop"));

    expectClosed();
  });

  // With a screen reader there's no Escape key on a phone, and no backdrop to tap.
  test("has a Close button after Duckets, for a tap or the keyboard", async () => {
    const user = userEvent.setup();
    stubServer();
    await openMenu();
    const close = () => menu().getByRole("button", { name: "Close menu" });
    expect(document.activeElement).toBe(menu().getByRole("link", { name: "Duckets, go to Home" }));

    await user.click(close());
    expectClosed();

    await user.click(menuButton());
    await user.tab();
    expect(document.activeElement).toBe(close());
    await user.keyboard("{Enter}");
    expectClosed();
  });

  test("choosing the page that's open closes it", async () => {
    stubServer();
    await openMenu();

    await userEvent.click(menu().getByRole("link", { name: "Home" }));

    await waitFor(expectClosed);
  });

  test.each([
    ["a page without a household", "/h/maple", "/admin/users", ["Alex: your menu", "Duckets Admin"]],
    ["Home, by way of /", "/me/security", "/h/maple", ["Home"]],
  ])("choosing %s closes it and keeps the cursor", async (_name, from, to, clicks) => {
    stubServer({ households: [maple, cedar] });
    localStorage.setItem("duckets.lastHousehold", "maple");
    await openMenu(from);
    await waitFor(() => expect(menu().getByRole("link", { name: "Home" })).not.toBeNull());

    for (const name of clicks) {
      const [control] = [
        ...menu().queryAllByRole("link", { name }),
        ...menu().queryAllByRole("button", { name }),
      ];
      await userEvent.click(control);
    }

    await waitFor(() => expect(window.location.pathname).toBe(to));
    await waitFor(expectClosed);
  });

  test("Escape still closes it after a tap on an empty part, and Tab stays inside", async () => {
    const user = userEvent.setup();
    stubServer();
    await openMenu();
    const empty = screen.getByRole("navigation", { name: "Main" });

    await user.click(empty);
    await user.tab({ shift: true });
    expect(document.activeElement).toBe(person());
    await user.click(empty);
    await user.tab();
    expect(document.activeElement).toBe(menu().getByRole("link", { name: "Duckets, go to Home" }));
    await user.click(empty);
    await user.keyboard("{Escape}");

    expectClosed();
  });

  test.each([
    ["Tab", false],
    ["Shift+Tab", true],
  ])("when the row with the cursor goes, %s comes back in and Escape closes it", async (_name, shift) => {
    const user = userEvent.setup();
    const list = held<Response>();
    stubServer({ list: () => list.promise });
    await openMenu("/me/security");
    const loseTheRow = menu().getByRole("link", { name: "Home" });
    loseTheRow.focus();

    await act(async () => list.release(Response.json({ households: [] })));
    await waitFor(() => expect(loseTheRow.isConnected).toBe(false));
    expect(document.activeElement).toBe(document.body);
    await user.tab({ shift });
    expect(document.activeElement).toBe(
      shift ? person() : menu().getByRole("link", { name: "Duckets, go to Home" }),
    );
    act(() => (document.activeElement as HTMLElement).blur());
    await user.keyboard("{Escape}");

    expectClosed();
  });

  test("browser Back closes it, and the person's menu in it", async () => {
    stubServer({ households: [maple, cedar] });
    visits("/h/cedar", "/h/maple");
    window.innerWidth = 375;
    render(<App />);
    await drawn();
    await userEvent.click(menuButton());
    await userEvent.click(person());

    await goBack();

    expect(window.location.pathname).toBe("/h/cedar");
    expectClosed();
    await userEvent.click(menuButton());
    expect(sliding()).not.toBeNull();
    expect(personMenu()).toBeNull();
  });

  test("moves only for a tap", async () => {
    const user = userEvent.setup();
    stubServer();
    await open("/h/maple", 375);
    const moves = () =>
      screen
        .getByRole("navigation", { name: "Main", hidden: true })
        // A duration alone moves everything: with no property named, it's `all`.
        .parentElement!.className.includes("duration-");

    await user.click(menuButton());
    expect(moves()).toBe(true);
    await user.keyboard("{Escape}");
    expect(moves()).toBe(false);

    await user.keyboard("{Enter}");
    expect(sliding()).not.toBeNull();
    expect(moves()).toBe(false);
    await user.click(screen.getByTestId("menu-backdrop"));
    expect(moves()).toBe(true);

    await user.click(menuButton());
    await user.click(menu().getByRole("link", { name: "Home" }));
    expect(sliding()).toBeNull();
    expect(moves()).toBe(false);

    await user.click(menuButton());
    await user.click(menu().getByRole("button", { name: "Close menu" }));
    expect(moves()).toBe(true);
    await user.click(menuButton());
    menu().getByRole("button", { name: "Close menu" }).focus();
    await user.keyboard("{Enter}");
    expect(sliding()).toBeNull();
    expect(moves()).toBe(false);
  });

  test("a question that opens behind it can be answered, and gives the cursor back to it", async () => {
    const user = userEvent.setup();
    const reset = held<Response>();
    const riley = { id: "user-2", email: "riley@example.test", display_name: "Riley", is_admin: false, households: [] };
    stubServer({
      other: (path) => {
        if (path === "/api/admin/users") return Response.json({ users: [riley] });
        if (path === "/api/auth/confirm") return new Response(null, { status: 204 });
        if (path === "/api/admin/users/user-2/reset") return reset.promise;
      },
    });
    await open("/admin/users", 375);
    await user.click(await screen.findByRole("button", { name: "Reset sign-in for Riley" }));
    await user.type(await screen.findByLabelText("Current password"), "a-made-up-password{Enter}");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await user.click(menuButton());
    const first = document.activeElement;

    await act(async () => reset.release(Response.json({ link: "/reset/made-up" })));

    const question = screen.getByRole("dialog", { name: "Reset link ready" });
    expect(question.closest("[inert]")).toBeNull();
    expect(question.contains(document.activeElement)).toBe(true);
    // While it's copying, the question ignores Escape. So does the menu under it.
    const copied = held<void>();
    vi.spyOn(navigator.clipboard, "writeText").mockReturnValue(copied.promise);
    await user.click(screen.getByRole("button", { name: "Copy" }));
    await user.keyboard("{Escape}");
    expect(question.isConnected).toBe(true);
    expect(sliding()).not.toBeNull();
    await act(async () => copied.release());
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog", { name: "Reset link ready" })).toBeNull();
    expect(sliding()!.contains(first)).toBe(true);
    expect(document.activeElement).toBe(first);
    await user.keyboard("{Escape}");
    expectClosed();
  });

  test("a wider window leaves nothing out of reach", async () => {
    stubServer();
    await openMenu();

    window.innerWidth = 1280;
    fireEvent(window, new Event("resize"));

    expect(sliding()).toBeNull();
    expect(behind()).toBeNull();
    expect(menu().getByRole("link", { name: "Home" })).not.toBeNull();
    window.innerWidth = 375;
    fireEvent(window, new Event("resize"));
    expect(sliding()).toBeNull();
  });
});

describe("the top bar", () => {
  test.each([
    ["/h/maple", "Home"],
    ["/h/maple/imports", "Imports"],
    ["/h/maple/imports/check", "Check accounts"],
    ["/H/maple/Imports/", "Imports"],
    ["/h/maple/%69mports", "Imports"],
    ["/h/maple/imports/%63heck", "Check accounts"],
    ["/h/maple/settings", "Settings"],
    ["/h/maple/settings/people", "Settings"],
    ["/h/maple/settings/log", "Settings"],
    ["/h/maple/settings/security", "Settings"],
    ["/settings", "Settings"],
    ["/me/security", "Settings"],
    ["/admin/users", "Settings"],
    ["/admin/log", "Settings"],
  ])("says where %s is, outside the page", async (path, expected) => {
    stubServer();
    await open(path);

    expect(title()).toBe(expected);
    expect(screen.getByRole("main").contains(screen.getByRole("banner"))).toBe(false);
    const gear = bar().getByRole("link", { name: /Settings$/ });
    expect(gear.getAttribute("aria-current")).toBe(expected === "Settings" ? "page" : null);
    expect(gear.getAttribute("aria-label")).toBe(
      expected === "Settings" ? "Close Settings" : "Settings",
    );
  });

  // jsdom does no layout. The control size is never under 44px where it's touched.
  test("its buttons, and the menu's rows, are the control size where they're touched", async () => {
    stubServer();
    await open("/h/maple");

    const buttons = [
      menuButton(),
      bar().getByRole("link", { name: "Imports" }),
      bar().getByRole("link", { name: "Settings" }),
    ];
    for (const button of buttons) {
      expect([...button.classList]).toEqual(
        expect.arrayContaining(["min-h-control", "min-w-control"]),
      );
      expect(button.className).not.toMatch(/min-[hw]-11/);
    }
    // On a phone they're 48px, but no smaller than the control size when the text is.
    const atLeast = "min-h-[max(var(--control-height),3rem)]";
    for (const row of [menu().getByRole("link", { name: "Home" }), person()]) {
      expect([...row.classList]).toEqual(
        expect.arrayContaining(["pointer-coarse:tablet:min-h-control", `max-tablet:${atLeast}`]),
      );
    }
    expect([...menu().getByRole("link", { name: "Duckets, go to Home" }).classList]).toContain(
      atLeast,
    );
  });

  test("Check accounts has Imports before its title, a link", async () => {
    stubServer();
    await open("/h/maple/imports/check");

    expect(bar().getByRole("link", { name: "Imports" }).getAttribute("href")).toBe(
      "/h/maple/imports",
    );
    expect(bar().getByRole("link", { name: "Close Imports" }).getAttribute("aria-current")).toBe(
      "page",
    );
  });

  test.each([
    ["/h/gone/settings", "Settings"],
    ["/h/gone/settings/people", "Settings"],
    ["/h/gone/imports/check", "Check accounts"],
  ])("at %s, of no such household, opens /settings and offers no Imports", async (path, says) => {
    stubServer();
    await open(path);
    await screen.findByRole("heading", { name: "No such household" });

    expect(title()).toBe(says);
    expect(names(bar().getAllByRole("link"))).toEqual(["Settings"]);
    const gear = bar().getByRole("link", { name: "Settings" });
    expect(gear.getAttribute("aria-current")).toBeNull();
    expect(gear.getAttribute("href")).toBe("/settings");
    await userEvent.click(gear);
    expect(bar().getByRole("link", { name: "Close Settings" })).not.toBeNull();
  });

  test("Check accounts has no way to Imports before the person's role is known", async () => {
    stubServer({ list: () => new Promise(() => undefined) });
    window.history.replaceState({}, "", "/h/maple/imports/check");
    render(<App />);
    await screen.findByText("Loading…");

    expect(title()).toBe("Check accounts");
    expect(bar().queryByRole("link", { name: /Imports/ })).toBeNull();
  });

  test.each(["admin", "editor"])("offers Imports to its %s", async (role) => {
    stubServer({ isAdmin: role === "admin", households: [{ ...maple, role }] });
    await open("/h/maple");

    await userEvent.click(bar().getByRole("link", { name: "Imports" }));
    expect(window.location.pathname).toBe("/h/maple/imports");
    expect(title()).toBe("Imports");
  });

  test.each([
    ["a Viewer", "viewer"],
    ["someone whose role isn't known", "owner"],
    ["someone without a role", undefined],
  ])("doesn't offer Imports to %s, and sends them Home from its pages", async (_name, role) => {
    stubServer({ isAdmin: false, households: [{ ...maple, role }] });
    for (const path of ["/h/maple/imports", "/h/maple/imports/check"]) {
      window.history.replaceState({}, "", path);
      const { unmount } = render(<App />);
      // The address changes before the page is drawn again.
      await waitFor(() => {
        expect(window.location.pathname).toBe("/h/maple");
        expect(title()).toBe("Home");
      });
      expect(bar().queryByRole("link", { name: /Imports/ })).toBeNull();
      unmount();
    }
  });

  test("goes by the role in the household that's open", async () => {
    stubServer({ isAdmin: false, households: [{ ...maple, role: "editor" }, { ...cedar, role: "viewer" }] });
    await open("/h/cedar");
    expect(bar().queryByRole("link", { name: "Imports" })).toBeNull();
  });

  test("has no Imports with no household open", async () => {
    stubServer();
    await open("/me/security");
    await settle();
    expect(bar().queryByRole("link", { name: /Imports/ })).toBeNull();
  });

  test.each([
    ["Imports", "/h/maple", "/h/maple/imports", "/h/maple"],
    ["Settings", "/h/maple", "/h/maple/settings", "/h/maple"],
    ["Settings", "/h/maple/imports", "/h/maple/settings", "/h/maple"],
  ])("%s opens its page from %s, and closes it to Home", async (name, from, page, home) => {
    stubServer();
    await open(from);

    await userEvent.click(bar().getByRole("link", { name }));
    expect(window.location.pathname).toBe(page);
    await userEvent.click(bar().getByRole("link", { name: `Close ${name}` }));
    expect(window.location.pathname).toBe(home);
    expect(bar().getByRole("link", { name })).not.toBeNull();
  });

  test("with no household open, the gear goes to / from Settings", async () => {
    stubServer();
    await open("/settings");
    expect(bar().getByRole("link", { name: "Close Settings" }).getAttribute("href")).toBe("/");
  });

  test.each(["Imports", "Settings"])("a double-click on %s opens it once", async (name) => {
    stubServer();
    await open("/h/maple");

    await userEvent.dblClick(bar().getByRole("link", { name }));

    expect(window.location.pathname).toBe(`/h/maple/${name.toLowerCase()}`);
  });
});

describe("the person's menu", () => {
  test("has the name, the email, Duckets Admin for an Admin, and Sign out", async () => {
    stubServer();
    await open("/h/maple");
    await userEvent.click(person());

    const panel = within(personMenu()!);
    expect(panel.getByText("Alex")).not.toBeNull();
    expect(panel.getByText("alex@example.test")).not.toBeNull();
    expect(panel.getByRole("link", { name: "Duckets Admin" }).getAttribute("href")).toBe(
      "/admin/users",
    );
    expect(panel.getAllByRole("link")).toHaveLength(1);
    expect(names(panel.getAllByRole("button"))).toEqual(["Sign out"]);
  });

  test("has no Duckets Admin for anyone else", async () => {
    stubServer({ isAdmin: false });
    await open("/h/maple");
    await userEvent.click(person());

    expect(within(personMenu()!).queryAllByRole("link")).toEqual([]);
    expect(within(personMenu()!).getByRole("button", { name: "Sign out" })).not.toBeNull();
  });

  test("shows Duckets Admin as soon as a later check makes the person an Admin", async () => {
    let isAdmin = false;
    stubServer({
      other: (path) =>
        path === "/api/auth/me"
          ? Response.json({
              id: "user-1",
              email: "alex@example.test",
              display_name: "Alex",
              is_admin: isAdmin,
              has_password: true,
              totp_on: false,
            })
          : undefined,
    });
    window.history.replaceState({}, "", "/h/maple");
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(<App queryClient={queryClient} />);
    await drawn();
    await userEvent.click(person());
    expect(within(personMenu()!).queryByRole("link", { name: "Duckets Admin" })).toBeNull();

    isAdmin = true;
    await act(() => queryClient.refetchQueries({ queryKey: ["auth", "snapshot"] }));
    await settle();

    expect(within(personMenu()!).getByRole("link", { name: "Duckets Admin" })).not.toBeNull();
  });

  test("closes when Duckets Admin is chosen", async () => {
    stubServer();
    await open("/me/security");
    await userEvent.click(person());
    await userEvent.click(screen.getByRole("link", { name: "Duckets Admin" }));

    expect(window.location.pathname).toBe("/admin/users");
    expect(personMenu()).toBeNull();
  });

  test("closes on browser Back", async () => {
    stubServer();
    visits("/me/security", "/h/maple");
    render(<App />);
    await drawn();
    await userEvent.click(person());

    await goBack();

    expect(window.location.pathname).toBe("/me/security");
    expect(personMenu()).toBeNull();
  });
});

describe("signing out", () => {
  const working = "Signing out…";
  const busyWords = "Duckets is busy. Try again later.";
  const signedOut = () => new Response(null, { status: 204 });
  const press = (name: string) => fireEvent.click(screen.getByRole("button", { name }));
  const heading = () => screen.getByRole("heading");

  afterEach(() => vi.useRealTimers());

  async function signOut() {
    await userEvent.click(person());
    await userEvent.click(screen.getByRole("button", { name: "Sign out" }));
  }

  // The card is all there is: no frame, page, question or notice.
  function expectCard(says: string, buttons: string[]) {
    expect(document.body.textContent).toBe(screen.getByRole("main").textContent);
    expect(screen.queryByRole("status")).toBeNull();
    expect(heading().tagName).toBe("H1");
    expect(heading().textContent).toBe(says);
    expect(names(screen.queryAllByRole("button"))).toEqual(buttons);
    expect(screen.queryAllByRole("link")).toEqual([]);
  }
  const expectWorking = () => expectCard(working, []);
  function expectFailed(reason: string) {
    expectCard("You may still be signed in", ["Try again", "Back to Duckets"]);
    expect(screen.getByText("Sign-out didn't finish.")).not.toBeNull();
    expect(screen.getByRole("alert").textContent).toBe(reason);
  }

  test("clears cached data and leaves protected routes", async () => {
    const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
    stubServer();
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    window.history.replaceState({}, "", "/h/maple");
    render(<App queryClient={queryClient} />);
    await drawn();
    queryClient.setQueryData(["old-account", "balances"], { secret: "stale" });

    await signOut();

    await waitFor(() => expect(assign).toHaveBeenCalledWith("/sign-in?next=%2Fh%2Fmaple"));
    expect(queryClient.getQueryData(["old-account", "balances"])).toBeUndefined();
    expect(localStorage.getItem("duckets.lastHousehold")).toBe("maple");
    const requestCount = vi.mocked(fetch).mock.calls.length;
    await expect(api.get("/api/auth/next-step")).rejects.toThrow("Page is leaving");
    expect(fetch).toHaveBeenCalledTimes(requestCount);
    expect(fetch).toHaveBeenCalledWith(
      "/api/auth/sign-out",
      expect.objectContaining({ method: "POST" }),
    );
  });

  test.each([
    ["the person's menu", "/h/maple", [maple], signOut],
    ["the page's own button", "/", [], async () => press("Sign out")],
  ])("from %s, a card takes the place of everything, from the press", async (_name, path, households, start) => {
    const answer = held<Response>();
    const { signOuts } = stubServer({
      isAdmin: false,
      households,
      signOut: () => answer.promise,
    });
    await open(path);
    await start();

    expectWorking();
    expect(document.activeElement).toBe(heading());
    await userEvent.keyboard("{Enter}{Escape}");
    expectWorking();
    expect(signOuts()).toBe(1);
    await userEvent.click(document.body);
    expect(document.activeElement).toBe(document.body);

    await act(async () => answer.release(busy()));

    expectFailed(busyWords);
    expect(document.activeElement).toBe(heading());
    expect(window.location.pathname).toBe(path);
  });

  test("Back to Duckets loads it afresh", async () => {
    const reload = vi.spyOn(pageNavigation, "reload").mockImplementation(() => undefined);
    stubServer({ signOut: busy });
    await open("/h/maple");
    await signOut();
    expect(reload).not.toHaveBeenCalled();

    press("Back to Duckets");

    expect(reload).toHaveBeenCalledTimes(1);
    expect(document.body.textContent).toBe("");
  });

  test("Try again asks again, and can fail or work", async () => {
    const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
    const answers = [held<Response>(), held<Response>(), held<Response>()];
    let sent = 0;
    stubServer({ signOut: () => answers[sent++].promise });
    await open("/h/maple");
    await signOut();

    for (const answer of answers.slice(0, 2)) {
      await act(async () => answer.release(busy()));
      expectFailed(busyWords);
      expect(document.activeElement).toBe(heading());
      await userEvent.tab();
      expect(document.activeElement).toBe(screen.getByRole("button", { name: "Try again" }));
      await userEvent.keyboard("{Enter}");
      expectWorking();
      expect(document.activeElement).toBe(heading());
    }
    expect(sent).toBe(3);
    await act(async () => answers[2].release(signedOut()));

    expect(assign.mock.calls).toEqual([["/sign-in?next=%2Fh%2Fmaple"]]);
  });

  test("no answer in 15 seconds is a failure, and a late one still counts", async () => {
    const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
    const answers = [held<Response>(), held<Response>()];
    let sent = 0;
    stubServer({ signOut: () => answers[sent++].promise });
    await open("/h/maple");
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    press("Alex: your menu");
    press("Sign out");

    act(() => void vi.advanceTimersByTime(14_999));
    expectWorking();
    act(() => void vi.advanceTimersByTime(1));
    expectFailed("Duckets didn't answer.");
    expect(document.activeElement).toBe(heading());

    // The first request can still work while the second waits.
    press("Try again");
    expectWorking();
    await act(async () => answers[0].release(signedOut()));

    expect(assign.mock.calls).toEqual([["/sign-in?next=%2Fh%2Fmaple"]]);
    expect(document.body.textContent).toBe("");
    act(() => void vi.advanceTimersByTime(15_000));
    await act(async () => answers[1].release(busy()));
    expect(document.body.textContent).toBe("");
  });

  test("an old try's late refusal doesn't end the new one, or move the cursor", async () => {
    const answers = [held<Response>(), held<Response>()];
    let sent = 0;
    stubServer({ signOut: () => answers[sent++].promise });
    await open("/h/maple");
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    press("Alex: your menu");
    press("Sign out");
    act(() => void vi.advanceTimersByTime(15_000));
    press("Try again");

    await act(async () => answers[0].release(busy()));
    expectWorking();

    act(() => void vi.advanceTimersByTime(15_000));
    const back = screen.getByRole("button", { name: "Back to Duckets" });
    back.focus();
    await act(async () => answers[1].release(busy()));
    expectFailed(busyWords);
    expect(document.activeElement).toBe(back);
  });

  test("when a lost answer had worked, Try again leads to sign-in and shows no failure", async () => {
    const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
    let sent = 0;
    stubServer({
      signOut: () => {
        sent += 1;
        if (sent === 1) return Promise.reject(new TypeError("Failed to fetch"));
        return Response.json({ error: { code: "signed_out", message: "x" } }, { status: 401 });
      },
    });
    await open("/h/maple");
    await signOut();
    expectFailed("Something went wrong. Try again.");

    press("Try again");

    await waitFor(() => expect(assign.mock.calls).toEqual([["/sign-in?next=%2Fh%2Fmaple"]]));
    await settle();
    expect(document.body.textContent).toBe("");
  });

  test.each([
    ["a reset link", "while it works"],
    ["a reset link", "after it failed"],
    ["an invite link", "while it works"],
    ["an invite link", "after it failed"],
  ])("%s that arrives %s is never drawn", async (what, when) => {
    const user = userEvent.setup();
    const link = held<Response>();
    const answer = held<Response>();
    const riley = { id: "user-2", email: "riley@example.test", display_name: "Riley", is_admin: false, households: [] };
    stubServer({
      signOut: () => answer.promise,
      other: (path) => {
        if (path === "/api/admin/users") return Response.json({ users: [riley] });
        if (path === "/api/auth/confirm") return signedOut();
        if (/\/(reset|invites)$/.test(path)) return link.promise;
      },
    });
    await open("/admin/users");
    if (what === "a reset link") {
      await user.click(await screen.findByRole("button", { name: "Reset sign-in for Riley" }));
    } else {
      await screen.findByText("Riley");
      await user.click(screen.getByRole("button", { name: "Invite Admin" }));
      await user.type(screen.getByLabelText("Admin email"), "new@example.test{Enter}");
    }
    await user.type(await screen.findByLabelText("Current password"), "a-made-up-password{Enter}");
    await waitFor(() => expect(screen.queryByLabelText("Current password")).toBeNull());
    await signOut();
    const arrives = () =>
      act(async () => {
        link.release(
          Response.json({ link: what === "a reset link" ? "/reset/made-up" : "/invite/made-up" }),
        );
      });

    if (when === "while it works") {
      await arrives();
      expectWorking();
    }
    await act(async () => answer.release(busy()));
    if (when === "after it failed") await arrives();
    await settle();

    expectFailed(busyWords);
    expect(document.body.innerHTML).not.toContain("made-up");
  });

  test("a request that then needs confirming is refused, and opens nothing", async () => {
    const save = held<Response>();
    stubServer({
      signOut: () => new Promise(() => undefined),
      other: (path) => (path === "/api/protected" ? save.promise : undefined),
    });
    await open("/h/maple");
    const saving = api.send("POST", "/api/protected", { value: 1 });
    saving.catch(() => undefined);
    await signOut();

    await act(async () =>
      save.release(
        Response.json({ error: { code: "confirm_required", message: "x" } }, { status: 403 }),
      ),
    );

    expectWorking();
    await expect(saving).rejects.toMatchObject({ code: "confirm_required" });
  });

  test.each([
    ["/me/security", "/sign-in?next=%2Fme%2Fsecurity"],
    ["/reset/made-up", "/reset/made-up"], // public, so it opens without signing in
  ])("browser Back to %s doesn't take the card away or move the cursor", async (path, next) => {
    const loaded: string[] = [];
    vi.spyOn(pageNavigation, "assign").mockImplementation((to) => void loaded.push(to));
    // How it opens the address that's open already.
    vi.spyOn(pageNavigation, "reload").mockImplementation(
      () => void loaded.push(window.location.pathname),
    );
    const answers = [held<Response>(), held<Response>()];
    let sent = 0;
    stubServer({ signOut: () => answers[sent++].promise });
    visits(path, "/h/maple/settings", "/h/maple");
    render(<App />);
    await drawn();
    await signOut();

    await goBack();
    expect(window.location.pathname).toBe("/h/maple/settings");
    expectWorking();
    await act(async () => answers[0].release(busy()));
    const again = screen.getByRole("button", { name: "Try again" });
    again.focus();
    await goBack();
    expect(window.location.pathname).toBe(path);
    expectFailed(busyWords);
    expect(document.activeElement).toBe(again);

    press("Try again");
    expectWorking();
    await act(async () => answers[1].release(signedOut()));
    expect(loaded).toEqual([next]);
  });

  const fromAnotherTab = (change: StorageEventInit = {}) =>
    act(() => {
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: authChangeStorageKey,
          newValue: "another-tab",
          storageArea: localStorage,
          ...change,
        }),
      );
    });

  // Trying again could sign out someone who has signed in since.
  function expectChanged() {
    expectCard("You may still be signed in", ["Back to Duckets"]);
    expect(screen.getByText("Sign-out didn't finish.")).not.toBeNull();
    expect(screen.getByRole("alert").textContent).toBe("The sign-in changed in another tab.");
  }

  test("after a failure, a sign-in change in another tab takes Try again away, once", async () => {
    const reload = vi.spyOn(pageNavigation, "reload").mockImplementation(() => undefined);
    const { signOuts } = stubServer({ signOut: busy });
    await open("/h/maple");
    await signOut();
    expectFailed(busyWords);
    const back = () => screen.getByRole("button", { name: "Back to Duckets" });
    back().focus();

    fromAnotherTab();
    expectChanged();
    expect(document.activeElement).toBe(heading());

    const drawn = heading();
    back().focus();
    fromAnotherTab({ newValue: "another-tab-again" });
    expectChanged();
    expect(heading()).toBe(drawn);
    expect(document.activeElement).toBe(back());
    expect(reload).not.toHaveBeenCalled();

    press("Back to Duckets");
    expect(reload).toHaveBeenCalledTimes(1);
    expect(document.body.textContent).toBe("");
    expect(signOuts()).toBe(1);
  });

  test.each(["is refused", "gets no answer"])(
    "a sign-in change in another tab while it works shows only once it %s",
    async (how) => {
      const reload = vi.spyOn(pageNavigation, "reload").mockImplementation(() => undefined);
      const answer = held<Response>();
      const { signOuts } = stubServer({ signOut: () => answer.promise });
      await open("/h/maple");
      vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
      press("Alex: your menu");
      press("Sign out");
      const drawn = heading();
      drawn.blur();

      fromAnotherTab();
      fromAnotherTab({ newValue: "another-tab-again" });
      expectWorking();
      expect(heading()).toBe(drawn);
      expect(document.activeElement).toBe(document.body);

      if (how === "is refused") await act(async () => answer.release(busy()));
      else act(() => void vi.advanceTimersByTime(15_000));
      expectChanged();
      expect(document.activeElement).toBe(heading());

      // A refusal that comes after the 15 seconds says nothing new.
      const back = screen.getByRole("button", { name: "Back to Duckets" });
      back.focus();
      await act(async () => answer.release(busy()));
      expectChanged();
      expect(document.activeElement).toBe(back);
      expect(reload).not.toHaveBeenCalled();
      expect(signOuts()).toBe(1);
    },
  );

  test.each(["in time", "late"])(
    "after a sign-in change in another tab, a sign-out that works %s goes to sign-in",
    async (when) => {
      const reload = vi.spyOn(pageNavigation, "reload").mockImplementation(() => undefined);
      const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
      const answer = held<Response>();
      stubServer({ signOut: () => answer.promise });
      await open("/h/maple");
      vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
      press("Alex: your menu");
      press("Sign out");
      fromAnotherTab();
      if (when === "late") {
        act(() => void vi.advanceTimersByTime(15_000));
        expectChanged();
      }

      await act(async () => answer.release(signedOut()));

      expect(assign.mock.calls).toEqual([["/sign-in?next=%2Fh%2Fmaple"]]);
      expect(reload).not.toHaveBeenCalled();
      expect(document.body.textContent).toBe("");
    },
  );

  test.each(["while it works", "after it failed"])(
    "%s, another key, a removed value and another storage area change nothing",
    async (when) => {
      const answer = held<Response>();
      stubServer({ signOut: () => answer.promise });
      await open("/h/maple");
      await signOut();
      const others = () => {
        fromAnotherTab({ key: "duckets.menu" });
        fromAnotherTab({ newValue: null });
        fromAnotherTab({ storageArea: sessionStorage });
      };

      if (when === "while it works") others();
      await act(async () => answer.release(busy()));
      if (when === "after it failed") others();

      expectFailed(busyWords);
    },
  );

  test("a card the browser kept is loaded afresh when they come back to it", async () => {
    const reload = vi.spyOn(pageNavigation, "reload").mockImplementation(() => undefined);
    stubServer({ signOut: busy });
    await open("/h/maple");
    await signOut();

    const shown = Object.assign(new Event("pageshow"), { persisted: true });
    act(() => void window.dispatchEvent(shown));

    expect(reload).toHaveBeenCalledTimes(1);
  });
});
