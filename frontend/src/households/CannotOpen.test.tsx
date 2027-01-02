import { QueryClient } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createElement } from "react";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import { resetPageNavigationForTests } from "../api/client";
import { App } from "../App";
import { cedar, maple, open, page, refused, serve, settle } from "../pages/settings/testing";

const shut = { ...maple, unavailable: true };
const other = { ...cedar, role: "admin" };
const admins = "Duckets can't open Maple Street";
const anyones = "Your household can't be opened right now";
const why = "Its data may be damaged, or its file may be missing.";
const still = "It still can't be opened.";

// The list as the test last set it, and how often it was asked for.
function listing(households: object[], unavailable?: true) {
  const list = { households, unavailable, asked: 0 };
  return {
    list,
    answer: (_method: string, path: string) => {
      if (path === "/api/admin/users") return Response.json({ users: [] });
      if (path.endsWith("/security-log")) return Response.json({ events: [], next: null });
      if (path !== "/api/households") return undefined;
      list.asked += 1;
      const { households, unavailable } = list;
      return Response.json(unavailable ? { households, unavailable } : { households });
    },
  };
}

// An Admin, with this list.
function forAdmin(...households: object[]) {
  const { list, answer } = listing(households);
  serve({ households: [shut], answer });
  return list;
}

// Anyone else isn't told which household it is: it's left out, and the list says there's one.
function forEditor(...households: object[]) {
  const { list, answer } = listing(households, true);
  serve({ role: "editor", households: [{ ...cedar, role: "editor" }], answer });
  return list;
}

const card = (name: string) => screen.findByRole("heading", { name });
const text = () => screen.getByRole("main").textContent;
const button = (name: string) => page().getByRole("button", { name });
const pageButtons = () => page().queryAllByRole("button").map((each) => each.textContent);
const person = () => screen.getByRole("button", { name: /your menu$/ });
const at = () => window.location.pathname;
const remember = (id: string) => localStorage.setItem("duckets.lastHousehold", id);

beforeEach(() => {
  localStorage.clear();
  window.innerWidth = 1024;
});

afterEach(() => {
  cleanup();
  resetPageNavigationForTests();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("for an Admin", () => {
  test("says what to do, with one household", async () => {
    forAdmin(shut);
    await open("/h/maple");

    await card(admins);
    expect(text()).toContain(why);
    expect(text()).not.toContain("Your other households");
    expect(page().getAllByRole("listitem").map((item) => item.textContent)).toEqual([
      "Restart Duckets, then try again.",
      "If that doesn't help, restore it from a backup. It goes back to how it was that day.",
    ]);
    expect(pageButtons()).toEqual(["Try again", "Open Backup"]);
    expect(text()).not.toContain("Delete this household");
  });

  test("with two, says the others aren't affected, and switches", async () => {
    forAdmin(shut, other);
    await open("/h/maple");

    await card(admins);
    expect(text()).toContain(`${why} Your other households aren't affected.`);
    expect(pageButtons()).toEqual(["Try again", "Open Backup", "Switch household"]);

    await userEvent.click(button("Switch household"));
    const rows = within(page().getByRole("group", { name: "Households" })).getAllByRole("link");
    expect(rows.map((row) => row.textContent)).toEqual([
      "Maple Street Can't be opened",
      "Cedar Lane",
    ]);
    await userEvent.click(rows[1]);

    expect(at()).toBe("/h/cedar");
    expect(screen.queryByRole("heading", { name: admins })).toBeNull();
    expect(document.activeElement).toBe(person());
    expect(document.querySelector("[aria-live=polite]")!.textContent).toBe(
      "Now showing Cedar Lane",
    );
  });

  test("switching from the card on a phone puts the cursor on the menu button", async () => {
    window.innerWidth = 390;
    forAdmin(shut, other);
    await open("/h/maple");

    await userEvent.click(button("Switch household"));
    await userEvent.click(page().getByRole("link", { name: "Cedar Lane" }));

    expect(at()).toBe("/h/cedar");
    expect(document.activeElement).toBe(screen.getByRole("button", { name: "Open menu" }));
  });

  test("the open one in Switch household only closes the list", async () => {
    forAdmin(shut, other);
    await open("/h/maple/imports");

    await userEvent.click(button("Switch household"));
    await userEvent.click(page().getByRole("link", { name: "Maple Street Can't be opened" }));

    expect(at()).toBe("/h/maple/imports");
    expect(page().queryByRole("group", { name: "Households" })).toBeNull();
    expect(document.activeElement).toBe(button("Switch household"));
  });

  test.each([
    "/h/maple/imports",
    "/h/maple/imports/check",
    "/h/maple/settings",
    "/h/maple/settings/household",
  ])("is what %s shows, and the address stays", async (address) => {
    forAdmin(shut);
    await open(address);

    await card(admins);
    expect(at()).toBe(address);
    expect(screen.queryByRole("navigation", { name: "Settings" })).toBeNull();
  });

  test("leaves the menu no pages, and the top bar no Imports or Sync", async () => {
    forAdmin(shut);
    await open("/h/maple");

    await card(admins);
    expect(screen.queryByRole("link", { name: "Home" })).toBeNull();
    const bar = within(screen.getByRole("banner"));
    expect(bar.queryByRole("link", { name: "Imports" })).toBeNull();
    expect(bar.queryByRole("button", { name: "Sync" })).toBeNull();
    expect(bar.getByRole("link", { name: "Settings" }).getAttribute("href")).toBe("/settings");
  });

  test("keeps the household's name under the person's, with two", async () => {
    forAdmin(shut, other);
    await open("/h/maple");

    await card(admins);
    expect(person().getAttribute("aria-label")).toBe("Alex, in Maple Street: your menu");
  });

  test("the gear and Settings reach every page that works without a household", async () => {
    forAdmin(shut);
    await open("/h/maple");
    await card(admins);

    await userEvent.click(screen.getByRole("link", { name: "Settings" }));
    const settings = within(screen.getByRole("navigation", { name: "Settings" }));
    expect(settings.getAllByRole("link").map((link) => link.getAttribute("href"))).toEqual([
      "/settings/appearance",
      "/me/security",
      "/admin/users",
      "/admin/log",
    ]);
    for (const [name, address] of [
      ["Security", "/me/security"],
      ["Users", "/admin/users"],
      ["Logs", "/admin/log"],
      ["Appearance", "/settings/appearance"],
    ]) {
      await userEvent.click(settings.getByRole("link", { name }));
      await settle();
      expect(at()).toBe(address);
      expect(screen.queryByRole("heading", { name: admins })).toBeNull();
    }
  });

  test("Open Backup goes to the Backup page outside any household", async () => {
    forAdmin(shut);
    await open("/h/maple");
    await card(admins);
    const went = vi.spyOn(window.history, "pushState");

    await userEvent.click(button("Open Backup"));

    expect(went.mock.calls.map(([, , address]) => address)).toEqual(["/admin/backup"]);
  });

  test("Try again asks for the list again, and says when it still can't be opened", async () => {
    const list = forAdmin(shut);
    await open("/h/maple");
    await card(admins);
    expect(text()).not.toContain(still);
    const before = list.asked;

    await userEvent.click(button("Try again"));
    await settle();

    expect(list.asked).toBe(before + 1);
    expect(page().getByRole("alert").textContent).toBe(still);
    expect(document.activeElement).toBe(button("Try again"));
  });

  test("shows the household once Try again finds it opens", async () => {
    const list = forAdmin(shut);
    await open("/h/maple/settings/appearance");
    await card(admins);
    list.households = [maple];

    await userEvent.click(button("Try again"));

    await screen.findByRole("heading", { name: "Appearance" });
    expect(screen.queryByRole("heading", { name: admins })).toBeNull();
    expect(at()).toBe("/h/maple/settings/appearance");
  });

  test("that it still can't be opened isn't said of another household", async () => {
    forAdmin(shut, { ...other, unavailable: true });
    await open("/h/maple");
    await userEvent.click(button("Try again"));
    await settle();
    expect(text()).toContain(still);

    await userEvent.click(button("Switch household"));
    await userEvent.click(page().getByRole("link", { name: "Cedar Lane Can't be opened" }));

    await card("Duckets can't open Cedar Lane");
    expect(text()).not.toContain(still);
  });
});

describe("for anyone else", () => {
  test("with none that opens, says so without naming it, and never offers to make one", async () => {
    const { answer } = listing([], true);
    serve({ role: "editor", households: [], answer });
    await open("/");

    await card(anyones);
    expect(text()).toContain(
      "Ask an Admin to look at it. Nothing you can do here will fix it or make it worse.",
    );
    expect(text()).not.toContain("You're not in a household yet");
    expect(text()).not.toContain("Maple Street");
    expect(pageButtons()).toEqual(["Try again"]);
    expect(at()).toBe("/");
  });

  test("Try again opens it once it can be", async () => {
    const list = forEditor();
    await open("/");
    await card(anyones);
    list.households = [{ ...cedar, role: "editor" }];
    list.unavailable = undefined;

    await userEvent.click(button("Try again"));

    await waitFor(() => expect(at()).toBe("/h/cedar"));
  });

  test("shows the same at the address of the one that can't be opened", async () => {
    forEditor();
    await open("/h/maple/imports");

    await card(anyones);
    expect(at()).toBe("/");
  });

  test.each(["/", "/h/maple"])(
    "with another that opens, that one opens from %s, and nothing is said",
    async (address) => {
      forEditor({ ...cedar, role: "editor" });
      remember("maple");
      await open(address);

      await waitFor(() => expect(at()).toBe("/h/cedar"));
      await settle();
      expect(screen.queryByRole("heading", { name: anyones })).toBeNull();
    },
  );
});

describe("/", () => {
  test("stays on the household used last when it can't be opened", async () => {
    forAdmin(shut, other);
    remember("maple");
    await open("/");

    await card(admins);
    expect(at()).toBe("/h/maple");
  });

  test("with none remembered, opens the first that can be", async () => {
    forAdmin(shut, other);
    await open("/");

    await waitFor(() => expect(at()).toBe("/h/cedar"));
  });

  test("shows the card when none can be, and never Create a household", async () => {
    forAdmin(shut);
    await open("/");

    await card(admins);
    expect(at()).toBe("/h/maple");
    expect(screen.queryByRole("heading", { name: "Create a household" })).toBeNull();
  });
});

describe("one that stops opening while it's in use", () => {
  function stops(list: { households: object[] }, marked: boolean) {
    const { answer } = listing([]);
    const seen = { asked: 0 };
    serve({
      answer: (method, path) => {
        if (path === "/api/households") {
          seen.asked += 1;
          return Response.json({ households: list.households });
        }
        if (path.startsWith("/api/households/maple/")) {
          if (marked) list.households = [shut];
          return refused(503, "household_unavailable", "made-up words");
        }
        return answer(method, path);
      },
    });
    return seen;
  }

  async function openOnce() {
    window.history.replaceState({}, "", "/h/maple");
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(createElement(App, { queryClient }));
    await screen.findByRole("main");
    await settle();
    await settle();
  }

  test("asks for the list again, and shows the card", async () => {
    stops({ households: [maple] }, true);
    await openOnce();

    await card(admins);
  });

  test("asks only once when the list still has it as fine", async () => {
    const seen = stops({ households: [maple] }, false);
    await openOnce();

    expect(seen.asked).toBe(2);
    expect(screen.queryByRole("heading", { name: admins })).toBeNull();
  });
});
