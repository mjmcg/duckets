import { cleanup, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import { resetPageNavigationForTests } from "../api/client";
import { cedar, maple, open, serve } from "../pages/settings/testing";

const two = [maple, cedar];
const person = () => screen.getByRole("button", { name: /your menu$/ });
const list = () => screen.queryByRole("group", { name: "Household" });
const rows = () => within(list()!).getAllByRole("link");
const marked = () => rows().map((row) => row.getAttribute("aria-current"));
const ticked = () => rows().map((row) => row.querySelector("svg") !== null);
const said = () => document.querySelector("[aria-live=polite]")?.textContent;
const at = () => window.location.pathname;

beforeEach(() => {
  localStorage.clear();
  window.innerWidth = 1024;
});

afterEach(() => {
  cleanup();
  resetPageNavigationForTests();
  vi.unstubAllGlobals();
});

describe("under the person's name", () => {
  test("with one household, nothing is added", async () => {
    serve();
    await open("/h/maple");

    expect(person().getAttribute("aria-label")).toBe("Alex: your menu");
    expect(person().title).toBe("Alex");
    expect(person().textContent).not.toContain("Maple Street");
    await userEvent.click(person());
    expect(list()).toBeNull();
    expect(screen.queryByRole("link", { name: "Maple Street" })).toBeNull();
  });

  test("with two, the open one is named, and the popup lists both", async () => {
    serve({ households: two });
    await open("/h/maple");

    await waitFor(() =>
      expect(person().getAttribute("aria-label")).toBe("Alex, in Maple Street: your menu"),
    );
    expect(person().title).toBe("Alex, Maple Street");
    expect(within(person()).getByText("Maple Street")).not.toBeNull();
    await userEvent.click(person());
    expect(rows().map((row) => row.textContent)).toEqual(["Maple Street", "Cedar Lane"]);
    expect(marked()).toEqual(["true", null]);
    expect(ticked()).toEqual([true, false]);
  });

  test("lists all of twelve", async () => {
    const twelve = Array.from({ length: 12 }, (_, i) => ({ ...cedar, id: `h${i}` }));
    serve({ households: twelve });
    await open("/h/h0");

    await userEvent.click(person());

    await waitFor(() => expect(rows()).toHaveLength(12));
  });

  test("gives all of a name of 100 characters to a screen reader and the tooltip", async () => {
    const name = "Maple Street ".repeat(8).slice(0, 99) + "s";
    serve({ households: [{ ...maple, name }, cedar] });
    await open("/h/maple");

    await waitFor(() =>
      expect(person().getAttribute("aria-label")).toBe(`Alex, in ${name}: your menu`),
    );
    expect(person().title).toBe(`Alex, ${name}`);
  });

  test("is only in the tooltip with the menu folded to icons", async () => {
    window.innerWidth = 900;
    serve({ households: two });
    await open("/h/maple");

    await waitFor(() => expect(person().title).toBe("Alex, Maple Street"));
    expect(person().textContent).not.toContain("Maple Street");
  });

  test("isn't named on a page outside any household, where the popup still lists them", async () => {
    serve({ households: two });
    await open("/settings/appearance");

    await userEvent.click(person());
    await waitFor(() => expect(list()).not.toBeNull());
    expect(marked()).toEqual([null, null]);
    expect(person().getAttribute("aria-label")).toBe("Alex: your menu");

    await userEvent.click(within(list()!).getByRole("link", { name: "Cedar Lane" }));
    expect(at()).toBe("/h/cedar");
  });
});

describe("switching from the name", () => {
  test("starts the page at its top", async () => {
    serve({ households: two });
    await open("/h/maple/settings/appearance");
    document.documentElement.scrollTop = 500;

    await userEvent.click(person());
    await userEvent.click(within(list()!).getByRole("link", { name: "Cedar Lane" }));

    expect(document.documentElement.scrollTop).toBe(0);
  });

  test("leaves the page where it is for the open one", async () => {
    serve({ households: two });
    await open("/h/maple/settings/appearance");
    document.documentElement.scrollTop = 500;

    await userEvent.click(person());
    await userEvent.click(within(list()!).getByRole("link", { name: "Maple Street" }));

    expect(document.documentElement.scrollTop).toBe(500);
  });

  test("keeps the page, and the cursor on the name", async () => {
    serve({ households: two });
    await open("/h/maple/settings/appearance");

    await userEvent.click(person());
    await userEvent.click(within(list()!).getByRole("link", { name: "Cedar Lane" }));

    expect(at()).toBe("/h/cedar/settings/appearance");
    expect(list()).toBeNull();
    expect(document.activeElement).toBe(person());
    expect(person().getAttribute("aria-label")).toBe("Alex, in Cedar Lane: your menu");
    expect(said()).toBe("Now showing Cedar Lane");
  });

  test("keeps the cursor on the name, not the Household page's switcher", async () => {
    serve({ households: two });
    await open("/h/maple/settings/household");

    await userEvent.click(person());
    await userEvent.click(within(list()!).getByRole("link", { name: "Cedar Lane" }));

    await screen.findByRole("button", { name: "Household: Cedar Lane. Switch household" });
    expect(document.activeElement).toBe(person());
  });

  test("works from the keyboard", async () => {
    serve({ households: two });
    await open("/h/maple");

    person().focus();
    await userEvent.keyboard("{Enter}");
    await userEvent.tab();
    await userEvent.tab();
    expect(document.activeElement).toBe(within(list()!).getByRole("link", { name: "Cedar Lane" }));
    await userEvent.keyboard("{Enter}");

    expect(at()).toBe("/h/cedar");
    expect(document.activeElement).toBe(person());
    expect(said()).toBe("Now showing Cedar Lane");
  });

  test("only closes the list for the open one", async () => {
    serve({ households: two });
    await open("/h/maple/settings/appearance?x=1");

    await userEvent.click(person());
    await userEvent.click(within(list()!).getByRole("link", { name: "Maple Street" }));

    expect(list()).toBeNull();
    expect(`${at()}${window.location.search}`).toBe("/h/maple/settings/appearance?x=1");
    expect(document.activeElement).toBe(person());
    expect(said()).toBe("");
  });

  test("on a phone, closes the menu and puts the cursor on its button", async () => {
    window.innerWidth = 390;
    serve({ households: two });
    await open("/h/maple");

    await userEvent.click(screen.getByRole("button", { name: "Open menu" }));
    await userEvent.click(person());
    await userEvent.click(within(list()!).getByRole("link", { name: "Cedar Lane" }));

    expect(at()).toBe("/h/cedar");
    expect(screen.queryByRole("dialog", { name: "Menu" })).toBeNull();
    expect(document.activeElement).toBe(screen.getByRole("button", { name: "Open menu" }));
    expect(said()).toBe("Now showing Cedar Lane");
  });
});

describe("one that can't be opened", () => {
  test("is listed with that under its name, in both switchers", async () => {
    serve({ households: [maple, { ...cedar, role: "admin", unavailable: true }] as never });
    await open("/h/maple/settings/household");

    const button = await screen.findByRole("button", {
      name: "Household: Maple Street. Switch household",
    });
    await userEvent.click(button);
    const inPage = within(screen.getByRole("group", { name: "Households" })).getAllByRole("link");
    expect(inPage.map((row) => row.textContent)).toEqual([
      "Maple Street",
      "Cedar Lane Can't be opened",
    ]);
    await userEvent.click(person());
    expect(rows().map((row) => row.textContent)).toEqual([
      "Maple Street",
      "Cedar Lane Can't be opened",
    ]);
  });
});
