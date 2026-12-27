import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { cedar, held, maple, open, page, serve } from "./testing";

const HOUSEHOLD = "/h/maple/settings/household";
const body = () => document.querySelector<HTMLElement>("main [data-page-body]")!;
const newHousehold = () => page().queryByRole("button", { name: "New household" });
const switcher = () => page().queryByRole("button", { name: /Switch household$/ });

beforeEach(() => localStorage.clear());
afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

test.each([
  ["admin", "Who this household plans for. Who can sign in is in Users.", true],
  ["editor", "Who this household plans for. This isn't the list of who can sign in.", false],
  [
    "viewer",
    "Who this household plans for. This isn't the list of who can sign in. You can see this page but not change it.",
    false,
  ],
])("the heading says what the page is for, and what an %s can do", async (role, line, admin) => {
  serve({ role });
  await open(HOUSEHOLD);

  const heading = page().getByRole("heading", { level: 2, name: "Household" });
  expect(body().contains(heading)).toBe(true);
  expect(page().getByText(/^Who this household plans for\./).textContent).toBe(line);
  expect(newHousehold() !== null).toBe(admin);
  if (admin) {
    const links = page().getAllByRole("link", { name: "Users" });
    expect(links.map((link) => link.getAttribute("href"))).toEqual([
      "/h/maple/settings/people",
      "/h/maple/settings/people",
    ]);
  }
  expect(switcher()).toBeNull(); // one household
});

test("the household button comes after the heading, then New household", async () => {
  serve({ households: [maple, cedar] });
  await open(HOUSEHOLD);

  const order = [
    page().getByRole("heading", { level: 2, name: "Household" }),
    switcher()!,
    newHousehold()!,
  ];
  for (const [i, element] of order.slice(1).entries()) {
    expect(order[i].compareDocumentPosition(element)).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
  }
});

test("switching from a household where they're an Admin to one where they're a Viewer takes the buttons at once", async () => {
  const user = userEvent.setup();
  serve({ households: [maple, cedar] });
  await open(HOUSEHOLD);
  await user.click(switcher()!);
  await user.click(page().getByRole("link", { name: "Cedar Lane" }));

  // Nothing waited for: with the first drawing of the other household.
  expect(window.location.pathname).toBe("/h/cedar/settings/household");
  expect(newHousehold()).toBeNull();
  expect(page().queryByRole("button", { name: /^(Add|Edit)/ })).toBeNull();
  expect(page().queryByRole("link", { name: "Users" })).toBeNull();
  expect(document.activeElement).toBe(switcher());
});

test("after a switch, nothing of the household before shows: not its members, nor who was removed", async () => {
  const user = userEvent.setup();
  const person = { birth_date: "1994-06-12", planned_retirement: null, is_dependent: false };
  const slow = held();
  serve({
    households: [maple, cedar],
    people: [
      { id: 1, name: "Alex", ...person },
      { id: 2, name: "Sam", ...person },
    ],
    answer: (_, path) => (path === "/api/households/cedar/people" ? slow.answer : undefined),
  });
  await open(HOUSEHOLD);
  await user.click(page().getByRole("button", { name: "Edit Alex" }));
  await user.click(screen.getByRole("button", { name: "Remove" }));
  const question = within(screen.getByRole("dialog", { name: "Remove Alex?" }));
  await user.click(question.getByRole("button", { name: "Remove" }));
  await page().findByText("Removed Alex.");
  await user.click(switcher()!);
  await user.click(page().getByRole("link", { name: "Cedar Lane" }));

  expect(page().queryByText(/Alex|Sam/)).toBeNull();
  slow.release(Response.json({ people: [{ id: 1, name: "Robin", ...person }] }));
  expect(await page().findByText("Robin")).not.toBeNull();
  expect(page().queryByText(/Alex|Sam/)).toBeNull();
});

test("New household opens Create a household, and Cancel comes back", async () => {
  const user = userEvent.setup();
  serve();
  await open(HOUSEHOLD);
  await user.click(newHousehold()!);

  expect(window.location.pathname).toBe("/h/maple/settings/household/new");
  const heading = page().getByRole("heading", { level: 2, name: "Create a household" });
  expect(document.activeElement).toBe(heading);
  expect(
    page().getByText("Each household keeps its own accounts, members and settings."),
  ).not.toBeNull();
  expect(page().getByText("Everyone in the household sees it.")).not.toBeNull();

  await user.click(page().getByRole("link", { name: "Cancel" }));
  expect(window.location.pathname).toBe(HOUSEHOLD);
  expect(document.activeElement).toBe(page().getByRole("heading", { name: "Household" }));
});

test.each([
  ["editor", `${HOUSEHOLD}/new`],
  ["viewer", `${HOUSEHOLD}/new`],
  ["editor", "/households/new"],
  ["viewer", "/households/new"],
])("an %s who opens %s reads that only an Admin can, and gets no form", async (role, path) => {
  const { sent } = serve({ role });
  await open(path);
  expect(page().getByRole("heading", { name: "Create a household" })).not.toBeNull();
  expect(page().getByText("Only an Admin can create a household.")).not.toBeNull();
  expect(page().queryByRole("textbox")).toBeNull();
  expect(page().queryByRole("button", { name: "Create household" })).toBeNull();
  expect(sent).toEqual([]);
});

test("an Admin gets the form with no household open", async () => {
  serve();
  await open("/households/new");
  expect(page().getByRole("textbox", { name: "Name" })).not.toBeNull();
  expect(page().queryByText("Only an Admin can create a household.")).toBeNull();
});

test("creating one opens its Household page, with the cursor on the heading", async () => {
  const user = userEvent.setup();
  const id = "00000000000000aa";
  const households = [{ ...maple }];
  serve({
    households,
    answer: (method, path, body) => {
      if (method !== "POST" || path !== "/api/households") return undefined;
      households.push({ id, name: String(body.name), role: "admin" });
      return Response.json({ id }, { status: 201 });
    },
  });
  await open(`${HOUSEHOLD}/new`);
  await user.type(page().getByLabelText("Name"), "<b>Elm</b> Road");
  await user.click(page().getByRole("button", { name: "Create household" }));

  await waitFor(() => expect(window.location.pathname).toBe(`/h/${id}/settings/household`));
  const heading = await page().findByRole("heading", { level: 2, name: "Household" });
  await waitFor(() => expect(document.activeElement).toBe(heading));
  expect(switcher()?.textContent).toBe("<b>Elm</b> Road");
});
