import { onlineManager } from "@tanstack/react-query";
import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import {
  cedar,
  held,
  lost,
  maple,
  NOT_YET,
  open,
  page,
  refused,
  type Row,
  serve,
  settle,
  waitTooLong,
} from "./testing";

const HOUSEHOLD = "/h/maple/settings/household";
const PEOPLE = "/api/households/maple/people";
const EMPLOYERS = "/api/households/maple/employers";

const alex = {
  id: 1,
  household_id: 1,
  name: "Alex",
  birth_date: "1994-06-12",
  planned_retirement: "2061-06-12",
  is_dependent: false,
};
const sam = {
  id: 2,
  household_id: 1,
  name: "Sam",
  birth_date: "1995-02-03",
  planned_retirement: null,
  is_dependent: false,
};
const emma = {
  id: 3,
  household_id: 1,
  name: "Emma",
  birth_date: "2021-09-18",
  planned_retirement: null,
  is_dependent: true,
};
const northwind = { id: 11, name: "Northwind Labs", security_id: 5, symbol: "ABC" };
const schools = { id: 12, name: "City Schools", security_id: null, symbol: null };
const everyone = { people: [alex, sam, emma], employers: [northwind, schools] };

const values = ({ id: _id, household_id: _household, security_id: _security, ...rest }: Row) => rest;

const card = (name: "Members" | "Employers") => within(page().getByRole("region", { name }));
const rows = (name: "Members" | "Employers") =>
  card(name)
    .queryAllByRole("listitem")
    .map((row) => row.textContent);
const pageButton = (name: string) => page().queryByRole("button", { name });
const dialog = () => screen.queryByRole("dialog");
const inside = () => within(screen.getByRole("dialog"));
const field = (label: string) => inside().getByLabelText<HTMLInputElement>(label);
const button = (name: string) => inside().queryByRole("button", { name });
const fill = (label: string, value: string) =>
  fireEvent.change(field(label), { target: { value } });
const alerts = () => inside().queryAllByRole("alert").map((alert) => alert.textContent);
const under = (label: string) => {
  const ids = field(label).getAttribute("aria-describedby")?.split(" ") ?? [];
  return ids
    .map((id) => document.getElementById(id))
    .find((words) => words?.getAttribute("role") === "alert")?.textContent;
};
const closed = () => waitFor(() => expect(dialog()).toBeNull());
const focusedOn = (name: string) =>
  waitFor(() => expect(document.activeElement).toBe(pageButton(name)));

const NAME = "Name";
const BORN = "Birth date";
const RETIRE = "Planned retirement (optional)";
const TICKER = "Stock ticker (optional)";
const LOST = "Duckets didn't answer, so this may not be saved.";

// jsdom never has a half-typed date. A browser says so only here: the value stays empty, and no
// change is sent.
function halfType(label: string) {
  const input = field(label);
  if (input.value) fireEvent.change(input, { target: { value: "" } });
  Object.defineProperty(input, "validity", { configurable: true, value: { badInput: true } });
  fireEvent.keyUp(input);
}

async function edit(name: string) {
  await userEvent.click(pageButton(`Edit ${name}`)!);
}

const asked = () => screen.queryByRole("dialog", { name: /^Remove / });
const answer = (name: string) =>
  userEvent.click(within(asked()!).getByRole("button", { name }));

async function remove() {
  await userEvent.click(button("Remove")!);
  await answer("Remove");
}

beforeEach(() => localStorage.clear());
afterEach(() => {
  onlineManager.setOnline(true);
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

test("lists the members and employers, with what's known of each", async () => {
  serve(everyone);
  await open(HOUSEHOLD);
  expect(rows("Members")).toEqual([
    "AlexAdult · Born Jun 12, 1994 · Plans to retire Jun 12, 2061",
    "SamAdult · Born Feb 3, 1995",
    "EmmaDependent · Born Sep 18, 2021",
  ]);
  expect(rows("Employers")).toEqual(["Northwind LabsTicker ABC", "City SchoolsNo ticker"]);
});

test.each([
  ["admin", true],
  ["editor", true],
  ["viewer", false],
])("an %s gets Add and the pencils: %s", async (role, can) => {
  serve({ role, ...everyone });
  await open(HOUSEHOLD);
  expect(rows("Members")).toHaveLength(3);
  const names = page()
    .queryAllByRole("button")
    .map((each) => each.getAttribute("aria-label") ?? "")
    .filter(Boolean);
  expect(names).toEqual(
    can
      ? [
          "Add a member",
          "Edit Alex",
          "Edit Sam",
          "Edit Emma",
          "Add an employer",
          "Edit Northwind Labs",
          "Edit City Schools",
        ]
      : [],
  );
});

test.each([
  [
    "editor",
    "Nobody yet. Add yourself first, then anyone else you plan for. Then you can say who owns each account.",
    "None yet. Add one if you have a workplace plan or company stock.",
  ],
  ["viewer", "Nobody yet.", "None yet."],
])("what an %s reads when there are none", async (role, nobody, none) => {
  serve({ role });
  await open(HOUSEHOLD);
  expect(card("Members").getByText(nobody)).not.toBeNull();
  expect(card("Employers").getByText(none)).not.toBeNull();
});

test("a list that can't be read says so, and never looks empty", async () => {
  let readable = false;
  serve({
    ...everyone,
    answer: (_method, path) =>
      path === PEOPLE && !readable ? refused(403, "household_unavailable", "text") : undefined,
  });
  await open(HOUSEHOLD);
  expect((await card("Members").findByRole("alert")).textContent).toBe(
    "Duckets can't read the members.",
  );
  expect(card("Members").queryByText(/Nobody yet/)).toBeNull();
  expect(pageButton("Add a member")).toBeNull();
  expect(rows("Employers")).toHaveLength(2);

  readable = true;
  await userEvent.click(card("Members").getByRole("button", { name: "Try again" }));
  await waitFor(() => expect(rows("Members")).toHaveLength(3));
});

test("a list that can't be read again says so above the rows it had, and can be tried again", async () => {
  let readable = true;
  const { store } = serve({
    ...everyone,
    answer: (method, path) =>
      method === "GET" && path === PEOPLE && !readable
        ? refused(403, "household_unavailable", "text")
        : undefined,
  });
  await open(HOUSEHOLD);
  expect(page().queryByRole("alert")).toBeNull();
  readable = false;
  store.lists.people.pop();
  act(() => void window.dispatchEvent(new Event("visibilitychange"))); // back to this tab

  const alert = await card("Members").findByRole("alert");
  expect(alert.textContent).toBe("Duckets can't read the members.");
  expect(rows("Members")).toHaveLength(3);
  expect(alert.compareDocumentPosition(card("Members").getAllByRole("listitem")[0])).toBe(
    Node.DOCUMENT_POSITION_FOLLOWING,
  );
  expect(card("Employers").queryByRole("alert")).toBeNull();

  readable = true;
  await userEvent.click(card("Members").getByRole("button", { name: "Try again" }));
  await waitFor(() => expect(rows("Members")).toHaveLength(2));
  expect(page().queryByRole("alert")).toBeNull();
});

test("a list that can't be read again because the device is offline says so too", async () => {
  serve(everyone);
  await open(HOUSEHOLD);
  act(() => {
    onlineManager.setOnline(false);
    window.dispatchEvent(new Event("visibilitychange"));
  });
  expect((await card("Members").findByRole("alert")).textContent).toBe(
    "Duckets can't read the members.",
  );
  expect(rows("Members")).toHaveLength(3);
  act(() => onlineManager.setOnline(true));
  await waitFor(() => expect(page().queryByRole("alert")).toBeNull());
});

test("adding a member sends what was typed, then shows the server's row with the cursor on it", async () => {
  const user = userEvent.setup();
  const { sent } = serve({
    answer: (method) =>
      method === "POST"
        ? Response.json({ ...alex, id: 9, name: "Alex from the server" }, { status: 201 })
        : undefined,
  });
  await open(HOUSEHOLD);
  await user.click(pageButton("Add a member")!);

  expect(screen.getByRole("dialog", { name: "Add member" })).not.toBeNull();
  expect(document.activeElement).toBe(field(NAME));
  expect(inside().getByText(/1 to 25 characters/)).not.toBeNull();
  await user.type(field(NAME), " Alex ");
  fill(BORN, "1994-06-12");
  fill(RETIRE, "2061-06-12");
  await user.click(button("Add member")!);

  await closed();
  expect(sent).toEqual([{ method: "POST", path: PEOPLE, body: values(alex) }]);
  await focusedOn("Edit Alex from the server");
  expect(rows("Members")).toHaveLength(1);
});

test("adding an employer sends its ticker, or none", async () => {
  const user = userEvent.setup();
  const { sent } = serve();
  await open(HOUSEHOLD);
  for (const [name, ticker] of [
    ["Northwind Labs", " abc "],
    ["City Schools", " "],
  ]) {
    await user.click(pageButton("Add an employer")!);
    expect(screen.getByRole("dialog", { name: "Add employer" })).not.toBeNull();
    expect(inside().getByText(/1 to 80 characters/)).not.toBeNull();
    expect(inside().getByText(/up to 12 characters/i)).not.toBeNull();
    fill(NAME, name);
    fill(TICKER, ticker);
    await user.click(button("Add employer")!);
    await closed();
    await focusedOn(`Edit ${name}`);
  }
  expect(sent.map(({ path, body }) => [path, body])).toEqual([
    [EMPLOYERS, { name: "Northwind Labs", symbol: "abc" }],
    [EMPLOYERS, { name: "City Schools", symbol: null }],
  ]);
  expect(rows("Employers")).toEqual(["Northwind LabsTicker ABC", "City SchoolsNo ticker"]);
});

test.each([
  ["Northwind Labs", NAME, "Northwind", { name: "Northwind" }, "NorthwindTicker ABC"],
  ["Northwind Labs", TICKER, " abc ", { name: "Northwind Labs" }, "Northwind LabsTicker ABC"],
  ["City Schools", NAME, "Schools", { name: "Schools" }, "SchoolsNo ticker"],
])("editing %s, %s to %o, doesn't send the ticker, which stays", async (name, label, value, body, shown) => {
  const { sent, store } = serve(everyone);
  await open(HOUSEHOLD);
  await edit(name);
  fill(label, value);
  await userEvent.click(button("Save")!);
  await closed();
  expect(sent.map((each) => each.body)).toEqual([body]);
  expect(rows("Employers")).toContain(shown);
  expect(store.lists.employers.map((row) => row.security_id)).toEqual([5, null]);
});

test("renaming an employer shows the ticker its stock has now, not the one the window opened with", async () => {
  let written = false;
  const { sent } = serve({
    ...everyone,
    answer: (method, path, body) => {
      if (method === "PUT") {
        written = true;
        return Response.json({ ...northwind, ...body, symbol: "NEW" });
      }
      // The list isn't read again, so only the save's answer can show it.
      return written && path === EMPLOYERS ? held().answer : undefined;
    },
  });
  await open(HOUSEHOLD);
  await edit("Northwind Labs");
  fill(NAME, "Northwind");
  await userEvent.click(button("Save")!);
  await closed();
  expect(sent.map((each) => each.body)).toEqual([{ name: "Northwind" }]);
  expect(rows("Employers")).toEqual(["NorthwindTicker NEW", "City SchoolsNo ticker"]);
});

// Duckets looks a ticker up in capitals. Two rare letters are the same in only one of the cases.
test.each([
  ["a long s, an S in capitals, isn't sent", "ASC", "a\u017Fc", {}],
  ["a Kelvin sign, not a K in capitals, is sent", "K", "\u212A", { symbol: "\u212A" }],
])("a ticker retyped with %s", async (_, symbol, typed, ticker) => {
  const { sent } = serve({ employers: [{ ...northwind, symbol }] });
  await open(HOUSEHOLD);
  await edit("Northwind Labs");
  fill(TICKER, typed);
  await userEvent.click(button("Save")!);
  await closed();
  expect(sent.map((each) => each.body)).toEqual([{ name: "Northwind Labs", ...ticker }]);
});

test.each([
  ["Northwind Labs", " xyz ", "xyz", "Northwind LabsTicker XYZ"],
  ["Northwind Labs", " ", null, "Northwind LabsNo ticker"],
  ["City Schools", "abc", "abc", "City SchoolsTicker ABC"],
])("editing %s, its ticker to %o, sends it", async (name, typed, symbol, shown) => {
  const { sent, store } = serve(everyone);
  await open(HOUSEHOLD);
  await edit(name);
  fill(TICKER, typed);
  await userEvent.click(button("Save")!);
  await closed();
  expect(sent.map((each) => each.body)).toEqual([{ name, symbol }]);
  expect(rows("Employers")).toContain(shown);
  // The made-up server links another stock, or none, as Duckets does.
  const stock = store.lists.employers.find((row) => row.name === name)!.security_id;
  expect(stock).toEqual(symbol === null ? null : expect.any(Number));
  expect(stock).not.toBe(northwind.security_id);
});

test("Save is off until something changes; then Discard is beside it and puts everything back", async () => {
  const user = userEvent.setup();
  const { sent } = serve(everyone);
  await open(HOUSEHOLD);
  await edit("Alex");
  const save = button("Save")!;
  expect(save.getAttribute("aria-disabled")).toBe("true");
  expect(save.hasAttribute("disabled")).toBe(false);
  expect(button("Discard")).toBeNull();
  await user.click(save);

  fill(NAME, "Alexis");
  await user.click(inside().getByRole("radio", { name: "Dependent" }));
  fill(BORN, "2000-01-01");
  expect(save.getAttribute("aria-disabled")).not.toBe("true");
  await user.click(button("Discard")!);

  expect(field(NAME).value).toBe("Alex");
  expect(field(BORN).value).toBe("1994-06-12");
  expect(field(RETIRE).value).toBe("2061-06-12");
  expect(inside().getByRole<HTMLInputElement>("radio", { name: "Adult" }).checked).toBe(true);
  expect(button("Discard")).toBeNull();
  expect(button("Save")!.getAttribute("aria-disabled")).toBe("true");
  expect(document.activeElement).toBe(field(NAME));
  expect(sent).toEqual([]);
});

test("closing it unchanged asks nothing, and the cursor goes back to the pencil", async () => {
  const user = userEvent.setup();
  serve(everyone);
  await open(HOUSEHOLD);
  for (const close of [() => user.keyboard("{Escape}"), () => user.click(button("Close")!)]) {
    await edit("Sam");
    await close();
    expect(dialog()).toBeNull();
    await focusedOn("Edit Sam");
  }
});

const day = (offset: number) => {
  const date = new Date();
  date.setDate(date.getDate() + offset);
  return date.toLocaleDateString("sv-SE"); // year-month-day
};

test.each([
  ["Name", " ", "Enter a name."],
  ["Name", "x".repeat(26), "Enter a name of 1 to 25 characters."],
  ["Name", " SAM ", "There's already someone called SAM. Use a different name."],
  ["Birth date", "", "Enter a full birth date."],
  ["Birth date", day(1), "The birth date can't be in the future."],
  ["Birth date", "1899-12-31", "Check the year."],
  ["Birth date", "19500-01-01", "Check the year."],
  [RETIRE, "1994-06-12", "This has to be after the birth date."],
  [RETIRE, "2201-01-01", "Check the year."],
])("%s %j is a mistake on Save: %s", async (label, value, words) => {
  const user = userEvent.setup();
  const { sent } = serve(everyone);
  await open(HOUSEHOLD);
  await edit("Alex");
  if (value.startsWith("19500")) field(label).type = "text"; // jsdom drops a long year
  fill(label, value);
  const save = button("Save")!;
  expect(save.getAttribute("aria-disabled")).not.toBe("true"); // a mistake never turns it off
  await user.click(save);

  expect(under(label)).toBe(words);
  expect(alerts()).toEqual([words]);
  expect(document.activeElement).toBe(field(label));
  expect(sent).toEqual([]);
});

test.each([
  ["Name", "x".repeat(25)],
  ["Name", "😀".repeat(25)],
  ["Birth date", day(0)],
  ["Birth date", "1900-01-01"],
  [RETIRE, "1994-06-13"],
  [RETIRE, "2200-12-31"],
  [RETIRE, ""],
])("%s %j can be saved", async (label, value) => {
  const user = userEvent.setup();
  const { sent } = serve(everyone);
  await open(HOUSEHOLD);
  await edit("Alex");
  if (label === BORN) fill(RETIRE, "");
  fill(label, value);
  await user.click(button("Save")!);
  await closed();
  expect(sent).toHaveLength(1);
});

test.each([
  ["Name", "", "Enter the employer's name."],
  ["Name", "x".repeat(81), "Enter a name of 1 to 80 characters."],
  [TICKER, "ABCDEFGHIJKLM", "Enter a ticker of up to 12 characters."],
])("an employer's %s %j is a mistake: %s", async (label, value, words) => {
  const user = userEvent.setup();
  const { sent } = serve(everyone);
  await open(HOUSEHOLD);
  await edit("Northwind Labs");
  fill(label, value);
  await user.click(button("Save")!);
  expect(under(label)).toBe(words);
  expect(field(label).value).toBe(value); // never cut off
  expect(sent).toEqual([]);
});

test("Save shows every mistake and goes to the first", async () => {
  const user = userEvent.setup();
  serve(everyone);
  await open(HOUSEHOLD);
  await user.click(pageButton("Add a member")!);
  await user.click(inside().getByRole("radio", { name: "Dependent" }));
  await user.click(button("Add member")!);
  expect(alerts()).toEqual(["Enter a name.", "Enter a full birth date."]);
  expect(document.activeElement).toBe(field(NAME));
});

test("a mistake shows on leaving a field, goes at the first change, and comes back if still wrong", async () => {
  const user = userEvent.setup();
  serve(everyone);
  await open(HOUSEHOLD);
  await user.click(pageButton("Add a member")!);
  await user.tab();
  expect(alerts()).toEqual([]); // empty

  await user.type(field(NAME), "sam");
  expect(alerts()).toEqual([]);
  await user.tab();
  expect(under(NAME)).toBe("There's already someone called sam. Use a different name.");
  await user.type(field(NAME), " ");
  expect(alerts()).toEqual([]);
  await user.tab();
  expect(under(NAME)).toBe("There's already someone called sam. Use a different name.");
  await user.type(field(NAME), "my");
  await user.tab();
  expect(alerts()).toEqual([]);
});

test("a mistake about the birth date goes from under the retirement once the birth date's right", async () => {
  serve(everyone);
  await open(HOUSEHOLD);
  await edit("Alex");
  fill(RETIRE, "1990-01-01");
  fireEvent.blur(field(RETIRE));
  expect(under(RETIRE)).toBe("This has to be after the birth date.");
  fill(BORN, "1980-01-01");
  expect(alerts()).toEqual([]);
});

test("pressing a button doesn't leave the field first, which could move the button away", async () => {
  const user = userEvent.setup();
  serve(everyone);
  await open(HOUSEHOLD);
  await edit("Alex");
  await user.clear(field(NAME));
  await user.type(field(NAME), "Sam");
  await user.pointer({ keys: "[MouseLeft>]", target: button("Discard")! });
  expect(document.activeElement).toBe(field(NAME));
  expect(alerts()).toEqual([]);
});

test.each([
  [BORN, "Enter the full date."],
  [RETIRE, "Enter the full date."],
])("a half-typed %s counts as changed and as a mistake, and is never saved as none", async (label, words) => {
  const user = userEvent.setup();
  const { sent } = serve(everyone);
  await open(HOUSEHOLD);
  await edit(label === BORN ? "Alex" : "Sam"); // Sam has no retirement date: the value doesn't change
  halfType(label);
  expect(button("Save")!.getAttribute("aria-disabled")).not.toBe("true");
  expect(button("Remove")).toBeNull();

  fireEvent.blur(field(label));
  expect(under(label)).toBe(words);
  await user.click(button("Save")!);
  expect(under(label)).toBe(words);
  expect(document.activeElement).toBe(field(label));
  expect(sent).toEqual([]);

  await user.click(button("Discard")!);
  expect(field(label).validity.badInput).toBe(false); // a new field: what was half-typed is gone
  expect(button("Save")!.getAttribute("aria-disabled")).toBe("true");
});

test("a half-typed date is found on Save though no key was let go in it", async () => {
  const user = userEvent.setup();
  const { sent } = serve(everyone);
  await open(HOUSEHOLD);
  await edit("Sam");
  fill(NAME, "Samuel");
  Object.defineProperty(field(RETIRE), "validity", { value: { badInput: true } });
  await user.click(button("Save")!);
  expect(under(RETIRE)).toBe("Enter the full date.");
  expect(sent).toEqual([]);
});

test("a stored duplicate name is sent as it is when only the birth date changes", async () => {
  const user = userEvent.setup();
  const twin = { ...sam, id: 4, name: " alex" };
  const { sent } = serve({ people: [alex, twin] });
  await open(HOUSEHOLD);
  await userEvent.click(page().getAllByRole("button", { name: /^Edit\s+alex$/ })[0]);
  fill(BORN, "1995-02-04");
  await user.click(button("Save")!);
  await closed();
  expect(sent).toEqual([
    { method: "PUT", path: `${PEOPLE}/4`, body: { ...values(twin), birth_date: "1995-02-04" } },
  ]);
});

test("a stored name over 25 characters shows in full, and has to be shortened first", async () => {
  const user = userEvent.setup();
  const long = "Alexandria the Third of Maple";
  const { sent } = serve({ people: [{ ...alex, name: long }] });
  await open(HOUSEHOLD);
  await edit(long);
  expect(field(NAME).value).toBe(long);
  fill(BORN, "1995-02-04");
  await user.click(button("Save")!);
  expect(under(NAME)).toBe("Enter a name of 1 to 25 characters.");
  expect(sent).toEqual([]);

  fill(NAME, "Alexandria");
  await user.click(button("Save")!);
  await closed();
  expect(sent[0].body).toMatchObject({ name: "Alexandria", birth_date: "1995-02-04" });
});

test("a dependent has no planned retirement, and changing back brings it back", async () => {
  const user = userEvent.setup();
  const { sent } = serve(everyone);
  await open(HOUSEHOLD);
  await edit("Alex");
  const gone =
    "Dependents don't have a planned retirement date, so saving removes it.";
  expect(inside().queryByText(gone)).toBeNull();
  await user.click(inside().getByRole("radio", { name: "Dependent" }));
  expect(inside().queryByLabelText(RETIRE)).toBeNull();
  expect(inside().getByText(gone)).not.toBeNull();
  await user.click(inside().getByRole("radio", { name: "Adult" }));
  expect(field(RETIRE).value).toBe("2061-06-12");
  expect(button("Save")!.getAttribute("aria-disabled")).toBe("true");

  await user.click(inside().getByRole("radio", { name: "Dependent" }));
  await user.click(button("Save")!);
  await closed();
  expect(sent[0].body).toEqual({
    ...values(alex),
    planned_retirement: null,
    is_dependent: true,
  });

  await edit("Sam");
  await user.click(inside().getByRole("radio", { name: "Dependent" }));
  expect(inside().queryByText(gone)).toBeNull(); // Sam had none
});

test("while saving, nothing closes the window, changes it or sends again", async () => {
  const user = userEvent.setup();
  const slow = held();
  const { sent } = serve({
    ...everyone,
    answer: (method) => (method === "PUT" ? slow.answer : undefined),
  });
  await open(HOUSEHOLD);
  await edit("Alex");
  fill(NAME, "Alexis");
  await user.click(button("Save")!);
  await user.keyboard("{Escape}");
  await user.click(button("Close")!);
  await user.click(button("Discard")!);
  await user.click(inside().getByRole("radio", { name: "Dependent" }));
  await user.type(field(NAME), "x{Enter}");
  await user.click(inside().getByRole("button", { name: /^Sav/ }));

  expect(field(NAME).value).toBe("Alexis");
  expect(inside().getByRole<HTMLInputElement>("radio", { name: "Adult" }).checked).toBe(true);
  expect(sent).toHaveLength(1);
  slow.release(Response.json({ ...alex, name: "Alexis" }));
  await closed();
  await focusedOn("Edit Alexis");
});

test.each([
  [422, "invalid", "This person has income streams, so they can't be a dependent."],
  [503, "household_busy", "The household is busy. Try again."],
  [404, "unknown_household", "There's no such household."],
])("a refusal (%i %s) shows the server's words above the buttons and keeps every field", async (status, code, words) => {
  const user = userEvent.setup();
  serve({
    ...everyone,
    answer: (method) => (method === "PUT" ? refused(status, code, words) : undefined),
  });
  await open(HOUSEHOLD);
  await edit("Alex");
  fill(NAME, "Alexis");
  fill(BORN, "1994-06-13");
  fill(RETIRE, "2061-06-13");
  await user.click(button("Save")!);

  const alert = await inside().findByRole("alert");
  expect(alert.textContent).toBe(words);
  expect(alert.compareDocumentPosition(button("Save")!)).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
  expect(alert.compareDocumentPosition(field(RETIRE))).toBe(Node.DOCUMENT_POSITION_PRECEDING);
  expect([field(NAME).value, field(BORN).value, field(RETIRE).value]).toEqual([
    "Alexis",
    "1994-06-13",
    "2061-06-13",
  ]);
  expect(rows("Members")[0]).toContain("AlexAdult");
  await user.keyboard("{Escape}");
});

test("a refusal that isn't Duckets' own shows none of it", async () => {
  const user = userEvent.setup();
  serve({
    ...everyone,
    answer: (method) =>
      method === "PUT" ? new Response("proxy at /srv/duckets", { status: 413 }) : undefined,
  });
  await open(HOUSEHOLD);
  await edit("Alex");
  fill(NAME, "Alexis");
  await user.click(button("Save")!);
  expect((await inside().findByRole("alert")).textContent).toBe("That didn't save. Try again.");
  expect(field(NAME).value).toBe("Alexis");
});

test.each(["Save", "Remove"])("%s, when someone else has removed the member, says so and closes without asking", async (how) => {
  const user = userEvent.setup();
  const { store } = serve(everyone);
  await open(HOUSEHOLD);
  await edit("Alex");
  store.lists.people.shift();
  if (how === "Save") {
    fill(NAME, "Alexis");
    await user.click(button("Save")!);
  } else {
    await remove();
  }

  expect((await inside().findByRole("alert")).textContent).toBe("Alex has already been removed.");
  expect(button("Remove")).toBeNull();
  await waitFor(() => expect(rows("Members")).toHaveLength(2));
  await user.click(button("Close")!);
  expect(dialog()).toBeNull();
  await focusedOn("Add a member"); // the pencil went with the row
});

test("Remove is there only while nothing has changed, and not when adding", async () => {
  const user = userEvent.setup();
  serve(everyone);
  await open(HOUSEHOLD);
  await edit("Alex");
  expect(button("Remove")).not.toBeNull();
  fill(NAME, "Alexis");
  expect(button("Remove")).toBeNull();
  fill(NAME, "Alex");
  expect(button("Remove")).not.toBeNull();
  await user.keyboard("{Escape}");
  await user.click(pageButton("Add a member")!);
  expect(button("Remove")).toBeNull();
});

const THEM = "This can't be undone. To have them back, you'd add them again.";
const IT = "This can't be undone. To have it back, you'd add it again.";

test.each([
  ["Alex", "people", alex, THEM, "Add a member"],
  ["Emma", "people", emma, THEM, "Add a member"],
  ["Northwind Labs", "employers", northwind, IT, "Add an employer"],
  ["City Schools", "employers", schools, IT, "Add an employer"],
])("removing %s asks first, then says so with the cursor on Add", async (name, kind, row, words, add) => {
  const user = userEvent.setup();
  const { sent } = serve(everyone);
  await open(HOUSEHOLD);
  await edit(name);
  await user.click(button("Remove")!);

  const question = within(screen.getByRole("dialog", { name: `Remove ${name}?` }));
  expect(question.getByText(words)).not.toBeNull();
  expect(question.getAllByRole("button").map((each) => each.textContent)).toEqual([
    "Remove",
    "Cancel",
  ]);
  expect(asked()!.contains(document.activeElement)).toBe(true);
  expect(sent).toEqual([]);

  await answer("Remove");
  await closed();
  expect((await page().findByText(`Removed ${name}.`)).getAttribute("role")).toBe("status");
  await focusedOn(add);
  expect(pageButton(`Edit ${name}`)).toBeNull();
  expect(pageButton("Undo")).toBeNull();
  expect(sent).toEqual([
    { method: "DELETE", path: `/api/households/maple/${kind}/${row.id}`, body: {} },
  ]);
});

test.each([
  ["Cancel", () => answer("Cancel")],
  ["Escape", () => userEvent.keyboard("{Escape}")],
])("%s to removing them goes back to the window, with the cursor on Remove", async (_, cancel) => {
  const { sent } = serve(everyone);
  await open(HOUSEHOLD);
  await edit("Alex");
  await userEvent.click(button("Remove")!);
  await cancel();
  expect(asked()).toBeNull();
  expect(document.activeElement).toBe(button("Remove"));
  expect(sent).toEqual([]);
});

test.each(["Alex", "Northwind Labs"])("Enter pressed twice on Remove, for %s, sends nothing", async (name) => {
  const { sent } = serve(everyone);
  await open(HOUSEHOLD);
  await edit(name);
  button("Remove")!.focus();
  await userEvent.keyboard("{Enter}");
  expect(document.activeElement).toBe(within(asked()!).getByRole("button", { name: "Cancel" }));
  await userEvent.keyboard("{Enter}");
  expect(asked()).toBeNull();
  expect(document.activeElement).toBe(button("Remove"));
  await settle();
  expect(sent).toEqual([]);
});

test("what was removed is said until the next change", async () => {
  serve(everyone);
  await open(HOUSEHOLD);
  await edit("Sam");
  await remove();
  await page().findByText("Removed Sam.");
  await edit("Alex");
  fill(NAME, "Alexis");
  await userEvent.click(button("Save")!);
  await focusedOn("Edit Alexis");
  expect(page().queryByText("Removed Sam.")).toBeNull();
});

const SERVER = "This person is used by other records.";

test.each<[string, object, string]>([
  ["Alex", { accounts: 1 }, "Alex owns 1 account. Give it another owner first."],
  ["Alex", { accounts: 2 }, "Alex owns 2 accounts. Give them another owner first."],
  ["Emma", { beneficiary_accounts: 1 }, "Emma is the beneficiary of 1 account. Change that first."],
  [
    "Emma",
    { beneficiary_accounts: 3 },
    "Emma is the beneficiary of 3 accounts. Change those first.",
  ],
  ["Alex", { grants: 1 }, "Alex still has 1 stock grant, so they can't be removed."],
  ["Alex", { deferred_comp: 1 }, "Alex still has 1 deferred comp plan, so they can't be removed."],
  [
    "Alex",
    { income_streams: 1 },
    "Alex still has 1 income stream, so they can't be removed.",
  ],
  [
    "Alex",
    { grants: 2, key_dates: 1 },
    "Alex still has 2 stock grants and 1 key date, so they can't be removed.",
  ],
  [
    "Alex",
    { grants: 2, deferred_comp: 2, income_streams: 2, key_dates: 2 },
    "Alex still has 2 stock grants, 2 deferred comp plans, 2 income streams and 2 key dates, so they can't be removed.",
  ],
  [
    "Alex",
    { accounts: 1, beneficiary_accounts: 1, key_dates: 1 },
    "Alex owns 1 account. Give it another owner first. Alex is the beneficiary of 1 account. Change that first. Alex still has 1 key date, so they can't be removed.",
  ],
  [
    "Northwind Labs",
    { accounts: 1 },
    "1 account is from this employer, so it can't be removed.",
  ],
  [
    "Northwind Labs",
    { accounts: 2 },
    "2 accounts are from this employer, so it can't be removed.",
  ],
  [
    "Northwind Labs",
    { grants: 1, deferred_comp: 1 },
    "Northwind Labs still has 1 stock grant and 1 deferred comp plan, so it can't be removed.",
  ],
  ["Alex", { yachts: 1 }, SERVER],
  ["Alex", { accounts: 1, yachts: 1 }, SERVER],
  ["Alex", { constructor: 1 }, SERVER],
  ["Alex", {}, SERVER],
])("%s in use by %o: %s", async (name, uses, words) => {
  const user = userEvent.setup();
  serve({
    ...everyone,
    answer: (method) =>
      method === "DELETE" ? refused(409, "in_use", SERVER, { uses }) : undefined,
  });
  await open(HOUSEHOLD);
  await edit(name);
  await remove();
  expect((await inside().findByRole("alert")).textContent).toBe(words);
  expect(document.activeElement).toBe(button("Remove"));
  expect(pageButton(`Edit ${name}`)).not.toBeNull();
  await user.keyboard("{Escape}");
  expect(dialog()).toBeNull();
  await focusedOn(`Edit ${name}`);
});

// What to do, what the server does with it though its answer is lost, and where the cursor goes.
type Lost = [string, () => Promise<void>, (lists: Record<string, Row[]>, body: Row) => void, string];
const user = userEvent.setup();
const lostAnswers: Lost[] = [
  [
    "Add",
    async () => {
      await user.click(pageButton("Add an employer")!);
      fill(NAME, "Old Mill");
      fill(TICKER, "vti");
      await user.click(button("Add employer")!);
    },
    ({ employers }) => employers.push({ id: 90, name: "Old Mill", security_id: 7, symbol: "VTI" }),
    "Edit Old Mill",
  ],
  [
    "Edit",
    async () => {
      await edit("Alex");
      fill(BORN, "1994-06-13");
      await user.click(button("Save")!);
    },
    ({ people }, body) => {
      people[0] = { ...people[0], ...body };
    },
    "Edit Alex",
  ],
  [
    "Remove",
    async () => {
      await edit("Alex");
      await remove();
    },
    ({ people }) => people.shift(),
    "Add a member",
  ],
  [
    "Edit an employer's name",
    async () => {
      await edit("Northwind Labs");
      fill(NAME, "Northwind");
      await user.click(button("Save")!);
    },
    ({ employers }, body) => {
      employers[0] = { ...employers[0], ...body };
    },
    "Edit Northwind",
  ],
];

test.each(lostAnswers)("%s goes on as if answered when the lost answer had worked", async (_, act, happen, where) => {
  const made = serve({
    ...everyone,
    answer: (method, _path, body) => {
      if (method === "GET") return undefined;
      happen(made.store.lists, body);
      return lost();
    },
  });
  await open(HOUSEHOLD);
  await act();
  await closed();
  await focusedOn(where);
  expect(page().queryByRole("alert")).toBeNull();
});

test.each(lostAnswers)("%s says it may not be saved when the lost answer hadn't worked", async (how, act) => {
  serve({ ...everyone, answer: (method) => (method === "GET" ? undefined : lost()) });
  await open(HOUSEHOLD);
  await act();
  expect((await inside().findByRole("alert")).textContent).toBe(LOST);
  if (how !== "Remove") expect(button("Discard")).not.toBeNull();
  expect(button("Close")!.getAttribute("aria-disabled")).not.toBe("true");
});

const empty = (status: number) => new Response(null, { status });

test.each(lostAnswers.slice(0, 2))("an empty answer to %s counts as none: it had worked", async (_, act, happen, where) => {
  const made = serve({
    ...everyone,
    answer: (method, _path, body) => {
      if (method === "GET") return undefined;
      happen(made.store.lists, body);
      return empty(204);
    },
  });
  await open(HOUSEHOLD);
  await act();
  await closed();
  await focusedOn(where);
  expect(page().queryByRole("alert")).toBeNull();
});

test.each(lostAnswers.slice(0, 2))("an empty answer to %s counts as none: it hadn't worked", async (_, act) => {
  serve({ ...everyone, answer: (method) => (method === "GET" ? undefined : empty(200)) });
  await open(HOUSEHOLD);
  await act();
  expect((await inside().findByRole("alert")).textContent).toBe(LOST);
  expect(rows("Members")).toHaveLength(3);
  expect(rows("Employers")).toHaveLength(2);
});

test("a member already there with the same values isn't taken for the one being added", async () => {
  serve({
    employers: [northwind],
    answer: (method) => (method === "POST" ? lost() : undefined),
  });
  await open(HOUSEHOLD);
  await user.click(pageButton("Add an employer")!);
  fill(NAME, northwind.name);
  fill(TICKER, northwind.symbol);
  await user.click(button("Add employer")!);
  expect((await inside().findByRole("alert")).textContent).toBe(LOST);
});

test.each([
  ["people", alex],
  ["employers", northwind],
])("after a save the list of %s is read again, so a later change shows", async (kind, row) => {
  let written = false;
  serve({
    ...everyone,
    answer: (method, path) => {
      if (method === "PUT") written = true;
      return method === "GET" && written && path.endsWith(`/${kind}`)
        ? Response.json({ [kind]: [{ ...row, name: "Theirs" }] }) // someone else's
        : undefined;
    },
  });
  await open(HOUSEHOLD);
  await edit(row.name);
  fill(NAME, "Mine");
  await user.click(button("Save")!);
  await closed();
  await waitFor(() => expect(pageButton("Edit Theirs")).not.toBeNull());
  expect(pageButton("Edit Mine")).toBeNull();
});

test("a save doesn't wait for the list to be read again, and is still saved if that fails", async () => {
  const slow = held();
  let written = false;
  serve({
    ...everyone,
    answer: (method, path) => {
      if (method === "PUT") written = true;
      return method === "GET" && written && path === PEOPLE ? slow.answer : undefined;
    },
  });
  await open(HOUSEHOLD);
  await edit("Alex");
  fill(NAME, "Alexis");
  await user.click(button("Save")!);
  await closed();
  await focusedOn("Edit Alexis");
  expect(waits("Edit Sam")).toBe(false);

  slow.release(refused(403, "household_unavailable", "text"));
  expect((await page().findByRole("alert")).textContent).toBe("Duckets can't read the members.");
  expect(page().queryByText(LOST)).toBeNull();
  expect(pageButton("Edit Alexis")).not.toBeNull();
});

test("a 500, and a list that can't be read after it, say it may not be saved", async () => {
  let down = false;
  serve({
    ...everyone,
    answer: (method, path) => {
      if (method === "PUT") down = true;
      return down && path.startsWith(PEOPLE)
        ? new Response("Internal Server Error", { status: 500 })
        : undefined;
    },
  });
  await open(HOUSEHOLD);
  await edit("Alex");
  fill(NAME, "Alexis");
  await user.click(button("Save")!);
  await waitFor(() => expect(alerts()).toEqual([LOST]), { timeout: 4000 });
  expect(field(NAME).value).toBe("Alexis");
});

// What to get ready, what starts it, the server's late answer, and what has the cursor after it.
type Late = [string, () => Promise<void>, () => void, () => Response, string];
const lateAnswers: Late[] = [
  [
    "Add",
    async () => {
      await user.click(pageButton("Add an employer")!);
      fill(NAME, "Old Mill");
    },
    () => fireEvent.click(button("Add employer")!),
    () => Response.json({ id: 90, name: "Old Mill", symbol: null }, { status: 201 }),
    "Edit Old Mill",
  ],
  [
    "Edit",
    async () => {
      await edit("Alex");
      fill(NAME, "Alexis");
    },
    () => fireEvent.click(button("Save")!),
    () => Response.json({ ...alex, name: "Alexis" }),
    "Edit Alexis",
  ],
  [
    "Remove",
    async () => {
      await edit("Alex");
      await user.click(button("Remove")!);
    },
    () => fireEvent.click(within(asked()!).getByRole("button", { name: "Remove" })),
    () => Response.json({ deleted: 1 }),
    "Add a member",
  ],
];

function serveHeld(more: object = {}) {
  const slow = held();
  const made = serve({
    ...everyone,
    ...more,
    answer: (method) => (method === "GET" ? undefined : slow.answer),
  });
  return { ...made, ...slow };
}

const waits = (name: string) => pageButton(name)!.getAttribute("aria-disabled") === "true";
const WAITING_LOOK = ["border", "border-line", "bg-sunk", "text-ink-muted", "cursor-not-allowed"];
const doneWaiting = async () => {
  await waitFor(() => expect(screen.queryByText(NOT_YET)).toBeNull());
  for (const name of ["Add a member", "Edit Sam", "Add an employer", "Edit City Schools"]) {
    expect(waits(name)).toBe(false);
    expect(pageButton(name)!.classList.contains("bg-sunk")).toBe(false);
  }
};

test.each(lateAnswers)("%s answered after 15 seconds waits in the window, then goes on", async (how, ready, start, answers, where) => {
  const { sent, release } = serveHeld();
  await open(HOUSEHOLD);
  await ready();
  await waitTooLong(start);
  expect(inside().getByRole("status").textContent).toBe(NOT_YET);
  expect(alerts()).toEqual([]); // nothing has failed

  // Nothing is sent beside it.
  const again = button(how === "Remove" ? "Removing…" : "Saving…")!;
  expect(again.getAttribute("aria-disabled")).toBe("true");
  await user.click(again);
  expect(asked()).toBeNull();
  expect(sent).toHaveLength(1);

  release(answers());
  await closed();
  await focusedOn(where);
  await doneWaiting();
  expect(sent).toHaveLength(1);
});

test.each(lateAnswers)("%s, with the window closed after 15 seconds: the page waits, says why, and takes the answer", async (how, ready, start, answers, where) => {
  const { sent, release } = serveHeld();
  await open(HOUSEHOLD);
  await ready();
  await waitTooLong(start);
  await user.click(button("Close")!);

  expect(dialog()).toBeNull(); // it was sent, so there's nothing to ask
  expect(page().getByText(NOT_YET).getAttribute("role")).toBe("status");
  for (const name of ["Add a member", "Edit Sam", "Add an employer", "Edit City Schools"]) {
    expect(waits(name)).toBe(true);
    expect([...pageButton(name)!.classList]).toEqual(expect.arrayContaining(WAITING_LOOK));
    await user.click(pageButton(name)!);
    expect(dialog()).toBeNull();
  }

  pageButton(how === "Edit" ? "Edit Alex" : "Edit Sam")!.focus();
  release(answers());
  await waitFor(() => expect(pageButton(where)).not.toBeNull());
  await doneWaiting();
  expect(page().queryByText("Removed Alex.") !== null).toBe(how === "Remove");
  // The cursor stays where they've put it since.
  expect(document.activeElement).toBe(pageButton(how === "Edit" ? where : "Edit Sam"));
  expect(sent).toHaveLength(1);
});

test("the window's status is there before it says anything, so its words are read out", async () => {
  const { release } = serveHeld();
  await open(HOUSEHOLD);
  await edit("Alex");
  const status = inside().getByRole("status");
  expect(status.textContent).toBe("");
  fill(NAME, "Alexis");
  await waitTooLong(() => fireEvent.click(button("Save")!));
  expect(inside().getByRole("status")).toBe(status);
  expect(status.textContent).toBe(NOT_YET);
  expect(status.classList.contains("text-danger")).toBe(false);

  // A real failure is still an alert, and the status is empty again.
  release(lost());
  await waitFor(() => expect(alerts()).toEqual([LOST]));
  expect(status.textContent).toBe("");
});

test("closing the window on a late Remove puts the cursor where the row's going can't lose it", async () => {
  const { release } = serveHeld();
  await open(HOUSEHOLD);
  await edit("Alex");
  await user.click(button("Remove")!);
  await waitTooLong(lateAnswers[2][2]);
  await user.click(button("Close")!);
  await focusedOn("Add a member");
  release(Response.json({ deleted: 1 }));
  await page().findByText("Removed Alex.");
  expect(document.activeElement).toBe(pageButton("Add a member"));
});

test.each(lateAnswers)("%s that fails after 15 seconds, with the window closed: the list is read again, and the page says so", async (how, ready, start) => {
  const { store, release } = serveHeld();
  await open(HOUSEHOLD);
  await ready();
  await waitTooLong(start);
  await user.click(button("Close")!);
  const theirs = how === "Add" ? { ...schools, name: "Robin" } : { ...sam, name: "Robin" };
  store.lists[how === "Add" ? "employers" : "people"].push({ ...theirs, id: 50 });
  release(lost());

  expect((await page().findByRole("alert")).textContent).toBe(LOST);
  await doneWaiting();
  expect(pageButton("Edit Robin")).not.toBeNull();
  expect(pageButton("Edit Alex")).not.toBeNull();
});

test("a save that fails after 15 seconds with the window open keeps what's typed, and can be sent again", async () => {
  const { sent, release } = serveHeld();
  await open(HOUSEHOLD);
  await edit("Alex");
  fill(NAME, "Alexis");
  await waitTooLong(() => fireEvent.click(button("Save")!));
  release(lost());
  await waitFor(() => expect(alerts()).toEqual([LOST]));
  expect(field(NAME).value).toBe("Alexis");
  await user.click(button("Save")!);
  expect(sent).toHaveLength(2);
});

const goTo = (name: string) => user.click(page().getByRole("link", { name }));

test.each(["answered", "lost"])("leaving and coming back doesn't end the wait: an Add %s after that", async (how) => {
  const { store, sent, release } = serveHeld();
  await open(HOUSEHOLD);
  await lateAnswers[0][1]();
  await waitTooLong(lateAnswers[0][2]);
  await user.click(button("Close")!);
  await goTo("Appearance");
  // The server has it by now, so the list read on coming back does too.
  if (how === "answered") store.lists.employers.push({ id: 90, name: "Old Mill", symbol: null });
  await goTo("Household");

  expect((await page().findByText(NOT_YET)).getAttribute("role")).toBe("status");
  expect(waits("Add a member")).toBe(true);
  expect(waits("Edit Sam")).toBe(true);
  if (how === "answered") await waitFor(() => expect(rows("Employers")).toHaveLength(3));

  release(how === "answered" ? lateAnswers[0][3]() : lost());
  await doneWaiting();
  expect(rows("Employers")).toHaveLength(how === "answered" ? 3 : 2); // never twice
  expect(page().queryAllByRole("alert").map((each) => each.textContent)).toEqual(
    how === "answered" ? [] : [LOST],
  );
  expect(sent).toHaveLength(1);
});

test("while a member's save waits, the time zone does too", async () => {
  const { store, sent, release } = serveHeld();
  await open(HOUSEHOLD);
  await lateAnswers[1][1]();
  await waitTooLong(lateAnswers[1][2]);
  await user.click(button("Close")!);
  await goTo("General");
  const zones = await page().findByRole<HTMLSelectElement>("combobox");
  expect(await page().findByText(NOT_YET)).not.toBeNull();
  expect(zones.getAttribute("aria-disabled")).toBe("true");
  fireEvent.change(zones, { target: { value: "America/Chicago" } });
  expect(zones.value).toBe("America/New_York");

  store.lists.people[0] = { ...alex, name: "Alexis" };
  release(Response.json({ ...alex, name: "Alexis" }));
  await waitFor(() => expect(zones.getAttribute("aria-disabled")).not.toBe("true"));
  expect(page().queryByText(NOT_YET)).toBeNull();
  await goTo("Household");
  await waitFor(() => expect(pageButton("Edit Alexis")).not.toBeNull());
  expect(sent).toHaveLength(1);
});

test("a second press before the page has drawn the first sends nothing", async () => {
  const { sent, release } = serveHeld();
  await open(HOUSEHOLD);
  await lateAnswers[1][1]();
  const save = button("Save")!;
  act(() => {
    save.click();
    save.click();
  });
  await waitFor(() => expect(button("Saving…")).not.toBeNull());
  release(Response.json({ ...alex, name: "Alexis" }));
  await closed();
  expect(sent).toHaveLength(1);
});

test("another household doesn't wait", async () => {
  serveHeld({ households: [maple, { ...cedar, role: "admin" }] });
  await open(HOUSEHOLD);
  await lateAnswers[1][1]();
  await waitTooLong(lateAnswers[1][2]);
  await user.click(button("Close")!);
  await user.click(page().getByRole("button", { name: /Switch household$/ }));
  await user.click(page().getByRole("link", { name: "Cedar Lane" }));
  await waitFor(() => expect(pageButton("Add a member")).not.toBeNull());
  expect(waits("Add a member")).toBe(false);
  expect(page().queryByText(NOT_YET)).toBeNull();
});

test("what went wrong is said once: in the window, and not by the page after it", async () => {
  serve({ ...everyone, answer: (method) => (method === "PUT" ? lost() : undefined) });
  await open(HOUSEHOLD);
  await edit("Alex");
  fill(NAME, "Alexis");
  await user.click(button("Save")!);
  await waitFor(() => expect(alerts()).toEqual([LOST]));
  await user.click(button("Close")!);
  const question = within(screen.getByRole("dialog", { name: "Save your changes?" }));
  await user.click(question.getByRole("button", { name: "Discard" }));
  await closed();
  expect(page().queryByText(LOST)).toBeNull();
});

test("names show as typed, in the list, the window and the messages", async () => {
  const name = "<b>Alex</b>";
  serve({
    people: [{ ...alex, name }],
    employers: [{ ...schools, name: "<i>Mill</i>" }],
    answer: (method, path) =>
      method === "DELETE" && path.startsWith(PEOPLE)
        ? refused(409, "in_use", "x", { uses: { accounts: 1 } })
        : undefined,
  });
  await open(HOUSEHOLD);
  expect(rows("Members")[0]).toContain(name);
  await edit(name);
  await user.click(button("Remove")!);
  expect(screen.getByRole("dialog", { name: `Remove ${name}?` })).not.toBeNull();
  await answer("Remove");
  expect((await inside().findByRole("alert")).textContent).toContain(`${name} owns 1 account.`);
  await user.keyboard("{Escape}");
  await edit("<i>Mill</i>");
  await remove();
  expect(await page().findByText("Removed <i>Mill</i>.")).not.toBeNull();
  await settle();
  expect(document.querySelector("main b, main i, [role=dialog] b")).toBeNull();
});

test("the window stays when their role changes, and Save shows the server's refusal", async () => {
  const households = [{ id: "maple", name: "Maple Street", role: "editor" }];
  serve({
    ...everyone,
    households,
    answer: (method) =>
      method === "PUT" ? refused(403, "not_allowed", "You can't change this household.") : undefined,
  });
  await open(HOUSEHOLD);
  await edit("Alex");
  fill(NAME, "Alexis");
  households[0].role = "viewer";
  act(() => void window.dispatchEvent(new Event("visibilitychange")));
  await waitFor(() => expect(page().queryByRole("button", { name: "Edit Alex" })).toBeNull());
  expect(field(NAME).value).toBe("Alexis");
  await user.click(button("Save")!);
  expect((await inside().findByRole("alert")).textContent).toBe("You can't change this household.");
});
