import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { pageNavigation } from "../../api/client";
import { held, open, page, refused, serve } from "./testing";

// Closing the window, or the tab, with something typed.

const HOUSEHOLD = "/h/maple/settings/household";
const alex = {
  id: 1,
  name: "Alex",
  birth_date: "1994-06-12",
  planned_retirement: null,
  is_dependent: false,
};
const northwind = { id: 11, name: "Northwind Labs", symbol: "ABC" };
const everyone = { people: [alex], employers: [northwind] };

const user = userEvent.setup();
const edits = () => screen.queryByRole("dialog", { name: /^(Edit|Add) / });
const asks = () => screen.queryByRole("dialog", { name: "Save your changes?" });
const field = (label: string) => within(edits()!).getByLabelText<HTMLInputElement>(label);
const type = (label: string, value: string) =>
  fireEvent.change(field(label), { target: { value } });
const answer = (name: string) => user.click(within(asks()!).getByRole("button", { name }));
const pageButton = (name: string) => page().getByRole("button", { name });
const focusedOn = (name: string) =>
  waitFor(() => expect(document.activeElement).toBe(pageButton(name)));
const pressClose = () => user.click(within(edits()!).getByRole("button", { name: "Close" }));
const pressEscape = () => user.keyboard("{Escape}");

async function openWindow(button = "Edit Alex") {
  await open(HOUSEHOLD);
  await user.click(pageButton(button));
}

// As the browser does: true when it would ask.
function closeTab() {
  const event = new Event("beforeunload", { cancelable: true });
  window.dispatchEvent(event);
  return event.defaultPrevented;
}

beforeEach(() => localStorage.clear());
afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

test.each([
  ["the X", pressClose],
  ["Escape", pressEscape],
])("%s with something typed asks, naming it, and Cancel goes back to typing", async (_, close) => {
  const { sent } = serve(everyone);
  await openWindow();
  type("Name", "Alexis");
  await close();

  expect(within(asks()!).getByText("You changed “Alex” and haven't saved it.")).not.toBeNull();
  const answers = within(asks()!).getAllByRole("button");
  expect(answers.map((each) => each.textContent)).toEqual(["Save", "Discard", "Cancel"]);
  expect(asks()!.contains(document.activeElement)).toBe(true);
  await answer("Cancel");
  expect(asks()).toBeNull();
  expect(field("Name").value).toBe("Alexis");
  expect(document.activeElement).toBe(field("Name"));
  expect(sent).toEqual([]);
});

test("Escape in the question means Cancel", async () => {
  serve(everyone);
  await openWindow();
  type("Name", "Alexis");
  await pressEscape();
  await pressEscape();
  expect(asks()).toBeNull();
  expect(field("Name").value).toBe("Alexis");
});

test("Discard closes both and sends nothing, and the cursor goes back to the pencil", async () => {
  const { sent } = serve(everyone);
  await openWindow();
  type("Name", "Alexis");
  await pressClose();
  await answer("Discard");
  expect(screen.queryByRole("dialog")).toBeNull();
  await focusedOn("Edit Alex");
  expect(sent).toEqual([]);
});

test("Save does what the window's Save does", async () => {
  const { sent } = serve(everyone);
  await openWindow();
  type("Name", "Alexis");
  await pressClose();
  await answer("Save");
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  await focusedOn("Edit Alexis");
  expect(sent).toHaveLength(1);
});

test("Save with a mistake goes back to the window, on the mistake", async () => {
  const { sent } = serve(everyone);
  await openWindow();
  type("Birth date", "1899-01-01");
  field("Name").focus();
  await pressClose();
  await answer("Save");
  expect(asks()).toBeNull();
  expect(within(edits()!).getByRole("alert").textContent).toBe("Check the year.");
  expect(document.activeElement).toBe(field("Birth date"));
  expect(sent).toEqual([]);
});

test("Save that fails goes back to the window, with the reason and what was typed", async () => {
  const slow = held();
  serve({ ...everyone, answer: (method) => (method === "PUT" ? slow.answer : undefined) });
  await openWindow();
  type("Name", "Alexis");
  await pressClose();
  await answer("Save");
  await pressClose(); // while it's saving
  expect(asks()).toBeNull();
  slow.release(refused(503, "household_busy", "The household is busy. Try again."));
  expect((await within(edits()!).findByRole("alert")).textContent).toBe(
    "The household is busy. Try again.",
  );
  expect(field("Name").value).toBe("Alexis");
});

test.each([
  ["Add a member", "Name", "You started adding a member and haven't saved it."],
  ["Add an employer", "Name", "You started adding an employer and haven't saved it."],
  ["Edit Northwind Labs", "Name", "You changed “Northwind Labs” and haven't saved it."],
])("%s: asks in its own words, and nothing typed asks nothing", async (button, label, words) => {
  serve(everyone);
  await openWindow(button);
  await pressClose();
  expect(screen.queryByRole("dialog")).toBeNull();
  await focusedOn(button);

  await user.click(pageButton(button));
  type(label, "M");
  await pressClose();
  expect(within(asks()!).getByText(words)).not.toBeNull();
});

test("a half-typed date asks, though no key was let go in it", async () => {
  serve(everyone);
  await openWindow();
  Object.defineProperty(field("Planned retirement (optional)"), "validity", {
    value: { badInput: true },
  });
  expect(closeTab()).toBe(true);
  await pressEscape();
  expect(asks()).not.toBeNull();
});

test("a name shows as typed in the question", async () => {
  serve({ people: [{ ...alex, name: "<b>Alex</b>" }] });
  await openWindow("Edit <b>Alex</b>");
  type("Name", "A");
  await pressClose();
  expect(within(asks()!).getByText("You changed “<b>Alex</b>” and haven't saved it.")).not.toBeNull();
});

test("a cursor put on a link behind the window, or in it, comes back to the question on top", async () => {
  serve(everyone);
  await openWindow();
  type("Name", "Alexis");
  const link = page().getByRole("link", { name: "Appearance" });
  link.focus();
  expect(edits()!.contains(document.activeElement)).toBe(true);
  await pressClose();
  link.focus();
  expect(asks()!.contains(document.activeElement)).toBe(true);
  field("Name").focus();
  expect(asks()!.contains(document.activeElement)).toBe(true);
});

// This one is last: once Duckets is leaving, it stays so.
test("the browser asks about closing the tab only with something typed, and not when Duckets is leaving", async () => {
  serve(everyone);
  await openWindow();
  expect(closeTab()).toBe(false);
  type("Name", "Alexis");
  expect(closeTab()).toBe(true);
  type("Name", "Alex");
  expect(closeTab()).toBe(false);
  type("Name", "Alexis");
  await pressClose();
  expect(closeTab()).toBe(true);
  await answer("Discard");
  expect(closeTab()).toBe(false);

  await user.click(pageButton("Edit Alex"));
  type("Name", "Alexis");
  pageNavigation.leave();
  expect(closeTab()).toBe(false);
});
