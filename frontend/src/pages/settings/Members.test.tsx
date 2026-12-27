import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { held, never, open, page, refused, type Row, serve, settle } from "./testing";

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

const lost = () => Promise.reject(new TypeError("Failed to fetch"));

beforeEach(() => localStorage.clear());
afterEach(() => {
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
  if (how === "Save") fill(NAME, "Alexis");
  await user.click(button(how)!);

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

test.each([
  ["Alex", "people", alex],
  ["Emma", "people", emma],
  ["Northwind Labs", "employers", northwind],
  ["City Schools", "employers", schools],
])("removing %s happens at once, and Undo adds the same values again", async (name, kind, row) => {
  const user = userEvent.setup();
  const { sent } = serve(everyone);
  await open(HOUSEHOLD);
  await edit(name);
  await user.click(button("Remove")!);

  await closed();
  expect((await page().findByText(`Removed ${name}.`)).getAttribute("role")).toBe("status");
  await focusedOn("Undo");
  expect(pageButton(`Edit ${name}`)).toBeNull();
  await user.click(pageButton("Undo")!);

  await waitFor(() => expect(page().getByText("Undone.")).not.toBeNull());
  await focusedOn(`Edit ${name}`);
  expect(pageButton("Undo")).toBeNull();
  const base = `/api/households/maple/${kind}`;
  expect(sent).toEqual([
    { method: "DELETE", path: `${base}/${row.id}`, body: {} },
    { method: "POST", path: base, body: values(row) },
  ]);
});

test("a failed Undo says why and can be pressed again", async () => {
  const user = userEvent.setup();
  let posts = 0;
  const slow = held();
  const { sent } = serve({
    ...everyone,
    answer: (method) => (method === "POST" && (posts += 1) === 1 ? slow.answer : undefined),
  });
  await open(HOUSEHOLD);
  await edit("Sam");
  await user.click(button("Remove")!);
  await focusedOn("Undo");
  await user.dblClick(pageButton("Undo")!);
  slow.release(refused(503, "household_busy", "The household is busy. Try again."));
  expect((await page().findByRole("alert")).textContent).toBe("The household is busy. Try again.");
  expect(posts).toBe(1);
  await focusedOn("Undo");
  await user.click(pageButton("Undo")!);
  await focusedOn("Edit Sam");
  expect(page().queryByRole("alert")).toBeNull();
  expect(sent).toHaveLength(3);
});

test("Undo goes at the next change, not when a window is only opened", async () => {
  const user = userEvent.setup();
  serve(everyone);
  await open(HOUSEHOLD);
  await edit("Sam");
  await user.click(button("Remove")!);
  await focusedOn("Undo");
  await edit("Alex");
  await user.keyboard("{Escape}");
  expect(pageButton("Undo")).not.toBeNull();
  await edit("Alex");
  fill(NAME, "Alexis");
  await user.click(button("Save")!);
  await focusedOn("Edit Alexis");
  expect(pageButton("Undo")).toBeNull();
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
  await user.click(button("Remove")!);
  expect((await inside().findByRole("alert")).textContent).toBe(words);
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
      await user.click(button("Remove")!);
    },
    ({ people }) => people.shift(),
    "Undo",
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

test.each([true, false])("Undo with its answer lost, when it had worked: %s", async (worked) => {
  const made = serve({
    ...everyone,
    answer: (method, _path, body) => {
      if (method !== "POST") return undefined;
      if (worked) made.store.lists.people.push({ id: 91, household_id: 1, ...body });
      return lost();
    },
  });
  await open(HOUSEHOLD);
  await edit("Alex");
  await user.click(button("Remove")!);
  await focusedOn("Undo");
  await user.click(pageButton("Undo")!);
  if (worked) {
    await focusedOn("Edit Alex");
    expect(page().getByText("Undone.")).not.toBeNull();
  } else {
    expect((await page().findByRole("alert")).textContent).toBe(LOST);
    expect(pageButton("Undo")).not.toBeNull();
  }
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

test("after 15 seconds with no answer, the window can be closed again", async () => {
  serve({ ...everyone, answer: (method) => (method === "PUT" ? never() : undefined) });
  await open(HOUSEHOLD);
  await edit("Alex");
  fill(NAME, "Alexis");
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  fireEvent.click(button("Save")!);
  await act(() => vi.advanceTimersByTimeAsync(14_999));
  expect(alerts()).toEqual([]);
  await act(() => vi.advanceTimersByTimeAsync(1));
  vi.useRealTimers();
  await waitFor(() => expect(alerts()).toEqual([LOST]));
  expect(button("Close")!.getAttribute("aria-disabled")).not.toBe("true");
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
  expect((await inside().findByRole("alert")).textContent).toContain(`${name} owns 1 account.`);
  await user.keyboard("{Escape}");
  await edit("<i>Mill</i>");
  await user.click(button("Remove")!);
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
