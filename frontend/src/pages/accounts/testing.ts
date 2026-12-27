// A made-up server for Check accounts' tests: it keeps what it's sent and refuses what Duckets does.
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { open, page, refused, type Row, serve, settle } from "../settings/testing";
import type { Account, Owner } from "./accountRules";

export const alex = { id: 1, name: "Alex", birth_date: "1984-01-02", planned_retirement: null, is_dependent: false };
export const sam = { ...alex, id: 2, name: "Sam" };
export const kim = { ...alex, id: 3, name: "Kim" };
export const emma = { ...alex, id: 9, name: "Emma", birth_date: "2016-01-02", is_dependent: true };

export const owns = (...ids: number[]): Owner[] =>
  ids.map((person_id) => ({ person_id, share: ids.length === 1 ? "1" : "0.5" }));

const buckets: Record<string, string> = {
  pre_tax: "tax_deferred",
  after_tax: "tax_deferred",
  roth: "tax_free",
  whole: "taxable",
};
let sourceIds = 500;
export const source = (kind: string, balance: string | null = null) => ({
  id: (sourceIds += 1),
  kind,
  bucket_key: buckets[kind],
  balance,
});

const allowed: Record<string, string[]> = {
  "": ["pre_tax", "roth", "after_tax"],
  "401k": ["pre_tax", "roth", "after_tax"],
  "403b": ["pre_tax", "roth", "after_tax"],
  traditional_ira: ["pre_tax", "after_tax"],
  roth_ira: ["roth"],
  "409a": ["pre_tax"],
};
const oneOwner = ["retirement", "hsa", "fsa", "education_529"];
const cannotHold = ["bank", "credit_card", "mortgage", "loan", "fsa", "asset"]; // investments

let accountIds = 100;
export function account(name: string, change: Partial<Account> = {}): Account {
  return {
    id: (accountIds += 1),
    name,
    account_type: "BROKERAGENORMAL",
    tracking_mode: "transactions",
    opening_mode: "full_history",
    is_closed: false,
    mapping_confirmed: false,
    owners: [],
    sources: [source("whole")],
    imported_name: name,
    name_set_by_user: false,
    value: "1000",
    source_label: "Quicken",
    kind: "brokerage",
    plan_type: null,
    beneficiary_id: null,
    one_owner: false,
    to_check: true,
    holds_investments: false,
    version: "",
    ...change,
  };
}
export const checked: Partial<Account> = { mapping_confirmed: true, owners: owns(1) };
export const retirement = (plan_type: string | null, ...parts: ReturnType<typeof source>[]) => ({
  kind: "retirement",
  plan_type,
  sources: parts,
});

type Answer = Response | Promise<Response> | undefined;

export function serveAccounts({
  accounts,
  people = [alex, sam],
  answer = () => undefined,
  ...rest
}: {
  accounts: Account[];
  people?: Row[];
  role?: string;
  answer?: (method: string, path: string, body: Row) => Answer;
}) {
  const facts = (each: Account): Account => {
    const one_owner = oneOwner.includes(each.kind ?? "");
    const to_check =
      !each.is_closed &&
      (!each.mapping_confirmed ||
        each.owners.length === 0 ||
        each.sources.length === 0 ||
        each.kind === null ||
        (each.holds_investments && cannotHold.includes(each.kind)) ||
        (one_owner && each.owners.length > 1));
    // What it stores, and not what's worked out from prices or the day.
    const version = JSON.stringify(each, (key, value: unknown) =>
      ["value", "to_check", "version"].includes(key) ? undefined : value,
    );
    return { ...each, one_owner, to_check, version };
  };
  const store = { accounts: accounts.map(facts), people };
  const dependent = (id: number) => people.some((one) => one.id === id && one.is_dependent);
  const no = (message: string) => refused(422, "invalid", message);

  function patch(
    at: number,
    { version, owners, kind, plan_type, tax_part, sources, confirmed, name, ...plain }: Row,
  ) {
    if (version !== store.accounts[at].version) {
      return refused(409, "changed_since_opened", "This account has changed since you opened it.");
    }
    const now: Account = { ...store.accounts[at], ...plain };
    const before = { ...now };
    if (owners) now.owners = owners as Owner[];
    if (name !== undefined) {
      now.name = (name as string | null) ?? now.imported_name;
      now.name_set_by_user = name !== null;
    }
    if (kind) {
      now.kind = kind as string;
      if (kind !== before.kind) now.plan_type = null;
    }
    if (plan_type !== undefined) now.plan_type = plan_type as string | null;
    const newType = now.kind !== before.kind || now.plan_type !== before.plan_type;
    if (now.holds_investments && cannotHold.includes(now.kind ?? "") && (newType || confirmed)) {
      return no("This account holds investments, so it can't be that kind.");
    }
    const parts = now.kind === "retirement" ? allowed[now.plan_type ?? ""] : ["whole"];
    if (!parts) return no("That plan type doesn't fit this kind of account.");
    if (tax_part && !parts.includes(tax_part as string)) {
      return no("This kind of account can't have that tax type.");
    }
    if (tax_part || (newType && now.sources.some((part) => !parts.includes(part.kind)))) {
      now.sources = [source((tax_part as string) ?? parts[0])];
    }
    if (now.kind !== "education_529") now.beneficiary_id = null;
    const joint = oneOwner.includes(now.kind ?? "") && now.owners.length > 1;
    if (joint || (now.kind === "education_529" && now.owners.some((o) => dependent(o.person_id)))) {
      if (owners) return no("This kind of account can have only one owner.");
      if (newType) {
        now.owners = [];
        now.mapping_confirmed = false;
      }
    }
    if (sources) {
      const { sources: mix, as_of } = sources as { sources: Row[]; as_of: string };
      if (mix.some((part) => !parts.includes(part.kind as string))) {
        return no("This kind of account can't have that tax type.");
      }
      now.sources = mix.map((part) => ({ ...source("whole"), ...part, as_of }));
    }
    if (confirmed) {
      if (!now.owners.length) return no("Pick an owner first.");
      if (now.kind === null) return no("Pick the kind of account first.");
      if (!now.sources.length) now.sources = [source(parts[0])];
      now.mapping_confirmed = true;
    }
    store.accounts[at] = facts(now);
    return Response.json(store.accounts[at]);
  }

  // What Duckets does with a request about accounts. A test that loses the answer calls it itself.
  function carryOut(method: string, path: string, body: Row): Response | undefined {
    const [, id] = /\/accounts(?:\/(\d+))?$/.exec(path) ?? [];
    if (!path.endsWith("/accounts") && !id) return undefined;
    if (method === "GET") return Response.json({ accounts: store.accounts });
    const at = store.accounts.findIndex((each) => String(each.id) === id);
    if (at < 0) return refused(404, "not_found", "Account not found.");
    return patch(at, body);
  }

  const { sent } = serve({
    people,
    ...rest,
    answer: (method, path, body) => answer(method, path, body) ?? carryOut(method, path, body),
  });
  return {
    store,
    carryOut,
    // [method, account's id, body], in order. The version isn't in it: `patch` checks that.
    sent: () =>
      sent.map(({ method, path, body: { version: _, ...body } }) => [
        method,
        Number(/accounts\/(\d+)/.exec(path)?.[1]),
        body,
      ]),
    change: (id: number, now: Partial<Account>) => {
      store.accounts = store.accounts.map((each) => (each.id === id ? facts({ ...each, ...now }) : each));
    },
  };
}

export const openPage = () => open("/h/maple/imports/check");
// The page reads the list again. A reading that's under way would do instead, so that ends first.
export const readAgain = async () => {
  await act(() => new Promise<void>((resolve) => setTimeout(resolve, 50)));
  act(() => void window.dispatchEvent(new Event("visibilitychange")));
  await settle();
};

const rowOf = (name: string) =>
  page()
    .queryAllByRole("listitem")
    .find((row) => row.querySelector("p")?.textContent === name);
export const row = (name: string) => {
  const found = rowOf(name);
  if (!found) throw new Error(`No row called ${name}`);
  return within(found);
};
export const rowWords = (name: string) => rowOf(name)?.textContent ?? null;
export const cardRows = (title: string) => {
  const card = page().queryByRole("region", { name: title });
  return card && within(card).getAllByRole("listitem").map((each) => each.querySelector("p")!.textContent);
};
export const owners = (name: string) =>
  row(name)
    .queryAllByRole("button")
    .filter((each) => each.hasAttribute("aria-pressed"))
    .map((each) => `${each.textContent}${each.getAttribute("aria-pressed") === "true" ? "*" : ""}`);
export const tax = (name: string) =>
  row(name).queryByRole<HTMLSelectElement>("combobox", { name: `How ${name} is taxed` });
export const taxShown = (name: string) => tax(name)?.selectedOptions[0].textContent;
export const press = async (name: string, owner: string) => {
  await userEvent.click(row(name).getByRole("button", { name: owner }));
  await settle();
};
export const pick = async (name: string, choice: string) => {
  await userEvent.selectOptions(tax(name)!, choice);
  await settle();
};
export const said = (name: string) =>
  row(name).queryAllByRole("alert").map((each) => each.textContent);
export const heading = () => page().queryByRole("heading", { level: 2 })?.textContent;
export const view = async (name: "New" | "All") => {
  await userEvent.click(page().getByRole("button", { name }));
};
export const saved = (name: string) =>
  waitFor(() => {
    if (row(name).queryByText("Saving…")) throw new Error("Still saving");
  });
export { page, screen };
