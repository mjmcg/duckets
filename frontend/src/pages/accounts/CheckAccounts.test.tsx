import { onlineManager } from "@tanstack/react-query";
import { act, fireEvent, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import { held, lost, NOT_YET, open, refused, settle, waitTooLong } from "../settings/testing";
import type { Account } from "./accountRules";
import {
  account,
  alex,
  cardRows,
  checked,
  emma,
  heading,
  kim,
  openPage,
  owners,
  owns,
  page,
  pick,
  press,
  readAgain,
  retirement,
  row,
  rowWords,
  said,
  sam,
  saved,
  screen,
  serveAccounts,
  source,
  tax,
  taxShown,
  view,
} from "./testing";

beforeEach(() => localStorage.clear());
afterEach(() => {
  onlineManager.setOnline(true);
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

const MAYBE = "Duckets didn't answer, so this may not be saved. Try again.";
const CHANGED = "This account has changed. Choose again.";
const FINISH = "Choose how it's taxed to finish checking it.";
const JOINT = "This kind of account can't be joint. Pick Alex or Sam.";

describe("the page", () => {
  test("puts each account under its card, with its type and value", async () => {
    serveAccounts({
      accounts: [
        account("Everyday", { kind: "bank", account_type: "CHECKING", value: "1234.5" }),
        account("Visa", { kind: "credit_card", value: "-50" }),
        account("Care", { kind: "fsa", value: null }),
        account("Home loan", { kind: "mortgage", value: "-200000" }),
        account("House", { kind: "asset" }),
        account("Fund", { value: "0" }),
        account("Mystery", { kind: null }),
        account("Sweep", { kind: "bank", holds_investments: true }),
        account("Upload", { kind: "hsa", source_label: "Snapshot" }),
      ],
    });
    await openPage();
    expect(heading()).toBe("9 accounts to check");
    expect(cardRows("Banking")).toEqual(["Everyday", "Visa", "Care"]);
    expect(cardRows("Property & Loans")).toEqual(["Home loan", "House"]);
    expect(cardRows("Investing")).toEqual(["Fund", "Mystery", "Sweep", "Upload"]);
    expect(rowWords("Everyday")).toContain("Checking · $1,234.50");
    expect(rowWords("Visa")).toContain("Credit card · -$50.00");
    expect(rowWords("Fund")).toContain("Brokerage · $0.00");
    // No value yet is left out: it isn't $0.00.
    expect(rowWords("Care")).not.toContain("$");
    expect(rowWords("Upload")).toContain("HSA · $1,000.00 · From a file");
    // How it's taxed is asked only for Investing and an FSA.
    expect(["Everyday", "Visa", "Care", "Home loan", "House", "Fund"].map((n) => tax(n) !== null)).toEqual(
      [false, false, true, false, false, true],
    );
    expect(taxShown("Mystery")).toBe("Choose…");
    expect(taxShown("Sweep")).toBe("Choose…");
  });

  test("a money market account's row says so", async () => {
    serveAccounts({ accounts: [account("Reserve", { kind: "bank", account_type: "MONEYMRKT" })] });
    await openPage();
    expect(rowWords("Reserve")).toContain("Money market · $1,000.00");
  });

  test("one account to check, and none", async () => {
    const one = account("Fund");
    const { change } = serveAccounts({ accounts: [one] });
    const { unmount } = await openPage();
    expect(heading()).toBe("1 account to check");
    unmount();
    change(one.id, checked);
    await openPage();
    expect(heading()).toBe("All accounts are checked");
    expect(page().getByText("Nothing new.")).not.toBeNull();
  });

  test.each([["accounts", "/accounts", "the accounts"], ["people", "/people", "the members"]])(
    "when the %s can't be read it says so, never that all are checked, and can try again",
    async (_name, end, what) => {
      let down = true;
      serveAccounts({
        accounts: [account("Fund", checked)],
        answer: (method, path) =>
          down && method === "GET" && path.endsWith(end)
            ? refused(403, "household_unavailable", "text")
            : undefined,
      });
      await openPage();
      expect(page().getByRole("alert").textContent).toBe(`Duckets can't read ${what}.`);
      expect(page().queryByText("All accounts are checked")).toBeNull();
      down = false;
      await userEvent.click(page().getByRole("button", { name: "Try again" }));
      await waitFor(() => expect(heading()).toBe("All accounts are checked"));
    },
  );

  test("a list that can't be read again keeps its rows, and doesn't say all are checked", async () => {
    let down = false;
    serveAccounts({
      accounts: [account("Fund", checked)],
      answer: (method, path) =>
        down && method === "GET" && path.endsWith("/accounts")
          ? refused(403, "household_unavailable", "text")
          : undefined,
    });
    await openPage();
    await view("All");
    down = true;
    act(() => void window.dispatchEvent(new Event("visibilitychange")));
    await waitFor(() =>
      expect(page().getByRole("alert").textContent).toBe("Duckets can't read the accounts."),
    );
    expect(rowWords("Fund")).not.toBeNull();
    expect(page().queryByText("All accounts are checked")).toBeNull();
  });

  test("New has those to check since it opened; All has the rest, and closed ones when asked", async () => {
    const accounts = [
      account("Fresh"),
      account("Done", checked),
      account("Old", { ...checked, is_closed: true }),
    ];
    const { change } = serveAccounts({ accounts });
    await openPage();
    expect(cardRows("Investing")).toEqual(["Fresh"]);
    expect(page().queryByRole("switch")).toBeNull();
    // One that became so since.
    change(accounts[1].id, { owners: [] });
    act(() => void window.dispatchEvent(new Event("visibilitychange")));
    await waitFor(() => expect(cardRows("Investing")).toEqual(["Fresh", "Done"]));

    await view("All");
    expect(cardRows("Investing")).toEqual(["Fresh", "Done"]);
    await userEvent.click(page().getByRole("switch", { name: "Show closed accounts" }));
    expect(cardRows("Investing")).toEqual(["Fresh", "Done", "Old"]);
    expect(rowWords("Old")).toContain("Closed");
  });

  test("an answered row stays, then goes on switching New and All", async () => {
    serveAccounts({ accounts: [account("Fund"), account("Other")] });
    await openPage();
    await press("Fund", "Alex");
    expect(heading()).toBe("1 account to check");
    expect(cardRows("Investing")).toEqual(["Fund", "Other"]);
    await view("New"); // already open: nothing switches
    expect(cardRows("Investing")).toEqual(["Fund", "Other"]);
    await view("All");
    expect(cardRows("Investing")).toEqual(["Fund", "Other"]);
    await view("New");
    expect(cardRows("Investing")).toEqual(["Other"]);
  });

  test("a row keeps its card and its list whatever's chosen, until the view is switched", async () => {
    serveAccounts({
      accounts: [account("Care", { kind: "fsa", account_type: "CHECKING" }), account("Mystery", { kind: null, account_type: "CHECKING" })],
    });
    await openPage();
    await pick("Care", "Taxable");
    await pick("Mystery", "Taxable");
    expect([cardRows("Banking"), cardRows("Investing")]).toEqual([["Care"], ["Mystery"]]);
    expect([taxShown("Care"), taxShown("Mystery")]).toEqual(["Taxable", "Taxable"]);
    await view("All");
    expect(cardRows("Banking")).toEqual(["Care", "Mystery"]);
    expect([tax("Care"), tax("Mystery")]).toEqual([null, null]);
  });

  test.each([
    ["no members", []],
    ["a dependent and no adult", [emma]],
  ])("with %s, asks for them first and has no owner buttons", async (_name, people) => {
    serveAccounts({ accounts: [account("Fund")], people });
    await openPage();
    expect(page().getByText("First, add your household's members")).not.toBeNull();
    expect(owners("Fund")).toEqual([]);
    await userEvent.click(page().getByRole("button", { name: "Add members" }));
    expect(window.location.pathname).toBe("/h/maple/settings/household");
  });

  test.each([
    ["one adult", [alex], ["Alex"]],
    ["two", [alex, sam], ["Alex", "Sam", "Both"]],
    ["three", [alex, sam, kim], ["Alex", "Sam", "Kim"]],
    ["two and a dependent", [alex, sam, emma], ["Alex", "Sam", "Both"]],
  ])("with %s it offers them, and Both only for two", async (_name, people, offers) => {
    serveAccounts({ accounts: [account("Fund")], people });
    await openPage();
    expect(owners("Fund")).toEqual(offers);
    expect(page().queryByText("First, add your household's members")).toBeNull();
  });

  test("a kind with one owner has no Both, and a dependent only where they own it", async () => {
    serveAccounts({
      accounts: [
        account("Pension", retirement(null, source("pre_tax"))),
        account("Hers", { owners: owns(9), mapping_confirmed: true, kind: null }),
      ],
      people: [alex, sam, emma],
    });
    await openPage();
    expect(owners("Pension")).toEqual(["Alex", "Sam"]);
    expect(owners("Hers")).toEqual(["Alex", "Sam", "Both", "Emma*"]);
  });

  test("who owns it is written out where the buttons can't say it", async () => {
    const shares = (...all: [number, string][]) => all.map(([person_id, share]) => ({ person_id, share }));
    serveAccounts({
      accounts: [
        account("Even", { owners: owns(1, 2) }),
        account("Uneven", { owners: shares([1, "0.6"], [2, "0.4"]) }),
        account("Child", { owners: shares([1, "0.5"], [9, "0.5"]) }),
      ],
      people: [alex, sam, emma],
    });
    await openPage();
    expect(owners("Even")).toEqual(["Alex", "Sam", "Both*"]);
    expect(rowWords("Even")).not.toContain("%");
    expect(owners("Uneven")).toEqual(["Alex", "Sam", "Both*"]);
    expect(rowWords("Uneven")).toContain("Alex 60%, Sam 40%");
    expect(owners("Child")).toEqual(["Alex", "Sam", "Both"]);
    expect(rowWords("Child")).toContain("Alex 50%, Emma 50%");
  });

  test("a 529 says who it's for", async () => {
    serveAccounts({
      accounts: [account("College", { kind: "education_529", beneficiary_id: 9 })],
      people: [alex, sam, emma],
    });
    await openPage();
    expect(rowWords("College")).toContain("For Emma");
  });

  const pencil = " For a dependent's own account, use the pencil.";
  test.each([
    ["one adult", [alex], ""],
    ["two", [alex, sam], " Both means half each."],
    ["three", [alex, sam, kim], ""],
    ["one and a dependent", [alex, emma], pencil],
    ["two and a dependent", [alex, sam, emma], ` Both means half each.${pencil}`],
  ])("with %s, it's explained in no more words than are true", async (_name, people, rest) => {
    const [one, two] = [account("Fund"), account("Other")];
    const { change } = serveAccounts({ accounts: [one, two], people });
    await openPage();
    const words = () => page().getByRole("heading", { level: 2 }).nextElementSibling?.textContent;
    expect(words()).toBe(`Say who owns each one.${rest}`);
    change(two.id, checked);
    await readAgain();
    await waitFor(() => expect(words()).toBe(`Say who owns it.${rest}`));
  });

  test("the tax types are explained, with FSA only where it's offered", async () => {
    serveAccounts({ accounts: [account("Fund", { holds_investments: true })] });
    await openPage();
    const why = page().getByRole("button", { name: "What do the tax types mean?" });
    expect(why.getAttribute("aria-expanded")).toBe("false");
    await userEvent.click(why);
    expect(why.getAttribute("aria-expanded")).toBe("true");
    const terms = page().getAllByRole("term").map((each) => each.textContent);
    expect(terms).toEqual(["Taxable", "Tax-deferred", "Roth", "HSA", "529", "A mix"]);
  });

  test("names from a file are shown as text", async () => {
    const html = "<img src=x onerror=alert(1)><b>Bold</b>";
    const wide = "W".repeat(25);
    serveAccounts({ accounts: [account(html), account(wide)] });
    await openPage();
    expect(cardRows("Investing")).toEqual([html, wide]);
    expect(page().queryByRole("img")).toBeNull();
    expect(screen.getByRole("main").querySelector("b")).toBeNull();
    expect(tax(html)).not.toBeNull();
  });

  test("a Viewer goes Home, and no account is asked for", async () => {
    const asked: string[] = [];
    serveAccounts({
      accounts: [account("Fund")],
      role: "viewer",
      answer: (_method, path) => void asked.push(path),
    });
    await open("/h/maple/imports/check");
    await waitFor(() => expect(window.location.pathname).toBe("/h/maple"));
    expect(asked.filter((path) => /\/(accounts|people)$/.test(path))).toEqual([]);
  });
});

describe("who owns it", () => {
  test.each([
    ["Alex", owns(1)],
    ["Both", owns(1, 2)],
  ])("one press on %s sends one request, that also checks it off", async (name, sentOwners) => {
    const fund = account("Fund");
    const { sent } = serveAccounts({ accounts: [fund] });
    await openPage();
    await press("Fund", name);
    expect(sent()).toEqual([["PATCH", fund.id, { owners: sentOwners, confirmed: true }]]);
    expect(owners("Fund")).toContain(`${name}*`);
    expect(heading()).toBe("All accounts are checked");
  });

  test("two rows pressed at once both save; one pressed twice sends one", async () => {
    const [one, two] = [account("One"), account("Two")];
    const slow = held();
    const { sent, carryOut } = serveAccounts({
      accounts: [one, two],
      answer: (method, path, body) =>
        method === "PATCH" && path.endsWith(String(one.id))
          ? slow.answer.then(() => carryOut(method, path, body)!)
          : undefined,
    });
    await openPage();
    const alexOf = (name: string) => row(name).getByRole("button", { name: "Alex" });
    act(() => {
      alexOf("One").click();
      alexOf("One").click(); // before anything is drawn again
    });
    fireEvent.click(row("One").getByRole("button", { name: "Sam" }));
    expect(alexOf("One").getAttribute("aria-disabled")).toBe("true");
    expect(tax("One")!.getAttribute("aria-disabled")).toBe("true");
    fireEvent.change(tax("One")!, { target: { value: "hsa" } });
    expect(alexOf("Two").getAttribute("aria-disabled")).not.toBe("true");
    await press("Two", "Sam");
    expect(owners("Two")).toContain("Sam*");
    expect(owners("One")).toEqual(["Alex", "Sam", "Both"]); // only what the server has
    slow.release(new Response());
    await waitFor(() => expect(owners("One")).toContain("Alex*"));
    expect(owners("Two")).toContain("Sam*");
    expect(sent().map(([, id]) => id)).toEqual([one.id, two.id]);
    expect(sent()[0][2]).toEqual({ owners: owns(1), confirmed: true });
  });

  test("while a row saves its pencil turns, and still has its name; no other row's does", async () => {
    const slow = held();
    const { carryOut } = serveAccounts({
      accounts: [account("One"), account("Two")],
      answer: (method, path, body) =>
        method === "PATCH" ? slow.answer.then(() => carryOut(method, path, body)!) : undefined,
    });
    await openPage();
    const pencil = (name: string) => row(name).getByRole("button", { name: `Edit ${name}` });
    const turning = (name: string) =>
      pencil(name).querySelector("svg")!.classList.contains("motion-safe:animate-spin");
    expect([turning("One"), turning("Two")]).toEqual([false, false]);
    await press("One", "Alex");
    expect([turning("One"), turning("Two")]).toEqual([true, false]);
    expect(pencil("One").getAttribute("aria-disabled")).toBe("true");
    expect(pencil("One").querySelector("svg")!.getAttribute("aria-hidden")).toBe("true");
    slow.release(new Response());
    await waitFor(() => expect(turning("One")).toBe(false));
  });

  test("an older reading of the list doesn't put back what a later answer changed", async () => {
    const [one, two] = [account("One"), account("Two")];
    const slow = held();
    let reads = 0;
    const { store } = serveAccounts({
      accounts: [one, two],
      answer: (method, path) => {
        if (method !== "GET" || !path.endsWith("/accounts")) return undefined;
        reads += 1;
        if (reads !== 2) return undefined;
        const then = Response.json({ accounts: store.accounts }); // after One, before Two
        return slow.answer.then(() => then);
      },
    });
    await openPage();
    await press("One", "Alex");
    await press("Two", "Sam");
    slow.release(new Response());
    await settle();
    expect(owners("One")).toContain("Alex*");
    expect(owners("Two")).toContain("Sam*");
  });

  const uneven = [{ person_id: 1, share: "0.6" }, { person_id: 2, share: "0.4" }];
  test.each<[string, Partial<Account>, string, object[]]>([
    ["Alex, to check", { owners: owns(1) }, "Alex", [{ confirmed: true }]],
    ["Alex, checked", { ...checked }, "Alex", []],
    ["Both at 60 and 40, to check", { owners: uneven }, "Both", [{ confirmed: true }]],
    ["Both at 60 and 40, checked", { owners: uneven, mapping_confirmed: true }, "Both", []],
  ])("pressing the pressed one: %s", async (_name, change, name, bodies) => {
    const { sent, store } = serveAccounts({ accounts: [account("Fund", change)] });
    await openPage();
    await view("All");
    await press("Fund", name);
    expect(sent().map(([, , body]) => body)).toEqual(bodies);
    expect(store.accounts[0].owners).toEqual(change.owners);
  });

  test("the arrow keys save nothing, and Tab and Enter save the one they're on", async () => {
    const { sent } = serveAccounts({ accounts: [account("Fund")] });
    await openPage();
    row("Fund").getByRole("button", { name: "Alex" }).focus();
    await userEvent.keyboard("{ArrowRight}{ArrowDown}{ArrowLeft}{ArrowUp}{Tab}");
    await settle();
    expect(sent()).toEqual([]);
    expect(document.activeElement).toBe(row("Fund").getByRole("button", { name: "Sam" }));
    await userEvent.keyboard("{Enter}");
    await settle();
    expect(sent()).toHaveLength(1);
    expect(document.activeElement).toBe(row("Fund").getByRole("button", { name: "Sam" }));
  });
});

describe("how it's taxed", () => {
  test("saves at once and doesn't check it off", async () => {
    const fund = account("Fund", { owners: owns(1) });
    const { sent } = serveAccounts({ accounts: [fund] });
    await openPage();
    await pick("Fund", "HSA");
    expect(sent()).toEqual([["PATCH", fund.id, { kind: "hsa" }]]);
    expect(taxShown("Fund")).toBe("HSA");
    expect(heading()).toBe("1 account to check");
  });

  test("Both, then Tax-deferred: the owners go, the row says why, and it's to check again", async () => {
    serveAccounts({ accounts: [account("Fund", { owners: owns(1, 2), mapping_confirmed: true })] });
    await openPage();
    await view("All");
    expect(heading()).toBe("All accounts are checked");
    await pick("Fund", "Tax-deferred");
    expect(said("Fund")).toEqual([JOINT]);
    expect(owners("Fund")).toEqual(["Alex", "Sam"]);
    expect(heading()).toBe("1 account to check");
    // Still true of another such kind; not of one that can be joint.
    await pick("Fund", "Roth");
    expect(said("Fund")).toEqual([JOINT]);
    await pick("Fund", "Taxable");
    expect(said("Fund")).toEqual([]);
    await pick("Fund", "Roth");
    await press("Fund", "Sam");
    expect(said("Fund")).toEqual([]);
    expect(heading()).toBe("All accounts are checked");
  });

  test("a dependent's account made a 529: the same, in its own words", async () => {
    serveAccounts({
      accounts: [account("Fund", { owners: owns(9), mapping_confirmed: true })],
      people: [alex, sam, emma],
    });
    await openPage();
    await view("All");
    await pick("Fund", "529");
    expect(said("Fund")).toEqual(["A 529 belongs to an adult. Pick Alex or Sam."]);
    expect(owners("Fund")).toEqual(["Alex", "Sam"]);
    expect(heading()).toBe("1 account to check");
  });

  test("no kind: the owner is saved without checking it off, and the type finishes it", async () => {
    const { sent } = serveAccounts({ accounts: [account("Fund", { kind: null })] });
    await openPage();
    await press("Fund", "Alex");
    expect(said("Fund")).toEqual([FINISH]);
    expect(heading()).toBe("1 account to check");
    await press("Fund", "Alex"); // nothing to send
    await pick("Fund", "Roth");
    expect(said("Fund")).toEqual([]);
    expect(heading()).toBe("All accounts are checked");
    expect(sent().map(([, , body]) => body)).toEqual([
      { owners: owns(1) },
      { kind: "retirement", tax_part: "roth", plan_type: null, confirmed: true },
    ]);
  });

  test("no kind and no owner: the type alone doesn't check it off", async () => {
    const { sent } = serveAccounts({ accounts: [account("Fund", { kind: null })] });
    await openPage();
    await pick("Fund", "HSA");
    expect(sent()[0][2]).toEqual({ kind: "hsa" });
    expect(heading()).toBe("1 account to check");
  });

  test("no kind and Both, then a kind with one owner: it isn't checked off, and says why", async () => {
    const { sent } = serveAccounts({ accounts: [account("Fund", { kind: null })] });
    await openPage();
    await press("Fund", "Both");
    await pick("Fund", "HSA");
    expect(sent()[1][2]).toEqual({ kind: "hsa" });
    expect(said("Fund")).toEqual([JOINT]);
    expect(heading()).toBe("1 account to check");
  });

  test("with investments an FSA isn't offered, and a bank account is asked for its type", async () => {
    const { sent } = serveAccounts({
      accounts: [
        account("Fund", { holds_investments: true }),
        account("Sweep", { kind: "bank", account_type: "CHECKING", holds_investments: true }),
        account("Plain", {}),
      ],
    });
    await openPage();
    const choices = (name: string) => [...tax(name)!.options].map((each) => each.textContent);
    expect(choices("Fund")).toEqual(["Taxable", "Tax-deferred", "Roth", "HSA", "529", "A mix…"]);
    expect(choices("Plain")).toContain("FSA");
    expect(choices("Sweep")).toEqual(["Choose…", "Taxable", "Tax-deferred", "Roth", "HSA", "529", "A mix…"]);
    await press("Sweep", "Alex");
    expect(said("Sweep")).toEqual([FINISH]);
    await pick("Sweep", "Taxable");
    expect(sent().map(([, , body]) => body)).toEqual([
      { owners: owns(1) },
      { kind: "brokerage", confirmed: true },
    ]);
    expect(taxShown("Sweep")).toBe("Taxable");
    expect(heading()).toBe("2 accounts to check");
  });

  test.each(["401k", "409a"])("a %s keeps its plan through Taxable and back", async (plan) => {
    const { sent, store } = serveAccounts({
      accounts: [account("Work", { ...retirement(plan, source("pre_tax")), ...checked })],
    });
    const { unmount } = await openPage();
    await view("All");
    await pick("Work", "Taxable");
    expect(store.accounts[0].plan_type).toBeNull();
    await pick("Work", "Tax-deferred");
    expect(sent()[1][2]).toEqual({ kind: "retirement", tax_part: "pre_tax", plan_type: plan });
    expect(store.accounts[0].plan_type).toBe(plan);

    // Once they've left the page, it's gone.
    await pick("Work", "Taxable");
    unmount();
    await openPage();
    await view("All");
    await pick("Work", "Tax-deferred");
    expect(store.accounts[0].plan_type).toBeNull();
  });

  // A plan comes back only if this page took it away, and nobody has changed the account since.
  const work = () => account("Work", { ...retirement("409a", source("pre_tax")), ...checked });
  const roth: Partial<Account> = { plan_type: null, sources: [source("roth")] };

  test("a plan someone else took away isn't put back", async () => {
    const one = work();
    const { change, store } = serveAccounts({ accounts: [one] });
    await openPage();
    await view("All");
    change(one.id, roth);
    await readAgain();
    await waitFor(() => expect(taxShown("Work")).toBe("Roth"));
    await pick("Work", "Tax-deferred");
    expect(taxShown("Work")).toBe("Tax-deferred");
    expect(store.accounts[0].plan_type).toBeNull();
  });

  test("a plan this page took away isn't put back once someone else changes the account", async () => {
    const one = work();
    const { change, store } = serveAccounts({ accounts: [one] });
    await openPage();
    await view("All");
    await pick("Work", "Taxable");
    change(one.id, { owners: owns(2) });
    await readAgain();
    await waitFor(() => expect(owners("Work")).toContain("Sam*"));
    await pick("Work", "Tax-deferred");
    expect(taxShown("Work")).toBe("Tax-deferred");
    expect(store.accounts[0].plan_type).toBeNull();
  });

  test("a plan stays through another change made here, and one that's refused", async () => {
    let no = false;
    const { store } = serveAccounts({
      accounts: [work()],
      answer: (method) =>
        method === "PATCH" && no ? refused(503, "household_busy", "Busy.") : undefined,
    });
    await openPage();
    await view("All");
    await pick("Work", "Taxable");
    await press("Work", "Sam");
    no = true;
    await pick("Work", "Tax-deferred");
    expect(said("Work")).toEqual(["Busy."]);
    no = false;
    await pick("Work", "Tax-deferred");
    expect(store.accounts[0]).toMatchObject({ plan_type: "409a", owners: owns(2) });
  });

  test("a plan taken away by a save that had no answer isn't put back", async () => {
    let isLost = true;
    const made = serveAccounts({
      accounts: [work()],
      answer: (method, path, body) => {
        if (method !== "PATCH" || !isLost) return undefined;
        made.carryOut(method, path, body);
        return lost();
      },
    });
    await openPage();
    await view("All");
    await pick("Work", "Taxable");
    expect(taxShown("Work")).toBe("Taxable");
    isLost = false;
    await pick("Work", "Tax-deferred");
    expect(taxShown("Work")).toBe("Tax-deferred");
    expect(made.store.accounts[0].plan_type).toBeNull();
  });

  // jsdom has no picker, and its lists don't change by key: check.mjs tries this in a browser.
  describe("by keyboard", () => {
    const opened = vi.fn();
    beforeEach(() => {
      opened.mockClear();
      Object.defineProperty(HTMLSelectElement.prototype, "showPicker", {
        configurable: true,
        value: opened,
      });
    });
    afterEach(() => void Reflect.deleteProperty(HTMLSelectElement.prototype, "showPicker"));
    // Whether the browser is left to do what it does with the key.
    const isLeft = (key: string, held = {}) => fireEvent.keyDown(tax("Fund")!, { key, ...held });

    test.each([
      "ArrowDown",
      "ArrowUp",
      "ArrowLeft",
      "ArrowRight",
      "Home",
      "End",
      "PageUp",
      "PageDown",
      "r",
      "5",
    ])("%s opens the list, and doesn't choose", async (key) => {
      serveAccounts({ accounts: [account("Fund")] });
      await openPage();
      expect(isLeft(key)).toBe(false);
      expect(opened).toHaveBeenCalledTimes(1);
    });

    test("the other keys do what they did", async () => {
      serveAccounts({ accounts: [account("Fund")] });
      await openPage();
      for (const key of ["Tab", "Escape", "Enter", " ", "Shift", "F5"]) {
        expect(isLeft(key), key).toBe(true);
      }
      for (const held of [{ ctrlKey: true }, { altKey: true }, { metaKey: true }]) {
        expect(isLeft("ArrowDown", held)).toBe(true);
        expect(isLeft("r", held)).toBe(true);
      }
      expect(opened).not.toHaveBeenCalled();
    });

    test("it doesn't open while the row waits", async () => {
      serveAccounts({
        accounts: [account("Fund")],
        answer: (method) => (method === "PATCH" ? held().answer : undefined),
      });
      await openPage();
      await press("Fund", "Alex");
      expect(isLeft("ArrowDown")).toBe(false);
      expect(opened).not.toHaveBeenCalled();
    });

    test("a browser that can't open it is left to its own way", async () => {
      Reflect.deleteProperty(HTMLSelectElement.prototype, "showPicker");
      serveAccounts({ accounts: [account("Fund")] });
      await openPage();
      expect(isLeft("ArrowDown")).toBe(true);
    });
  });

  const mix = () => account("Work", { ...retirement("401k", source("pre_tax", "70"), source("roth", "30")), ...checked });
  const loose = () => account("Work", { kind: null, sources: [source("pre_tax", "70"), source("roth", "30")] });
  test.each<[string, () => Account, string]>([
    ["a mix", mix, "A mix…"],
    ["two parts and no kind", loose, "Choose…"],
  ])("leaving %s asks first", async (_name, make, shown) => {
    const { sent, store } = serveAccounts({ accounts: [make()] });
    await openPage();
    await view("All");
    expect(taxShown("Work")).toBe(shown);
    await pick("Work", "Roth");
    const question = () => screen.queryByRole("dialog", { name: "Change Work to Roth?" });
    expect(question()!.textContent).toContain(
      "Its pre-tax, Roth and after-tax amounts are removed. To get them back, you'd enter them again.",
    );
    expect(sent()).toEqual([]);
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(question()).toBeNull();
    expect(taxShown("Work")).toBe(shown);
    expect(document.activeElement).toBe(tax("Work"));

    await pick("Work", "Roth");
    await userEvent.click(screen.getByRole("button", { name: "Change" }));
    await settle();
    expect(sent()).toHaveLength(1);
    expect(store.accounts[0].sources).toHaveLength(1);
    expect(taxShown("Work")).toBe("Roth");
  });

  test("after-tax shows where the account is that, and isn't offered elsewhere", async () => {
    serveAccounts({ accounts: [account("Work", retirement(null, source("after_tax")))] });
    await openPage();
    expect(taxShown("Work")).toBe("After-tax");
    await pick("Work", "Roth");
    expect([...tax("Work")!.options].map((each) => each.textContent)).not.toContain("After-tax");
  });
});

describe("a row that isn't saved", () => {
  test("refused: the server's words, on that row only, until it's pressed again", async () => {
    let no = true;
    const reads = vi.fn();
    serveAccounts({
      accounts: [account("Fund"), account("Other")],
      answer: (method, path) => {
        if (method === "GET" && path.endsWith("/accounts")) reads();
        return method === "PATCH" && no
          ? refused(503, "household_busy", "The household is busy. Try again.")
          : undefined;
      },
    });
    await openPage();
    await press("Fund", "Alex");
    expect(said("Fund")).toEqual(["The household is busy. Try again."]);
    expect(said("Other")).toEqual([]);
    expect(owners("Fund")).toEqual(["Alex", "Sam", "Both"]);
    expect(reads).toHaveBeenCalledTimes(2); // the list was read again
    no = false;
    await press("Fund", "Alex");
    expect(said("Fund")).toEqual([]);
    expect(owners("Fund")).toContain("Alex*");
  });

  test.each([
    ["it was saved", true],
    ["it wasn't", false],
  ])("no answer, and %s: it may not be saved, and the next press works", async (_what, isSaved) => {
    let isLost = true;
    const made = serveAccounts({
      accounts: [account("Fund")],
      answer: (method, path, body) => {
        if (method !== "PATCH" || !isLost) return undefined;
        if (isSaved) made.carryOut(method, path, body);
        return lost();
      },
    });
    await openPage();
    await press("Fund", "Alex");
    expect(said("Fund")).toEqual([MAYBE]);
    expect(owners("Fund")).toEqual([isSaved ? "Alex*" : "Alex", "Sam", "Both"]); // it's read again
    isLost = false;
    await press("Fund", "Sam");
    expect(said("Fund")).toEqual([]);
    expect(owners("Fund")).toContain("Sam*");
  });

  test("changed since it was read: the press is refused, the row shows it, and the next works", async () => {
    const fund = account("Fund", checked);
    const { change, store } = serveAccounts({ accounts: [fund] });
    await openPage();
    await view("All");
    change(fund.id, { owners: owns(1, 2) });
    await press("Fund", "Sam");
    expect(said("Fund")).toEqual([CHANGED]);
    expect(owners("Fund")).toContain("Both*");
    expect(store.accounts[0].owners).toEqual(owns(1, 2));
    await press("Fund", "Sam");
    expect(said("Fund")).toEqual([]);
    expect(owners("Fund")).toContain("Sam*");
  });

  test("pressing the owner it already shows clears what it says, and sends nothing", async () => {
    let no = true;
    const fund = account("Fund", checked);
    const { change, sent } = serveAccounts({
      accounts: [fund],
      answer: (method) =>
        method === "PATCH" && no ? refused(503, "household_busy", "Busy. Try again.") : undefined,
    });
    await openPage();
    await view("All");
    await press("Fund", "Sam");
    expect(said("Fund")).toEqual(["Busy. Try again."]);
    await press("Fund", "Alex");
    expect(said("Fund")).toEqual([]);

    no = false;
    change(fund.id, { owners: owns(1, 2) });
    await press("Fund", "Sam");
    expect(said("Fund")).toEqual([CHANGED]);
    await press("Fund", "Both");
    expect(said("Fund")).toEqual([]);
    expect(rowWords("Fund")).not.toContain("Saved");
    expect(sent()).toHaveLength(2);
  });

  test("what the row says is tied to its list and its owner buttons, and marks neither wrong", async () => {
    serveAccounts({
      accounts: [account("Fund")],
      answer: (method) =>
        method === "PATCH" ? refused(503, "household_busy", "Busy. Try again.") : undefined,
    });
    await openPage();
    const controls = () => [
      tax("Fund")!,
      ...["Alex", "Sam", "Both"].map((name) => row("Fund").getByRole("button", { name })),
    ];
    const describedBy = () => controls().map((each) => each.getAttribute("aria-describedby"));
    expect(describedBy()).toEqual([null, null, null, null]);
    await press("Fund", "Alex");
    expect(describedBy().map((id) => document.getElementById(id ?? "")?.textContent)).toEqual(
      Array(4).fill("Busy. Try again."),
    );
    expect(tax("Fund")!.getAttribute("aria-invalid")).toBeNull();
  });

  test("two presses in a row work, before the list is read again", async () => {
    let reads = 0;
    const { store } = serveAccounts({
      accounts: [account("Fund")],
      answer: (method, path) =>
        method === "GET" && path.endsWith("/accounts") && (reads += 1) > 1 ? held().answer : undefined,
    });
    await openPage();
    await press("Fund", "Alex");
    await press("Fund", "Sam");
    expect(said("Fund")).toEqual([]);
    expect(store.accounts[0].owners).toEqual(owns(2));
  });

  test("a mix the page hasn't seen isn't replaced: it's refused, and then asked about", async () => {
    const work = account("Work", { ...checked, ...retirement("401k", source("pre_tax")) });
    const { change, store } = serveAccounts({ accounts: [work] });
    await openPage();
    await view("All");
    change(work.id, { sources: [source("pre_tax", "70"), source("roth", "30")] });
    await pick("Work", "Roth");
    expect(said("Work")).toEqual([CHANGED]);
    expect(taxShown("Work")).toBe("A mix…");
    await pick("Work", "Roth");
    expect(screen.queryByRole("dialog", { name: "Change Work to Roth?" })).not.toBeNull();
    expect(store.accounts[0].sources).toHaveLength(2);
  });

  test("a mix that changes while it's asked about isn't removed", async () => {
    const split = [source("pre_tax", "70"), source("roth", "30")];
    const work = account("Work", { ...checked, ...retirement("401k", ...split) });
    const { change, store } = serveAccounts({ accounts: [work] });
    await openPage();
    await view("All");
    await pick("Work", "Roth");
    change(work.id, { sources: [source("pre_tax", "80"), source("roth", "20")] });
    await readAgain(); // the row has it, and the question was about the one before
    await userEvent.click(screen.getByRole("button", { name: "Change" }));
    await settle();
    expect(said("Work")).toEqual([CHANGED]);
    expect(store.accounts[0].sources.map(({ balance }) => balance)).toEqual(["80", "20"]);
  });

  test("a card with investments keeps its new owner, though it can't be checked off here", async () => {
    const card = account("Card", { kind: "credit_card", holds_investments: true });
    const { sent } = serveAccounts({ accounts: [card] });
    await openPage();
    await press("Card", "Alex");
    expect(sent()).toEqual([["PATCH", card.id, { owners: owns(1) }]]);
    expect(owners("Card")).toContain("Alex*");
    expect(said("Card")).toEqual([]);
    expect(heading()).toBe("1 account to check");
  });

  test("no answer, and the list can't be read: it may not be saved, and the page says so too", async () => {
    let down = false;
    const made = serveAccounts({
      accounts: [account("Fund")],
      answer: (method, path, body) => {
        if (method === "PATCH") {
          made.carryOut(method, path, body);
          down = true;
          return lost();
        }
        return down && path.endsWith("/accounts")
          ? refused(403, "household_unavailable", "text")
          : undefined;
      },
    });
    await openPage();
    await press("Fund", "Alex");
    expect(said("Fund")).toEqual([MAYBE]);
    expect(page().getByText("Duckets can't read the accounts.")).not.toBeNull();
    expect(page().queryByText("All accounts are checked")).toBeNull();
    down = false;
    await userEvent.click(page().getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(owners("Fund")).toContain("Alex*"));
  });

  test("after 15 seconds it says so and still waits; the other rows work", async () => {
    const slow = held();
    const fund = account("Fund");
    const { sent } = serveAccounts({
      accounts: [fund, account("Other")],
      answer: (method, path) =>
        method === "PATCH" && path.endsWith(String(fund.id)) ? slow.answer : undefined,
    });
    await openPage();
    await waitTooLong(() => fireEvent.click(row("Fund").getByRole("button", { name: "Alex" })));
    expect(row("Fund").getByText(NOT_YET)).not.toBeNull();
    await press("Fund", "Sam");
    expect(sent()).toHaveLength(1);
    await press("Other", "Sam");
    expect(owners("Other")).toContain("Sam*");
    slow.release(Response.json({ ...fund, owners: owns(1), mapping_confirmed: true, to_check: false }));
    await waitFor(() => expect(page().queryByText(NOT_YET)).toBeNull());
    await saved("Fund");
  });
});
