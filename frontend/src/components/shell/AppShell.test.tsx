import { QueryClient } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import { App } from "../../App";
import { api, pageNavigation } from "../../api/client";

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

function visits(...paths: string[]) {
  window.history.replaceState({}, "", paths[0]);
  for (const path of paths.slice(1)) window.history.pushState({}, "", path);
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

    expect(await screen.findByRole("heading", { name: "My security" })).not.toBeNull();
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
    expect(sliding()!.contains(document.activeElement)).toBe(true);
    await user.tab({ shift: true });
    expect(document.activeElement).toBe(person());
    await user.click(empty);
    await user.tab();
    expect(document.activeElement).toBe(menu().getByRole("link", { name: "Duckets, go to Home" }));
    await user.click(empty);
    await user.keyboard("{Escape}");

    expectClosed();
  });

  test("moves only for a tap", async () => {
    const user = userEvent.setup();
    const answers = [busy()];
    stubServer({ signOut: () => answers.pop()! });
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
    expect(moves()).toBe(true);
    await user.click(person());
    await user.click(screen.getByRole("button", { name: "Sign out" }));
    await waitFor(() => expect(sliding()).toBeNull());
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
      await waitFor(() => expect(window.location.pathname).toBe("/h/maple"));
      expect(title()).toBe("Home");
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

  test("closes when Duckets Admin is chosen", async () => {
    stubServer();
    await open("/me/security");
    await userEvent.click(person());
    await userEvent.click(screen.getByRole("link", { name: "Duckets Admin" }));

    expect(window.location.pathname).toBe("/admin/users");
    expect(personMenu()).toBeNull();
  });
});

describe("signing out", () => {
  const failure =
    "Sign-out didn't finish, so you may still be signed in. Duckets is busy. Try again later.";
  const scrolled = vi.fn();

  beforeEach(() => {
    // jsdom has none.
    Element.prototype.scrollIntoView = function (this: Element) {
      scrolled(this.textContent);
    };
    scrolled.mockClear();
  });
  afterEach(() => {
    delete (Element.prototype as Partial<Element>).scrollIntoView;
  });

  async function signOut() {
    if (!personMenu()) await userEvent.click(person());
    await userEvent.click(screen.getByRole("button", { name: "Sign out" }));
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

  test("comes back to the page the person had gone to", async () => {
    const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
    const answer = held<Response>();
    stubServer({ signOut: () => answer.promise });
    await open("/h/maple");
    await signOut();
    await userEvent.click(bar().getByRole("link", { name: "Settings" }));

    answer.release(new Response(null, { status: 204 }));

    await waitFor(() =>
      expect(assign).toHaveBeenCalledWith("/sign-in?next=%2Fh%2Fmaple%2Fsettings"),
    );
  });

  test("keeps the menu open and sends one request while it works", async () => {
    const user = userEvent.setup();
    const answer = held<Response>();
    const { signOuts } = stubServer({ signOut: () => answer.promise });
    await open("/h/maple");
    await signOut();

    const working = screen.getByRole("button", { name: "Signing out…" });
    expect(document.activeElement).toBe(working);
    await user.click(working);
    await user.keyboard("{Enter}");
    await user.keyboard("{Escape}");
    await user.click(document.body);
    await user.tab();
    await user.click(menuButton());

    expect(personMenu()).not.toBeNull();
    expect(screen.getByRole("button", { name: "Signing out…" })).toBe(working);
    expect(signOuts()).toBe(1);
    await act(async () => answer.release(busy()));
  });

  test("failing closes the menu and says so at the top, in Duckets' own words", async () => {
    stubServer({ signOut: busy });
    await open("/h/maple");

    await signOut();

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toBe(failure);
    expect(personMenu()).toBeNull();
    expect(document.activeElement).toBe(person());
    expect(scrolled.mock.calls).toEqual([[failure]]);
    expect(window.location.pathname).toBe("/h/maple");
    // Between the menu and the top bar: beside the person's button, not above it.
    const position = (element: Element) => alert.compareDocumentPosition(element);
    expect(position(screen.getByRole("navigation"))).toBe(Node.DOCUMENT_POSITION_PRECEDING);
    expect(position(screen.getByRole("banner"))).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
  });

  test("on a phone, the failure stays in reach behind the menu", async () => {
    stubServer({ signOut: busy });
    await open("/h/maple", 375);
    await userEvent.click(menuButton());
    await signOut();
    const alert = await screen.findByRole("alert");

    await userEvent.click(menuButton());

    expect(screen.getByRole("banner", { hidden: true }).closest("[inert]")).not.toBeNull();
    expect(alert.isConnected).toBe(true);
    expect(alert.closest("[inert]")).toBeNull();
  });

  test("failing after going to a page without the frame is still seen", async () => {
    const answer = held<Response>();
    stubServer({ signOut: () => answer.promise });
    visits("/reset/made-up", "/h/maple");
    render(<App />);
    await drawn();
    await signOut();
    await goBack();
    expect(await screen.findByRole("heading", { name: "Reset sign-in" })).not.toBeNull();

    await act(async () => answer.release(busy()));

    expect(screen.getAllByText(failure)).toHaveLength(1);
    expect(scrolled.mock.calls).toEqual([[failure]]);
  });

  test("the page's own button and the menu's are one sign-out", async () => {
    const user = userEvent.setup();
    const answer = held<Response>();
    const { signOuts } = stubServer({
      isAdmin: false,
      households: [],
      signOut: () => answer.promise,
    });
    await open("/");
    const page = within(screen.getByRole("main"));
    await user.click(page.getByRole("button", { name: "Sign out" }));

    // The menu opens only for the person, and then stays.
    const working = page.getByRole("button", { name: "Signing out…" });
    expect(document.activeElement).toBe(working);
    expect(personMenu()).toBeNull();
    await user.click(person());
    const mine = within(personMenu()!).getByRole("button", { name: "Signing out…" });
    await user.click(mine);
    await user.click(working);
    await user.click(person());
    expect(personMenu()).not.toBeNull();
    expect(signOuts()).toBe(1);

    await act(async () => answer.release(busy()));

    expect(screen.getByRole("alert").textContent).toBe(failure);
    expect(page.queryByRole("alert")).toBeNull();
    expect(page.getByRole("button", { name: "Sign out" })).not.toBeNull();
    expect(personMenu()).toBeNull();
  });

  test("choosing Duckets Admin doesn't close the menu while it works", async () => {
    const answer = held<Response>();
    stubServer({ signOut: () => answer.promise });
    await open("/h/maple");
    await signOut();

    await userEvent.click(screen.getByRole("link", { name: "Duckets Admin" }));

    expect(window.location.pathname).toBe("/admin/users");
    expect(personMenu()).not.toBeNull();
    await act(async () => answer.release(busy()));
    expect(personMenu()).toBeNull();
  });

  test("doesn't take the cursor back from someone who has moved on", async () => {
    const answer = held<Response>();
    stubServer({ signOut: () => answer.promise });
    await open("/h/maple");
    await signOut();
    const gear = bar().getByRole("link", { name: "Settings" });
    gear.focus();

    await act(async () => answer.release(busy()));

    expect(screen.getByRole("alert").textContent).toBe(failure);
    expect(personMenu()).toBeNull();
    expect(document.activeElement).toBe(gear);
  });

  test("failing after going to another household is still seen", async () => {
    const answer = held<Response>();
    const { signOuts } = stubServer({
      households: [maple, cedar],
      signOut: () => answer.promise,
    });
    await open("/h/maple/settings");
    await signOut();
    await userEvent.click(screen.getByRole("button", { name: /^Household/ }));
    await userEvent.click(screen.getByRole("link", { name: "Cedar Lane" }));
    expect(window.location.pathname).toBe("/h/cedar/settings");

    // It still knows it's working, and sends no second request.
    await userEvent.click(screen.getByRole("button", { name: "Signing out…" }));
    expect(signOuts()).toBe(1);
    await act(async () => answer.release(busy()));

    expect(screen.getByRole("alert").textContent).toBe(failure);
    expect(personMenu()).toBeNull();
    expect(window.location.pathname).toBe("/h/cedar/settings");
  });

  test("failing after going to /me/security is still seen", async () => {
    const answer = held<Response>();
    stubServer({ signOut: () => answer.promise });
    window.history.replaceState({}, "", "/me/security");
    window.history.pushState({}, "", "/h/maple");
    render(<App />);
    await drawn();
    await signOut();
    await goBack();
    expect(await screen.findByRole("heading", { name: "My security" })).not.toBeNull();

    await act(async () => answer.release(busy()));

    expect(screen.getByRole("alert").textContent).toBe(failure);
    expect(personMenu()).toBeNull();
  });

  test("a failure is read out once, and stays until they try again", async () => {
    const answers = [busy(), held<Response>(), busy()] as const;
    let sent = 0;
    stubServer({
      signOut: () => {
        sent += 1;
        return sent === 1 ? answers[0] : answers[1].promise;
      },
    });
    await open("/h/maple");
    await signOut();
    const alert = await screen.findByRole("alert");
    await userEvent.click(menuButton());
    await userEvent.click(person());
    expect(screen.getAllByRole("alert")).toEqual([alert]);

    await signOut();
    expect(screen.queryByRole("alert")).toBeNull();
    await act(async () => answers[1].release(answers[2]));
    expect(screen.getByRole("alert").textContent).toBe(failure);
    expect(personMenu()).toBeNull();
  });

  test("a failure goes when they go to another page", async () => {
    stubServer({ signOut: busy });
    await open("/h/maple");
    await signOut();
    await screen.findByRole("alert");

    await userEvent.click(bar().getByRole("link", { name: "Settings" }));

    expect(window.location.pathname).toBe("/h/maple/settings");
    expect(screen.queryByRole("alert")).toBeNull();
  });

  test("a page that only passes them on doesn't take the failure away", async () => {
    const list = held<Response>();
    const answer = held<Response>();
    stubServer({ list: () => list.promise, signOut: () => answer.promise });
    await open("/me/security");
    await signOut();
    await userEvent.click(menu().getByRole("link", { name: "Home" }));
    expect(window.location.pathname).toBe("/");
    await act(async () => answer.release(busy()));
    const alert = screen.getByRole("alert");

    list.release(Response.json({ households: [maple] }));

    await waitFor(() => expect(window.location.pathname).toBe("/h/maple"));
    await drawn();
    expect(screen.getByRole("alert")).toBe(alert);
  });

  test("on a phone, the menu stays while it works, then closes on a failure", async () => {
    const user = userEvent.setup();
    const answer = held<Response>();
    stubServer({ signOut: () => answer.promise });
    await open("/h/maple", 375);
    await user.click(menuButton());
    await signOut();

    await user.keyboard("{Escape}");
    await user.click(screen.getByTestId("menu-backdrop"));
    await user.click(screen.getByRole("link", { name: "Duckets Admin" }));
    expect(window.location.pathname).toBe("/admin/users");
    expect(screen.getByRole("dialog", { name: "Menu" })).not.toBeNull();
    expect(screen.getByRole("button", { name: "Signing out…" })).not.toBeNull();

    await act(async () => answer.release(busy()));

    expect(screen.getByRole("alert").textContent).toBe(failure);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(document.activeElement).toBe(menuButton());
  });

  test("on a phone, so does a menu opened after the page's own button", async () => {
    const answer = held<Response>();
    stubServer({ isAdmin: false, households: [], signOut: () => answer.promise });
    await open("/", 375);
    await userEvent.click(
      within(screen.getByRole("main")).getByRole("button", { name: "Sign out" }),
    );
    await userEvent.click(menuButton());

    await userEvent.click(menu().getByRole("link", { name: "Duckets, go to Home" }));

    expect(screen.getByRole("dialog", { name: "Menu" })).not.toBeNull();
    await act(async () => answer.release(busy()));
    expect(screen.queryByRole("dialog")).toBeNull();
  });
});
