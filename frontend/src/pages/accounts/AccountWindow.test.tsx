import { focusManager } from "@tanstack/react-query";
import { act, fireEvent, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import { held, lost, NOT_YET, refused, type Row, settle, waitTooLong } from "../settings/testing";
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
const DIDNT = "That didn't save. Try again.";
const MAYBE = "Duckets didn't answer, so this may not be saved.";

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

  test("checked before and still to check: with no answer, it isn't called saved until it's not", async () => {
    let answers: "lost" | "saved" = "lost";
    const it = account("Fund", { ...checked, sources: [] });
    const made = await start("Fund", {
      accounts: [it],
      answer: (method, path, body) => {
        if (method !== "PATCH") return undefined;
        if (answers === "saved") made.carryOut(method, path, body);
        return lost();
      },
    });
    await type("Name", "New");
    made.change(it.id, { name: "New" }); // someone else, the same: only the check is left to send
    act(() => void window.dispatchEvent(new Event("visibilitychange")));
    await waitFor(() => expect(rowWords("New")).not.toBeNull());
    await save();
    await waitFor(() => expect(wrong()).toEqual([DIDNT]));
    answers = "saved";
    await save();
    await waitFor(() => expect(shut()).toBe(true));
    expect(made.bodies()).toEqual([{ confirmed: true }, { confirmed: true }]);
    expect(heading()).toBe("All accounts are checked");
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

  test("what someone else changed meanwhile isn't put back", async () => {
    const fund = account("Fund", { ...checked, imported_name: "FUND" });
    const { bodies, change } = await start("Fund", { accounts: [fund] });
    change(fund.id, { name: "Theirs", opening_mode: "quicken_lots" });
    act(() => void window.dispatchEvent(new Event("visibilitychange")));
    await settle();
    await own("Sam");
    await save();
    expect(bodies()).toEqual([{ owners: owns(2) }]);
  });
});

describe("changed by someone else while it's open", () => {
  const THEIRS =
    "Someone changed this account's owner or tax type while you had it open. Discard your changes to see what it has now.";
  const uneven = [{ person_id: 1, share: "0.6" }, { person_id: 2, share: "0.4" }];
  const readAgain = async () => {
    act(() => void window.dispatchEvent(new Event("visibilitychange")));
    await settle();
  };

  test.each<[string, Partial<Account>, string | null, Partial<Account>]>([
    ["the same type, which took the owners", { owners: owns(1) }, "HSA", { kind: "hsa", owners: [] }],
    ["a second owner", { owners: owns(1) }, "HSA", { owners: owns(1, 2) }],
    ["other shares", { owners: owns(1, 2) }, null, { owners: uneven }],
    ["an owner and a type, where there were none", { kind: null }, null, { kind: "brokerage", owners: owns(2) }],
    ["the type alone", checked, null, { kind: "hsa" }],
    ["no owner any more", { ...checked, owners: owns(1, 2) }, null, { kind: "hsa", owners: [], mapping_confirmed: false }],
  ])("%s: nothing's sent, it says so, and what's typed stays", async (_what, before, choice, theirs) => {
    const it = account("Fund", before);
    const { bodies, change, store } = await start("Fund", { accounts: [it] });
    await type("Name", "Mine");
    if (choice) await choose("How it's taxed", choice);
    change(it.id, theirs);
    await readAgain();
    expect(wrong()).toEqual([]); // not until Save
    await save();
    expect(wrong()).toEqual([THEIRS]);
    expect(bodies()).toEqual([]);
    expect(store.accounts[0]).toMatchObject({ name: "Fund", ...theirs });
    expect(field("Name").value).toBe("Mine");
    if (choice) expect(shown("How it's taxed")).toBe(choice);
  });

  test("Discard shows what it has now, and Save works again", async () => {
    const it = account("Fund", { owners: owns(1) });
    const { bodies, change } = await start("Fund", { accounts: [it] });
    await type("Name", "Mine");
    change(it.id, { kind: "hsa", owners: owns(2) });
    await readAgain();
    await save();
    await userEvent.click(box().getByRole("button", { name: "Discard" }));
    expect(wrong()).toEqual([]);
    expect([field("Name").value, shown("How it's taxed"), ownersThere()]).toEqual(
      ["Fund", "HSA", ["Alex", "Sam*"]],
    );
    await type("Name", "Mine");
    await save();
    expect(bodies()).toEqual([{ name: "Mine", confirmed: true }]);
    expect(shut()).toBe(true);
  });

  test.each<[string, Partial<Account>]>([
    ["name", { name: "Theirs" }],
    ["history", { opening_mode: "quicken_lots" }],
    ["beneficiary", { beneficiary_id: null }],
  ])("their new %s doesn't stop a save, and isn't put back", async (_what, theirs) => {
    const it = account("Fund", { ...checked, kind: "education_529", beneficiary_id: 9 });
    const { bodies, change, store } = await start("Fund", { accounts: [it], people: family });
    await own("Sam");
    change(it.id, theirs);
    await readAgain();
    await save();
    expect(bodies()).toEqual([{ owners: owns(2) }]);
    expect(store.accounts[0]).toMatchObject(theirs);
    expect(shut()).toBe(true);
  });

  test("their new amounts don't stop one either", async () => {
    const it = account("Fund", { ...checked, ...retirement(null, source("pre_tax", "7"), source("roth", "3")) });
    const { bodies, change } = await start("Fund", { accounts: [it] });
    await type("Name", "Mine");
    change(it.id, { sources: [source("pre_tax", "8"), source("roth", "2")] });
    await readAgain();
    await save();
    expect(bodies()).toEqual([{ name: "Mine" }]);
  });

  // Their own save, saved without an answer. The list can't be read at first, or is read too early.
  async function lostSave(how: "unread" | "early") {
    let answers = false;
    let down = false;
    let again = false;
    const it = account("Fund", { owners: owns(1) });
    const made = serveAccounts({
      accounts: [it],
      answer: (method, path, body) => {
        if (answers) return again && method === "PATCH" ? lost() : undefined;
        if (down && method === "GET" && path.endsWith("/accounts")) return lost();
        if (method !== "PATCH") return undefined;
        if (how === "unread") made.carryOut(method, path, body);
        down = how === "unread";
        return lost();
      },
    });
    await openPage();
    await edit("Fund");
    await type("Name", "Mine");
    await own("Sam");
    await choose("How it's taxed", "HSA");
    await save();
    await waitFor(() => expect(wrong()).toEqual([how === "unread" ? MAYBE : DIDNT]));
    answers = true;
    const bodies = () => made.sent().map(([, , body]) => body);
    if (how === "early") made.carryOut("PATCH", `/accounts/${it.id}`, bodies()[0] as Row);
    await readAgain();
    await waitFor(() => expect(owners("Mine")).toContain("Sam*"));
    return { ...made, bodies, lose: (on: boolean) => (again = on) };
  }

  test.each(["unread", "early"] as const)("their own, %s: Save again has nothing to send, and it closes", async (how) => {
    const { bodies } = await lostSave(how);
    if (how === "unread") expect(wrong()).toEqual([]);
    await save();
    expect(bodies()).toEqual([{ name: "Mine", owners: owns(2), kind: "hsa", confirmed: true }]);
    expect(shut()).toBe(true);
  });

  test("their own, then back to what it was: that's sent", async () => {
    const { bodies } = await lostSave("unread");
    await type("Name", "Fund");
    await own("Alex");
    await choose("How it's taxed", "Taxable");
    await save();
    expect(bodies()[1]).toEqual({ name: "Fund", owners: owns(1), kind: "brokerage" });
    expect(shut()).toBe(true);
  });

  test("their own, then another that's lost: neither is called someone else's", async () => {
    const { bodies, lose } = await lostSave("unread");
    await type("Name", "Other");
    lose(true);
    await save();
    await waitFor(() => expect(wrong()).toEqual([DIDNT]));
    lose(false);
    await save();
    expect(bodies().slice(1)).toEqual([{ name: "Other" }, { name: "Other" }]);
    expect(shut()).toBe(true);
  });

  test("their own, and then someone else's: it's stopped", async () => {
    const { bodies, change, store } = await lostSave("unread");
    change(store.accounts[0].id, { owners: owns(1) });
    await readAgain();
    await save();
    expect(wrong()).toEqual([THEIRS]);
    expect(bodies()).toHaveLength(1);
  });

  // Nothing of a refused save was kept, so the same change is someone else's.
  test("refused, and then someone else makes the same change: it's stopped", async () => {
    const it = account("Fund", checked);
    const { bodies, change } = await start("Fund", {
      accounts: [it],
      answer: (method) => (method === "PATCH" ? refused(503, "busy", "Busy.") : undefined),
    });
    await own("Sam");
    await save();
    expect(wrong()).toEqual(["Busy."]);
    change(it.id, { owners: owns(2) });
    await readAgain();
    await save();
    expect(wrong()).toEqual([THEIRS]);
    expect(bodies()).toHaveLength(1);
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
    expect(wrong()).toEqual([DIDNT]);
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

  test("no answer, but saved: it closes", async () => {
    const made = serveAccounts({
      accounts: [account("Fund", checked)],
      answer: (method, path, body) => {
        if (method !== "PATCH") return undefined;
        made.carryOut(method, path, body);
        return lost();
      },
    });
    await openPage();
    await view("All");
    await edit("Fund");
    await type("Name", "Other");
    await save();
    await waitFor(() => expect(shut()).toBe(true));
    expect(rowWords("Other")).not.toBeNull();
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

  test.each<[string, Partial<Account>]>([
    ["name", { name: "Theirs" }],
    ["opening mode", { opening_mode: "quicken_lots" }],
  ])("saved again, it doesn't undo someone else's %s", async (_what, theirs) => {
    let no = true;
    const it = account("Work", { owners: owns(1) });
    const { bodies, change, store } = await start("Work", {
      accounts: [it],
      answer: (method) => (method === "PATCH" && no ? refused(503, "busy", "Busy.") : undefined),
    });
    await choose("How it's taxed", "A mix…");
    await fill();
    change(it.id, theirs);
    await save();
    no = false;
    await save();
    const mine = { kind: "retirement", plan_type: null, ...amounts(), confirmed: true };
    expect(bodies()).toEqual([mine, mine]);
    expect(store.accounts[0]).toMatchObject(theirs);
    expect(shut()).toBe(true);
  });

  // The page hasn't seen the second owner at the first Save, so the server refuses it. By the next
  // one the page has, and nobody is picked in their place.
  test("a second owner the new type can't have: Save again is stopped, and both stay", async () => {
    const it = account("Work", { owners: owns(1) });
    const { bodies, change } = await start("Work", { accounts: [it] });
    await choose("How it's taxed", "A mix…");
    await fill();
    change(it.id, { owners: owns(1, 2) });
    await save();
    expect(wrong()).toEqual(["Pick an owner first."]);
    await save();
    expect(wrong()).toEqual([expect.stringMatching(/^Someone changed this account's owner or tax type/)]);
    expect(bodies()).toEqual([{ kind: "retirement", plan_type: null, ...amounts(), confirmed: true }]);
    expect(owners("Work")).toEqual(["Alex", "Sam", "Both*"]);
    expect([field("Pre-tax ($)").value, date().value]).toEqual(["1,250.50", "2026-12-01"]);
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

  test("no answer about a mix: the list decides", async () => {
    let how: "saved" | "not" | "unread" = "not";
    const made = serveAccounts({
      accounts: [work("401k", checked)],
      answer: (method, path, body) => {
        if (how === "unread" && method === "GET" && path.endsWith("/accounts")) return lost();
        if (method !== "PATCH") return undefined;
        if (how === "saved") made.carryOut(method, path, body);
        return lost();
      },
    });
    await openPage();
    await view("All");
    await edit("Work");
    await choose("How it's taxed", "A mix…");
    await fill();
    await save();
    await waitFor(() => expect(wrong()).toEqual([DIDNT]));
    how = "unread";
    await save();
    await waitFor(() => expect(wrong()).toEqual([MAYBE]));
    how = "saved";
    await save();
    await waitFor(() => expect(shut()).toBe(true));
    expect(taxShown("Work")).toBe("A mix…");
  });

  test("no answer, and the list has the rest but not the amounts: it isn't called saved", async () => {
    const it = account("Work", { owners: owns(1) });
    const made = await start("Work", {
      accounts: [it],
      answer: (method) => {
        if (method !== "PATCH") return undefined;
        // Someone else's, meanwhile.
        made.change(it.id, { ...retirement(null, source("pre_tax")), mapping_confirmed: true });
        return lost();
      },
    });
    await choose("How it's taxed", "A mix…");
    await fill();
    await save();
    await waitFor(() => expect(wrong()).toEqual([DIDNT]));
    expect(date().value).toBe("2026-12-01");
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
    // The list has the amounts either way, so it can't tell, however often it's read.
    await waitFor(() => expect(wrong()).toEqual([MAYBE]));
    act(() => void window.dispatchEvent(new Event("visibilitychange")));
    await settle();
    expect(wrong()).toEqual([MAYBE]);
    expect(date().value).toBe("2026-12-01");
    // The same with something else in the request, whatever the list says of that.
    await type("Name", "Other");
    await save();
    expect(bodies()[1]).toEqual({ name: "Other", ...amounts("70", "30") });
    await settle();
    expect(wrong()).toEqual([MAYBE]);
  });

  test.each([
    ["someone else gave it the same name", false],
    ["it was saved", true],
  ])("a new date and a name, no answer, and %s: the date may not be saved", async (_what, isSaved) => {
    let isLost = true;
    const it = mixed(checked);
    const made = await start("Work", {
      accounts: [it],
      answer: (method, path, body) => {
        if (method !== "PATCH" || !isLost) return undefined;
        if (isSaved) made.carryOut(method, path, body);
        else made.change(it.id, { name: "Other" });
        return lost();
      },
    });
    await type("Name", "Other");
    setDate("2026-12-01");
    await save();
    await waitFor(() => expect(wrong()).toEqual([MAYBE]));
    expect(rowWords("Other")).not.toBeNull();
    expect([field("Name").value, date().value]).toEqual(["Other", "2026-12-01"]);
    isLost = false;
    await save();
    expect(made.bodies()).toEqual([{ name: "Other", ...amounts("70", "30") }, amounts("70", "30")]);
    expect(shut()).toBe(true);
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
});
