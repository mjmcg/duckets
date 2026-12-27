import { focusManager } from "@tanstack/react-query";
import { act, fireEvent, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import { held, lost, NOT_YET, refused, settle, waitTooLong } from "../settings/testing";
import type { Account } from "./accountRules";
import {
  account,
  alex,
  checked,
  emma,
  heading,
  kim,
  openPage,
  owners,
  owns,
  page,
  pick,
  readAgain,
  retirement,
  row,
  rowWords,
  said,
  sam,
  screen,
  serveAccounts,
  source,
  tax,
  taxShown,
  view,
} from "./testing";

beforeEach(() => localStorage.clear());
afterEach(() => {
  focusManager.setFocused(undefined);
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

const family = [alex, sam, emma];
const MAYBE = "Duckets didn't answer, so this may not be saved. Try again.";
const CHANGED =
  "This account has changed since you opened it. Discard your changes to see what it has now.";

const shut = () => screen.queryByRole("dialog", { name: "Edit account" }) === null;
const box = () => within(screen.getByRole("dialog", { name: "Edit account" }));
const field = (name: string | RegExp) => box().getByRole<HTMLInputElement>("textbox", { name });
const list = (name: string | RegExp) => box().queryByRole<HTMLSelectElement>("combobox", { name });
const shown = (name: string | RegExp) => list(name)?.selectedOptions[0].textContent;
const date = () => box().getByLabelText<HTMLInputElement>("Statement date");
const wrong = () => box().queryAllByRole("alert").map((each) => each.textContent);
// The fields marked as wrong, each with the words that describe it.
const marked = () =>
  box()
    .getAllByRole<HTMLInputElement>("textbox")
    .filter((each) => each.getAttribute("aria-invalid") === "true")
    .map((each) => [
      each.labels![0].textContent,
      document.getElementById(each.getAttribute("aria-describedby") ?? "")?.textContent,
    ]);
const ownersThere = () =>
  within(box().getByRole("group", { name: "Who owns it" }))
    .getAllByRole("button")
    .map((each) => `${each.textContent}${each.getAttribute("aria-pressed") === "true" ? "*" : ""}`);

async function edit(name: string) {
  await userEvent.click(row(name).getByRole("button", { name: `Edit ${name}` }));
}
async function type(name: string | RegExp, value: string) {
  await userEvent.clear(field(name));
  if (value) await userEvent.type(field(name), value);
}
const choose = (name: string | RegExp, choice: string) =>
  userEvent.selectOptions(list(name)!, choice);
const own = (name: string) => userEvent.click(box().getByRole("button", { name }));
const setDate = (value: string) => fireEvent.change(date(), { target: { value } });
async function save() {
  await userEvent.click(box().getByRole("button", { name: /^(Save|Saving…)$/ }));
  await settle();
}

async function start(name: string, options: Parameters<typeof serveAccounts>[0]) {
  const made = serveAccounts(options);
  await openPage();
  if (rowWords(name) === null) await view("All");
  await edit(name);
  return { ...made, bodies: () => made.sent().map(([, , body]) => body) };
}

describe("what it shows", () => {
  test.each<[string, Partial<Account>, string[]]>([
    ["a bank account", { kind: "bank", account_type: "CHECKING" }, ["tax"]],
    ["a card", { kind: "credit_card" }, []],
    ["a house", { kind: "asset" }, []],
    ["one with no kind", { kind: null }, ["tax", "history"]],
    ["a brokerage", {}, ["tax", "history"]],
    ["one tracked by holdings", { tracking_mode: "holdings" }, ["tax"]],
    ["one from a file", { source_label: "Snapshot", tracking_mode: "holdings" }, ["tax"]],
    ["an FSA", { kind: "fsa" }, ["tax"]],
    ["a 529", { kind: "education_529" }, ["tax", "history", "beneficiary"]],
  ])("%s", async (_name, change, parts) => {
    await start("Fund", { accounts: [account("Fund", change)] });
    expect(field("Name").value).toBe("Fund");
    expect(document.activeElement).toBe(field("Name"));
    expect([
      list("How it's taxed") && "tax",
      box().queryByRole("group", { name: "Where its history starts" }) && "history",
      list(/^Beneficiary/) && "beneficiary",
    ].filter(Boolean)).toEqual(parts);
  });

  test("untouched, it can't be saved and just closes", async () => {
    const { sent } = await start("Fund", { accounts: [account("Fund")] });
    expect(box().getByRole("button", { name: "Save" }).getAttribute("aria-disabled")).toBe("true");
    expect(box().queryByRole("button", { name: "Discard" })).toBeNull();
    await save();
    await userEvent.click(box().getByRole("button", { name: "Close" }));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(document.activeElement).toBe(row("Fund").getByRole("button", { name: "Edit Fund" }));
    expect(sent()).toEqual([]);
  });

  test("changed, closing asks first, and Discard puts it back", async () => {
    await start("Fund", { accounts: [account("Fund")] });
    await type("Name", "Other");
    await userEvent.click(box().getByRole("button", { name: "Close" }));
    const question = within(screen.getByRole("dialog", { name: "Save your changes?" }));
    expect(question.getByText("You changed “Fund” and haven't saved it.")).not.toBeNull();
    await userEvent.click(question.getByRole("button", { name: "Cancel" }));
    await userEvent.click(box().getByRole("button", { name: "Discard" }));
    expect(field("Name").value).toBe("Fund");
  });

  test("with no adult there's nobody to pick", async () => {
    await start("Fund", { accounts: [account("Fund")], people: [emma] });
    expect(box().queryByRole("group", { name: "Who owns it" })).toBeNull();
  });
});

describe("the name", () => {
  const long = "A made-up brokerage with forty-four letters.";

  test("a longer one from a file shows whole, and isn't sent with another change", async () => {
    expect(long).toHaveLength(44);
    const { bodies } = await start(long, { accounts: [account(long)] });
    expect(field("Name").value).toBe(long);
    await own("Sam");
    await save();
    expect(bodies()).toEqual([{ owners: owns(2), confirmed: true }]);
    expect(shut()).toBe(true);
    expect(rowWords(long)).not.toBeNull();
  });

  test("changed, it's 1 to 25 characters", async () => {
    const { bodies } = await start("Fund", { accounts: [account("Fund")] });
    await type("Name", "W".repeat(26));
    await save();
    expect(wrong()).toEqual(["Use 25 characters or fewer."]);
    expect(document.activeElement).toBe(field("Name"));
    expect(bodies()).toEqual([]);
    await type("Name", ` ${"W".repeat(25)} `);
    expect(wrong()).toEqual([]);
    await save();
    expect(bodies()).toEqual([{ name: "W".repeat(25) }]);
    expect(rowWords("W".repeat(25))).not.toBeNull();
  });

  test.each([
    ["Quicken", "Quicken"],
    ["Snapshot", "the file"],
  ])("emptied, it goes back to what %s calls it, and says so", async (source_label, what) => {
    const { bodies } = await start("Mine", {
      accounts: [account("Mine", { imported_name: "THEIRS", name_set_by_user: true, source_label })],
    });
    const called = `${what[0].toUpperCase()}${what.slice(1)} calls it “THEIRS”.`;
    expect(box().getByText(called)).not.toBeNull();
    await type("Name", "");
    expect(box().getByText(`Saving puts back what ${what} calls it: “THEIRS”.`)).not.toBeNull();
    await save();
    expect(bodies()).toEqual([{ name: null }]);
    expect(rowWords("THEIRS")).not.toBeNull();
  });
});

describe("who owns it", () => {
  test("offers the adults, Both, then the dependents, but none of those for a 529", async () => {
    const { bodies } = await start("Fund", { accounts: [account("Fund")], people: family });
    expect(ownersThere()).toEqual(["Alex", "Sam", "Both", "Emma"]);
    await choose("How it's taxed", "529");
    expect(ownersThere()).toEqual(["Alex", "Sam"]);
    await choose("How it's taxed", "Roth");
    expect(ownersThere()).toEqual(["Alex", "Sam", "Emma"]);
    await own("Emma");
    await save();
    expect(bodies()).toEqual([
      { owners: owns(9), kind: "retirement", tax_part: "roth", plan_type: null, confirmed: true },
    ]);
    expect(owners("Fund")).toEqual(["Alex", "Sam", "Emma*"]);
  });

  test("a type that Both can't have asks for one of them, and gives Both back with the type", async () => {
    const { bodies } = await start("Fund", { accounts: [account("Fund", { owners: owns(1, 2) })] });
    await choose("How it's taxed", "HSA");
    const joint = "This kind of account can't be joint. Pick Alex or Sam.";
    expect(wrong()).toEqual([joint]);
    expect(ownersThere()).toEqual(["Alex", "Sam"]);
    await save();
    expect(bodies()).toEqual([]);
    expect(document.activeElement?.textContent).toBe("Alex");
    await choose("How it's taxed", "Taxable");
    expect(wrong()).toEqual([]);
    expect(ownersThere()).toEqual(["Alex", "Sam", "Both*"]);
    await choose("How it's taxed", "HSA");
    await own("Sam");
    await save();
    expect(bodies()).toEqual([{ owners: owns(2), kind: "hsa", confirmed: true }]);
  });

  test("with no type chosen, Both is there only if the account as it is can be joint", async () => {
    const sweep = account("Sweep", { kind: "fsa", owners: owns(1), holds_investments: true });
    const { bodies } = await start("Sweep", { accounts: [sweep, account("New", { kind: null })] });
    expect(shown("How it's taxed")).toBe("Choose…");
    expect(ownersThere()).toEqual(["Alex*", "Sam"]);
    await choose("How it's taxed", "Taxable");
    await own("Both");
    await choose("How it's taxed", "Choose…");
    expect(ownersThere()).toEqual(["Alex", "Sam"]);
    expect(wrong()).toEqual(["This kind of account can't be joint. Pick Alex or Sam."]);
    await save();
    expect(bodies()).toEqual([]);

    await userEvent.click(box().getByRole("button", { name: "Discard" }));
    await userEvent.click(box().getByRole("button", { name: "Close" }));
    await edit("New");
    expect(ownersThere()).toEqual(["Alex", "Sam", "Both"]);
  });

  test("three owners show as text, and stay unless another is picked", async () => {
    const three = [1, 2, 3].map((person_id) => ({ person_id, share: "0.3333" }));
    const { bodies, store } = await start("Fund", {
      accounts: [account("Fund", { owners: three })],
      people: [alex, sam, kim],
    });
    expect(box().getByText("Alex 33.33%, Sam 33.33%, Kim 33.33%")).not.toBeNull();
    expect(ownersThere()).toEqual(["Alex", "Sam", "Kim"]);
    await type("Name", "Ours");
    await save();
    expect(bodies()).toEqual([{ name: "Ours", confirmed: true }]);
    expect(store.accounts[0].owners).toEqual(three);
    await edit("Ours");
    await own("Kim");
    await save();
    expect(bodies()[1]).toEqual({ owners: owns(3) });
  });

  const shares = (a: string, b: string) => [
    { person_id: 1, share: a },
    { person_id: 2, share: b },
  ];
  test.each([
    ["33.33", "66.67", "0.3333", "0.6667"],
    ["60", "40", "0.6", "0.4"],
    ["99.99", "0.01", "0.9999", "0.0001"],
  ])("shares of %s and %s are sent as %s and %s", async (a, b, first, second) => {
    const { bodies } = await start("Fund", { accounts: [account("Fund")] });
    await own("Both");
    expect([field("Alex's share (%)").value, field("Sam's share (%)").value]).toEqual(["50", "50"]);
    await type("Alex's share (%)", a);
    await type("Sam's share (%)", b);
    await save();
    expect(bodies()).toEqual([{ owners: shares(first, second), confirmed: true }]);
  });

  test.each([
    ["50", "49.99", "The shares add up to 99.99%. They need to add up to 100%."],
    ["0", "100", "Enter both shares as numbers above zero, like 50."],
    ["abc", "50", "Enter both shares as numbers above zero, like 50."],
    ["", "100", "Enter both shares as numbers above zero, like 50."],
    ["33.333", "66.667", "Enter each share with up to two decimals, like 33.33."],
  ])("shares of %s and %s aren't", async (a, b, words) => {
    const { bodies } = await start("Fund", { accounts: [account("Fund", { owners: owns(1, 2) })] });
    await type("Alex's share (%)", a);
    await type("Sam's share (%)", b);
    await save();
    expect(wrong()).toEqual([words]);
    expect(document.activeElement).toBe(field("Alex's share (%)"));
    expect(bodies()).toEqual([]);
  });

  test.each([
    ["a sum marks both", "50", "49.99", ["Alex", "Sam"]],
    ["one that's wrong is marked alone", "50", "abc", ["Sam"]],
    ["two that are wrong are both marked", "0", "33.333", ["Alex", "Sam"]],
  ])("a mistake in the shares: %s", async (_name, a, b, about) => {
    await start("Fund", { accounts: [account("Fund", { owners: owns(1, 2) })] });
    await type("Alex's share (%)", a);
    await type("Sam's share (%)", b);
    expect(marked()).toEqual([]); // still typing
    await save();
    const labels = about.map((who) => `${who}'s share (%)`);
    expect(marked()).toEqual(labels.map((label) => [label, ...wrong()]));
    expect(document.activeElement).toBe(field(labels[0]));
    await userEvent.type(field("Alex's share (%)"), "1");
    expect(marked()).toEqual([]);
  });

  test("shares stay with the two they were typed for, though the members change", async () => {
    let now = [alex, sam];
    let no = true;
    const { bodies } = await start("Fund", {
      accounts: [account("Fund")],
      answer: (method, path) => {
        if (method === "GET" && path.endsWith("/people")) return Response.json({ people: now });
        return method === "PATCH" && no ? refused(422, "invalid", "An owner was not found.") : undefined;
      },
    });
    await own("Both");
    await type("Alex's share (%)", "60");
    await type("Sam's share (%)", "40");
    now = [kim, { ...kim, id: 4, name: "Lee" }];
    act(() => void window.dispatchEvent(new Event("visibilitychange")));
    await waitFor(() => expect(owners("Fund")).toEqual(["Kim", "Lee", "Both"])); // the row behind
    const typed = [{ owners: shares("0.6", "0.4"), confirmed: true }];
    await save();
    expect(bodies()).toEqual(typed);
    expect(wrong()).toEqual(["An owner was not found."]);
    expect(ownersThere()).toEqual(["Alex", "Sam", "Both*"]);
    expect([field("Alex's share (%)").value, field("Sam's share (%)").value]).toEqual(["60", "40"]);
    no = false;
    await save();
    expect(bodies()).toEqual([...typed, ...typed]);
  });

  test("finer shares it already has show whole, and aren't sent unless they're changed", async () => {
    const fine = shares("0.33333", "0.66667");
    const { bodies, store } = await start("Fund", { accounts: [account("Fund", { owners: fine })] });
    expect(field("Alex's share (%)").value).toBe("33.333");
    await type("Name", "Ours");
    await save();
    expect(bodies()).toEqual([{ name: "Ours", confirmed: true }]);
    expect(store.accounts[0].owners).toEqual(fine);
  });
});

describe("the rest of it", () => {
  test("where its history starts", async () => {
    const { bodies } = await start("Fund", { accounts: [account("Fund", checked)] });
    const group = within(box().getByRole("group", { name: "Where its history starts" }));
    expect(group.getByText("A change takes effect the next time Quicken is read.")).not.toBeNull();
    expect(group.getByRole<HTMLInputElement>("radio", { name: /^Every transaction/ }).checked).toBe(true);
    await userEvent.click(group.getByRole("radio", { name: /^Quicken's tax lots today/ }));
    await save();
    expect(bodies()).toEqual([{ opening_mode: "quicken_lots" }]);
  });

  test("a new 529 and who it's for go together", async () => {
    const { bodies } = await start("Fund", {
      accounts: [account("Fund", checked)],
      people: family,
    });
    await choose("How it's taxed", "529");
    expect([...list(/^Beneficiary/)!.options].map((each) => each.textContent)).toEqual(["Not set", "Emma"]);
    await choose(/^Beneficiary/, "Emma");
    await save();
    expect(bodies()).toEqual([{ kind: "education_529", beneficiary_id: 9 }]);
    expect(rowWords("Fund")).toContain("For Emma");
    await edit("Fund");
    await choose(/^Beneficiary/, "Not set");
    await save();
    expect(bodies()[1]).toEqual({ beneficiary_id: null });
  });

  test("a beneficiary who's no longer a dependent stays until changed", async () => {
    const { bodies, store } = await start("College", {
      accounts: [account("College", { ...checked, kind: "education_529", beneficiary_id: 9 })],
      people: [alex, sam, { ...emma, is_dependent: false }],
    });
    expect(shown(/^Beneficiary/)).toBe("Emma");
    expect(box().getByText("Add a dependent in Settings, under Household, to pick one.")).not.toBeNull();
    await type("Name", "School");
    await save();
    expect(bodies()).toEqual([{ name: "School" }]);
    expect(store.accounts[0].beneficiary_id).toBe(9);
  });

  test("a bank account that holds investments can be made what it is, and checked off", async () => {
    const { bodies } = await start("Sweep", {
      accounts: [
        account("Sweep", { ...checked, kind: "bank", account_type: "CASH", holds_investments: true }),
      ],
    });
    expect(shown("How it's taxed")).toBe("Choose…");
    await choose("How it's taxed", "Taxable");
    await save();
    expect(bodies()).toEqual([{ kind: "brokerage", confirmed: true }]);
    expect(heading()).toBe("All accounts are checked");
  });

  test.each<[string, Partial<Account>, object]>([
    ["with no owner it isn't checked off", {}, { name: "New" }],
    ["with no tax type it isn't", { kind: null, owners: owns(1) }, { name: "New" }],
    ["with both it is", { owners: owns(1) }, { name: "New", confirmed: true }],
    ["a card needs only an owner", { kind: "credit_card", owners: owns(1) }, { name: "New", confirmed: true }],
    ["checked before, it isn't sent again", checked, { name: "New" }],
    // It can't be checked off here, so that isn't asked: the server would refuse the name too.
    [
      "a card with investments is saved without it",
      { ...checked, kind: "credit_card", holds_investments: true },
      { name: "New" },
    ],
  ])("%s", async (_name, change, body) => {
    const { bodies } = await start("Fund", { accounts: [account("Fund", change)] });
    await type("Name", "New");
    await save();
    expect(bodies()).toEqual([body]);
    expect(shut()).toBe(true);
  });

  // With no part it isn't counted in net worth. Confirming it is what adds one.
  test("checked before but with no tax part, it's to check, and a rename checks it off", async () => {
    const { bodies, store } = await start("Fund", {
      accounts: [account("Fund", { ...checked, sources: [] })],
    });
    expect(store.accounts[0].to_check).toBe(true);
    await type("Name", "New");
    await save();
    expect(bodies()).toEqual([{ name: "New", confirmed: true }]);
    expect(store.accounts[0].sources.map(({ kind }) => kind)).toEqual(["whole"]);
    expect(heading()).toBe("All accounts are checked");
  });
});

describe("changed since it was opened", () => {
  const discard = async () => {
    await userEvent.click(box().getByRole("button", { name: "Discard" }));
    await settle();
  };
  const isOff = (name: string) =>
    box().getByRole("button", { name }).getAttribute("aria-disabled") === "true";
  const parts = (preTax: string, roth: string, as_of = "2026-10-01") => ({
    ...retirement("401k", ...[source("pre_tax", preTax), source("roth", roth)].map((part) => ({ ...part, as_of }))),
  });
  const split = parts("70", "30");
  const uneven = [{ person_id: 1, share: "0.6" }, { person_id: 2, share: "0.4" }];

  test.each<[string, Partial<Account>, string | null, Partial<Account>]>([
    ["the name", checked, null, { name: "Theirs" }],
    ["the owner", checked, null, { owners: owns(2) }],
    ["the shares", { owners: owns(1, 2) }, null, { owners: uneven }],
    ["the type, which took the owner", { owners: owns(1) }, "HSA", { kind: "hsa", owners: [] }],
    ["an owner and a type, where there were none", { kind: null }, null, { kind: "brokerage", owners: owns(2) }],
    ["one type, now a mix", { ...checked, ...retirement("401k", source("pre_tax")) }, "Roth", split],
    ["the amounts", { ...checked, ...split }, null, parts("80", "20")],
    ["only the statement's date", { ...checked, ...split }, null, {
      sources: split.sources.map((part) => ({ ...part, as_of: "2026-11-01" })),
    }],
    ["where its history starts", checked, null, { opening_mode: "quicken_lots" }],
  ])("%s: Save is refused, says so, and what's typed stays", async (_what, before, choice, theirs) => {
    const it = account("Fund", before);
    const { bodies, change, store } = await start("Fund", { accounts: [it] });
    await type("Name", "Mine");
    if (choice) await choose("How it's taxed", choice);
    change(it.id, theirs);
    const now = store.accounts[0];
    await readAgain(); // the page has it, and the window hasn't shown it
    expect(wrong()).toEqual([]);
    await save();
    expect(wrong()).toEqual([CHANGED]);
    expect(store.accounts[0]).toEqual(now);
    expect(field("Name").value).toBe("Mine");
    if (choice) expect(shown("How it's taxed")).toBe(choice);
    expect([isOff("Save"), isOff("Discard")]).toEqual([true, false]);
    await save();
    expect(bodies()).toHaveLength(1);
  });

  test("a new price doesn't stop a Save", async () => {
    const it = account("Fund", checked);
    const { change, store } = await start("Fund", { accounts: [it] });
    await type("Name", "Mine");
    change(it.id, { value: "2000" });
    await save();
    expect(shut()).toBe(true);
    expect(store.accounts[0].name).toBe("Mine");
  });

  test("two Saves in a row work, before the list is read again", async () => {
    let reads = 0;
    const { store } = await start("Fund", {
      accounts: [account("Fund", checked)],
      answer: (method, path) =>
        method === "GET" && path.endsWith("/accounts") && (reads += 1) > 1 ? held().answer : undefined,
    });
    await type("Name", "One");
    await save();
    await edit("One");
    await type("Name", "Two");
    await save();
    expect(shut()).toBe(true);
    expect(store.accounts[0].name).toBe("Two");
  });

  test("Discard reads the account again, shows what it has now, and Save works again", async () => {
    const it = account("Fund", { owners: owns(1) });
    const { bodies, change, store } = await start("Fund", { accounts: [it] });
    await type("Name", "Mine");
    change(it.id, { kind: "hsa" });
    await save();
    change(it.id, { owners: owns(2) }); // the page hasn't read this one
    await discard();
    expect(wrong()).toEqual([]);
    expect([field("Name").value, shown("How it's taxed"), ownersThere()]).toEqual(
      ["Fund", "HSA", ["Alex", "Sam*"]],
    );
    expect(isOff("Save")).toBe(true);
    await type("Name", "Mine");
    await save();
    expect(bodies()[1]).toEqual({ name: "Mine", confirmed: true });
    expect(store.accounts[0]).toMatchObject({ name: "Mine", kind: "hsa", owners: owns(2) });
    expect(shut()).toBe(true);
  });

  test("with nothing typed any more Discard is still there, and Close doesn't ask", async () => {
    const it = account("Fund", checked);
    const { change } = await start("Fund", { accounts: [it] });
    await type("Name", "Mine");
    change(it.id, { name: "Theirs" });
    await save();
    await type("Name", "Fund");
    expect(wrong()).toEqual([CHANGED]);
    expect([isOff("Save"), isOff("Discard")]).toEqual([true, false]);
    await userEvent.click(box().getByRole("button", { name: "Close" }));
    expect(screen.queryByRole("dialog")).toBeNull();
    await edit("Theirs");
    expect(wrong()).toEqual([]);
  });

  test("while Discard reads nothing can be typed, and it can be closed; unread, all stays", async () => {
    let reading: ReturnType<typeof held> | null = null;
    const it = account("Fund", checked);
    const { change } = await start("Fund", {
      accounts: [it],
      answer: (method, path) =>
        method === "GET" && path.endsWith("/accounts") ? reading?.answer : undefined,
    });
    await type("Name", "Mine");
    change(it.id, { name: "Theirs" });
    await save();
    reading = held();
    await discard();
    expect(field("Name").readOnly).toBe(true);
    reading.release(lost());
    await waitFor(() => expect(field("Name").readOnly).toBe(false));
    expect(field("Name").value).toBe("Mine");
    expect(wrong()).toEqual([CHANGED]);
    reading = held();
    await discard();
    await userEvent.click(box().getByRole("button", { name: "Close" }));
    await userEvent.click(
      within(screen.getByRole("dialog", { name: "Save your changes?" })).getByRole("button", {
        name: "Discard",
      }),
    );
    expect(shut()).toBe(true);
  });

  // A Save nobody answered. `land` carries it out late; the page has read the list before that.
  async function lostSave(before: Partial<Account>, act: () => Promise<unknown>) {
    let isLost = true;
    let land = (): unknown => undefined;
    const it = account("Fund", before);
    const made = await start("Fund", {
      accounts: [it],
      answer: (method, path, body) => {
        if (method !== "PATCH" || !isLost) return undefined;
        land = () => made.carryOut(method, path, body);
        return lost();
      },
    });
    await act();
    await save();
    expect(wrong()).toEqual([MAYBE]);
    isLost = false;
    return { ...made, id: it.id, land: () => land() };
  }

  test("no answer, and it was saved: Save again is refused, and Discard shows it", async () => {
    const { bodies, land, store } = await lostSave({ owners: owns(1) }, async () => {
      await type("Name", "Mine");
      await own("Sam");
      await choose("How it's taxed", "HSA");
    });
    land();
    await readAgain();
    await waitFor(() => expect(owners("Mine")).toContain("Sam*"));
    expect([wrong(), field("Name").value]).toEqual([[MAYBE], "Mine"]); // nothing's worked out
    await save();
    expect(wrong()).toEqual([CHANGED]);
    expect(bodies()).toHaveLength(2);
    await discard();
    expect([field("Name").value, shown("How it's taxed"), ownersThere(), wrong()]).toEqual(
      ["Mine", "HSA", ["Alex", "Sam*"], []],
    );
    expect(isOff("Save")).toBe(true);
    expect(store.accounts[0].mapping_confirmed).toBe(true);
  });

  test("no answer, and it wasn't saved: Save again saves it", async () => {
    const { store } = await lostSave(checked, () => type("Name", "Mine"));
    await save();
    expect(shut()).toBe(true);
    expect(store.accounts[0].name).toBe("Mine");
  });

  test("no answer, saved, then renamed by someone else: their name stays", async () => {
    const { change, id, land, store } = await lostSave(checked, () => type("Name", "Mine"));
    land();
    change(id, { name: "Theirs" });
    await readAgain();
    await save();
    expect(wrong()).toEqual([CHANGED]);
    expect(store.accounts[0].name).toBe("Theirs");
  });

  test("no answer, not saved, and someone else makes the same change: it isn't called saved", async () => {
    const { change, id } = await lostSave(checked, () => own("Sam"));
    change(id, { owners: owns(2) });
    await readAgain();
    expect(wrong()).toEqual([MAYBE]);
    await save();
    expect([wrong(), shut()]).toEqual([[CHANGED], false]);
  });

  test("no answer about a new date: sent again, it doesn't put the amounts back over new ones", async () => {
    const { change, id, store } = await lostSave({ ...checked, ...split }, async () =>
      setDate("2026-12-01"),
    );
    change(id, parts("80", "20"));
    await readAgain();
    await save();
    expect(wrong()).toEqual([CHANGED]);
    expect(store.accounts[0].sources.map(({ balance }) => balance)).toEqual(["80", "20"]);
  });

  test("no answer, saved late, and the name emptied: it isn't called saved with nothing to send", async () => {
    const { land, store } = await lostSave(checked, () => type("Name", "Mine"));
    land();
    await type("Name", ""); // what it was called to begin with
    await save();
    expect([wrong(), shut()]).toEqual([[CHANGED], false]);
    expect(store.accounts[0].name).toBe("Mine");
  });

  // Neither can be sent, so only the version tells them from a change that was undone.
  test.each<[string, Partial<Account>]>([
    ["After-tax", { ...checked, ...retirement(null, source("after_tax")) }],
    ["Choose…", { ...checked, kind: null }],
  ])("no answer, saved late, and back to %s: it isn't called saved", async (was, before) => {
    const { bodies, land, store } = await lostSave(before, () => choose("How it's taxed", "Roth"));
    land();
    await choose("How it's taxed", was);
    expect(isOff("Save")).toBe(true);
    await type("Name", "Mine");
    await save();
    expect(wrong()).toEqual([CHANGED]);
    expect(bodies()).toHaveLength(2);
    expect(store.accounts[0].name).toBe("Fund");
    await discard();
    expect(shown("How it's taxed")).toBe("Roth");
  });
});

describe("a window that isn't saved", () => {
  test("refused: it stays with what's typed, and the row says nothing", async () => {
    let no = true;
    const { bodies } = await start("Fund", {
      accounts: [account("Fund", checked)],
      answer: (method) =>
        method === "PATCH" && no ? refused(422, "invalid", "The server's words.") : undefined,
    });
    await type("Name", "Other");
    await save();
    expect(wrong()).toEqual(["The server's words."]);
    expect(field("Name").value).toBe("Other");
    expect(page().queryAllByText("The server's words.")).toEqual([]);
    no = false;
    await save();
    expect(shut()).toBe(true);
    expect(bodies()).toEqual([{ name: "Other" }, { name: "Other" }]);
  });

  test("a failure goes when the window's closed, and isn't there when it's opened again", async () => {
    await start("Fund", {
      accounts: [account("Fund", checked)],
      answer: (method) => (method === "PATCH" ? lost() : undefined),
    });
    await type("Name", "Other");
    await save();
    expect(wrong()).toEqual([MAYBE]);
    await userEvent.click(box().getByRole("button", { name: "Close" }));
    await userEvent.click(
      within(screen.getByRole("dialog", { name: "Save your changes?" })).getByRole("button", {
        name: "Discard",
      }),
    );
    expect(said("Fund")).toEqual([]);
    await edit("Fund");
    expect(wrong()).toEqual([]);
  });

  test("a sign-in check that fails leaves what's typed", async () => {
    let down = false;
    await start("Fund", {
      accounts: [account("Fund", checked)],
      answer: (_method, path) =>
        down && path === "/api/auth/state" ? refused(503, "busy", "text") : undefined,
    });
    await type("Name", "Half-typed");
    down = true;
    act(() => focusManager.setFocused(false));
    act(() => focusManager.setFocused(true));
    await screen.findByRole("button", { name: "Try again" });
    expect(field("Name").value).toBe("Half-typed");
    down = false;
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    await settle();
    expect(field("Name").value).toBe("Half-typed");
  });

  test("late, it can be closed, and the row says how it went", async () => {
    const slow = held();
    const { sent } = await start("Fund", {
      accounts: [account("Fund", checked), account("Next", checked)],
      answer: (method) => (method === "PATCH" ? slow.answer : undefined),
    });
    await type("Name", "Other");
    await waitTooLong(() => fireEvent.click(box().getByRole("button", { name: "Save" })));
    await save(); // waits still
    await userEvent.click(box().getByRole("button", { name: "Close" }));
    expect(row("Fund").getByText(NOT_YET)).not.toBeNull();
    await userEvent.click(row("Fund").getByRole("button", { name: "Edit Fund" }));
    expect(shut()).toBe(true);
    await edit("Next");
    slow.release(refused(422, "invalid", "The server's words."));
    await waitFor(() =>
      expect(screen.getByRole("main").textContent).toContain("The server's words."),
    );
    expect(shut()).toBe(false); // the other account's
    expect(field("Name").value).toBe("Next");
    expect(sent()).toHaveLength(1);
  });
});

describe("a mix", () => {
  const amounts = (preTax = "1250.50", roth = "300") => ({
    sources: {
      sources: [
        { kind: "pre_tax", bucket_key: "tax_deferred", balance: preTax },
        { kind: "roth", bucket_key: "tax_free", balance: roth },
      ],
      source_note: "From a statement",
      as_of: "2026-12-01",
    },
  });
  const work = (plan: string | null, change: Partial<Account> = {}) =>
    account("Work", { ...retirement(plan, source("pre_tax")), ...change });
  const mixed = (change: Partial<Account> = {}) =>
    account("Work", { ...retirement("401k", source("pre_tax", "70"), source("roth", "30")), ...change });

  async function fill(preTax = "1,250.50", roth = "$300", on = "2026-12-01") {
    await type("Pre-tax ($)", preTax);
    await type("Roth ($)", roth);
    if (on) setDate(on);
  }

  test("on a row it opens the window there, and Save sends the amounts and the check at once", async () => {
    const it = work("401k", { owners: owns(1) });
    const { sent, store } = serveAccounts({ accounts: [it] });
    await openPage();
    await pick("Work", "A mix…");
    expect(sent()).toEqual([]);
    expect(taxShown("Work")).toBe("Tax-deferred"); // until it's saved
    expect(shown("How it's taxed")).toBe("A mix…");
    expect(document.activeElement).toBe(field("Pre-tax ($)"));
    await fill();
    await save();
    // It's a 401(k) already, so there's no type to send.
    expect(sent()).toEqual([["PATCH", it.id, { ...amounts(), confirmed: true }]]);
    expect(shut()).toBe(true);
    expect(taxShown("Work")).toBe("A mix…");
    expect(store.accounts[0].plan_type).toBe("401k");
    expect(heading()).toBe("All accounts are checked");
    expect(document.activeElement).toBe(tax("Work"));
  });

  test.each<[string, Partial<Account>, object]>([
    ["a brokerage", {}, { kind: "retirement", plan_type: null }],
    ["a 409A", retirement("409a", source("pre_tax")), { kind: "retirement", plan_type: null }],
    ["a traditional IRA", retirement("traditional_ira", source("pre_tax")), { kind: "retirement", plan_type: null }],
    ["a 403(b)", retirement("403b", source("pre_tax")), {}],
  ])("%s made a mix sends its type too, with a plan that allows it", async (_name, change, type) => {
    const { bodies } = await start("Work", { accounts: [account("Work", { ...change, ...checked })] });
    await choose("How it's taxed", "A mix…");
    await fill();
    await save();
    expect(bodies()).toEqual([{ ...type, ...amounts() }]);
    expect(shut()).toBe(true);
  });

  const day = (from: number) => {
    const then = new Date();
    then.setDate(then.getDate() + from);
    return `${then.getFullYear()}-${String(then.getMonth() + 1).padStart(2, "0")}-${String(then.getDate()).padStart(2, "0")}`;
  };
  test.each([
    ["one amount", "100", "", day(0), "Enter at least two amounts. If it's all one kind, pick that kind above."],
    ["a second of zero", "100", "0", day(0), "Enter at least two amounts. If it's all one kind, pick that kind above."],
    ["no number", "abc", "1", day(0), "Enter amounts in numbers, like 1,250.00."],
    ["no date", "1", "1", "", "Enter the date on the statement."],
    ["a date to come", "1", "1", day(1), "The statement's date can't be in the future."],
    ["a mistyped year", "1", "1", "0026-12-01", "Check the year."],
  ])("%s isn't sent", async (_name, preTax, roth, on, words) => {
    const { bodies } = await start("Work", { accounts: [work("401k", checked)] });
    await choose("How it's taxed", "A mix…");
    await fill(preTax, roth, on);
    await save();
    expect(wrong()).toEqual([words]);
    expect(bodies()).toEqual([]);
    expect(document.activeElement).toBe(
      /date|year/.test(words) ? date() : field("Pre-tax ($)"),
    );
  });

  describe.each(["the row", "the window"])("an account with no type and no tax part, from %s", (from) => {
    async function begin() {
      const made = serveAccounts({ accounts: [account("Work", { kind: null, sources: [] })] });
      await openPage();
      if (from === "the row") {
        await pick("Work", "A mix…");
      } else {
        await edit("Work");
        await choose("How it's taxed", "A mix…");
      }
      await own("Alex");
      return made;
    }

    test("with nothing typed it isn't sent, and says what's missing", async () => {
      const { sent, store } = await begin();
      await save();
      expect(sent()).toEqual([]);
      expect(wrong()).toEqual([
        "Enter at least two amounts. If it's all one kind, pick that kind above.",
        "Enter the date on the statement.",
      ]);
      expect(store.accounts[0].to_check).toBe(true);
    });

    test("with two amounts and a date it saves once, with them", async () => {
      const { sent, store } = await begin();
      await fill();
      await save();
      expect(sent().map(([, , body]) => body)).toEqual([
        { owners: owns(1), kind: "retirement", plan_type: null, ...amounts(), confirmed: true },
      ]);
      expect(shut()).toBe(true);
      expect(store.accounts[0].sources).toHaveLength(2);
    });
  });

  test.each([
    ["too few marks them all", "100", "", ["Pre-tax ($)", "Roth ($)", "After-tax ($)"]],
    ["one that's no number is marked alone", "100", "abc", ["Roth ($)"]],
  ])("a mistake in the amounts: %s", async (_name, preTax, roth, labels) => {
    await start("Work", { accounts: [work("401k", checked)] });
    await choose("How it's taxed", "A mix…");
    await fill(preTax, roth, day(0));
    await save();
    expect(marked()).toEqual(labels.map((label) => [label, ...wrong()]));
    expect(document.activeElement).toBe(field(labels[0]));
    await userEvent.type(field("After-tax ($)"), "1");
    expect(marked()).toEqual([]);
  });

  test("today's date is fine, and a half-typed one is asked for", async () => {
    const { bodies } = await start("Work", { accounts: [work("401k", checked)] });
    await choose("How it's taxed", "A mix…");
    await fill("1", "1", "");
    Object.defineProperty(date(), "validity", { configurable: true, value: { badInput: true } });
    await save();
    expect(wrong()).toEqual(["Enter the full date."]);
    Object.defineProperty(date(), "validity", { configurable: true, value: { badInput: false } });
    setDate(day(0));
    await save();
    expect(bodies()).toHaveLength(1);
  });

  test("refused: everything typed stays, nothing's saved, and Save sends it all again", async () => {
    let no = true;
    const { bodies } = await start("Work", {
      accounts: [account("Work", { owners: owns(1) })],
      answer: (method) =>
        method === "PATCH" && no ? refused(422, "invalid", "The server's words.") : undefined,
    });
    await type("Name", "Mine");
    await own("Sam");
    await choose("How it's taxed", "A mix…");
    await fill();
    await save();
    expect(wrong()).toEqual(["The server's words."]);
    expect(field("Name").value).toBe("Mine");
    expect(ownersThere()).toEqual(["Alex", "Sam*"]);
    expect(shown("How it's taxed")).toBe("A mix…");
    expect([field("Pre-tax ($)").value, field("Roth ($)").value]).toEqual(["1,250.50", "$300"]);
    expect(date().value).toBe("2026-12-01");
    expect([taxShown("Work"), owners("Work")]).toEqual(["Taxable", ["Alex*", "Sam", "Both"]]);
    expect(page().getByText("1 account to check")).not.toBeNull();
    no = false;
    await save();
    const all = {
      name: "Mine",
      owners: owns(2),
      kind: "retirement",
      plan_type: null,
      ...amounts(),
      confirmed: true,
    };
    expect(bodies()).toEqual([all, all]);
    expect(shut()).toBe(true);
    expect(heading()).toBe("All accounts are checked");
  });

  test("Discard after a refusal shows what Duckets has, with nothing to save", async () => {
    const it = account("Work", { owners: owns(1) });
    const { change } = await start("Work", {
      accounts: [it],
      answer: (method) => (method === "PATCH" ? refused(503, "busy", "Busy.") : undefined),
    });
    await choose("How it's taxed", "A mix…");
    await fill();
    change(it.id, { name: "Theirs" });
    await save();
    await userEvent.click(box().getByRole("button", { name: "Discard" }));
    expect([field("Name").value, shown("How it's taxed")]).toEqual(["Theirs", "Taxable"]);
    expect(wrong()).toEqual([]);
    expect(box().getByRole("button", { name: "Save" }).getAttribute("aria-disabled")).toBe("true");
    await userEvent.click(box().getByRole("button", { name: "Close" }));
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  test("back to a 529 after a refusal, who it's for is still there and nothing's to save", async () => {
    const { bodies, store } = await start("Work", {
      accounts: [account("Work", { ...checked, kind: "education_529", beneficiary_id: 9 })],
      people: family,
      answer: (method) => (method === "PATCH" ? refused(503, "busy", "Busy.") : undefined),
    });
    await choose("How it's taxed", "A mix…");
    await fill();
    await save();
    await choose("How it's taxed", "529");
    expect(shown(/^Beneficiary/)).toBe("Emma");
    expect(store.accounts[0].beneficiary_id).toBe(9);
    await save();
    expect(bodies()).toHaveLength(1);
  });

  test("closed after a refusal, it's as it was and still to check", async () => {
    await start("Work", {
      accounts: [account("Work", { owners: owns(1) })],
      answer: (method) => (method === "PATCH" ? refused(503, "busy", "Busy.") : undefined),
    });
    await choose("How it's taxed", "A mix…");
    await fill();
    await save();
    await userEvent.click(box().getByRole("button", { name: "Close" }));
    await userEvent.click(
      within(screen.getByRole("dialog", { name: "Save your changes?" })).getByRole("button", {
        name: "Discard",
      }),
    );
    expect(heading()).toBe("1 account to check");
    expect(taxShown("Work")).toBe("Taxable");
  });

  test("the amounts it has are filled in, and aren't sent unless one's changed", async () => {
    const { bodies } = await start("Work", { accounts: [mixed()] });
    expect([field("Pre-tax ($)").value, field("Roth ($)").value, field("After-tax ($)").value]).toEqual(
      ["70", "30", ""],
    );
    expect(date().value).toBe("");
    await own("Sam");
    await save();
    expect(bodies()).toEqual([{ owners: owns(2), confirmed: true }]);

    await edit("Work");
    await type("Roth ($)", "40");
    await save();
    expect(wrong()).toEqual(["Enter the date on the statement."]);
    await type("Roth ($)", "30.00"); // as it was
    await save();
    expect(bodies()).toHaveLength(1);
    await type("Roth ($)", "40");
    setDate("2026-12-01");
    await save();
    expect(bodies()).toHaveLength(2);
  });

  test("a new date alone is sent with the amounts it has, and stays typed if that's refused", async () => {
    const { bodies } = await start("Work", {
      accounts: [mixed(checked)],
      answer: (method) => (method === "PATCH" ? lost() : undefined),
    });
    setDate("2026-12-01");
    await save();
    expect(bodies()).toEqual([amounts("70", "30")]);
    expect(wrong()).toEqual([MAYBE]);
    expect(date().value).toBe("2026-12-01");
  });

  test("two parts with no amounts and no kind: a mix asks for them", async () => {
    const { bodies } = await start("Work", {
      accounts: [account("Work", { kind: null, sources: [source("pre_tax"), source("roth")] })],
    });
    await choose("How it's taxed", "A mix…");
    await save();
    expect(wrong()).toEqual([
      "Enter at least two amounts. If it's all one kind, pick that kind above.",
      "Enter the date on the statement.",
    ]);
    expect(bodies()).toEqual([]);
  });

  test("a part its plan doesn't allow takes the plan away in the same request", async () => {
    const { bodies } = await start("Work", {
      accounts: [
        account("Work", {
          ...retirement("traditional_ira", source("pre_tax", "70"), source("after_tax", "30")),
          ...checked,
        }),
      ],
    });
    await type("Roth ($)", "5");
    setDate("2026-12-01");
    await save();
    expect(bodies()).toMatchObject([
      { kind: "retirement", plan_type: null, sources: { as_of: "2026-12-01" } },
    ]);
    expect(shut()).toBe(true);
  });

  test("leaving one asks first, and again says what saving does", async () => {
    const { bodies, store } = await start("Work", { accounts: [mixed(checked)] });
    await choose("How it's taxed", "Roth");
    const question = () => screen.queryByRole("dialog", { name: "Change Work to Roth?" });
    await userEvent.click(within(question()!).getByRole("button", { name: "Cancel" }));
    expect(shown("How it's taxed")).toBe("A mix…");
    await choose("How it's taxed", "Roth");
    await userEvent.click(within(question()!).getByRole("button", { name: "Change" }));
    expect(question()).toBeNull();
    expect(shown("How it's taxed")).toBe("Roth");
    expect(box().getByText(/Saving removes the amounts in its mix\.$/)).not.toBeNull();
    await choose("How it's taxed", "HSA"); // asked already
    expect(shown("How it's taxed")).toBe("HSA");
    expect(bodies()).toEqual([]);
    await save();
    expect(bodies()).toEqual([{ kind: "hsa" }]);
    expect(store.accounts[0].sources).toHaveLength(1);
  });

  test("two parts and no kind: a mix keeps them as they are, and one type asks first", async () => {
    const loose = account("Work", {
      kind: null,
      owners: owns(1),
      sources: [source("pre_tax", "70"), source("roth", "30")],
    });
    const { bodies, store } = await start("Work", { accounts: [loose] });
    await choose("How it's taxed", "Taxable");
    await userEvent.click(
      within(screen.getByRole("dialog", { name: "Change Work to Taxable?" })).getByRole("button", {
        name: "Cancel",
      }),
    );
    expect(shown("How it's taxed")).toBe("Choose…");
    await choose("How it's taxed", "A mix…");
    await save();
    expect(bodies()).toEqual([{ kind: "retirement", plan_type: null, confirmed: true }]);
    expect(store.accounts[0].sources).toHaveLength(2);
  });

  test("two parts and no kind: back from a mix to no type doesn't ask, and keeps what's typed", async () => {
    const loose = account("Work", {
      kind: null,
      sources: [source("pre_tax", "70"), source("roth", "30")],
    });
    await start("Work", { accounts: [loose] });
    await choose("How it's taxed", "A mix…");
    await type("Pre-tax ($)", "80");
    await choose("How it's taxed", "Choose…");
    expect(screen.getAllByRole("dialog")).toHaveLength(1);
    expect(shown("How it's taxed")).toBe("Choose…");
    await choose("How it's taxed", "A mix…");
    expect(field("Pre-tax ($)").value).toBe("80");
  });

  test("a plan the row took away comes back from the window too", async () => {
    const work = account("Work", { ...checked, ...retirement("409a", source("pre_tax")) });
    const { store } = serveAccounts({ accounts: [work] });
    await openPage();
    await view("All");
    await pick("Work", "Taxable");
    await edit("Work");
    await choose("How it's taxed", "Tax-deferred");
    await save();
    expect(shut()).toBe(true);
    expect(store.accounts[0].plan_type).toBe("409a");
  });
});
